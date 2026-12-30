"""腾讯子表选择与写入授权的唯一解释入口。

显式 schema 1 选择以稳定表 ID 同时限定同步与写入；旧名称列表仅兼容
同步，不授予写入。这里只解释公开设置，不接触账户、凭据或业务数据。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from contextlib import ExitStack, contextmanager


DOC_KEY = "DRnd3bkhkQUR1aEJr"
ROW_TAB_IDS = frozenset({"ss_h2uh2s", "ss_1xgstm", "ss_ktwk0t",
                         "ss_e1kkm2", "ss_ekd4cz"})
PLAYLIST_TAB_ID = "ss_e1kkm2"
DASHBOARD_TAB_ID = "33mt1g"
MAX_TABS = 2000
_DOC_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_TAB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


class TableScopeError(ValueError):
    """子表选择无效、不可读取或不允许当前写入。"""


def _doc_key(doc_key):
    if type(doc_key) is not str or _DOC_ID.fullmatch(doc_key) is None:
        raise TableScopeError("文档身份无效，请重新选择文档")


def _tab_id(tab_id):
    if type(tab_id) is not str or _TAB_ID.fullmatch(tab_id) is None:
        raise TableScopeError("子表身份无效，请重新选择子表")


def _name(value):
    if (type(value) is not str or not value.strip() or len(value) > 512
            or any(ord(char) < 32 or ord(char) == 127
                   or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise TableScopeError("子表名称无效，请重新读取子表清单")


def normalize_selection(tabs):
    """校验本次明确选择的 ID/名称，构造唯一 schema 1 配置值。"""
    if type(tabs) is not list or len(tabs) > MAX_TABS:
        raise TableScopeError("子表选择数量或格式无效，请重新选择")
    selected, seen = [], set()
    for tab in tabs:
        if type(tab) is not dict or set(tab) != {"id", "name"}:
            raise TableScopeError("子表选择必须包含明确的表 ID 与名称")
        _tab_id(tab["id"])
        _name(tab["name"])
        if tab["id"] in seen:
            raise TableScopeError("子表选择包含重复表 ID，请重新选择")
        seen.add(tab["id"])
        selected.append({"id": tab["id"], "name": tab["name"]})
    return {"schema": 1, "tabs": selected}


def _validate_value(value):
    if type(value) is list:
        if len(value) > MAX_TABS:
            raise TableScopeError("旧子表选择数量超过限制，请重新选择")
        for name in value:
            _name(name)
        return
    if (type(value) is not dict or set(value) != {"schema", "tabs"}
            or type(value["schema"]) is not int or value["schema"] != 1):
        raise TableScopeError("子表选择配置无效，请重新打开子表选择后保存")
    normalize_selection(value["tabs"])


def selection_names(value):
    """同步名称兼容视图；None 表示旧版未配置，空列表明确不选。"""
    if value is None:
        return None
    _validate_value(value)
    if type(value) is list:
        return list(value)
    return [tab["name"] for tab in value["tabs"]]


def _settings(settings):
    if settings is None:
        try:
            from toolbox import config_manager
            settings = config_manager.load_convert_config_readonly()
        except Exception:
            raise TableScopeError("无法安全读取子表选择，写入已停止，请重新打开设置") from None
    if type(settings) is not dict:
        raise TableScopeError("子表选择设置无效，写入已停止")
    return settings


def read_selection(doc_key, settings=None):
    """返回原始单文档选择、缺失标记与 CAS 版本；settings 为 convert 字典。"""
    _doc_key(doc_key)
    settings = _settings(settings)
    mapping = settings.get("tcdoc_sync_tabs", {})
    if type(mapping) is not dict:
        raise TableScopeError("子表选择配置无效，写入已停止")
    missing = doc_key not in mapping
    value = None if missing else mapping[doc_key]
    if not missing:
        _validate_value(value)
    copied = copy.deepcopy(value)
    encoded = json.dumps({"doc_key": doc_key, "missing": missing, "value": copied},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    return {"value": copied, "missing": missing,
            "revision": hashlib.sha256(encoded).hexdigest()}


def selection_revision(doc_key, settings=None):
    return read_selection(doc_key, settings=settings)["revision"]


def selected_ids(doc_key, settings=None):
    """仅显式 schema 1 授予 ID 选择；旧配置不产生任何写入授权。"""
    value = read_selection(doc_key, settings=settings)["value"]
    if type(value) is not dict:
        return frozenset()
    return frozenset(tab["id"] for tab in value["tabs"])


def sync_allows(doc_key, tab_id, tab_name, settings=None):
    """同步沿用旧缺省/名称语义，显式新选择始终按稳定 ID 匹配。"""
    _doc_key(doc_key)
    _tab_id(tab_id)
    state = read_selection(doc_key, settings=settings)
    if state["missing"]:
        return True
    value = state["value"]
    if type(value) is list:
        return type(tab_name) is str and tab_name in value
    return any(tab["id"] == tab_id for tab in value["tabs"])


def _write_target(doc_key, tab_id, operation):
    # 先检查静态边界，错误文档/ID/操作不触发任何配置读取。
    if doc_key != DOC_KEY:
        raise TableScopeError("禁止写入此文档：仅允许封茗囧菌数据汇总库")
    _tab_id(tab_id)
    if operation == "rows":
        allowed = tab_id in ROW_TAB_IDS
    elif operation == "playlist":
        allowed = tab_id == PLAYLIST_TAB_ID
    elif operation == "dashboard":
        allowed = tab_id == DASHBOARD_TAB_ID
    else:
        raise TableScopeError("未识别的表格写入用途，写入已停止")
    if not allowed:
        raise TableScopeError("该子表不允许当前写入用途")


def require_write(doc_key, tab_id, operation="rows", *, settings=None):
    """检查静态用途和当前明确选择；业务/字段门禁仍由各执行器收紧。"""
    _write_target(doc_key, tab_id, operation)
    if tab_id not in selected_ids(doc_key, settings=settings):
        raise TableScopeError("该子表尚未明确勾选授权，请在子表选择中确认后重试")


def write_access(doc_key, tab_id, operation="rows", *, settings=None):
    try:
        require_write(doc_key, tab_id, operation, settings=settings)
    except TableScopeError:
        return False
    return True


@contextmanager
def write_session(doc_key, tab_id, operation="rows"):
    """单次发请求期间固定原生配置快照；下一请求必须重新读取。

    不接收调用方快照。保存撤销与正在发送的请求不能交错成功；离开此
    上下文后即可撤销，后续请求重新检查。不会冻结整个批次的旧授权。
    """
    _write_target(doc_key, tab_id, operation)
    from toolbox import config_manager
    with ExitStack() as stack:
        try:
            settings = stack.enter_context(config_manager.convert_config_readonly_session())
        except Exception:
            raise TableScopeError("无法安全固定子表授权快照，写入已停止") from None
        require_write(doc_key, tab_id, operation, settings=settings)
        yield
