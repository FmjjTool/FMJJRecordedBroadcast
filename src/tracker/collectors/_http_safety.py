"""Bounded, strict response parsing shared by account-tracking adapters."""

from __future__ import annotations

import json
import math
import re


MAX_PROFILE_JSON_BYTES = 1024 * 1024
MAX_PROFILE_HTML_BYTES = 2 * 1024 * 1024
_CHUNK_SIZE = 8192


class ResponseValidationError(ValueError):
    """A remote response violated the collector's transport contract."""


def _header(response, name: str) -> str:
    headers = getattr(response, "headers", None)
    if not hasattr(headers, "items"):
        return ""
    for key, value in headers.items():
        if str(key).lower() == name.lower():
            return str(value).strip()
    return ""


def _check_response(response, allowed_media_types) -> None:
    status = getattr(response, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int):
        raise ResponseValidationError("invalid HTTP response status")
    if not 200 <= status < 300:
        if 300 <= status < 400:
            raise ResponseValidationError("redirect response rejected")
        raise ResponseValidationError(f"HTTP response rejected (status {status})")

    if allowed_media_types is not None:
        content_type = _header(response, "content-type")
        media_type = content_type.partition(";")[0].strip().lower()
        allowed = {item.lower() for item in allowed_media_types}
        if media_type not in allowed:
            raise ResponseValidationError("unexpected response content type")

    content_length = _header(response, "content-length")
    if content_length:
        if not re.fullmatch(r"[0-9]+", content_length):
            raise ResponseValidationError("invalid response content length")


def read_bounded_body(response, max_bytes: int, *, allowed_media_types=None) -> bytes:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    _check_response(response, allowed_media_types)

    content_length = _header(response, "content-length")
    if content_length and int(content_length) > max_bytes:
        raise ResponseValidationError("response body exceeds size limit")

    reader = getattr(response, "iter_content", None)
    if not callable(reader):
        reader = getattr(response, "iter_bytes", None)
    if not callable(reader):
        raise ResponseValidationError("streaming response body is unavailable")

    body = bytearray()
    try:
        chunks = reader(chunk_size=_CHUNK_SIZE)
        for chunk in chunks:
            if not chunk:
                continue
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise ResponseValidationError("invalid response body chunk")
            body.extend(chunk)
            if len(body) > max_bytes:
                raise ResponseValidationError("response body exceeds size limit")
    except ResponseValidationError:
        raise
    except Exception:
        raise ResponseValidationError("response body could not be read") from None
    return bytes(body)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ResponseValidationError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_non_finite(value):
    raise ResponseValidationError("non-finite JSON number rejected")


def _finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ResponseValidationError("non-finite JSON number rejected")
    return parsed


def parse_json_document(body: bytes | str) -> dict:
    try:
        if isinstance(body, bytes):
            text = body.decode("utf-8-sig", errors="strict")
        elif isinstance(body, str):
            text = body
        else:
            raise ResponseValidationError("invalid JSON document")
        value = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_non_finite,
            parse_float=_finite_float,
        )
    except ResponseValidationError:
        raise
    except (UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise ResponseValidationError("invalid JSON document") from None
    if not isinstance(value, dict):
        raise ResponseValidationError("JSON object response required")
    return value


def parse_json_response(response, *, max_bytes: int = MAX_PROFILE_JSON_BYTES) -> dict:
    body = read_bounded_body(
        response,
        max_bytes,
        allowed_media_types=("application/json",),
    )
    return parse_json_document(body)


def read_bounded_text_response(
    response,
    max_bytes: int,
    *,
    allowed_media_types,
) -> str:
    body = read_bounded_body(
        response,
        max_bytes,
        allowed_media_types=allowed_media_types,
    )
    content_type = _header(response, "content-type")
    match = re.search(r"(?:^|;)\s*charset\s*=\s*['\"]?([A-Za-z0-9._-]{1,40})", content_type, re.I)
    encoding = match.group(1) if match else "utf-8"
    try:
        return body.decode(encoding, errors="strict")
    except (LookupError, UnicodeError):
        raise ResponseValidationError("invalid response text encoding") from None
