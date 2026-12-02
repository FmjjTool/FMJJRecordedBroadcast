"""快手账号采集：严格读取 visionProfile GraphQL DTO。

先使用统一账号管理器当前 Cookie；仅在平台明确返回无资料时最多尝试一次游客票据。
网络、HTTP、GraphQL DTO 与统计校验错误直接拒绝，不会被伪装成游客结果。
"""

from __future__ import annotations

import asyncio
import re
from decimal import Decimal, InvalidOperation

from ._http_safety import (
    MAX_PROFILE_JSON_BYTES,
    ResponseValidationError,
    parse_json_response,
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

_GUEST_COOKIE = "kpf=PC_WEB; clientid=3; did=web_66ce2b981cc6326ce81c6593ec91501c"
_GRAPHQL_URL = "https://www.kuaishou.com/graphql"
_QUERY = """query visionProfile($userId: String) {
  visionProfile(userId: $userId) {
    result
    userProfile {
      ownerCount { fan photo follow photo_public __typename }
      profile { gender user_name user_id headurl user_text __typename }
      __typename
    }
    __typename
  }
}"""
_ID_RE = re.compile(r"[A-Za-z0-9]{1,128}\Z")
_COUNT_RE = re.compile(
    r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?:万|亿)?\Z"
)
_MAX_COUNT = Decimal(1_000_000_000_000)


class _NetworkRequestError(Exception):
    """Transport failure that may use the existing guest fallback once."""


def _validate_id(principal_id) -> str:
    if isinstance(principal_id, bool) or not isinstance(principal_id, (str, int)):
        raise ResponseValidationError("快手用户标识无效")
    value = str(principal_id).strip()
    if not _ID_RE.fullmatch(value):
        raise ResponseValidationError("快手用户标识无效")
    return value


def _to_int(value) -> int:
    """严格解析快手计数字段，不把缺失/畸形值降级成零。"""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ResponseValidationError("快手计数字段无效")
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 64 or not _COUNT_RE.fullmatch(text):
            raise ResponseValidationError("快手计数字段无效")
        multiplier = Decimal(1)
        if text.endswith("万"):
            text = text[:-1]
            multiplier = Decimal(10_000)
        elif text.endswith("亿"):
            text = text[:-1]
            multiplier = Decimal(100_000_000)
        text = text.replace(",", "")
    else:
        text = str(value)
        multiplier = Decimal(1)
    try:
        number = Decimal(text) * multiplier
    except (InvalidOperation, ValueError):
        raise ResponseValidationError("快手计数字段无效") from None
    if not number.is_finite() or number < 0 or number > _MAX_COUNT:
        raise ResponseValidationError("快手计数字段越界")
    if number != number.to_integral_value():
        raise ResponseValidationError("快手计数字段不是整数")
    return int(number)


def _text_field(value, field: str, *, max_length: int, optional: bool = False) -> str:
    if optional and value is None:
        return ""
    if not isinstance(value, str) or len(value) > max_length:
        raise ResponseValidationError(f"快手{field}字段无效")
    return value


