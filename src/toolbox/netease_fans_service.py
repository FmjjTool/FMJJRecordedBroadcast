"""网易云乐迷团统计用例（L3，Qt-free）。

输入歌手 ID 或主页链接，经 L4 适配器读取乐迷团统计，再由 L5 唯一写入方保存快照。
登录信息由统一认证管理层只读获取；未登录或登录失效时匿名读取，平台对今日听歌 UV 与
今日发布笔记 UV 返回 0。桌面页、WebUI 与定时任务共用本用例，不直接访问平台或文件。
"""

from __future__ import annotations

LOGIN_HINT = "未登录网易云时，今日听歌人数与今日发布笔记人数可能为 0；请先登录网易云后再抓取。"
LOGIN_EXPIRED_WARNING = "当前未使用网易云登录，今日听歌人数与今日发布笔记人数可能为 0。"
DEFAULT_ARTIST = "封茗囧菌"


class FansServiceError(ValueError):
    """面向用户的用例错误；code 为稳定分类，消息不含凭据、路径或响应原文。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def parse_artist_id(text) -> str:
    from platforms.netease_fans_group import FansGroupError, parse_artist_id as _parse
    try:
        return _parse(text)
    except FansGroupError as exc:
        raise FansServiceError(exc.code, exc.message) from None


def _request_cookie() -> str:
    """只读获取采集用登录信息；读取失败回落匿名，不影响成员统计读取。"""
    try:
        from auth import get_netease_cookie
        value = get_netease_cookie()
        return value if isinstance(value, str) else ""
    except Exception:  # noqa: BLE001 - 统一认证读取失败不泄露细节
        return ""


def fetch_and_save(text, *, is_cancelled=None) -> dict:
    """抓取并保存一个歌手的乐迷团统计；返回 {data, path}。"""
    artist_id = parse_artist_id(text)
    if is_cancelled is not None and not callable(is_cancelled):
        raise FansServiceError("invalid_input", "取消参数无效")
    if is_cancelled is not None and is_cancelled():
        raise FansServiceError("cancelled", "已取消")
    from platforms import netease_fans_group as adapter
    try:
        data = adapter.fetch_fans_group(
            artist_id, cookie=_request_cookie(), is_cancelled=is_cancelled)
    except adapter.FansGroupError as exc:
        if exc.code == "cancelled":
            raise FansServiceError("cancelled", "已取消") from None
        raise FansServiceError(exc.code, exc.message) from None
    except Exception:  # noqa: BLE001 - 不把底层细节或凭据带出用例
        raise FansServiceError("network", "网络异常，请检查网络或代理后重试") from None
    if is_cancelled is not None and is_cancelled():
        raise FansServiceError("cancelled", "已取消")
    from toolbox import netease_fans_store as store
    try:
        path = store.save_snapshot(data)
    except ValueError:
        raise FansServiceError("parse_changed", "乐迷团接口返回格式已变化，暂无法保存统计") from None
    except Exception:  # noqa: BLE001 - 文件系统错误不包含路径
        raise FansServiceError("save_failed", "保存快照失败，请检查导出目录权限后重试") from None
    return {"data": data, "path": path}


def list_snapshots() -> list[dict]:
    """只读返回本地最新快照摘要（每个歌手一条，按抓取时间倒序）。"""
    from toolbox import netease_fans_store as store
    try:
        return store.latest_snapshots()
    except Exception:  # noqa: BLE001 - 读取失败按无本地快照展示
        return []


def latest_for(artist_id) -> dict | None:
    from toolbox import netease_fans_store as store
    try:
        return store.latest_for(artist_id)
    except Exception:  # noqa: BLE001
        return None
