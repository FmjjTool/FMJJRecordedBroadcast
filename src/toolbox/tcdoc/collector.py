"""腾讯文档监控 · 浏览器能力（正文预览 / 登录 / 诊断 + 旧版指标兜底）。

浏览量和表格同步使用 `http_api`；智能文档正文使用 `aio_http` 纯 HTTP 读取。
本模块保留浏览器用于：
1. 普通文档正文预览与旧智能文档诊断；
2. 统一管理器已提供的当前登录态注入；
3. 页面改版时的诊断包；
4. `collect()` 旧版浏览器指标采集，作为接口异常时的备用路径。

浏览器统一走 toolbox.browser.launch（系统 Edge → Chrome → 本地内核），
不单独维护渠道列表。
"""

from __future__ import annotations

import re
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from toolbox.browser import launch as pw_launch

from . import config as cfg_mod
from . import body_images, http_api, job_runtime, pull_layers, resource_guard
from .browser_identity import (BrowserIdentityGuard, SessionStopped, browser_step,
                               browser_task, check_active, current_scope,
                               require_browser_context, validate_document)

PAGE_TIMEOUT = 90_000
LOGIN_TIMEOUT = 900

# 页面可用性等待 / 登录态识别
LOGIN_HINTS = ("登录腾讯文档", "立即登录", "扫码登录")

# 弹层里的汇总文案，如「浏览量 16566」「文档成员 · 1704」
VIEW_PATTERNS = (
    r"浏览量\s*[:：]?\s*(\d{1,9})",
    r"浏览(?:次数|人数|总量)\s*[:：]?\s*(\d{1,9})",
)
MEMBER_PATTERNS = (
    r"文档成员\s*[·•:：]?\s*(\d{1,9})",
    r"成员\s*[·•:]\s*(\d{1,9})",
    r"共\s*(\d{1,9})\s*[个位]?成员",
    r"(\d{1,9})\s*位成员",
    r"成员数\s*[:：]?\s*(\d{1,9})",
)

MEMBER_ENTRIES = ["文档成员", "成员管理", "文档成员管理", "协作成员", "成员"]
VIEW_ENTRIES = ["浏览记录", "浏览统计", "文档浏览", "浏览量"]

OVERLAY_SELECTORS = (
    ".dui-modal",
    "[class*=dui-modal]",
    "[class*=drawer]",
    "[class*=dui-dialog]",
    "[class*=dialog]",
    "[class*=popover]",
)

CLICKABLE_ANCESTOR = (
    "e => e.closest('button, [role=button], [class*=button], [class*=trigger]') || e"
)

_LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled", "--disable-notifications",
                "--no-proxy-server"]


class LoginRequired(RuntimeError):
    """登录态缺失或已过期。"""


# ==================== 浏览器基础 ====================

@browser_step
def _sync_api():
    try:
        from toolbox.browser_process import sync_playwright
    except ImportError as exc:  # noqa: BLE001 - 缺依赖时给可操作提示
        raise RuntimeError(
            "未安装 playwright，无法采集腾讯文档。\n"
            "请执行：pip install playwright（首次还需重新打开本页）") from exc
    return sync_playwright


@browser_step
def _new_context(browser, state: Path | None, *, body_doc=None):
    """只建全新上下文；state 仅兼容旧调用签名，不读取旧快照。"""
    scope = current_scope()
    kwargs = {
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "viewport": {"width": 1500, "height": 950},
        "service_workers": "block", "accept_downloads": False,
        "ignore_https_errors": False,
    }
    try:
        context = browser.new_context(**kwargs)
    except SessionStopped:
        raise
    except Exception:
        check_active()
        raise RuntimeError("无法创建文档浏览器会话") from None
    try:
        cancel = job_runtime._BODY_CANCEL.get()
        if cancel is None:
            BrowserIdentityGuard(scope, body_doc=body_doc).install(context)
        else:
            class PreviewGuard(BrowserIdentityGuard):
                def _route(self, route, request=None):
                    # Cancel blocks new browser requests without poisoning the
                    # identity lease needed to retain completed local pages.
                    if cancel():
                        route.abort()
                        return
                    return super()._route(route, request)
            PreviewGuard(scope, body_doc=body_doc).install(context)
    except BaseException:
        try:
            context.close()
        finally:
            raise
    return context


@browser_step
def _emit(on_status, text: str) -> None:
    if on_status:
        try:
            on_status(text)
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001 - 状态回调不许影响采集
            check_active()
            pass


@browser_step
def _safe_text(page, selector: str) -> str:
    try:
        return page.inner_text(selector) or ""
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001
        check_active()
        return ""


@browser_step
def _body_text(page, limit: int = 400_000) -> str:
    try:
        return (page.inner_text("body") or "")[:limit]
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001
        check_active()
        return ""


@browser_step
def _wait_ready(page, timeout_ms: int = PAGE_TIMEOUT) -> None:
    try:
        page.wait_for_selector("#workbench-titlebar", timeout=timeout_ms)
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001 - 页面结构可能改版，继续等待即可
        check_active()
        pass
    deadline = time.time() + min(timeout_ms / 1000, 30)
    while time.time() < deadline:
        if "正在下载" not in _body_text(page, 5000):
            break
        page.wait_for_timeout(500)
    page.wait_for_timeout(1500)


@browser_step
def _is_login_required(page) -> bool:
    bar = _safe_text(page, "#workbench-titlebar")
    if any(hint in bar for hint in LOGIN_HINTS):
        return True
    body = _body_text(page, 5000)
    return any(hint in body for hint in LOGIN_HINTS) and "只能查看" in body


# ==================== 页面交互 ====================

@browser_step
def _overlay_text(page) -> str:
    chunks: list[str] = []
    for selector in OVERLAY_SELECTORS:
        try:
            handles = page.query_selector_all(selector)
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001
            check_active()
            continue
        for handle in handles:
            try:
                if not handle.is_visible():
                    continue
                text = handle.inner_text()
                if text and len(text) < 20_000:
                    chunks.append(text)
            except SessionStopped:
                raise
            except Exception:  # noqa: BLE001
                check_active()
                continue
    return "\n".join(chunks)


@browser_step
def _scan(page, patterns, timeout: float = 20.0) -> int | None:
    """轮询弹层与页面文本，命中「浏览量 16566」这类汇总文案。"""
    deadline = time.time() + timeout
    while True:
        for text in (_overlay_text(page), _body_text(page)):
            for pattern in patterns:
                found = re.findall(pattern, text)
                if found:
                    return int(found[-1])
        if time.time() > deadline:
            return None
        page.wait_for_timeout(500)


@browser_step
def _click_text(page, texts, exact: bool = False) -> bool:
    """按可见短文本点击入口；跳过弹窗内部文本和说明性长文本。"""
    for text in texts:
        try:
            locator = page.get_by_text(text, exact=exact)
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001
            check_active()
            continue
        for index in range(min(locator.count(), 12)):
            element = locator.nth(index)
            try:
                if not element.is_visible():
                    continue
                label = (element.inner_text() or "").strip()
                if len(label) > 12:
                    continue
                inside_overlay = element.evaluate(
                    "e => !!e.closest('.dui-modal, [class*=drawer], [class*=dui-dialog]')")
                if inside_overlay:
                    continue
                target = element.evaluate_handle(CLICKABLE_ANCESTOR)
                target.as_element().click(timeout=4000)
                page.wait_for_timeout(700)
                return True
            except SessionStopped:
                raise
            except Exception:  # noqa: BLE001
                check_active()
                continue
    return False


