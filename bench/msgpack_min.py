"""A minimal MessagePack-compatible encoder/decoder subset.

This module is a *benchmark baseline only*.  It implements the subset of
the MessagePack specification (https://github.com/msgpack/msgpack/blob/
master/spec.md) needed to encode the benchmark datasets, using the real
MessagePack byte formats so that sizes are directly comparable with a
conforming implementation:

===================  ==================================================
Type                 Formats emitted / accepted
===================  ==================================================
nil                  ``0xc0``
bool                 ``0xc2`` (false), ``0xc3`` (true)
int                  positive/negative fixint, uint 8/16/32/64
                     (``0xcc``-``0xcf``), int 8/16/32/64
                     (``0xd0``-``0xd3``); smallest form that fits
float                float 64 (``0xcb``) emitted; float 32 (``0xca``)
                     also accepted on decode
str                  fixstr, str 8/16/32 (``0xd9``/``0xda``/``0xdb``),
                     UTF-8 payload
bin                  bin 8/16/32 (``0xc4``/``0xc5``/``0xc6``)
array                fixarray, array 16/32 (``0xdc``/``0xdd``)
map                  fixmap, map 16/32 (``0xde``/``0xdf``); ``str`` keys
===================  ==================================================

Deliberately *not* supported: extension types (``0xc7``-``0xc9``,
``0xd4``-``0xd8``), timestamp, non-string map keys, and the never-used
``0xc1`` byte (rejected on decode).  Integers outside the signed/unsigned
64-bit range raise :class:`OverflowError` on encode, matching the
MessagePack integer model (unlike Bolt, which allows arbitrary
precision).  This is a small pure-Python implementation written for
size/timing comparison in this repository; it makes no performance
claims against native MessagePack libraries.
"""

from __future__ import annotations

import struct
import sys
from contextlib import contextmanager

__all__ = ["dumps", "loads", "MsgpackError", "MAX_DEPTH"]

#: Maximum nesting depth accepted by the decoder (and encoder).  Guards
#: against stack exhaustion on adversarial input, mirroring Bolt's cap.
MAX_DEPTH = 512


class MsgpackError(ValueError):
    """Raised for malformed MessagePack input or unsupported values."""


@contextmanager
def _recursion_headroom():
    """Enough Python stack for MAX_DEPTH nesting on Python 3.10, whose
    default recursion limit is exhausted before the depth cap fires."""
    needed = MAX_DEPTH * 4 + 1000
    current = sys.getrecursionlimit()
    if current >= needed:
        yield
        return
    sys.setrecursionlimit(needed)
    try:
        yield
    finally:
        sys.setrecursionlimit(current)


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------

def dumps(obj) -> bytes:
    """Encode *obj* as MessagePack bytes (subset described above)."""
    out = bytearray()
    with _recursion_headroom():
        _encode(obj, out, 0)
    return bytes(out)


