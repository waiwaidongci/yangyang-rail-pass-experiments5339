"""Bounded JSON admission with the same contract on both entry points."""
import hashlib
import json

from .errors import ServiceError

MAX_BODY = 256 * 1024


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"Duplicate field: {name}")
        result[name] = value
    return result


def reject_constant(value):
    raise ValueError(f"Non-finite JSON value: {value}")


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":"))


def decode(raw):
    if not isinstance(raw, bytes):
        raise TypeError("decode requires bytes")
    if len(raw) > MAX_BODY:
        raise ServiceError(413, "payload_too_large", "JSON input exceeds 256 KiB")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                           parse_constant=reject_constant)
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        # A JSON exponent such as 1e999 can overflow even with parse_constant set.
        encode(value).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise ServiceError(400, "invalid_json", str(exc)) from exc
    return value


def payload_hash(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()
