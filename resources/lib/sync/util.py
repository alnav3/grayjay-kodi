# -*- coding: utf-8 -*-
"""Small shared helpers for the sync layer."""
import base64
import json
import os
import tempfile
import time


def b64(data):
    """Android's ByteArray.toBase64(): standard alphabet, NO padding."""
    return base64.b64encode(bytes(data)).decode("ascii").rstrip("=")


def unb64(value):
    """Decode standard base64 with or without padding."""
    if isinstance(value, bytes):
        raw = value.decode("ascii")
    else:
        raw = str(value or "")
    raw = raw.strip()
    raw += "=" * ((4 - len(raw) % 4) % 4)
    return base64.b64decode(raw)


def canon_key(value):
    """Canonical public-key string (unpadded standard base64, 32 bytes)."""
    try:
        raw = unb64(value)
        if len(raw) != 32:
            return value
        return b64(raw)
    except Exception:
        return value


def now_seconds():
    return int(time.time())


def parse_epoch(value, default=0):
    """Mirror Android OffsetDateTimeSerializer's permissive integer decoding."""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        v = int(value)
    else:
        try:
            v = int(str(value))
        except (TypeError, ValueError):
            return default
    if v < 0:
        return 0
    return v


def encode_epoch(value):
    """OffsetDateTime -> epoch seconds integer expected by Android."""
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def json_dumps(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def json_loads(raw):
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw)


def atomic_write_text(path, text):
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj, indent=None):
    if indent is None:
        text = json_dumps(obj)
    else:
        text = json.dumps(obj, indent=indent, ensure_ascii=False)
    atomic_write_text(path, text)


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (IOError, OSError, ValueError):
        return default