@browser_step
def _click_avatars(page) -> bool:
    """点击标题栏协作者头像，通常可打开「文档成员管理」。"""
    selectors = (
        "#workbench-titlebar [class*=avatar]",
        "#workbench-titlebar [class*=avator]",
        "[class*=collaborator]",
    )
    for selector in selectors:
        try:
            handles = page.query_selector_all(selector)
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001
            check_active()
            continue
        for handle in handles:
            try:
                if not handle.is_visible():
                    continue
                target = handle.evaluate_handle(CLICKABLE_ANCESTOR)
                target.as_element().click(timeout=4000)
                page.wait_for_timeout(800)
                return True
            except SessionStopped:
                raise
            except Exception:  # noqa: BLE001
                check_active()
                continue
    return False


@browser_step
def _click_through_more(page, texts) -> bool:
    """先展开「更多」菜单，再在里面找目标入口。"""
    try:
        more = page.get_by_text("更多", exact=True)
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001
        check_active()
        return False
    for index in range(min(more.count(), 6)):
        element = more.nth(index)
        try:
            if not element.is_visible():
                continue
            element.click(timeout=3000)
            page.wait_for_timeout(600)
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001
            check_active()
            continue
        if _click_text(page, texts, exact=True) or _click_text(page, texts):
            return True
        _close_overlays(page)
    return False


@browser_step
def _close_overlays(page) -> None:
    for _ in range(2):
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001
            check_active()
            return


@browser_step
def _read_members(page) -> int:
    value = _scan(page, MEMBER_PATTERNS, timeout=3)
    if value:
        return value
    if not _click_text(page, MEMBER_ENTRIES):
        if not _click_avatars(page):
            _click_through_more(page, MEMBER_ENTRIES)
    value = _scan(page, MEMBER_PATTERNS, timeout=20)
    _close_overlays(page)
    if not value:
        raise RuntimeError("未能读取到「文档成员」数量，页面入口可能已改版"
                           "（可在文档维护页生成诊断包）")
    return value


@browser_step
def _read_views(page) -> int:
    value = _scan(page, VIEW_PATTERNS, timeout=3)
    if value:
        return value
    if not _click_text(page, VIEW_ENTRIES):
        _click_through_more(page, VIEW_ENTRIES)
    value = _scan(page, VIEW_PATTERNS, timeout=20)
    _close_overlays(page)
    if not value:
        raise RuntimeError("未能读取到「浏览量」，页面入口可能已改版"
                           "（可在文档维护页生成诊断包）")
    return value


# ==================== 接口取数 ====================

@browser_step
def _merge_api(responses, data: dict) -> None:
    for response in responses:
        try:
            body = response.json()
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001 - 非 JSON 或响应已释放
            check_active()
            continue
        if not isinstance(body, dict):
            continue
        url = response.url
        if "get_count" in url:
            result = body.get("result") or {}
            if isinstance(result.get("count"), int):
                data["members"] = result["count"]
        elif "browser_list" in url:
            if isinstance(body.get("views"), int):
                data["views"] = body["views"]
            if isinstance(body.get("total"), int):
                data["readers"] = body["total"]


@browser_step
def _wait_api(page, responses, timeout: float = 25.0, data: dict | None = None) -> dict:
    deadline = time.time() + timeout
    data = dict(data or {})
    while True:
        _merge_api(responses, data)
        if data.get("members") is not None and data.get("views") is not None:
            return data
        if time.time() > deadline:
            return data
        page.wait_for_timeout(700)


@browser_step
def _fetch_web_views(page) -> dict:
    """直接调文档自己的统计接口取浏览量 / 已查看人数。

    智能表格新版分享面板已经不展示「浏览记录」，等页面自己发 browser_list 请求
    会不稳定；这里用 opendoc 拿到真实 padId，再直接请求 browser_list。
    """
    try:
        info = page.evaluate("""async () => {
            const m = document.cookie.match(/(?:^|; )TOK=([^;]+)/);
            const tok = m ? decodeURIComponent(m[1]) : '';
            const key = location.pathname.split('/').filter(Boolean).pop() || '';
            const r = await fetch('/dop-api/opendoc?u=&noEscape=1&id='
                + encodeURIComponent(key) + '&normal=1&outformat=1&wb=1&nowb=0',
                {credentials: 'include'});
            if (!r.ok) return null;
            const raw = (await r.text()).trim();
            let data;
            try {
                // 大部分是纯 JSON；旧版接口可能包成 JSONP，先看首字符再剥壳
                if (raw[0] === '{' || raw[0] === '[') {
                    data = JSON.parse(raw);
                } else {
                    const i = raw.indexOf('('), j = raw.lastIndexOf(')');
                    data = JSON.parse(i >= 0 && j > i ? raw.slice(i + 1, j) : raw);
                }
            } catch (e) { return null; }
            const cv = data.clientVars || {};
            if (!cv.padId) return null;
            const url = '/cgi-bin/online_docs/browser_list?domain_id='
                + encodeURIComponent(cv.domainId || '300000000')
                + '&pad_id=' + encodeURIComponent(cv.padId)
                + '&start=0&limit=15&xsrf=' + encodeURIComponent(tok);
            const r2 = await fetch(url, {credentials: 'include'});
            if (!r2.ok) return null;
            const d2 = await r2.json();
            return {views: d2.views, readers: d2.total, pad: cv.padId};
        }""")
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001 - 接口失败继续走界面兜底
        check_active()
        return {}
    if not isinstance(info, dict):
        return {}
    out = {}
    if isinstance(info.get("views"), int):
        out["views"] = info["views"]
    if isinstance(info.get("readers"), int):
        out["readers"] = info["readers"]
    return out


@browser_step
def _open_share_panel(page) -> bool:
    """智能表格 / AI 文档等类型打开「分享」面板才会请求浏览统计接口。"""
    try:
        locator = page.get_by_text("分享", exact=True)
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001
        check_active()
        return False
    for index in range(min(locator.count(), 6)):
        element = locator.nth(index)
        try:
            if not element.is_visible():
                continue
            element.click(timeout=3000)
            page.wait_for_timeout(1200)
            return True
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001
            check_active()
            continue
    return False


# 文档正文预览：不同文档类型的正文容器（取不到就回退到整页文本）
PREVIEW_SELECTORS = {
    "aio": ("#sc-page-content", "#sc-page-edit-content", "#grid-root"),
    "doc": ("#workbench-content-container", "#grid-root"),
    "slide": ("#workbench-content-container",),
    "form": ("#workbench-content-container",),
    "pdf": ("#workbench-content-container",),
}
_ZW_SPACE = "\u200b\u200c\u200d\ufeff"


_PREVIEW_TEXT_JS = """(selector) => {
    const box = document.querySelector(selector);
    if (!box) return null;
    // 代码块的行号栏不属于正文：读取时临时隐藏，避免正文里混进 1/2/3…
    const gutters = Array.from(box.querySelectorAll(
        '.sc-code-linenumber-wrapper, .sc-block-code-linenumber-wrapper, .sc-code-linenumber-item'));
    const saved = gutters.map(el => el.style.display);
    try {
        gutters.forEach(el => { el.style.display = 'none'; });
        const text = box.innerText || '';
        return text.length > 1048576 ? {oversized: true} : text;
    } finally {
        gutters.forEach((el, i) => { el.style.display = saved[i]; });
    }
}"""


@browser_step
def _preview_text(page, selectors) -> str:
    """按候选顺序取第一个存在的正文容器（容器未渲染时返回空串，外层会重试）。"""
    for selector in selectors:
        try:
            text = page.evaluate(_PREVIEW_TEXT_JS, selector)
            from .body_preview import check_page_text, quota
            if type(text) is dict and text.get('oversized') is True:
                quota()
            if text is not None:
                check_page_text(text)
        except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
            raise
        except Exception:  # noqa: BLE001 - 选择器/页面异常
            check_active()
            continue
        if text is not None:
            return text or ""
    return ""


def _clean_preview_text(text: str) -> str:
    """去掉零宽字符与连续空行，避免预览框里出现大片空白。"""
    lines: list[str] = []
    for raw in str(text or "").translate({ord(ch): None for ch in _ZW_SPACE}).splitlines():
        line = raw.strip()
        if not line:
            if lines and lines[-1]:
                lines.append("")
            continue
        lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


