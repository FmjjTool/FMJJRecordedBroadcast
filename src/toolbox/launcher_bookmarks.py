"""快捷跳转「网站」收藏夹的数据模型、浏览器收藏夹 HTML 导入与树操作。

这里是快捷跳转页（网站模式）的纯数据层：
- 解析浏览器导出的 Netscape Bookmark HTML（只保留 http/https 链接与文件夹层级）；
- 收藏夹树的校验、搜索、增删改移等纯函数；
- 图标 data URI 的受限解码（供页面图标线程复用 image_safety 栅格化）。

配置读写仍由 config_manager / convert_cache_store 负责：
状态存放在 config.json 的 convert.launcher_bookmarks，与 launcher_items 分开。
"""
from __future__ import annotations

import base64
import os
import re
import stat
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

# 导入与树规模上限（与 convert_cache_store 的存储校验保持一致）
MAX_IMPORT_BYTES = 8 * 1024 * 1024
MAX_NODES = 5000
MAX_DEPTH = 12
MAX_NAME_LENGTH = 256
MAX_URL_LENGTH = 4096
MAX_ICON_URI_LENGTH = 128 * 1024
MAX_SEARCH_RESULTS = 100
DEFAULT_ROOT_NAME = "个人收藏"

_ICON_MIME_TYPES = ("png", "jpeg", "webp", "gif", "bmp", "x-icon", "vnd.microsoft.icon")
_ICON_PAYLOAD_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}")


class BookmarkImportError(ValueError):
    """导入收藏夹文件时的用户可读错误（消息可直接展示）。"""


def _text_ok(value, max_length, *, allow_empty):
    if type(value) is not str or len(value) > max_length:
        return False
    if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
           for char in value):
        return False
    return True if allow_empty else bool(value.strip())


def _clean_text(raw):
    text = "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in raw)
    return " ".join(text.split())[:MAX_NAME_LENGTH]


def validate_node_name(name):
    """校验并返回去掉首尾空白后的名称；失败抛出带说明的 ValueError。"""
    if type(name) is not str:
        raise ValueError("名称不能为空")
    cleaned = "".join(" " if ord(char) < 32 or ord(char) == 127 else char
                      for char in name).strip()
    if not cleaned:
        raise ValueError("名称不能为空")
    if len(cleaned) > MAX_NAME_LENGTH:
        raise ValueError(f"名称不能超过 {MAX_NAME_LENGTH} 个字符")
    return cleaned


def validate_link_name(name, url):
    """链接显示名称：去掉控制字符与首尾空白；留空时回退为网址主机名。"""
    if name is None:
        cleaned = ""
    elif type(name) is not str:
        raise ValueError("名称格式不正确")
    else:
        cleaned = "".join(" " if ord(char) < 32 or ord(char) == 127 else char
                          for char in name).strip()
    if len(cleaned) > MAX_NAME_LENGTH:
        raise ValueError(f"名称不能超过 {MAX_NAME_LENGTH} 个字符")
    return cleaned or display_host(url)


def validate_http_link(url):
    """校验并返回 http/https 网址；拒绝其它协议、空白字符与账号密码。"""
    if type(url) is not str or not url.strip():
        raise ValueError("请输入网址")
    value = url.strip()
    if len(value) > MAX_URL_LENGTH:
        raise ValueError("网址过长")
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        raise ValueError("网址不能包含空格或换行")
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        _ = parts.port
    except ValueError:
        raise ValueError("网址格式不正确") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("仅支持 http:// 或 https:// 链接")
    if parts.username is not None or parts.password is not None:
        raise ValueError("网址不能包含账号密码")
    if not hostname or any(char.isspace() for char in hostname):
        raise ValueError("网址缺少有效的主机名")
    return value


def display_host(url):
    """空标题链接的回退名称：取主机名；解析失败时原样返回。"""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return (host or url).rstrip(".")


def normalize_icon_uri(uri):
    """仅接受受限类型的 base64 图片 data URI；不合格返回空串（丢弃图标）。"""
    if type(uri) is not str:
        return ""
    value = uri.strip()
    if not value or len(value) > MAX_ICON_URI_LENGTH:
        return ""
    if not value.lower().startswith("data:"):
        return ""
    header, sep, payload = value[5:].partition(",")
    if not sep or ";base64" not in header.lower():
        return ""
    mime = header.split(";", 1)[0].strip().lower()
    if not mime.startswith("image/"):
        return ""
    kind = mime[6:]
    if kind not in _ICON_MIME_TYPES:
        return ""
    if not payload or not _ICON_PAYLOAD_RE.fullmatch(payload):
        return ""
    try:
        raw = base64.b64decode(payload, validate=True)
    except Exception:
        return ""
    if not raw or len(raw) > 512 * 1024:
        return ""
    return f"data:image/{kind};base64,{payload}"


