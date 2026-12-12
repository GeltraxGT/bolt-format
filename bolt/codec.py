"""Bolt Format v1 -- encoder/decoder (see CONTRACT.md, the binding spec).

Design decisions where the contract leaves room (documented for the spec /
JS slices that mirror this implementation):

* Schema *names* are not stored on the wire; the registry stores field
  lists only.  ``BoltView.schemas`` therefore returns a tuple of tuples of
  field names, and ``BoltView.dictionary`` a tuple of strings.
* Schema-registry field names are encoded inline (tag 0x05) unless the same
  string is already interned because of its occurrences in the root value
  (map key, or repeated string value), in which case tag 0x06 is used.
  Field names alone never cause a dictionary entry.
* Dictionary ids are assigned by first-occurrence order in the root value,
  counting both map-key and string-value occurrences in encoding order
  (schema-record values are visited in schema field order).
* Container offsets must exactly tile the container payload: the first
  offset is 0, offsets are strictly increasing, and each element/entry
  ends exactly where the next one begins.  Gaps or overlaps are malformed.
* The presence bitmap's padding bits (beyond ``field_count`` in the last
  byte) must be zero; duplicate field names in a registry schema are
  malformed.
* Nesting limit: at most 512 nested containers (arrays, maps, schema
  records).  A scalar inside 512 containers is fine; a 513th container is
  rejected on both encode and decode.
* Floats are stored as raw little-endian IEEE-754 binary64, so inf, -inf,
  NaN and -0.0 round-trip bit-exactly (NaN != NaN, as usual).
* ``bytearray`` / ``memoryview`` values are accepted by ``dumps`` and
  encoded as bytes (tag 0x07); they always decode as ``bytes`` (or
  ``memoryview`` via ``BoltView.get(..., zero_copy=True)``).
* Duplicate map keys on decode: the last occurrence wins (per contract).
  The encoder never emits duplicates (Python dicts cannot hold them).
"""

from __future__ import annotations

import struct
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from typing import NamedTuple

__all__ = ["BoltError", "Schema", "dumps", "loads", "MAX_DEPTH"]

MAGIC = b"BOLT"
VERSION = 1
FLAG_DICTIONARY = 0x01
FLAG_SCHEMA_REGISTRY = 0x02
MAX_DEPTH = 512

TAG_NULL = 0x00
TAG_FALSE = 0x01
TAG_TRUE = 0x02
TAG_INT = 0x03
TAG_FLOAT = 0x04
TAG_STRING = 0x05
TAG_INTERNED = 0x06
TAG_BYTES = 0x07
TAG_ARRAY = 0x08
TAG_MAP = 0x09
TAG_SCHEMA_RECORD = 0x0A

_TAG_NAMES = {
    TAG_NULL: "null",
    TAG_FALSE: "bool",
    TAG_TRUE: "bool",
    TAG_INT: "int",
    TAG_FLOAT: "float",
    TAG_STRING: "string",
    TAG_INTERNED: "string",
    TAG_BYTES: "bytes",
    TAG_ARRAY: "array",
    TAG_MAP: "map",
    TAG_SCHEMA_RECORD: "schema_record",
}


class BoltError(ValueError):
    """Raised for every malformed Bolt document (and unencodable input
    such as nesting beyond the depth limit or a reference cycle)."""


@contextmanager
def _recursion_headroom():
    """Guarantee enough Python stack for MAX_DEPTH nested containers.

    Each nesting level costs a few interpreter frames; on Python 3.10 the
    default recursion limit (1000) is exhausted before the format's own
    512-container limit is reached.  Temporarily raise the limit (and
    restore it afterwards) so the format limit, not the interpreter's,
    is what rejects over-deep input.
    """
    needed = MAX_DEPTH * 8 + 1000
    current = sys.getrecursionlimit()
    if current >= needed:
        yield
        return
    sys.setrecursionlimit(needed)
    try:
        yield
    finally:
        sys.setrecursionlimit(current)