# ==================== AI 文档多页面预览 ====================
# /aio/ 是「一篇文档里挂着很多子页面」的结构，左侧页面树里每个节点对应 ?p=<id>。
# 展开整棵树后逐页点击读取，才能拿到用户真正需要的全部正文。

AIO_SIDEBAR = "#sc-sidebar-section"
_AIO_TOGGLE = (':scope > div > [data-tid="sc-button"], '
               '[data-tid="sc-tree-expand"], [aria-expanded], '
               '.sc-tree-switcher')
_AIO_TREE_JS = """() => {
    const root = document.querySelector('#sc-sidebar-section');
    if (!root) return [];
    const selected = root.querySelectorAll('.sc-tree-node, [role="treeitem"]');
    if (selected.length > 2000) return {oversized: true};
    const rows = Array.from(selected);
    const seen = new Set();
    return rows.map(e => {
        const wrap = e.closest('[data-block-id]') || e;
        const id = wrap.getAttribute('data-block-id') || e.getAttribute('data-page-id') || '';
        if (!id || seen.has(id)) return null;
        seen.add(id);
        const title = e.querySelector('.sc-page-item-rich-title, .sc-page-title');
        const arrow = e.querySelector(':scope > div > [data-tid="sc-button"], '
            + '[data-tid="sc-tree-expand"], [aria-expanded], .sc-tree-switcher');
        let expanded = null;
        for (const candidate of [e, wrap, arrow]) {
            if (!candidate) continue;
            for (const name of ['aria-expanded', 'data-expanded', 'data-state']) {
                const value = String(candidate.getAttribute(name) || '').toLowerCase();
                if (['true', 'open', 'expanded'].includes(value)) expanded = true;
                if (['false', 'closed', 'collapsed'].includes(value)) expanded = false;
            }
            const label = (candidate.getAttribute('aria-label') || '') + ' '
                + (candidate.getAttribute('title') || '');
            if (/收起|collapse/i.test(label)) expanded = true;
            else if (/展开|expand/i.test(label)) expanded = false;
        }
        const ariaLevel = parseInt(e.getAttribute('aria-level') || wrap.getAttribute('aria-level'));
        const pad = parseInt(getComputedStyle(e).paddingLeft) || 8;
        const labelText = (title ? title.innerText : e.innerText || '').trim();
        if (labelText.length > 512 || id.length > 256) return {oversized: true};
        return {id, title: labelText,
            level: Number.isFinite(ariaLevel) ? Math.max(0, ariaLevel - 1)
                : Math.max(0, Math.round((pad - 8) / 12)),
            expanded, toggle: !!arrow};
    }).filter(Boolean);
}"""
_AIO_SCROLL_JS = """(position) => {
    const root = document.querySelector('#sc-sidebar-section');
    if (!root) return {top: 0, max: 0, height: 0};
    let box = null;
    const candidates = [root, ...root.querySelectorAll('*')];
    for (let p = root.parentElement, n = 0; p && n < 5; p = p.parentElement, n++) {
        if (p === document.body || p === document.documentElement) break;
        candidates.push(p);
    }
    for (const e of candidates) {
        if (e.clientHeight > 0 && e.scrollHeight > e.clientHeight + 2
                && /auto|scroll/.test(getComputedStyle(e).overflowY)) {
            if (!box || e.clientHeight > box.clientHeight) box = e;
        }
    }
    box = box || root;
    if (position !== null) box.scrollTop = position;
    return {top: box.scrollTop, max: Math.max(0, box.scrollHeight - box.clientHeight),
        height: box.clientHeight};
}"""
_AIO_FIND_NODE_JS = """(id) => {
    const root = document.querySelector('#sc-sidebar-section');
    if (!root) return null;
    return Array.from(root.querySelectorAll('.sc-tree-node, [role="treeitem"]')).find(e => {
        const wrap = e.closest('[data-block-id]') || e;
        return (wrap.getAttribute('data-block-id') || e.getAttribute('data-page-id')) === id;
    }) || null;
}"""


@browser_step
def _aio_tree_items(page) -> list[dict]:
    from .body_preview import quota
    items = page.evaluate(_AIO_TREE_JS) or []
    if (type(items) is not list or len(items) > 2000
            or any(type(item) is not dict or item.get('oversized')
                   or type(item.get('level')) is not int or not 0 <= item['level'] <= 32
                   for item in items)):
        quota()
    return items


@browser_step
def _aio_scroll(page, position=None) -> dict:
    return page.evaluate(_AIO_SCROLL_JS, position) or {"top": 0, "max": 0, "height": 0}


@browser_step
def _aio_node(page, page_id: str):
    # 参数传递而不是把外部页面 ID 拼进 CSS，避免引号或相似 ID 定位到其它页。
    handle = page.evaluate_handle(_AIO_FIND_NODE_JS, str(page_id))
    return handle.as_element()


@browser_step
def _aio_pages(page) -> list[dict]:
    """当前 DOM 窗口中的页面；不能据此判定整个目录完整。"""
    try:
        return [{key: item[key] for key in ("id", "title", "level")}
                for item in _aio_tree_items(page)]
    except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
        raise
    except Exception:  # noqa: BLE001
        check_active()
        return []


def _merge_aio_items(collected: list[dict], visible: list[dict]) -> None:
    """按重叠窗口中的邻居合并，保留虚拟树与展开后插入的目录顺序。"""
    by_id = {item["id"]: item for item in collected}
    for index, item in enumerate(visible):
        page_id = item["id"]
        value = {key: item[key] for key in ("id", "title", "level")}
        if page_id in by_id:
            by_id[page_id].update(value)
            continue
        previous = next((visible[i]["id"] for i in range(index - 1, -1, -1)
                         if visible[i]["id"] in by_id), None)
        following = next((row["id"] for row in visible[index + 1:]
                          if row["id"] in by_id), None)
        if previous is not None:
            insertion = next(i for i, row in enumerate(collected)
                             if row["id"] == previous) + 1
        elif following is not None:
            insertion = next(i for i, row in enumerate(collected)
                             if row["id"] == following)
        else:
            insertion = len(collected)
        if len(collected) >= 2000:
            from .body_preview import quota
            quota()
        collected.insert(insertion, value)
        by_id[page_id] = value


@browser_step
def _aio_expand_visible(page, visible: list[dict], attempted: set[str],
                        eligible: set[str] | None = None) -> bool:
    """优先读语义展开态；未知态只作一次有界探测，不依赖哈希类名。"""
    for index, item in enumerate(visible):
        page_id = item["id"]
        if (not item.get("toggle") or page_id in attempted
                or (eligible is not None and page_id not in eligible)):
            continue
        expanded = item.get("expanded")
        # 后面已有更深一层的行，是展开态的行为证据。
        if expanded is True or (index + 1 < len(visible)
                                and visible[index + 1]["level"] > item["level"]):
            continue
        try:
            node = _aio_node(page, page_id)
            arrow = node.query_selector(_AIO_TOGGLE) if node is not None else None
            if arrow is None:
                continue
            before_ids = {row["id"] for row in visible}
            arrow.click(timeout=2000)
            # DOM 重绘造成的临时缺失或 detached 不消耗展开机会；
            # 仅记已执行的点击，下一轮仍先核验当前展开态。
            attempted.add(page_id)
            for _ in range(5):
                page.wait_for_timeout(100)
                after = _aio_tree_items(page)
                current = next((row for row in after if row["id"] == page_id), {})
                if current.get("expanded") is True or {row["id"] for row in after} != before_ids:
                    break
            if expanded is None and len(after) < len(visible):
                # 无语义状态且探测实际收起了目录，恢复后不再猜测。
                node = _aio_node(page, page_id)
                arrow = node.query_selector(_AIO_TOGGLE) if node is not None else None
                if arrow is not None:
                    arrow.click(timeout=2000)
                    page.wait_for_timeout(150)
            return True
        except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
            raise
        except Exception:  # noqa: BLE001 - 保留已经收集到的目录，不把失败当完整
            check_active()
            continue
    return False