def _extract_profile(document: dict, requested_id: str) -> dict | None:
    errors = document.get("errors")
    if errors is not None and (not isinstance(errors, list) or errors):
        raise ResponseValidationError("快手 GraphQL 请求失败")
    data = document.get("data")
    if not isinstance(data, dict):
        raise ResponseValidationError("快手 GraphQL 响应结构无效")
    result = data.get("visionProfile")
    if not isinstance(result, dict):
        raise ResponseValidationError("快手 GraphQL 响应结构无效")
    code = result.get("result")
    if isinstance(code, bool) or not isinstance(code, int):
        raise ResponseValidationError("快手 GraphQL 状态无效")

    user_profile = result.get("userProfile")
    if code == 2 and user_profile is None:
        return None
    if code != 1 or not isinstance(user_profile, dict):
        raise ResponseValidationError("快手 GraphQL 状态无效")

    counts = user_profile.get("ownerCount")
    info = user_profile.get("profile")
    if not isinstance(counts, dict) or not isinstance(info, dict):
        raise ResponseValidationError("快手用户资料结构无效")

    name = _text_field(info.get("user_name"), "昵称", max_length=512)
    sign = _text_field(info.get("user_text"), "简介", max_length=4096, optional=True)
    uid_value = info.get("user_id")
    if isinstance(uid_value, bool) or not isinstance(uid_value, (str, int)):
        raise ResponseValidationError("快手用户标识字段无效")
    uid = _validate_id(uid_value)
    if uid != requested_id:
        raise ResponseValidationError("快手响应用户与请求标识不匹配")

    if "fan" not in counts or "follow" not in counts:
        raise ResponseValidationError("快手统计字段缺失")
    public_value = counts.get("photo_public")
    photo_value = counts.get("photo")
    public_count = _to_int(public_value) if public_value is not None else None
    photo_count = _to_int(photo_value) if photo_value is not None else None
    video_count = public_count or photo_count
    if video_count is None:
        raise ResponseValidationError("快手作品统计字段缺失")
    fans = _to_int(counts["fan"])
    following = _to_int(counts["follow"])

    return {
        "platform": "kuaishou",
        "name": name,
        "fans": fans,
        "following": following,
        "video_count": video_count,
        "sign": sign,
        "uid": uid,
    }


def _call(principal_id: str, cookie: str) -> dict | None:
    headers = {
        "User-Agent": UA,
        "Referer": f"https://www.kuaishou.com/profile/{principal_id}",
        "Origin": "https://www.kuaishou.com",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if cookie:
        headers["Cookie"] = cookie
    try:
        import httpx

        with httpx.stream(
            "POST",
            _GRAPHQL_URL,
            json={
                "operationName": "visionProfile",
                "query": _QUERY,
                "variables": {"userId": principal_id},
            },
            headers=headers,
            timeout=20,
            verify=True,
            follow_redirects=False,
        ) as response:
            document = parse_json_response(response, max_bytes=MAX_PROFILE_JSON_BYTES)
    except ResponseValidationError:
        raise
    except Exception:
        raise _NetworkRequestError from None
    return _extract_profile(document, principal_id)


def _sync_collect(principal_id=None) -> dict:
    try:
        pid = _validate_id(principal_id)
    except ResponseValidationError:
        return {"platform": "kuaishou", "error": "快手用户标识无效"}

    try:
        from auth import get_cookie
        cookie = get_cookie("kuaishou") or ""
    except Exception:
        cookie = ""
    if (
        not isinstance(cookie, str)
        or len(cookie) > 16_384
        or "\r" in cookie
        or "\n" in cookie
    ):
        return {"platform": "kuaishou", "error": "快手登录状态不可用"}

    if cookie:
        try:
            profile = _call(pid, cookie)
        except ResponseValidationError:
            return {
                "platform": "kuaishou",
                "error": "快手接口响应异常或已变化，请稍后重试",
            }
        except _NetworkRequestError:
            return {
                "platform": "kuaishou",
                "error": "快手请求失败，请检查网络后重试",
            }
        if profile is not None:
            return profile

    try:
        profile = _call(pid, _GUEST_COOKIE)
    except ResponseValidationError:
        return {
            "platform": "kuaishou",
            "error": "快手接口响应异常或已变化，请稍后重试",
        }
    except _NetworkRequestError:
        return {
            "platform": "kuaishou",
            "error": "快手请求失败，请检查网络后重试",
        }
    if profile is None:
        return {
            "platform": "kuaishou",
            "error": "快手未返回用户资料，请检查登录状态后重试",
        }
    return profile


async def collect(principal_id=None) -> dict:
    try:
        return await asyncio.to_thread(_sync_collect, principal_id)
    except Exception:
        return {"platform": "kuaishou", "error": "快手数据暂时不可用，请稍后重试"}
