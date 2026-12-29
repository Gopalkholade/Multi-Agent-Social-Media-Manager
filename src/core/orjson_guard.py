"""Runtime mitigation for unpatched orjson CVEs (PYSEC-2026-4403..4406).

Replaces native ``orjson.loads`` and ``orjson.dumps`` with pure-Python stdlib
``json`` equivalents so downstream libraries (LangGraph, LangSmith, LangChain)
never invoke the vulnerable native C/Rust decoder key cache, released-memoryview
reader, or compact-formatter buffer serializer.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import re
import sys
import uuid
from collections.abc import Callable
from typing import Any

import orjson as _native_orjson

_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_STRICT_INT_MIN = -(2**53) + 1
_STRICT_INT_MAX = (2**53) - 1

_ORIG_JSON_DECODE_ERROR = _native_orjson.JSONDecodeError
_ORIG_FRAGMENT = _native_orjson.Fragment

OPT_INDENT_2 = getattr(_native_orjson, "OPT_INDENT_2", 1)
OPT_NAIVE_UTC = getattr(_native_orjson, "OPT_NAIVE_UTC", 2)
OPT_NON_STR_KEYS = getattr(_native_orjson, "OPT_NON_STR_KEYS", 4)
OPT_OMIT_MICROSECONDS = getattr(_native_orjson, "OPT_OMIT_MICROSECONDS", 8)
OPT_SERIALIZE_NUMPY = getattr(_native_orjson, "OPT_SERIALIZE_NUMPY", 16)
OPT_SORT_KEYS = getattr(_native_orjson, "OPT_SORT_KEYS", 32)
OPT_STRICT_INTEGER = getattr(_native_orjson, "OPT_STRICT_INTEGER", 64)
OPT_UTC_Z = getattr(_native_orjson, "OPT_UTC_Z", 128)
OPT_PASSTHROUGH_SUBCLASS = getattr(_native_orjson, "OPT_PASSTHROUGH_SUBCLASS", 256)
OPT_PASSTHROUGH_DATETIME = getattr(_native_orjson, "OPT_PASSTHROUGH_DATETIME", 512)
OPT_APPEND_NEWLINE = getattr(_native_orjson, "OPT_APPEND_NEWLINE", 1024)
OPT_PASSTHROUGH_DATACLASS = getattr(_native_orjson, "OPT_PASSTHROUGH_DATACLASS", 2048)

_INSTALLED = False


class SafeFragment:
    """Pure-Python Fragment holding pre-serialized JSON bytes without native calls."""

    def __init__(self, content: bytes | str) -> None:
        self.content: bytes = content.encode("utf-8") if isinstance(content, str) else bytes(content)


def safe_loads(data: bytes | bytearray | memoryview | str, /) -> Any:
    """Decode JSON safely using Python stdlib json.

    - Materializes ``memoryview`` cleanly via ``tobytes()`` (prevents UAF PYSEC-2026-4405).
    - Uses stdlib ``json.loads`` with full string key comparisons (prevents cache poisoning PYSEC-2026-4403).
    """
    if isinstance(data, memoryview):
        raw_bytes = data.tobytes()
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _ORIG_JSON_DECODE_ERROR(str(exc), "", 0) from exc
    elif isinstance(data, (bytes, bytearray)):
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _ORIG_JSON_DECODE_ERROR(str(exc), "", 0) from exc
    elif isinstance(data, str):
        text = data
    else:
        raise TypeError("Input must be bytes, bytearray, memoryview, or str")

    if _SURROGATE_RE.search(text):
        raise _ORIG_JSON_DECODE_ERROR("Lone surrogate in JSON input", text, 0)

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _ORIG_JSON_DECODE_ERROR(exc.msg, exc.doc, exc.pos) from exc


def _format_datetime(val: dt.datetime, opt: int) -> str:
    if val.tzinfo is None and (opt & OPT_NAIVE_UTC):
        val = val.replace(tzinfo=dt.timezone.utc)
    if opt & OPT_OMIT_MICROSECONDS:
        val = val.replace(microsecond=0)
    iso = val.isoformat()
    if (opt & OPT_UTC_Z) and iso.endswith("+00:00"):
        iso = iso[:-6] + "Z"
    return iso


def _format_time(val: dt.time, opt: int) -> str:
    if opt & OPT_OMIT_MICROSECONDS:
        val = val.replace(microsecond=0)
    return val.isoformat()


def _normalize_key(key: Any, opt: int) -> str:
    allow_non_str = bool(opt & OPT_NON_STR_KEYS)
    passthrough_sub = bool(opt & OPT_PASSTHROUGH_SUBCLASS)
    if type(key) is str or (isinstance(key, str) and not passthrough_sub):
        return str(key)
    if not allow_non_str:
        raise TypeError("Dict key must be str")
    if isinstance(key, bool):
        return "true" if key else "false"
    if key is None:
        return "null"
    if isinstance(key, int):
        return str(key)
    if isinstance(key, float):
        return "null" if (math.isnan(key) or math.isinf(key)) else repr(key)
    if isinstance(key, uuid.UUID):
        return str(key)
    if isinstance(key, dt.datetime):
        return _format_datetime(key, opt)
    if isinstance(key, dt.date):
        return key.isoformat()
    if isinstance(key, dt.time):
        return _format_time(key, opt)
    raise TypeError(f"Dict key type {type(key).__name__} is not JSON serializable")


def _encode_fragment(val: SafeFragment | Any) -> str:
    if isinstance(val, SafeFragment):
        return val.content.decode("utf-8")
    raise TypeError("Native orjson.Fragment cannot be serialized once safe guard is installed")


def _prepare_json_value(
    obj: Any,
    *,
    default: Callable[[Any], Any] | None,
    opt: int,
    depth: int = 0,
) -> Any:
    if depth > 254:
        raise TypeError("Recursion limit exceeded")

    passthrough_sub = bool(opt & OPT_PASSTHROUGH_SUBCLASS)
    passthrough_dt = bool(opt & OPT_PASSTHROUGH_DATETIME)
    passthrough_dc = bool(opt & OPT_PASSTHROUGH_DATACLASS)

    if obj is None:
        return None
    if type(obj) is bool or (isinstance(obj, bool) and not passthrough_sub):
        return bool(obj)
    if type(obj) is int or (isinstance(obj, int) and not passthrough_sub):
        iv = int(obj)
        if (opt & OPT_STRICT_INTEGER) and (iv < _STRICT_INT_MIN or iv > _STRICT_INT_MAX):
            raise TypeError("Integer exceeds strict 53-bit JSON integer bounds")
        return iv
    if type(obj) is float or (isinstance(obj, float) and not passthrough_sub):
        fv = float(obj)
        return None if (math.isnan(fv) or math.isinf(fv)) else fv
    if type(obj) is str or (isinstance(obj, str) and not passthrough_sub):
        sv = str(obj)
        if _SURROGATE_RE.search(sv):
            raise TypeError("String contains lone UTF-16 surrogate")
        return sv
    if type(obj) is list or (isinstance(obj, list) and not passthrough_sub):
        return [
            _prepare_json_value(item, default=default, opt=opt, depth=depth + 1)
            for item in obj
        ]
    if isinstance(obj, tuple):
        return [
            _prepare_json_value(item, default=default, opt=opt, depth=depth + 1)
            for item in obj
        ]
    if type(obj) is dict or (isinstance(obj, dict) and not passthrough_sub):
        return {
            _normalize_key(k, opt): _prepare_json_value(
                v, default=default, opt=opt, depth=depth + 1
            )
            for k, v in obj.items()
        }
    if isinstance(obj, dt.datetime) and not passthrough_dt:
        return _format_datetime(obj, opt)
    if isinstance(obj, dt.date) and not isinstance(obj, dt.datetime) and not passthrough_dt:
        return obj.isoformat()
    if isinstance(obj, dt.time) and not passthrough_dt:
        return _format_time(obj, opt)
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type) and not passthrough_dc:
        return _prepare_json_value(
            dataclasses.asdict(obj), default=default, opt=opt, depth=depth + 1
        )
    if (opt & OPT_SERIALIZE_NUMPY) and hasattr(obj, "tolist"):
        return _prepare_json_value(obj.tolist(), default=default, opt=opt, depth=depth + 1)

    if default is not None:
        return _prepare_json_value(default(obj), default=default, opt=opt, depth=depth + 1)
    raise TypeError(f"Type is not JSON serializable: {type(obj).__name__}")


def safe_dumps(
    obj: Any,
    /,
    default: Callable[[Any], Any] | None = None,
    option: int | None = None,
) -> bytes:
    """Serialize JSON safely via Python stdlib json (prevents buffer overflows PYSEC-2026-4404/4406)."""
    opt = int(option or 0)
    indent = 2 if (opt & OPT_INDENT_2) else None
    separators = (",", ": ") if indent else (",", ":")
    sort_keys = bool(opt & OPT_SORT_KEYS)

    if isinstance(obj, SafeFragment):
        raw = obj.content
        return raw + b"\n" if (opt & OPT_APPEND_NEWLINE) else raw

    # Support Fragment leaves inside containers when encountered cleanly.
    marker_map: dict[str, str] = {}

    def _replace_fragments(val: Any) -> Any:
        if isinstance(val, SafeFragment):
            token = f"__ORJSON_FRAG_{len(marker_map)}_{uuid.uuid4().hex}__"
            marker_map[json.dumps(token)] = val.content.decode("utf-8")
            return token
        if isinstance(val, list):
            return [_replace_fragments(x) for x in val]
        if isinstance(val, tuple):
            return [_replace_fragments(x) for x in val]
        if isinstance(val, dict):
            return {k: _replace_fragments(v) for k, v in val.items()}
        return val

    normalized = _prepare_json_value(obj, default=default, opt=opt)
    if isinstance(normalized, SafeFragment):
        raw = normalized.content
        return raw + b"\n" if (opt & OPT_APPEND_NEWLINE) else raw

    # Re-scan only if SafeFragment exists anywhere inside default-converted payloads.
    if marker_map or "SafeFragment" in repr(type(normalized)):
        normalized = _replace_fragments(normalized)

    serialized = json.dumps(
        normalized,
        allow_nan=False,
        ensure_ascii=False,
        indent=indent,
        separators=separators,
        sort_keys=sort_keys,
    )
    for quoted_token, frag_json in marker_map.items():
        serialized = serialized.replace(quoted_token, frag_json)

    out = serialized.encode("utf-8")
    if opt & OPT_APPEND_NEWLINE:
        out += b"\n"
    return out


def install_orjson_mitigation() -> None:
    """Replace native orjson.loads/dumps/Fragment with safe pure-Python stdlib wrappers."""
    global _INSTALLED
    targets = [_native_orjson, getattr(_native_orjson, "orjson", None)]
    ls_orjson = sys.modules.get("langsmith._internal._orjson")
    if ls_orjson is not None:
        targets.append(ls_orjson)

    for mod in targets:
        if mod is None:
            continue
        mod.loads = safe_loads
        mod.dumps = safe_dumps
        mod.Fragment = SafeFragment
    _INSTALLED = True


def is_orjson_mitigated() -> bool:
    """Return True when runtime orjson calls route through the stdlib safe wrappers."""
    return (
        _INSTALLED
        and _native_orjson.loads is safe_loads
        and _native_orjson.dumps is safe_dumps
    )