@browser_step
def _expand_aio_tree(page, is_cancelled=None,
                     collected: list[dict] | None = None) -> tuple[int, bool]:
    """展开并跨滚动窗口收集目录；DOM 没有全量凭据，永不据此删除历史页。

    找不到箭头、到达滚动底部或节点数稳定都只能证明当前渲染窗口稳定，
    不能证明云端页面树完整。返回的 complete 固定 False，直至有权威全量目录接口。
    """
    found = collected if collected is not None else []
    attempted: set[str] = set()
    deadline = time.monotonic() + 45
    try:
        previous_count = -1
        exhausted = False
        for _sweep in range(3):
            _aio_scroll(page, 0)
            page.wait_for_timeout(100)
            for _step in range(400):
                body_images._check_cancelled(is_cancelled)
                if time.monotonic() >= deadline or len(found) >= 2000:
                    exhausted = True
                    break
                visible = _aio_tree_items(page)
                _merge_aio_items(found, visible)
                if _aio_expand_visible(page, visible, attempted):
                    continue
                scroll = _aio_scroll(page)
                if scroll["top"] >= scroll["max"] - 1:
                    break
                _aio_scroll(page, min(scroll["max"], scroll["top"]
                                     + max(40, scroll["height"] * 0.75)))
                page.wait_for_timeout(100)
            if exhausted or len(found) == previous_count:
                break
            previous_count = len(found)
    except body_images.BodyImagesCancelled:
        raise
    except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
        raise
    except Exception:  # noqa: BLE001 - 页面树改版或中途卸载：保留部分目录，绝不推断删除
        check_active()
        pass
    # 超时或 DOM 中途卸载也要补齐已收集页面的祖先；否则重绘后无法重新展开定位。
    ancestors: list[dict] = []
    for item in found:
        while ancestors and ancestors[-1]["level"] >= item["level"]:
            ancestors.pop()
        item["ancestors"] = [parent["id"] for parent in ancestors]
        ancestors.append(item)
    return len(found), False


@browser_step
def _locate_aio_node(page, item: dict, is_cancelled=None):
    """图片加载与切页可能重绘虚拟树；每次按稳定 ID 从目录中重新定位。"""
    target = str(item["id"])
    deadline = time.monotonic() + 15
    attempted: set[str] = set()
    for _sweep in range(2):
        _aio_scroll(page, 0)
        page.wait_for_timeout(80)
        for _step in range(300):
            body_images._check_cancelled(is_cancelled)
            if time.monotonic() >= deadline:
                return None
            node = _aio_node(page, target)
            if node is not None:
                return node
            visible = _aio_tree_items(page)
            if _aio_expand_visible(page, visible, attempted,
                                   set(item.get("ancestors", []))):
                continue
            scroll = _aio_scroll(page)
            if scroll["top"] >= scroll["max"] - 1:
                break
            _aio_scroll(page, min(scroll["max"], scroll["top"]
                                 + max(40, scroll["height"] * 0.75)))
            page.wait_for_timeout(80)
    return None


def _merge_aio_directory(pages: list[dict], directory: list[dict]) -> None:
    """保留侧栏顺序，补入正文块或集合中的非侧栏页面。"""
    known = {item['id'] for item in pages}
    for item in directory:
        if item['id'] in known:
            continue
        if len(pages) >= 2000:
            from .body_preview import quota
            quota()
        pages.append({'id':item['id'],'title':item['title'],'level':0,
                      'ancestors':[],'direct':True})
        known.add(item['id'])


@browser_step
def _open_aio_page(page, item, doc, is_cancelled=None):
    """目录外页面使用网页自身的路由事件切换，目标必须在绑定清单中。"""
    body_images._check_cancelled(is_cancelled)
    if not item.get('direct'):
        node = _locate_aio_node(page, item, is_cancelled)
        if node is None:
            raise RuntimeError('侧栏中找不到该页面')
        entry = node.query_selector('.sc-page-item-rich-title, .sc-page-title') or node
        entry.click(timeout=4000)
    else:
        validate_document(doc)
        guard = require_browser_context(page.context)
        if item['id'] not in guard._aio_page_ids:
            guard.scope.stop()
        previous_read = guard._requests
        target = urlparse(doc['url'])
        switched = page.evaluate("""({path,id}) => {
            if(location.origin !== 'https://docs.qq.com' || location.pathname !== path) return false;
            const url=new URL(location.href); url.searchParams.set('p',id);
            history.pushState({},'',url);
            window.dispatchEvent(new PopStateEvent('popstate',{state:{}}));
            return true;
        }""", {'path':target.path,'id':item['id']})
        if switched is not True:
            guard.scope.stop()
        deadline = time.monotonic() + 10
        while guard._aio_loaded_pages.get(item['id'], 0) <= previous_read:
            body_images._check_cancelled(is_cancelled)
            if time.monotonic() >= deadline:
                raise RuntimeError('页面尚未完成加载')
            page.wait_for_timeout(100)
    page.wait_for_function(
        "pid => new URLSearchParams(location.search).get('p') === pid",
        arg=str(item['id']),timeout=8000)


@browser_step
def _aio_page_text(page, selectors, prev_text: str, is_cancelled=None) -> str:
    """切页后等正文渲染完：内容非空、与上一篇不同，并稳定一小段时间再取。

    子页面里的代码块 / 附件 / 子页面列表是分批渲染的，看到第一段文字就返回会截断，
    所以用「连续几次读到的内容一致」作为完成信号。
    """
    start = time.time()
    last, stable_since = "", 0.0
    while True:
        body_images._check_cancelled(is_cancelled)
        text = _preview_text(page, selectors)
        now = time.time()
        elapsed = now - start
        if text.strip() and text != prev_text:
            if text == last:
                if now - stable_since >= 0.4 and elapsed >= 0.85:
                    return text
            else:
                last, stable_since = text, now
        elif text.strip() and text == prev_text and elapsed >= 2.5:
            return text  # 两篇内容完全相同（少见）：别无限等下去
        if elapsed > 2.5 and not text.strip():
            try:
                if page.query_selector("#sc-page-content") is not None:
                    return ""  # 容器已渲染但确实没有正文
            except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
                raise
            except Exception:  # noqa: BLE001
                check_active()
                pass
        if elapsed > 10:
            return text
        page.wait_for_timeout(150)


@browser_step
def _read_aio_pages(page, pages: list[dict], on_status, doc=None,
                    is_cancelled=None, capture=None) -> list[dict]:
    """逐页点击侧栏切换，抓取每篇正文（进度通过 on_status 汇报）。"""
    selectors = PREVIEW_SELECTORS["aio"] + ("#workbench-content-container",)
    results: list[dict] = []
    text_bytes = image_count = 0
    prev = ""
    total = len(pages)
    for i, item in enumerate(pages, 1):
        title = item.get("title") or f"第 {i} 篇"
        _emit(on_status, f"正在读取第 {i}/{total} 篇：{title}")
        text, error, images = "", "", []
        try:
            body_images._check_cancelled(is_cancelled)
            _open_aio_page(page, item, doc or {}, is_cancelled)
            text = _aio_page_text(page, selectors, prev, is_cancelled)
            prev = text or prev
            images = body_images.collect_page_images(
                page, doc or {}, item["id"], on_status, is_cancelled,
                capture=capture)
        except body_images.BodyImagesCancelled as exc:
            # 本页尚未完成时不交给存档；携带此前已经读完的页面供外层保留。
            exc.completed_pages = list(results)
            raise
        except resource_guard.ResourceLimitError:
            raise
        except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
            raise
        except Exception:  # noqa: BLE001 - 单页失败继续抓其余页面，不输出URL或本地路径
            check_active()
            error = "页面未能完成读取，已保留旧存档，可重新抓取"
        check_active()
        from . import body_preview
        text = _clean_preview_text(body_preview.check_page_text(text))
        text_bytes += body_preview.text_bytes(text, body_preview.MAX_PAGE_BYTES, multiline=True)
        image_count += len(images)
        if text_bytes > body_preview.MAX_PAGE_TEXT_BYTES or image_count > body_preview.MAX_IMAGES:
            body_preview.quota()
        results.append({**item, "order": i, "text": text, "error": error, "images": images})
    return results