@dataclass(frozen=True)
class Schema:
    """A record shape for schema mode: ``Schema(name, fields)``.

    ``fields`` is an iterable of unique, non-empty-count field-name
    strings.  Only the field list is written to the wire registry.
    """

    name: str
    fields: tuple

    def __post_init__(self):
        if not isinstance(self.name, str):
            raise TypeError("Schema name must be a str")
        if isinstance(self.fields, (str, bytes)):
            raise TypeError("Schema fields must be an iterable of str, not a str")
        fields = tuple(self.fields)
        if not fields:
            raise ValueError("Schema must declare at least one field")
        for field in fields:
            if not isinstance(field, str):
                raise TypeError("Schema field names must be str")
            _utf8(field)  # reject lone surrogates early
        if len(set(fields)) != len(fields):
            raise ValueError("Schema field names must be unique")
        object.__setattr__(self, "fields", fields)


def _utf8(text):
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BoltError(f"string is not encodable as UTF-8: {exc}") from exc


# ---------------------------------------------------------------------------
# Varints (unsigned LEB128, minimal form)
# ---------------------------------------------------------------------------

def _encode_uvarint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_uvarint(data, pos, *, allow_big=False):
    """Read a uvarint at ``pos``; return ``(value, end_pos)``.

    Rejects truncated, non-minimal and (unless ``allow_big``, used for the
    arbitrary-precision int payload) overflowing (> 2**64 - 1) varints.
    """
    if allow_big:
        end = _skip_uvarint(data, pos, allow_big=True)
        return _decode_leb128(data, pos, end), end
    result = 0
    shift = 0
    start = pos
    size = len(data)
    while True:
        if pos >= size:
            raise BoltError("truncated varint")
        byte = data[pos]
        pos += 1
        count = pos - start
        if not allow_big and count == 10 and (byte & 0x80 or byte > 1):
            # 9*7 = 63 bits already read; the 10th group may only carry
            # bit 63, and an 11th byte would overflow 64 bits.
            raise BoltError("overflowing varint")
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            if count > 1 and byte == 0:
                raise BoltError("non-minimal varint")
            return result, pos


def _skip_uvarint(data, pos, *, allow_big=False):
    """Validate a uvarint without materialising its value; return end pos."""
    start = pos
    size = len(data)
    while True:
        if pos >= size:
            raise BoltError("truncated varint")
        byte = data[pos]
        pos += 1
        count = pos - start
        if not allow_big and count == 10 and (byte & 0x80 or byte > 1):
            raise BoltError("overflowing varint")
        if not byte & 0x80:
            if count > 1 and byte == 0:
                raise BoltError("non-minimal varint")
            return pos


def _decode_leb128(data, start, end):
    """Value of the (already validated) LEB128 varint in data[start:end].

    Divide and conquer, so a crafted megabyte-long int varint decodes in
    near-linear time instead of quadratic big-int shifting.
    """
    length = end - start
    if length <= 8:
        result = 0
        shift = 0
        for i in range(start, end):
            result |= (data[i] & 0x7F) << shift
            shift += 7
        return result
    mid = start + length // 2
    low = _decode_leb128(data, start, mid)
    high = _decode_leb128(data, mid, end)
    return low | (high << (7 * (mid - start)))


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------

class _Header(NamedTuple):
    dictionary: tuple  # tuple[str, ...]
    schemas: tuple  # tuple[tuple[str, ...], ...]
    root_pos: int
    flags: int


def _read_inline_string(data, pos):
    """Read ``uvarint byte_len + UTF-8 bytes`` (payload of tag 0x05)."""
    length, pos = _read_uvarint(data, pos)
    if length > len(data) - pos:
        raise BoltError("truncated string")
    raw = bytes(data[pos:pos + length])
    try:
        return raw.decode("utf-8"), pos + length
    except UnicodeDecodeError as exc:
        raise BoltError("invalid UTF-8 in string") from exc


