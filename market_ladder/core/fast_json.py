"""Compact UTF-8 JSON with the standard library's number semantics."""
import json
import math

try:
    import orjson
except ImportError:  # Also supports platforms without a native wheel.
    orjson = None

_DIGITS = bytes.maketrans(b"0123456789", b"##########")
_NATIVE = (str, int, bool, type(None))


def loads_json(raw):
    if orjson is not None:
        try:
            # Beyond uint64 the native decoder silently parses integer literals as doubles.
            data = raw.encode() if isinstance(raw, str) else bytes(raw)
            marked = data.translate(_DIGITS)
            pos = marked.find(b"#" * 19)
            while pos >= 0 and pos and marked[pos - 1] in b'."':
                pos += 19
                while pos < len(marked) and marked[pos] == 35:
                    pos += 1
                pos = marked.find(b"#" * 19, pos)
            if pos < 0:
                return orjson.loads(data)
        except (ValueError, TypeError, UnicodeError):
            pass
    return json.loads(raw)


def _compatible(obj):
    """Check values the native encoder would silently coerce (notably NaN to null)."""
    if type(obj) is dict:
        values = obj.values()
    elif type(obj) in (tuple, list):
        values = obj
    else:
        return type(obj) in _NATIVE or type(obj) is float and math.isfinite(obj)
    for value in values:
        kind = type(value)
        if kind is str or kind is int or value is None or kind is bool:
            continue
        if kind is float:
            if not math.isfinite(value):
                return False
        elif not _compatible(value):
            return False
    return True


def _integer_keys(obj):
    if type(obj) is dict:
        return all(type(key) in _NATIVE and _integer_keys(value) for key, value in obj.items())
    return type(obj) not in (list, tuple) or all(map(_integer_keys, obj))


def dumps_json_bytes(obj, *, allow_nan=True):
    if orjson is not None:
        try:
            if _compatible(obj):
                try:
                    return orjson.dumps(obj)
                except TypeError:
                    # Preserve stdlib handling of non-string keys, including rejection
                    # of dates/UUIDs and spelling of float keys.
                    if _integer_keys(obj):
                        return orjson.dumps(obj, option=orjson.OPT_NON_STR_KEYS)
        except (TypeError, RecursionError):
            pass
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=allow_nan).encode()


def dumps_json_str(obj, *, allow_nan=True):
    try:
        return dumps_json_bytes(obj, allow_nan=allow_nan).decode()
    except UnicodeEncodeError:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=allow_nan)