def _encode(obj, out: bytearray, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise MsgpackError(f"nesting deeper than {MAX_DEPTH}")
    # bool must be tested before int (bool is an int subclass).
    if obj is None:
        out.append(0xC0)
    elif obj is False:
        out.append(0xC2)
    elif obj is True:
        out.append(0xC3)
    elif isinstance(obj, int):
        _encode_int(obj, out)
    elif isinstance(obj, float):
        out.append(0xCB)
        out += struct.pack(">d", obj)
    elif isinstance(obj, str):
        data = obj.encode("utf-8")
        n = len(data)
        if n < 32:
            out.append(0xA0 | n)
        elif n < 256:
            out.append(0xD9)
            out.append(n)
        elif n < 65536:
            out.append(0xDA)
            out += struct.pack(">H", n)
        elif n < 2**32:
            out.append(0xDB)
            out += struct.pack(">I", n)
        else:  # pragma: no cover - unreachable for in-memory strings
            raise OverflowError("string too long for MessagePack str 32")
        out += data
    elif isinstance(obj, (bytes, bytearray, memoryview)):
        data = bytes(obj)
        n = len(data)
        if n < 256:
            out.append(0xC4)
            out.append(n)
        elif n < 65536:
            out.append(0xC5)
            out += struct.pack(">H", n)
        elif n < 2**32:
            out.append(0xC6)
            out += struct.pack(">I", n)
        else:  # pragma: no cover
            raise OverflowError("bytes too long for MessagePack bin 32")
        out += data
    elif isinstance(obj, (list, tuple)):
        n = len(obj)
        if n < 16:
            out.append(0x90 | n)
        elif n < 65536:
            out.append(0xDC)
            out += struct.pack(">H", n)
        elif n < 2**32:
            out.append(0xDD)
            out += struct.pack(">I", n)
        else:  # pragma: no cover
            raise OverflowError("array too long for MessagePack array 32")
        for item in obj:
            _encode(item, out, depth + 1)
    elif isinstance(obj, dict):
        n = len(obj)
        if n < 16:
            out.append(0x80 | n)
        elif n < 65536:
            out.append(0xDE)
            out += struct.pack(">H", n)
        elif n < 2**32:
            out.append(0xDF)
            out += struct.pack(">I", n)
        else:  # pragma: no cover
            raise OverflowError("map too long for MessagePack map 32")
        for key, value in obj.items():
            if not isinstance(key, str):
                raise MsgpackError(
                    f"msgpack_min supports str map keys only, got {type(key).__name__}"
                )
            _encode(key, out, depth + 1)
            _encode(value, out, depth + 1)
    else:
        raise MsgpackError(f"unsupported type for msgpack_min: {type(obj).__name__}")


def _encode_int(value: int, out: bytearray) -> None:
    """Emit the smallest MessagePack integer format that holds *value*."""
    if 0 <= value <= 0x7F:                       # positive fixint
        out.append(value)
    elif -32 <= value < 0:                       # negative fixint
        out.append(value & 0xFF)
    elif 0 <= value <= 0xFF:                     # uint 8
        out.append(0xCC)
        out.append(value)
    elif 0 <= value <= 0xFFFF:                   # uint 16
        out.append(0xCD)
        out += struct.pack(">H", value)
    elif 0 <= value <= 0xFFFFFFFF:               # uint 32
        out.append(0xCE)
        out += struct.pack(">I", value)
    elif 0 <= value <= 0xFFFFFFFFFFFFFFFF:       # uint 64
        out.append(0xCF)
        out += struct.pack(">Q", value)
    elif -0x80 <= value < 0:                     # int 8
        out.append(0xD0)
        out.append(value & 0xFF)
    elif -0x8000 <= value < 0:                   # int 16
        out.append(0xD1)
        out += struct.pack(">h", value)
    elif -0x80000000 <= value < 0:               # int 32
        out.append(0xD2)
        out += struct.pack(">i", value)
    elif -0x8000000000000000 <= value < 0:       # int 64
        out.append(0xD3)
        out += struct.pack(">q", value)
    else:
        raise OverflowError(
            f"integer {value} is outside the MessagePack 64-bit range"
        )


# --------------------------------------------------------------------------
# Decoding
# --------------------------------------------------------------------------

class _Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def read(self, n: int) -> bytes:
        end = self.pos + n
        if end > len(self.data):
            raise MsgpackError("truncated MessagePack data")
        chunk = self.data[self.pos:end]
        self.pos = end
        return chunk

    def byte(self) -> int:
        if self.pos >= len(self.data):
            raise MsgpackError("truncated MessagePack data")
        value = self.data[self.pos]
        self.pos += 1
        return value

    def unpack(self, fmt: str):
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))[0]


def loads(data) -> object:
    """Decode one MessagePack value from *data* (bytes-like).

    Raises :class:`MsgpackError` on truncated input, trailing bytes,
    the never-used ``0xc1`` byte, extension types (outside this subset),
    invalid UTF-8 in a str, or nesting deeper than :data:`MAX_DEPTH`.
    """
    if isinstance(data, (bytearray, memoryview)):
        data = bytes(data)
    if not isinstance(data, bytes):
        raise TypeError(f"loads() requires a bytes-like object, got {type(data).__name__}")
    reader = _Reader(data)
    with _recursion_headroom():
        value = _decode(reader, 0)
    if reader.pos != len(data):
        raise MsgpackError("trailing bytes after MessagePack value")
    return value


