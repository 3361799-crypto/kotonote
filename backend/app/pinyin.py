"""Toneless Mandarin reading of one character, from macOS itself (offline, no dictionary to ship)."""
from __future__ import annotations

import ctypes
import ctypes.util
import unicodedata
from functools import lru_cache
from typing import Any, Optional

_UTF8 = 0x08000100
_TONES = {"\u0300", "\u0301", "\u0304", "\u030c"}  # keep the diaeresis: lü and lu are different sounds


def _load() -> Optional[Any]:
    try:
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        ref = ctypes.c_void_p
        cf.CFStringCreateWithCString.restype = ref
        cf.CFStringCreateWithCString.argtypes = [ref, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateMutableCopy.restype = ref
        cf.CFStringCreateMutableCopy.argtypes = [ref, ctypes.c_long, ref]
        cf.CFStringTransform.restype = ctypes.c_bool
        cf.CFStringTransform.argtypes = [ref, ref, ref, ctypes.c_bool]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [ref, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ref]
        ref.in_dll(cf, "kCFStringTransformMandarinLatin")
        return cf
    except (OSError, TypeError, ValueError, AttributeError):
        return None


_CF = _load()


@lru_cache(maxsize=8192)
def toneless_pinyin(char: str) -> Optional[str]:
    """None when there is no reading, so callers treat "unknown" as "not the same sound"."""
    if _CF is None:
        return None
    src = _CF.CFStringCreateWithCString(None, char.encode("utf-8"), _UTF8)
    if not src:
        return None
    text = _CF.CFStringCreateMutableCopy(None, 0, src)
    try:
        transform = ctypes.c_void_p.in_dll(_CF, "kCFStringTransformMandarinLatin")
        buf = ctypes.create_string_buffer(64)
        if not _CF.CFStringTransform(text, None, transform, False) or not _CF.CFStringGetCString(text, buf, 64, _UTF8):
            return None
    finally:
        _CF.CFRelease(text)
        _CF.CFRelease(src)
    latin = buf.value.decode("utf-8")
    plain = "".join(c for c in unicodedata.normalize("NFD", latin) if c not in _TONES)
    return plain if plain != char and plain[:1].isascii() and plain[:1].isalpha() else None