def _parse_header(data):
    size = len(data)
    if size < 6:
        # Distinguish a wrong magic from a merely short document when we can.
        if size >= 4 and bytes(data[:4]) != MAGIC:
            raise BoltError("bad magic")
        raise BoltError("truncated header")
    if bytes(data[:4]) != MAGIC:
        raise BoltError("bad magic")
    version = data[4]
    if version != VERSION:
        raise BoltError(f"unsupported version: {version}")
    flags = data[5]
    if flags & ~(FLAG_DICTIONARY | FLAG_SCHEMA_REGISTRY):
        raise BoltError(f"unknown flag bits: 0x{flags:02x}")
    pos = 6

    dictionary = ()
    if flags & FLAG_DICTIONARY:
        count, pos = _read_uvarint(data, pos)
        # Each entry needs at least its 1-byte length varint; reject a
        # count that cannot fit before allocating anything.
        if count > size - pos:
            raise BoltError("dictionary count exceeds remaining bytes")
        entries = []
        for _ in range(count):
            entry, pos = _read_inline_string(data, pos)
            entries.append(entry)
        dictionary = tuple(entries)

    schemas = ()
    if flags & FLAG_SCHEMA_REGISTRY:
        count, pos = _read_uvarint(data, pos)
        if count > size - pos:
            raise BoltError("schema count exceeds remaining bytes")
        parsed = []
        for _ in range(count):
            field_count, pos = _read_uvarint(data, pos)
            # Each field is a tagged string: at least 2 bytes.
            if field_count * 2 > size - pos:
                raise BoltError("schema field count exceeds remaining bytes")
            fields = []
            for _ in range(field_count):
                if pos >= size:
                    raise BoltError("truncated schema registry")
                tag = data[pos]
                pos += 1
                if tag == TAG_STRING:
                    field, pos = _read_inline_string(data, pos)
                elif tag == TAG_INTERNED:
                    dict_id, pos = _read_uvarint(data, pos)
                    if dict_id >= len(dictionary):
                        raise BoltError("dictionary id out of range in schema registry")
                    field = dictionary[dict_id]
                else:
                    raise BoltError("schema field name must be a string value")
                fields.append(field)
            if len(set(fields)) != len(fields):
                raise BoltError("duplicate field name in schema registry")
            parsed.append(tuple(fields))
        schemas = tuple(parsed)

    return _Header(dictionary, schemas, pos, flags)


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------

def _container_table(data, pos):
    """Read a container count + u32 offset table starting at ``pos``.

    Returns ``(count, base, offsets)`` where ``base`` is the byte right
    after the table (offsets are relative to it).  Validates the count
    against the remaining bytes before unpacking, and the offsets for
    strict increase / in-document bounds / first offset 0.
    """
    count, pos = _read_uvarint(data, pos)
    remaining = len(data) - pos
    # Count-vs-remaining guard: the table alone needs 4 bytes per entry,
    # and each element/entry needs at least 1 byte after the table.
    if count * 4 > remaining:
        raise BoltError("container count exceeds remaining bytes")
    base = pos + count * 4
    if count > len(data) - base:
        raise BoltError("container count exceeds remaining bytes")
    if count == 0:
        return 0, base, ()
    offsets = struct.unpack_from(f"<{count}I", data, pos)
    if offsets[0] != 0:
        raise BoltError("container first offset is not 0")
    limit = len(data) - base
    previous = -1
    for offset in offsets:
        if offset <= previous:
            raise BoltError("container offsets are not strictly increasing")
        if offset >= limit:
            raise BoltError("container offset out of bounds")
        previous = offset
    return count, base, offsets