def decode_icon_data_uri(uri, *, max_bytes=512 * 1024):
    """把收藏夹图标 data URI 解码为受限字节；不合格抛出 ValueError。"""
    if type(uri) is not str or len(uri) > MAX_ICON_URI_LENGTH:
        raise ValueError("图标数据无效")
    normalized = normalize_icon_uri(uri)
    if not normalized:
        raise ValueError("图标数据无效")
    payload = normalized.split(",", 1)[1]
    raw = base64.b64decode(payload, validate=True)
    if type(max_bytes) is not int or not 0 < len(raw) <= max_bytes:
        raise ValueError("图标数据过大")
    return raw


def empty_state():
    return {
        "version": 1,
        "root_name": DEFAULT_ROOT_NAME,
        "source": "",
        "imported_at": "",
        "items": [],
    }


def normalize_state(state):
    """通过存储层校验器归一化收藏夹状态，返回 (state, revision)。"""
    from .convert_cache_store import _launcher_bookmarks
    return _launcher_bookmarks(state)


def load_bookmark_state():
    """读取当前 config.json 的收藏夹状态，返回 (state, revision)。"""
    from .config_manager import load_convert_config
    raw = load_convert_config().get("launcher_bookmarks", {})
    return normalize_state(raw)


def save_bookmark_state(state, expected_revision):
    """按乐观版本校验只替换 convert.launcher_bookmarks，返回 (归一化状态, 新版本)。"""
    from .config_manager import save_launcher_bookmarks_settings
    saved = save_launcher_bookmarks_settings(state, expected_revision)
    return normalize_state(saved)