def join_pages(pages: list[dict]) -> str:
    """多篇正文合并成一段可滚动的文本，篇与篇之间带标题分隔。"""
    chunks = []
    for i, item in enumerate(pages, 1):
        title = item.get("title") or f"第 {i} 篇"
        body = item.get("error") or item.get("text") or "（空白页）"
        chunks.append(f"━━━━━━━━ {i}. {title} ━━━━━━━━\n{body}")
    return "\n\n".join(chunks)


@browser_step
def _save_cancelled_pages(doc: dict, exc, pages: list[dict], on_status=None,
                          *, expected_generation: int | None = None) -> None:
    """取消时只保存本轮完整成功页；不删除旧页面，不覆盖未完成页。"""
    current_scope()
    completed = [item for item in pages if isinstance(item, dict) and not item.get("error")]
    if not completed:
        exc.saved_pages = 0
        return
    try:
        from . import archive
        from .body_preview import pages_from_owner
        pages_from_owner(doc, completed)
        archive.save_preview(doc, completed, join_pages(completed), complete=False,
                             expected_generation=expected_generation)
        check_active()
        exc.saved_pages = len(completed)
        _emit(on_status, f"已取消，已保留本轮完成的 {len(completed)} 篇正文")
    except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
        raise
    except Exception:  # noqa: BLE001 - 保留取消异常，不暴露本地路径
        check_active()
        exc.save_error = "已取消，本轮完成的正文未能保存"
        _emit(on_status, exc.save_error)


@browser_step
def _finish_preview(doc: dict, page, text: str, pages: list[dict],
                    complete: bool, *, expected_generation: int | None = None,
                    directory_order: bool = False) -> dict:
    """组装预览结果，并自动存档（落库 + Markdown 快照）；存档失败不影响预览。"""
    current_scope()
    result = {"ok": True, "title": doc.get("name") or (page.title() if page is not None else doc['key']),
              "url": doc.get("url") or (page.url if page is not None else ''), "text": text, "pages": pages}
    from .body_preview import _finish
    _finish(doc, result)  # Refuse DTO/text expansion before any archive write.
    try:
        from . import archive
        result["save"] = archive.save_preview(doc, pages, text, complete=complete,
                                              expected_generation=expected_generation,
                                              directory_order=directory_order)
        check_active()
    except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
        raise
    except Exception:  # noqa: BLE001 - 本地存档失败不能挡住预览
        check_active()
        result["save_error"] = "正文已读取，但本地存档保存失败"
        return result
    try:
        # 失败页/暂时缺失的图片由存档层保留；立即用实际提交结果展示，
        # 不让本次失败的临时清单遮住旧的完整正文和图片。
        stored_pages = archive.preview_pages(str(doc.get("key") or ""))
        check_active()
        from . import body_cache
        result['cache_stamp'] = body_cache.from_owner(doc, stored_pages)['cache_stamp']
        check_active()
        if stored_pages:
            stored_by_id = {item['id']: item for item in stored_pages}
            visible = []
            for item in pages:
                # New failed pages have no archived row yet. Keep their place
                # and explicit error instead of silently shrinking the list.
                selected = dict(stored_by_id.pop(item['id'], item))
                if item.get('error'):
                    selected['error'] = item['error']
                visible.append(selected)
            visible.extend(item for item in stored_pages if item['id'] in stored_by_id)
            result["pages"] = visible
            result["text"] = (join_pages(visible) if len(visible) > 1
                              else str(visible[0].get("text") or ""))
    except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
        raise
    except Exception:  # noqa: BLE001 - 读回失败不回传完整路径
        check_active()
        result["save_error"] = "正文已保存，但本地存档读取失败"
    return result


def preview(doc: dict, on_status=None, is_cancelled=None) -> dict:
    """Bounded public body preview; online owner work stays in one worker."""
    from .body_preview import preview as body_preview
    return body_preview(doc, on_status=on_status, is_cancelled=is_cancelled)


def _aio_http_page_order(pages, top_ids, records, directory, *, check=None):
    """Resolve page ownership before ordering its bounded directory tree."""
    from . import aio_http, body_preview
    if (type(pages) is not list or len(pages) > aio_http.MAX_PAGES
            or type(top_ids) not in (list, tuple) or len(top_ids) > aio_http.MAX_PAGES
            or type(directory) is not list or len(directory) > aio_http.MAX_PAGES
            or type(records) is not dict or set(records) - {'block', 'collection', 'collectionview'}
            or check is not None and not callable(check)):
        current_scope().stop()
    blocks, collections = records.get('block', {}), records.get('collection', {})
    if (any(type(rows) is not dict for rows in records.values())
            or sum(len(rows) for rows in records.values()) > aio_http.MAX_RECORDS):
        current_scope().stop()
    steps = child_edges = 0
    spaces, metadata, by_id, directory_index = set(), {}, {}, {}
    parents, values, first = {}, {}, {}
    def checkpoint():
        nonlocal steps
        check_active()
        if check is not None:
            check()
        steps += 1
        if steps > aio_http.MAX_RECORDS * 16:
            body_preview.quota()
    def identifier(value):
        if type(value) is not str or re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value) is None:
            current_scope().stop()
        return value
    def parent_pair(table, key):
        if table == 'space':
            if type(key) is not str or re.fullmatch(r'[0-9]{1,12}\$[A-Za-z0-9_-]{1,256}', key) is None:
                current_scope().stop()
            spaces.add(key)
            if len(spaces) > 1:
                current_scope().stop()
        elif table in ('block', 'collection'):
            identifier(key)
        else:
            current_scope().stop()
        return table, key
    def child_ids(children):
        nonlocal child_edges
        checkpoint()
        if type(children) is not list or len(children) > aio_http.MAX_CHILDREN:
            current_scope().stop()
        child_edges += len(children)
        if child_edges > aio_http.MAX_RECORDS * 4:
            body_preview.quota()
        seen = set()
        for key in children:
            checkpoint()
            identifier(key)
            if key in seen:
                current_scope().stop()
            seen.add(key)
        return children
    for index, item in enumerate(directory):
        checkpoint()
        if type(item) is not dict or set(item) != {'id', 'title', 'parent_id', 'parent_table', 'children'}:
            current_scope().stop()
        key = identifier(item['id'])
        if key in metadata:
            current_scope().stop()
        parent_pair(item['parent_table'], item['parent_id'])
        child_ids(item['children'])
        metadata[key] = item
        directory_index[key] = index
    for item in pages:
        checkpoint()
        if type(item) is not dict:
            current_scope().stop()
        key = identifier(item.get('id'))
        if key in by_id or key not in metadata:
            current_scope().stop()
        by_id[key] = item
    top_order = {}
    for index, key in enumerate(top_ids):
        checkpoint()
        identifier(key)
        if key in top_order or key not in metadata:
            current_scope().stop()
        top_order[key] = index
    def record(node):
        if node not in values:
            checkpoint()
            table, key = node
            row = (blocks if table == 'block' else collections).get(key)
            value = {} if row is None else row.get('value') if type(row) is dict else None
            if type(value) is not dict or row is not None and value.get('id') != key:
                current_scope().stop()
            values[node] = value
        return values[node]
    collection_hosts = None
    def parent(node):
        nonlocal collection_hosts
        value = record(node)
        if value.get('enabled') is False:
            current_scope().stop()
        table, key = node
        item = metadata.get(key) if table == 'block' else None
        explicit = None
        if 'parentId' in value or 'parentTable' in value:
            explicit = parent_pair(value.get('parentTable'), value.get('parentId'))
        if item is not None:
            selected = parent_pair(item['parent_table'], item['parent_id'])
            if explicit is not None and explicit != selected:
                current_scope().stop()
            return selected
        if explicit is not None:
            return explicit
        if table == 'collection':
            if collection_hosts is None:
                collection_hosts = {}
                for block_id in blocks:
                    checkpoint()
                    identifier(block_id)
                    block = record(('block', block_id))
                    if block.get('enabled') is False or block.get('type') != 'smartsheet':
                        continue
                    props = block.get('props')
                    if type(props) is not dict:
                        current_scope().stop()
                    collection_id = identifier(props.get('collectionId'))
                    collection_hosts.setdefault(collection_id, []).append(block_id)
            hosts = collection_hosts.get(key, [])
            if len(hosts) == 1:
                return 'block', hosts[0]
        # Unknown ancestry cannot safely be published as a root page.
        current_scope().stop()
    for key in by_id:
        index = directory_index[key]
        node, path = ('block', key), set()
        while node[0] != 'space':
            checkpoint()
            if node in path:
                current_scope().stop()
            if len(path) > 128:
                body_preview.quota()
            path.add(node)
            first[node] = min(first.get(node, index), index)
            if node not in parents:
                if len(parents) >= aio_http.MAX_RECORDS:
                    body_preview.quota()
                parents[node] = parent(node)
            node = parents[node]
    children = {}
    for node, owner in parents.items():
        checkpoint()
        children.setdefault(owner, []).append(node)
    def siblings(owner):
        checkpoint()
        selected = children.get(owner, [])
        positions = {}
        if owner[0] == 'space':
            positions = {('block', key): index for key, index in top_order.items()}
        else:
            item = metadata.get(owner[1]) if owner[0] == 'block' else None
            groups = ([item['children']] if item is not None else [])
            groups.append(child_ids(record(owner).get('children', [])))
            for group in groups:
                for key in group:
                    checkpoint()
                    child = ('block', key)
                    # Extra references do not establish ownership or levels.
                    if parents.get(child) == owner and child not in positions:
                        positions[child] = len(positions)
        return sorted(selected, key=lambda node:(positions.get(node, aio_http.MAX_CHILDREN), first[node]))
    ordered, seen = [], set()
    roots = siblings(('space', next(iter(spaces)))) if spaces else []
    stack = [(node, 0, 0) for node in reversed(roots)]
    while stack:
        checkpoint()
        node, level, depth = stack.pop()
        if node in seen:
            current_scope().stop()
        if level > 32 or depth > 128:
            body_preview.quota()
        seen.add(node)
        is_page = node[0] == 'block' and node[1] in metadata
        if is_page and node[1] in by_id:
            ordered.append(dict(by_id[node[1]], level=level))
        child_level = level + int(is_page)
        stack.extend((child, child_level, depth + 1) for child in reversed(siblings(node)))
    if len(ordered) != len(by_id):
        current_scope().stop()
    for index, item in enumerate(ordered, 1):
        item['order'] = index
    return ordered