def _decode(reader: _Reader, depth: int):
    # Containers are decoded inline in this function (no helper call
    # per level) so each nesting level costs one stack frame and the
    # MAX_DEPTH check fires before Python's own recursion limit does.
    if depth > MAX_DEPTH:
        raise MsgpackError(f"nesting deeper than {MAX_DEPTH}")
    marker = reader.byte()

    if marker <= 0x7F:                            # positive fixint
        return marker
    if marker >= 0xE0:                            # negative fixint
        return marker - 0x100
    if 0xA0 <= marker <= 0xBF:                    # fixstr
        return _decode_str(reader, marker & 0x1F)
    if marker == 0xC0:
        return None
    if marker == 0xC1:
        raise MsgpackError("0xc1 is never used in MessagePack")
    if marker == 0xC2:
        return False
    if marker == 0xC3:
        return True
    if marker in (0xC4, 0xC5, 0xC6):              # bin 8/16/32
        length = reader.unpack({0xC4: ">B", 0xC5: ">H", 0xC6: ">I"}[marker])
        return reader.read(length)
    if marker == 0xCA:                            # float 32
        return reader.unpack(">f")
    if marker == 0xCB:                            # float 64
        return reader.unpack(">d")
    if marker == 0xCC:
        return reader.unpack(">B")
    if marker == 0xCD:
        return reader.unpack(">H")
    if marker == 0xCE:
        return reader.unpack(">I")
    if marker == 0xCF:
        return reader.unpack(">Q")
    if marker == 0xD0:
        return reader.unpack(">b")
    if marker == 0xD1:
        return reader.unpack(">h")
    if marker == 0xD2:
        return reader.unpack(">i")
    if marker == 0xD3:
        return reader.unpack(">q")
    if marker in (0xD9, 0xDA, 0xDB):              # str 8/16/32
        length = reader.unpack({0xD9: ">B", 0xDA: ">H", 0xDB: ">I"}[marker])
        return _decode_str(reader, length)

    if 0x90 <= marker <= 0x9F:                    # fixarray
        count, is_map = marker & 0x0F, False
    elif marker in (0xDC, 0xDD):                  # array 16/32
        count = reader.unpack(">H" if marker == 0xDC else ">I")
        is_map = False
    elif 0x80 <= marker <= 0x8F:                  # fixmap
        count, is_map = marker & 0x0F, True
    elif marker in (0xDE, 0xDF):                  # map 16/32
        count = reader.unpack(">H" if marker == 0xDE else ">I")
        is_map = True
    else:
        # 0xc7-0xc9 (ext 8/16/32) and 0xd4-0xd8 (fixext): outside subset.
        raise MsgpackError(
            f"unsupported MessagePack marker 0x{marker:02x} "
            "(extension types are outside the msgpack_min subset)"
        )

    # Every element occupies >= 1 byte, every map entry >= 2 bytes, so
    # a count beyond the remaining input is malformed; reject before
    # allocating anything sized by it.
    remaining = len(reader.data) - reader.pos
    if count * (2 if is_map else 1) > remaining:
        raise MsgpackError("container count exceeds remaining bytes")

    if not is_map:
        return [_decode(reader, depth + 1) for _ in range(count)]
    result = {}
    for _ in range(count):
        key = _decode(reader, depth + 1)
        value = _decode(reader, depth + 1)
        try:
            result[key] = value
        except TypeError as exc:  # unhashable key, e.g. an array
            raise MsgpackError("unhashable MessagePack map key") from exc
    return result


def _decode_str(reader: _Reader, length: int) -> str:
    raw = reader.read(length)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MsgpackError("invalid UTF-8 in MessagePack str") from exc