def _schema_record_header(data, pos, header):
    """Parse tag-adjacent schema-record fields starting after the tag.

    Returns ``(fields, present, values_pos)`` where ``present`` is a tuple
    of bools, one per field.
    """
    if not header.flags & FLAG_SCHEMA_REGISTRY:
        raise BoltError("schema record without schema registry")
    schema_id, pos = _read_uvarint(data, pos)
    if schema_id >= len(header.schemas):
        raise BoltError("schema id out of range")
    fields = header.schemas[schema_id]
    bitmap_len = (len(fields) + 7) // 8
    if bitmap_len > len(data) - pos:
        raise BoltError("truncated presence bitmap")
    bitmap = data[pos:pos + bitmap_len]
    pos += bitmap_len
    if len(fields) % 8 and bitmap_len:
        padding_mask = 0xFF << (len(fields) % 8)
        if bitmap[-1] & padding_mask:
            raise BoltError("presence bitmap padding bits must be zero")
    present = tuple(
        bool(bitmap[i // 8] >> (i % 8) & 1) for i in range(len(fields))
    )
    return fields, present, pos


def _decode_map_key(data, pos, header):
    if pos >= len(data):
        raise BoltError("truncated map entry")
    tag = data[pos]
    if tag == TAG_STRING:
        return _read_inline_string(data, pos + 1)
    if tag == TAG_INTERNED:
        dict_id, end = _read_uvarint(data, pos + 1)
        if dict_id >= len(header.dictionary):
            raise BoltError("dictionary id out of range")
        return header.dictionary[dict_id], end
    raise BoltError("map key must be a string")


def _decode_value(data, pos, header, depth, zero_copy=False):
    """Decode the value at ``pos``; return ``(value, end_pos)``.

    ``depth`` is the container-nesting depth of this value (root = 0).
    """
    if pos >= len(data):
        raise BoltError("truncated value")
    tag = data[pos]
    pos += 1

    if tag == TAG_NULL:
        return None, pos
    if tag == TAG_FALSE:
        return False, pos
    if tag == TAG_TRUE:
        return True, pos
    if tag == TAG_INT:
        unsigned, pos = _read_uvarint(data, pos, allow_big=True)
        return (unsigned >> 1) ^ -(unsigned & 1), pos
    if tag == TAG_FLOAT:
        if len(data) - pos < 8:
            raise BoltError("truncated float64")
        return struct.unpack_from("<d", data, pos)[0], pos + 8
    if tag == TAG_STRING:
        return _read_inline_string(data, pos)
    if tag == TAG_INTERNED:
        dict_id, pos = _read_uvarint(data, pos)
        if dict_id >= len(header.dictionary):
            raise BoltError("dictionary id out of range")
        return header.dictionary[dict_id], pos
    if tag == TAG_BYTES:
        length, pos = _read_uvarint(data, pos)
        if length > len(data) - pos:
            raise BoltError("truncated bytes")
        end = pos + length
        if zero_copy:
            return memoryview(data)[pos:end], end
        return bytes(data[pos:end]), end
    if tag == TAG_ARRAY:
        if depth >= MAX_DEPTH:
            raise BoltError(f"nesting deeper than {MAX_DEPTH}")
        count, base, offsets = _container_table(data, pos)
        items = []
        for i, offset in enumerate(offsets):
            item, end = _decode_value(data, base + offset, header, depth + 1, zero_copy)
            if i + 1 < count and end != base + offsets[i + 1]:
                raise BoltError("array elements do not tile the container payload")
            items.append(item)
        return items, (end if count else base)
    if tag == TAG_MAP:
        if depth >= MAX_DEPTH:
            raise BoltError(f"nesting deeper than {MAX_DEPTH}")
        count, base, offsets = _container_table(data, pos)
        result = {}
        end = base
        for i, offset in enumerate(offsets):
            key, value_pos = _decode_map_key(data, base + offset, header)
            value, end = _decode_value(data, value_pos, header, depth + 1, zero_copy)
            if i + 1 < count and end != base + offsets[i + 1]:
                raise BoltError("map entries do not tile the container payload")
            result[key] = value  # duplicate keys: last occurrence wins
        return result, end
    if tag == TAG_SCHEMA_RECORD:
        if depth >= MAX_DEPTH:
            raise BoltError(f"nesting deeper than {MAX_DEPTH}")
        fields, present, pos = _schema_record_header(data, pos, header)
        result = {}
        for field, is_present in zip(fields, present):
            if is_present:
                value, pos = _decode_value(data, pos, header, depth + 1, zero_copy)
                result[field] = value
        return result, pos
    raise BoltError(f"unknown tag: 0x{tag:02x}")


def _skip_value(data, pos, header, depth):
    """Return the end position of the value at ``pos`` without decoding it.

    Containers are skipped via their offset table (only the last
    element/entry is walked), so this validates the offset tables and
    scalar bounds along the last-element spine, not every sibling inside
    a skipped container.  That is what makes ``BoltView.raw`` cheap.
    """
    if pos >= len(data):
        raise BoltError("truncated value")
    tag = data[pos]
    pos += 1

    if tag in (TAG_NULL, TAG_FALSE, TAG_TRUE):
        return pos
    if tag == TAG_INT:
        return _skip_uvarint(data, pos, allow_big=True)
    if tag == TAG_FLOAT:
        if len(data) - pos < 8:
            raise BoltError("truncated float64")
        return pos + 8
    if tag == TAG_STRING:
        _, end = _read_inline_string(data, pos)  # validates UTF-8 too
        return end
    if tag == TAG_INTERNED:
        dict_id, end = _read_uvarint(data, pos)
        if dict_id >= len(header.dictionary):
            raise BoltError("dictionary id out of range")
        return end
    if tag == TAG_BYTES:
        length, pos = _read_uvarint(data, pos)
        if length > len(data) - pos:
            raise BoltError("truncated bytes")
        return pos + length
    if tag == TAG_ARRAY:
        if depth >= MAX_DEPTH:
            raise BoltError(f"nesting deeper than {MAX_DEPTH}")
        count, base, offsets = _container_table(data, pos)
        if count == 0:
            return base
        return _skip_value(data, base + offsets[-1], header, depth + 1)
    if tag == TAG_MAP:
        if depth >= MAX_DEPTH:
            raise BoltError(f"nesting deeper than {MAX_DEPTH}")
        count, base, offsets = _container_table(data, pos)
        if count == 0:
            return base
        _, value_pos = _decode_map_key(data, base + offsets[-1], header)
        return _skip_value(data, value_pos, header, depth + 1)
    if tag == TAG_SCHEMA_RECORD:
        if depth >= MAX_DEPTH:
            raise BoltError(f"nesting deeper than {MAX_DEPTH}")
        fields, present, pos = _schema_record_header(data, pos, header)
        for is_present in present:
            if is_present:
                pos = _skip_value(data, pos, header, depth + 1)
        return pos
    raise BoltError(f"unknown tag: 0x{tag:02x}")


def loads(data):
    """Decode a Bolt document.  Accepts bytes / bytearray / memoryview."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("loads() requires bytes, bytearray or memoryview")
    data = bytes(data)
    with _recursion_headroom():
        header = _parse_header(data)
        value, end = _decode_value(data, header.root_pos, header, 0)
        if end != len(data):
            raise BoltError("trailing bytes after root value")
        return value


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------

def _match_schema(obj, schemas):
    """Index of the first schema whose fields are a superset of obj's keys
    (with non-empty intersection), or None."""
    if not obj:
        return None
    keys = set(obj)
    for index, schema in enumerate(schemas):
        if keys.issubset(schema.fields):
            return index
    return None


class _Scan:
    """First pass: validate the object graph and collect string statistics
    in encoding order, so dictionary ids follow first-occurrence order."""

    def __init__(self, schemas):
        self.schemas = schemas
        self.first_seen = {}   # str -> sequence number of first occurrence
        self.value_counts = {}  # str -> occurrences as a string value
        self.key_strings = set()
        self.schema_choice = {}  # id(dict) -> schema index
        self.utf8_cache = {}
        self._sequence = 0

    def _note(self, text):
        if text not in self.first_seen:
            self.first_seen[text] = self._sequence
            self._sequence += 1
            self.utf8_cache[text] = _utf8(text)

    def scan(self, obj, depth, active):
        # bool must be tested before int (bool is an int subclass).
        if obj is None or isinstance(obj, (bool, int, float)):
            return
        if isinstance(obj, str):
            self._note(obj)
            self.value_counts[obj] = self.value_counts.get(obj, 0) + 1
            return
        if isinstance(obj, (bytes, bytearray, memoryview)):
            return
        if isinstance(obj, (list, tuple, dict)):
            if depth >= MAX_DEPTH:
                raise BoltError(f"nesting deeper than {MAX_DEPTH}")
            marker = id(obj)
            if marker in active:
                raise BoltError("cannot encode a reference cycle")
            active.add(marker)
            try:
                if isinstance(obj, dict):
                    schema_index = _match_schema(obj, self.schemas) if self.schemas else None
                    if schema_index is not None:
                        self.schema_choice[marker] = schema_index
                        for field in self.schemas[schema_index].fields:
                            if field in obj:
                                self.scan(obj[field], depth + 1, active)
                    else:
                        for key, value in obj.items():
                            if not isinstance(key, str):
                                raise TypeError("dict keys must be str")
                            self._note(key)
                            self.key_strings.add(key)
                            self.scan(value, depth + 1, active)
                else:
                    for item in obj:
                        self.scan(item, depth + 1, active)
            finally:
                active.discard(marker)
            return
        raise TypeError(f"unsupported type for Bolt encoding: {type(obj).__name__}")


class _Encoder:
    def __init__(self, schemas, dictionary, utf8_cache, schema_choice):
        self.schemas = schemas
        self.dictionary = dictionary
        self.dict_ids = {text: i for i, text in enumerate(dictionary)}
        self.utf8_cache = utf8_cache
        self.schema_choice = schema_choice

    def _string_value(self, text):
        dict_id = self.dict_ids.get(text)
        if dict_id is not None:
            return bytes([TAG_INTERNED]) + _encode_uvarint(dict_id)
        raw = self.utf8_cache.get(text)
        if raw is None:
            raw = _utf8(text)
        return bytes([TAG_STRING]) + _encode_uvarint(len(raw)) + raw

    def _container(self, tag, payloads):
        offsets = []
        position = 0
        for payload in payloads:
            if position > 0xFFFFFFFF:
                raise BoltError("container payload exceeds u32 offset range")
            offsets.append(position)
            position += len(payload)
        table = struct.pack(f"<{len(offsets)}I", *offsets) if offsets else b""
        return bytes([tag]) + _encode_uvarint(len(payloads)) + table + b"".join(payloads)

    def encode(self, obj, depth):
        if obj is None:
            return bytes([TAG_NULL])
        if obj is True:
            return bytes([TAG_TRUE])
        if obj is False:
            return bytes([TAG_FALSE])
        if isinstance(obj, bool):  # bool subclass instance
            return bytes([TAG_TRUE if obj else TAG_FALSE])
        if isinstance(obj, int):
            unsigned = (obj << 1) if obj >= 0 else ((-obj << 1) - 1)
            return bytes([TAG_INT]) + _encode_uvarint(unsigned)
        if isinstance(obj, float):
            return bytes([TAG_FLOAT]) + struct.pack("<d", obj)
        if isinstance(obj, str):
            return self._string_value(obj)
        if isinstance(obj, (bytes, bytearray, memoryview)):
            raw = bytes(obj)
            return bytes([TAG_BYTES]) + _encode_uvarint(len(raw)) + raw
        if isinstance(obj, dict):
            schema_index = self.schema_choice.get(id(obj))
            if schema_index is not None:
                fields = self.schemas[schema_index].fields
                bitmap = bytearray((len(fields) + 7) // 8)
                values = []
                for i, field in enumerate(fields):
                    if field in obj:
                        bitmap[i // 8] |= 1 << (i % 8)
                        values.append(self.encode(obj[field], depth + 1))
                return (
                    bytes([TAG_SCHEMA_RECORD])
                    + _encode_uvarint(schema_index)
                    + bytes(bitmap)
                    + b"".join(values)
                )
            entries = []
            for key, value in obj.items():
                # Map keys are always interned (contract).
                key_bytes = bytes([TAG_INTERNED]) + _encode_uvarint(self.dict_ids[key])
                entries.append(key_bytes + self.encode(value, depth + 1))
            return self._container(TAG_MAP, entries)
        if isinstance(obj, (list, tuple)):
            return self._container(
                TAG_ARRAY, [self.encode(item, depth + 1) for item in obj]
            )
        raise TypeError(f"unsupported type for Bolt encoding: {type(obj).__name__}")


def _dumps_impl(obj, schemas):
    """Implementation of dumps(); see dumps() for documentation."""
    if schemas is None:
        schemas = ()
    else:
        if isinstance(schemas, (str, bytes, Schema)):
            raise TypeError("schemas must be an iterable of Schema")
        schemas = tuple(schemas)
        for schema in schemas:
            if not isinstance(schema, Schema):
                raise TypeError("schemas must be an iterable of Schema")

    scan = _Scan(schemas)
    scan.scan(obj, 0, set())

    dictionary = [
        text
        for text, _ in sorted(scan.first_seen.items(), key=lambda item: item[1])
        if text in scan.key_strings or scan.value_counts.get(text, 0) >= 2
    ]

    encoder = _Encoder(schemas, dictionary, scan.utf8_cache, scan.schema_choice)
    root = encoder.encode(obj, 0)

    flags = 0
    header = bytearray(MAGIC)
    header.append(VERSION)
    # flags placeholder, patched below once both sections are known
    header.append(0)
    if dictionary:
        flags |= FLAG_DICTIONARY
        header += _encode_uvarint(len(dictionary))
        for text in dictionary:
            raw = scan.utf8_cache[text]
            header += _encode_uvarint(len(raw)) + raw
    if schemas:
        flags |= FLAG_SCHEMA_REGISTRY
        header += _encode_uvarint(len(schemas))
        for schema in schemas:
            header += _encode_uvarint(len(schema.fields))
            for field in schema.fields:
                header += encoder._string_value(field)
    header[5] = flags
    return bytes(header) + root


def dumps(obj, *, schemas=None):
    """Encode ``obj`` as a Bolt document.

    ``schemas`` is an optional iterable of :class:`Schema`; any dict whose
    key set is a non-empty subset of a schema's fields is encoded as a
    schema record using the first matching schema.
    """
    with _recursion_headroom():
        return _dumps_impl(obj, schemas)