def _aio_image_layout(parsed, images, check):
    """Bind source placeholders to the downloader's deduplicated manifest."""
    from . import aio_blocks, aio_layout
    try:
        fragment = aio_layout.validate_fragment(parsed['html'],
            image_count=len(parsed['sources']), check=check)
        positions = {item['key']: index for index, item in enumerate(images)}
        mapped = []
        for source in parsed['sources']:
            check()
            key = body_images._identity({'src': source['src'], 'node': source.get('node', ''),
                                        'classification': 'body-image-v2'})
            if key not in positions:
                raise aio_blocks.AioBlocksError('layout-image')
            mapped.append(positions[key])
        fragment = re.sub(r'src="tcdoc-body-image:/([0-9]+)"',
            lambda match: 'src="tcdoc-body-image:/' + str(mapped[int(match[1])]) + '"', fragment)
        return aio_layout.validate_fragment(fragment, image_count=len(images), check=check)
    except (aio_layout.LayoutError, KeyError, IndexError):
        raise aio_blocks.AioBlocksError('layout-image') from None


@browser_step
def _read_aio_http(doc, on_status, is_cancelled, generation):
    """Read every selected-document page using bounded HTTP and block parsing."""
    pull_layers.require("aio_body.collect", pull_layers.HTTP)
    from . import aio_blocks, aio_http, body_preview
    completed, all_records, top_ids, directory = [], {}, (), []
    text_bytes = html_bytes = image_count = 0
    warned = 0
    class PageIncomplete(ValueError):
        pass
    def checkpoint():
        body_images._check_cancelled(is_cancelled)
    try:
        _emit(on_status, '正在通过接口读取智能文档目录……')
        with aio_http.AioClient(doc, check=checkpoint) as client:
            directory = client.directory()
            top_ids = client.top_page_ids
            total = len(directory)
            if not total:
                raise RuntimeError('文档目录未能读取')
            for index, item in enumerate(directory, 1):
                checkpoint()
                _emit(on_status, f"正在读取第 {index}/{total} 篇：{item['title']}")
                text, html, images, error = '', '', [], ''
                try:
                    records = client.read_page(item['id'])
                    embeds = client.read_embeds(item['id'])
                    tables = client.read_tables(item['id'])
                    parsed = aio_blocks.parse_page(item['id'], records,
                        embeds=embeds, tables=tables, check=checkpoint, document_key=doc['key'])
                    for table, rows in records.items():
                        target = all_records.setdefault(table, {})
                        for key, row in rows.items():
                            previous = target.get(key)
                            if previous is None or row['value'].get('version', 0) >= previous['value'].get('version', 0):
                                target[key] = row
                    if sum(len(rows) for rows in all_records.values()) > aio_http.MAX_RECORDS:
                        body_preview.quota()
                    if parsed['missing'] or parsed['unsupported']:
                        # A partial block tree is never published as a successful
                        # empty page, nor allowed to overwrite its previous body.
                        raise PageIncomplete('正文包含尚未完整解析的内容')
                    text = body_preview.check_page_text(parsed['text'])
                    images = body_images.collect_page_images(None, doc, item['id'],
                        on_status, is_cancelled, sources=parsed['sources'])
                    html = _aio_image_layout(parsed, images, checkpoint)
                    if parsed.get('warnings'):
                        warned += 1
                        _emit(on_status, f'第 {index}/{total} 篇已读取，部分排版或跳转采用兼容显示，说明见正文')
                except (SessionStopped, body_images.BodyImagesCancelled,
                        resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
                    raise
                except aio_blocks.AioBlocksError:
                    # Malformed trees and parser quotas are safety failures,
                    # never a reason to retry in a less constrained browser.
                    current_scope().stop()
                except PageIncomplete:
                    checkpoint()
                    error = '页面未能完成读取，已保留旧存档，可重新抓取'
                    _emit(on_status, f'第 {index}/{total} 篇未能完整读取，已保留旧存档')
                text_bytes += body_preview.text_bytes(text, body_preview.MAX_PAGE_BYTES, multiline=True)
                html_bytes += len(html.encode('utf-8'))
                image_count += len(images)
                if (text_bytes > body_preview.MAX_PAGE_TEXT_BYTES
                        or html_bytes > body_preview.MAX_HTML_BYTES or image_count > body_preview.MAX_IMAGES):
                    body_preview.quota()
                completed.append({'id': item['id'], 'title': item['title'], 'level': 0,
                    'order': index, 'text': text, 'html': html, 'images': images, 'error': error})
            checkpoint()
            completed = _aio_http_page_order(completed, top_ids, all_records, directory, check=checkpoint)
        failed = sum(bool(item['error']) for item in completed)
        note = f'，其中 {warned} 篇含排版或跳转兼容说明' if warned else ''
        _emit(on_status, f'已读取 {total - failed}/{total} 篇{note}，正在核对并保存存档……')
        # The endpoint does not supply a deletion-safe global snapshot receipt.
        # Preserve historical pages even after all returned IDs were processed.
        return _finish_preview(doc, None, join_pages(completed), completed,
                               complete=False, expected_generation=generation,
                               directory_order=True)
    except body_images.BodyImagesCancelled as exc:
        if completed:
            completed = _aio_http_page_order(completed, top_ids, all_records, directory)
        exc.completed_pages = list(completed)
        _save_cancelled_pages(doc, exc, completed, on_status, expected_generation=generation)
        raise


@browser_task(safe_errors=(LoginRequired, body_images.BodyImagesCancelled,
                          resource_guard.ResourceLimitError, job_runtime.JobRuntimeError))
def _preview_owned(doc: dict, on_status=None, is_cancelled=None) -> dict:
    """打开文档并提取正文（软件内只读预览；表格类请在「表格同步」里看）。"""
    if not job_runtime.is_worker():
        raise job_runtime.JobRuntimeError('input')
    validate_document(doc)
    body_images._check_cancelled(is_cancelled)
    from . import archive
    generation = browser_step(archive.capture_ticket)(str(doc["key"]))
    if doc.get('kind') == 'aio':
        return _read_aio_http(doc, on_status, is_cancelled, generation)
    sync_playwright = _sync_api()
    _emit(on_status, "正在打开文档……")
    with sync_playwright(pipe_queue_limit=256) as p:
        browser = pw_launch(p, headless=True, args=_LAUNCH_ARGS)
        context = None
        capture = None
        try:
            context = _new_context(browser, None, body_doc=doc)
            check_active()
            page = context.new_page()
            check_active()
            # 必须早于 goto：正文图片的首批响应可能在正文选择器出现之前完成。
            capture = body_images.capture_page_responses(page)
            page.set_default_timeout(20_000)
            page.goto(doc["url"], wait_until="domcontentloaded", timeout=PAGE_TIMEOUT)
            body_images._check_cancelled(is_cancelled)
            # 预览不需要等完整初始化：给标题栏 15 秒，正文由下面的轮询等待
            try:
                page.wait_for_selector("#workbench-titlebar", timeout=15_000)
            except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
                raise
            except Exception:  # noqa: BLE001 - 页面结构可能改版
                check_active()
                pass
            page.wait_for_timeout(1200)
            if _is_login_required(page):
                raise LoginRequired("抓取正文失败：需要登录，请稍后重试")

            _emit(on_status, "正在读取正文……")
            kind = (doc.get("kind") or "").lower()
            selectors = PREVIEW_SELECTORS.get(kind, ()) + ("#workbench-content-container",)

            # AI 文档：展开左侧页面树，逐篇抓取（只抓当前页会漏掉其余子页面）
            tree_complete = False
            if kind == "aio":
                completed_pages = []
                try:
                    _emit(on_status, "正在展开文档页面列表……")
                    pages = []
                    _, tree_complete = _expand_aio_tree(page, is_cancelled, pages)
                    if not pages:
                        pages = _aio_pages(page)
                    directory = require_browser_context(context).read_aio_page_directory()
                    _merge_aio_directory(pages, directory)
                    if pages:
                        _emit(on_status, f"发现 {len(pages)} 篇页面，正在逐篇读取……")
                        _emit(on_status, "目录完整性尚未确认，本次只更新已读取页面并保留其余历史页")
                        results = _read_aio_pages(page, pages, on_status, doc,
                                                  is_cancelled, capture=capture)
                        completed_pages = results
                        body_images._check_cancelled(is_cancelled)
                        return _finish_preview(doc, page, join_pages(results),
                                               results, complete=tree_complete,
                                               expected_generation=generation)
                except body_images.BodyImagesCancelled as exc:
                    _save_cancelled_pages(doc, exc,
                                          getattr(exc, "completed_pages", completed_pages), on_status,
                                          expected_generation=generation)
                    raise
                except resource_guard.ResourceLimitError:
                    raise
                except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
                    raise
                except Exception:  # noqa: BLE001 - 页面树异常时退回单篇预览
                    check_active()
                    tree_complete = False

            text = ""
            deadline = time.time() + 15
            while True:
                body_images._check_cancelled(is_cancelled)
                text = _preview_text(page, selectors)
                if len(text.strip()) >= 80 or time.time() > deadline:
                    break
                page.wait_for_timeout(800)
            # 容器存在但无文字可能是纯图片页，不用整页导航文案冒充正文。
            if not text.strip() and not any(page.query_selector(selector) is not None
                                            for selector in selectors):
                text = _preview_text(page, ('body',))
            text = _clean_preview_text(text)
            page_id = "main"
            if kind == "aio":
                try:
                    page_id = (parse_qs(urlparse(page.url).query).get("p") or ["main"])[0]
                except (SessionStopped, resource_guard.ResourceLimitError, job_runtime.JobRuntimeError):
                    raise
                except Exception:  # noqa: BLE001
                    check_active()
                    page_id = "main"
            images = body_images.collect_page_images(
                page, doc, page_id, on_status, is_cancelled, capture=capture)
            body_images._check_cancelled(is_cancelled)
            if not text and not images:
                raise RuntimeError("没有读取到文档正文，页面可能尚未加载完成或结构已改版")
            page_item = {"id": page_id, "title": doc.get("name") or page.title(),
                         "level": 0, "text": text, "error": "", "images": images}
            return _finish_preview(doc, page, text, [page_item],
                                   complete=(kind != "aio"), expected_generation=generation)
        finally:
            try:
                if capture is not None:
                    capture.close()
            finally:
                try:
                    if context is not None:
                        context.close()
                finally:
                    browser.close()


# ==================== 对外接口 ====================

def login(docs: list[dict], on_status=None, timeout: int = LOGIN_TIMEOUT) -> bool:
    """已停用的旧业务登录入口；登录能力仅由统一管理器提供。"""
    return False


@browser_task(safe_errors=(LoginRequired, body_images.BodyImagesCancelled))
def collect(docs: list[dict], headless: bool = True, on_status=None,
            debug: bool = True, save_session: bool = True) -> list[dict]:
    """旧版浏览器指标采集（保留备用；正常链路走 http_api.collect_metrics）。

    单文档失败不影响其它文档。save_session 仅保留签名兼容，业务无权回写登录态。
    """
    if not docs:
        raise RuntimeError("尚未配置任何腾讯文档，请先在「文档维护」里添加")
    if type(docs) is not list or len(docs) > 2000:
        current_scope().stop()
    for doc in docs:
        validate_document(doc)
    account = current_scope()._identity
    if not account:
        raise LoginRequired("腾讯文档登录状态不可用")
    sync_playwright = _sync_api()

    results: list[dict] = []
    with sync_playwright() as p:
        browser = pw_launch(p, headless=headless, args=_LAUNCH_ARGS)
        context = None
        try:
            context = _new_context(browser, None)
            check_active()
            total = len(docs)
            for index, doc in enumerate(docs, start=1):
                check_active()
                _emit(on_status, f"（{index}/{total}）正在采集：{doc['name']}")
                result = _collect_one(context, doc, debug)
                check_active()
                results.append(result)
        finally:
            try:
                if context is not None:
                    context.close()
            finally:
                browser.close()
    return results


@browser_step
def _collect_one(context, doc: dict, debug: bool) -> dict:
    require_browser_context(context)
    validate_document(doc)
    page = context.new_page()
    check_active()
    page.set_default_timeout(20_000)
    responses: list = []
    page.on(
        "response",
        lambda r: responses.append(r)
        if ("get_count" in r.url or "browser_list" in r.url) else None,
    )
    result = {"doc_key": doc["key"], "name": doc["name"], "url": doc["url"], "ok": False}
    try:
        page.goto(doc["url"], wait_until="domcontentloaded", timeout=PAGE_TIMEOUT)
        _wait_ready(page)
        if _is_login_required(page):
            raise LoginRequired("登录态已失效：请到「Cookie 管理器」重新登录腾讯文档")

        is_aio = (doc.get("kind") or "").lower() == "aio"
        # 分享面板改版后不再主动请求浏览量；先直接查统计接口，再退回页面监听/界面兜底
        api = {} if is_aio else _fetch_web_views(page)
        api = _wait_api(page, responses,
                        timeout=15 if api.get("views") is not None else 25, data=api)
        if api.get("views") is None and not is_aio:
            if _open_share_panel(page):
                api = _wait_api(page, responses, timeout=10, data=api)

        members, views = api.get("members"), api.get("views")
        source = "接口"
        if members is None:
            members = _read_members(page)
            source = "界面兜底"
        if views is None and not is_aio:
            try:
                views = _read_views(page)
                source = "界面兜底"
            except SessionStopped:
                raise
            except Exception:  # noqa: BLE001 - 浏览量缺失不应让整篇文档失败
                check_active()
                source = "未读取到浏览量（按无浏览量记录）"
        if views is None and is_aio:
            source = "接口（该文档无浏览量）"

        result.update(ok=True, views=views, members=members,
                      readers=api.get("readers"), source=source, title=page.title())
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001 - 单文档失败只记录原因
        check_active()
        result["error"] = "文档指标未能完成读取，请稍后重试"
        if debug:
            try:
                _dump_debug(page, doc["key"])
            except SessionStopped:
                raise
            except Exception:  # noqa: BLE001
                check_active()
                pass
    finally:
        try:
            page.close()
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001
            check_active()
            pass
    return result


@browser_step
def _write_diagnostic(lines: list[str]) -> Path:
    """只写固定标签与有界计数；不含URL、正文、标题、DOM属性或截图。"""
    current_scope()
    body = "\n".join(lines)
    peak = len(body.encode("utf-8")) + body.count("\n") * (len(os.linesep) - 1)
    check_active()
    with resource_guard.reserve_output(None, max(1, peak), check=check_active):
        out_dir = Path(cfg_mod.debug_dir()).absolute()
        for item in (out_dir, *out_dir.parents):
            info = item.lstat()
            if item.is_symlink() or getattr(info, "st_file_attributes", 0) & 1024:
                current_scope().stop()
        check_active()
        fd, name = tempfile.mkstemp(prefix="probe_", suffix=".txt", dir=out_dir)
        out = Path(name)
        failed = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = None
                check_active()
                handle.write(body)
                check_active()
            check_active()
            return out
        except BaseException:
            # 独占的新派生文件可保留失败现场；不删除既有文件或登录快照。
            failed = True
            raise
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    if not failed:
                        raise


@browser_step
def _diagnostic_counts(page) -> list[str]:
    current_scope()
    lines = ["诊断格式: 2", "内容策略: 仅定位计数和交互结果"]
    for label, selector in (("标题栏", "#workbench-titlebar"),
                            ("侧栏", AIO_SIDEBAR), ("正文", "#workbench-content-container")):
        check_active()
        try:
            count = min(len(page.query_selector_all(selector)), 2000)
            check_active()
            lines.append(f"{label}匹配数量: {count}")
        except SessionStopped:
            raise
        except Exception:
            check_active()
            lines.append(f"{label}定位: 失败")
    return lines


@browser_step
def _dump_debug(page, tag: str) -> Path:
    """生成不含页面内容或请求信息的改版定位计数。tag不进入路径。"""
    current_scope()
    return _write_diagnostic(_diagnostic_counts(page))


class _ProbeReceipt(dict):
    """诊断 artifact 的父进程回执；身份与可信根只保留在内存属性。"""

    __slots__ = ("_scope", "_root", "_artifact", "_doc_key")

    def __init__(self, result, scope, root):
        super().__init__(result)
        self._scope, self._root = scope, Path(root)
        self._artifact, self._doc_key = result["artifact"], result["doc_key"]


def check_probe_result(result) -> None:
    """使用异步成功回执前复验原任务；不重新绑定当前身份。"""
    if type(result) is not _ProbeReceipt:
        raise SessionStopped("采集任务安全校验失败，已停止") from None
    result._scope.check()
    if (set(result) != {"doc_key", "artifact"}
            or type(result.get("doc_key")) is not str
            or type(result.get("artifact")) is not str
            or result.get("doc_key") != result._doc_key
            or result.get("artifact") != result._artifact):
        result._scope.stop()


def probe_path(result) -> Path:
    """从受控回执纯路径重建；不创建目录、不探测或读取文件。"""
    check_probe_result(result)
    return result._root / result["artifact"]


def _probe_receipt(result, scope, root):
    if scope is not current_scope() or type(result) is not dict:
        scope.stop()
    receipt = _ProbeReceipt(result, scope, root)
    check_probe_result(receipt)
    return receipt


def _probe_document(doc):
    """在目录 / worker 启动前纯校验并固定诊断输入。"""
    scope = current_scope()
    try:
        if type(doc) is not dict:
            raise ValueError
        snapshot = dict(doc)
        for name, limit in (("key", 256), ("name", 512), ("kind", 32)):
            value = snapshot.get(name, "")
            if (type(value) is not str or len(value) > limit
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError
        url = snapshot.get("url")
        if (type(url) is not str or not url or len(url) > 4096
                or "\\" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
            raise ValueError
        parsed = http_api._trusted_url(http_api._referer(snapshot))
        match = re.fullmatch(
            r"/(?:aio|doc|sheet|smartsheet|slide|form|pdf|mind)/([A-Za-z0-9_-]{1,256})/?",
            parsed.path)
        if match is None or snapshot.get("key") not in (None, "", match.group(1)):
            raise ValueError
        return {"key": match.group(1), "name": snapshot.get("name", ""),
                "kind": snapshot.get("kind", ""), "url": parsed.geturl()}
    except Exception:
        scope.stop()


@browser_task(safe_errors=(LoginRequired, body_images.BodyImagesCancelled,
                          job_runtime.JobRuntimeError))
def probe(doc: dict, on_status=None) -> dict:
    """生成诊断 artifact 回执；桌面使用前经 probe_path 复验原任务。"""
    snapshot = _probe_document(doc)
    if on_status is not None and not callable(on_status):
        current_scope().stop()
    result = _probe(snapshot, on_status=on_status)
    if not job_runtime.is_worker():
        check_probe_result(result)
    return result


@job_runtime.supervised("browser_probe")
def _probe(doc: dict, on_status=None) -> dict:
    """诊断页面入口；只保留固定标签、计数和点击结果。"""
    validate_document(doc)
    root = Path(cfg_mod.resource_root())
    sync_playwright = _sync_api()
    _emit(on_status, "正在打开浏览器生成诊断包……")
    with sync_playwright() as p:
        browser = pw_launch(p, headless=False, args=_LAUNCH_ARGS)
        context = None
        try:
            context = _new_context(browser, None)
            check_active()
            page = context.new_page()
            check_active()
            page.set_default_timeout(20_000)
            check_active()
            page.goto(doc["url"], wait_until="domcontentloaded", timeout=PAGE_TIMEOUT)
            _wait_ready(page)
            lines = _diagnostic_counts(page)
            lines.append(f"需要登录: {_is_login_required(page)}")
            for label, entries in (("成员", MEMBER_ENTRIES), ("浏览", VIEW_ENTRIES)):
                check_active()
                clicked = _click_text(page, entries)
                lines.append(f"{label}直接入口: {clicked}")
                if not clicked:
                    clicked = _click_through_more(page, entries)
                    lines.append(f"{label}更多入口: {clicked}")
                _close_overlays(page)
            check_active()
            out = _write_diagnostic(lines)
        finally:
            try:
                if context is not None:
                    context.close()
            finally:
                browser.close()
    check_active()
    return {"doc_key": doc["key"], "artifact": out.relative_to(root).as_posix()}