class _NetscapeParser(HTMLParser):
    """容错的 Netscape Bookmark 解析器：只在闭合 H3 / A 时产出节点。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"children": []}
        self._stack = [self.root]
        self._dl_pushed = []
        self._pending_folder = None
        self._heading = None
        self._anchor = None
        self._node_count = 0
        self.skipped_links = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "h3":
            if self._anchor is not None:
                self._anchor = None
            self._heading = []
        elif tag == "a":
            if self._heading is not None:
                self._heading = None
            attributes = {str(key).lower(): value for key, value in attrs if value is not None}
            self._anchor = {"href": attributes.get("href", ""), "icon": attributes.get("icon", ""),
                            "text": []}
        elif tag == "dl":
            pushed = False
            if self._pending_folder is not None:
                self._stack.append(self._pending_folder)
                self._pending_folder = None
                pushed = True
            self._dl_pushed.append(pushed)
            if len(self._stack) - 1 > MAX_DEPTH:
                raise BookmarkImportError(f"收藏夹层级超过 {MAX_DEPTH} 层，已停止导入")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "h3" and self._heading is not None:
            name = _clean_text("".join(self._heading))
            self._heading = None
            if not name:
                name = "未命名文件夹"
            self._node_count += 1
            if self._node_count > MAX_NODES:
                raise BookmarkImportError(f"收藏夹条目超过 {MAX_NODES} 个，已停止导入")
            folder = {"kind": "folder", "name": name, "children": []}
            self._stack[-1]["children"].append(folder)
            # 紧随其后的 <DL> 归入这个文件夹；没有 <DL> 时它就是一个空文件夹
            self._pending_folder = folder
        elif tag == "a" and self._anchor is not None:
            href = self._anchor["href"].strip()
            title = _clean_text("".join(self._anchor["text"]))
            self._pending_folder = None
            raw_icon = self._anchor["icon"]
            self._anchor = None
            try:
                url = validate_http_link(href)
            except ValueError:
                self.skipped_links += 1
                return
            name = title or display_host(url)
            name = name[:MAX_NAME_LENGTH]
            icon = normalize_icon_uri(raw_icon) if raw_icon else ""
            self._node_count += 1
            if self._node_count > MAX_NODES:
                raise BookmarkImportError(f"收藏夹条目超过 {MAX_NODES} 个，已停止导入")
            self._stack[-1]["children"].append(
                {"kind": "link", "name": name, "url": url, "icon": icon})
        elif tag == "dl":
            if self._dl_pushed:
                pushed = self._dl_pushed.pop()
                if pushed and len(self._stack) > 1:
                    self._stack.pop()

    def handle_data(self, data):
        if self._anchor is not None:
            self._anchor["text"].append(data)
        elif self._heading is not None:
            self._heading.append(data)


def parse_bookmark_html(text, *, source_name="", imported_at=None):
    """解析浏览器导出的收藏夹 HTML，返回归一化后的收藏夹状态。

    - 仅收 http/https 链接；其它协议（javascript:、file:、place: 等）跳过；
    - 单层顶层文件夹（例如「收藏夹栏」）自动展开为根层；
    - 空标题链接使用主机名作为回退名称；
    - 超限 / 无内容 / 校验失败抛出 BookmarkImportError。
    """
    if type(text) is not str:
        raise BookmarkImportError("收藏夹文件内容无效")
    if len(text) > MAX_IMPORT_BYTES:
        raise BookmarkImportError("收藏夹文件过大，已停止导入")
    parser = _NetscapeParser()
    try:
        parser.feed(text)
        parser.close()
    except BookmarkImportError:
        raise
    except Exception:
        raise BookmarkImportError("收藏夹文件解析失败") from None

    children = parser.root["children"]
    if not children:
        raise BookmarkImportError("没有找到浏览器书签内容，请确认选择的是收藏夹导出的 HTML 文件")

    items = children
    if len(children) == 1 and children[0]["kind"] == "folder":
        items = children[0]["children"]
    folders, links = count_items(items)
    if folders == 0 and links == 0:
        raise BookmarkImportError("文件中没有可导入的网站链接或文件夹")

    source = os.path.basename(source_name or "")
    source = "".join(" " if ord(char) < 32 or ord(char) == 127 else char
                     for char in source).strip()[:MAX_NAME_LENGTH]
    if imported_at is None:
        imported_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state = {
        "version": 1,
        "root_name": DEFAULT_ROOT_NAME,
        "source": source,
        "imported_at": str(imported_at)[:32],
        "items": items,
    }
    try:
        state, _ = normalize_state(state)
    except Exception:
        raise BookmarkImportError("收藏夹内容不符合格式要求，已停止导入") from None
    return state


def parse_bookmark_file(path):
    """读取并解析一个本地收藏夹 HTML 文件（有大小上限的普通文件读取）。"""
    try:
        info = os.stat(path)
    except OSError:
        raise BookmarkImportError("无法读取收藏夹文件") from None
    if not stat.S_ISREG(info.st_mode):
        raise BookmarkImportError("请选择一个收藏夹 HTML 文件")
    if info.st_size <= 0:
        raise BookmarkImportError("收藏夹文件为空")
    if info.st_size > MAX_IMPORT_BYTES:
        raise BookmarkImportError(
            f"收藏夹文件超过 {MAX_IMPORT_BYTES // (1024 * 1024)} MB 上限")
    try:
        with open(path, "rb") as stream:
            raw = stream.read(MAX_IMPORT_BYTES + 1)
    except OSError:
        raise BookmarkImportError("无法读取收藏夹文件") from None
    if len(raw) > MAX_IMPORT_BYTES:
        raise BookmarkImportError(
            f"收藏夹文件超过 {MAX_IMPORT_BYTES // (1024 * 1024)} MB 上限")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BookmarkImportError("收藏夹文件不是 UTF-8 编码，请重新导出后再导入") from None
    return parse_bookmark_html(text, source_name=os.path.basename(path))


def count_items(items):
    """统计一组树节点下的 (文件夹数, 链接数)。"""
    folders = links = 0
    stack = list(items) if type(items) is list else []
    while stack:
        node = stack.pop()
        if type(node) is not dict:
            continue
        if node.get("kind") == "folder":
            folders += 1
            children = node.get("children")
            if type(children) is list:
                stack.extend(children)
        elif node.get("kind") == "link":
            links += 1
    return folders, links


def count_state(state):
    return count_items(state.get("items", []))


def count_descendants(folder):
    """删除确认文案用：不含文件夹自身的子文件夹数与网站数。"""
    return count_items(folder.get("children", []))


def find_parent_list(items, target):
    """返回直接包含 target 的 children 列表；找不到返回 None。"""
    if type(items) is not list:
        return None
    stack = [items]
    while stack:
        children = stack.pop()
        for node in children:
            if node is target:
                return children
            if type(node) is dict and node.get("kind") == "folder":
                sub = node.get("children")
                if type(sub) is list:
                    stack.append(sub)
    return None


def remove_node(items, target):
    parent = find_parent_list(items, target)
    if parent is None:
        return False
    for index, node in enumerate(parent):
        if node is target:
            del parent[index]
            return True
    return False


def folder_contains(ancestor, target):
    """ancestor 是否为 target 本身或其子孙文件夹。"""
    if ancestor is target:
        return True
    stack = [ancestor]
    while stack:
        node = stack.pop()
        children = node.get("children") if type(node) is dict else None
        if type(children) is not list:
            continue
        for child in children:
            if child is target:
                return True
            if type(child) is dict and child.get("kind") == "folder":
                stack.append(child)
    return False


def iter_folders(items, path=(), *, exclude=None):
    """按树序产出 (祖先名称元组, 文件夹)；可排除某文件夹整棵子树。"""
    for node in items:
        if type(node) is not dict or node.get("kind") != "folder":
            continue
        if exclude is not None and folder_contains(exclude, node):
            continue
        folder_path = path + (node.get("name", ""),)
        yield folder_path, node
        yield from iter_folders(node.get("children", []), folder_path, exclude=exclude)


def folder_choices(state, *, exclude=None):
    """编辑/新建对话框的「所在位置」选项：[(显示路径, 目标 children 列表)]。"""
    root_name = state.get("root_name", DEFAULT_ROOT_NAME)
    choices = [(f"{root_name}（顶层）", state["items"])]
    for folder_path, folder in iter_folders(state["items"], exclude=exclude):
        choices.append((f"{root_name} / " + " / ".join(folder_path), folder["children"]))
    return choices


def move_node(items, target, new_children):
    """把 target 移到 new_children 末尾（调用方负责排除自身上下级）。"""
    if find_parent_list(items, target) is None:
        return False
    if new_children is None or not hasattr(new_children, "append"):
        return False
    remove_node(items, target)
    new_children.append(target)
    return True


def new_folder(name):
    return {"kind": "folder", "name": validate_node_name(name), "children": []}


def new_link(name, url):
    url = validate_http_link(url)
    return {"kind": "link", "name": validate_link_name(name, url), "url": url, "icon": ""}


def is_link_item(item):
    """launcher_items 条目是否为旧版链接快捷项（type 标记或 http/https 路径）。"""
    if type(item) is not dict:
        return False
    path = str(item.get("path", "")).lower()
    return item.get("type") == "link" or path.startswith(("http://", "https://"))


def migrate_legacy_links(state, items):
    """把 launcher_items 中有效的 http/https 链接迁入收藏夹根层末尾。

    返回 (归一化前的 state 副本, items 列表副本, 迁移数量)；不修改入参。
    无效链接（非 http/https、缺主机等）保留在 items 中，不删除用户数据。
    """
    import copy
    if type(state) is not dict or type(items) is not list:
        return copy.deepcopy(state), copy.deepcopy(items), 0
    new_state = copy.deepcopy(state)
    root_items = new_state.setdefault("items", [])
    if type(root_items) is not list:
        return copy.deepcopy(state), copy.deepcopy(items), 0
    new_items = []
    moved = 0
    total = count_items(root_items)[0] + count_items(root_items)[1]
    for item in items:
        if not is_link_item(item):
            new_items.append(copy.deepcopy(item))
            continue
        try:
            url = validate_http_link(item.get("path", ""))
            name = validate_link_name(item.get("name", ""), url)
        except ValueError:
            new_items.append(copy.deepcopy(item))
            continue
        if total + 1 > MAX_NODES:
            new_items.append(copy.deepcopy(item))
            continue
        root_items.append({"kind": "link", "name": name, "url": url, "icon": ""})
        total += 1
        moved += 1
    return new_state, new_items, moved


def search_bookmarks(items, query, limit=MAX_SEARCH_RESULTS):
    """按名称/网址大小写不敏感搜索整棵树；返回 (结果列表, 命中总数)。

    结果元素：{"kind", "node", "path"}，path 为祖先文件夹名称元组（不含根名称）。
    文件夹与其中的链接均可能命中；保持树序。
    """
    needle = " ".join(str(query or "").split()).casefold()
    if not needle:
        return [], 0
    results = []
    total = 0

    def walk(children, path):
        nonlocal total
        for node in children:
            if type(node) is not dict:
                continue
            kind = node.get("kind")
            name = str(node.get("name", ""))
            matched = needle in name.casefold()
            if kind == "link":
                matched = matched or needle in str(node.get("url", "")).casefold()
            if matched:
                total += 1
                if len(results) < limit:
                    results.append({"kind": kind, "node": node, "path": path})
            if kind == "folder":
                walk(node.get("children", []), path + (name,))

    walk(items, ())
    return results, total