"""BoltView -- random access / zero-copy view over a Bolt document.

Only the header is parsed at construction.  ``get(path)`` walks container
offset tables and decodes only the addressed value; sibling subtrees are
never decoded (map lookup decodes entry *keys* only, and reaching a
schema-record field skips -- does not decode -- preceding present values).
``raw(path)`` returns a zero-copy ``memoryview`` slice of the encoded
value, located via the offset tables.

Path errors use Python conventions: ``IndexError`` for an out-of-range
array index, ``KeyError`` for a missing map key / absent schema field,
``TypeError`` for a path element that does not match the node type (or a
path that continues into a scalar).  Malformed bytes raise ``BoltError``.
Negative array indices work as they do for Python lists.

Validation is deliberately partial, which is the point of random access:
containers on the walked path have their offset tables validated, the
addressed value is fully decoded/validated, and when the addressed value
is not the last sibling its end must match the next sibling's offset.
Unvisited siblings and (for a non-root path) trailing bytes are not
validated.  ``get(())`` / ``raw(())`` do check for trailing bytes.
"""

from __future__ import annotations

from .codec import (
    MAX_DEPTH,
    TAG_ARRAY,
    TAG_MAP,
    TAG_SCHEMA_RECORD,
    _TAG_NAMES,
    BoltError,
    _container_table,
    _decode_map_key,
    _decode_value,
    _parse_header,
    _recursion_headroom,
    _schema_record_header,
    _skip_value,
)

__all__ = ["BoltView"]


class BoltView:
    """Random-access view over Bolt document bytes."""

    def __init__(self, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("BoltView requires bytes, bytearray or memoryview")
        view = memoryview(data)
        if view.format not in (None, "B", "b", "c"):
            view = view.cast("B")
        if not view.c_contiguous:
            # struct.unpack_from needs contiguity; copy only in this case.
            view = memoryview(bytes(view))
        self._data = view
        self._header = _parse_header(view)
        if self._header.root_pos >= len(view):
            raise BoltError("truncated document: no root value")

    @property
    def dictionary(self):
        """Tuple of interned strings, in dictionary-id order."""
        return self._header.dictionary

    @property
    def schemas(self):
        """Tuple of schemas from the registry; each schema is a tuple of
        field names (schema names are not stored on the wire)."""
        return self._header.schemas

    def root_type(self):
        """Type name of the root value: one of 'null', 'bool', 'int',
        'float', 'string', 'bytes', 'array', 'map', 'schema_record'."""
        tag = self._data[self._header.root_pos]
        try:
            return _TAG_NAMES[tag]
        except KeyError:
            raise BoltError(f"unknown tag: 0x{tag:02x}") from None

    def _walk(self, path):
        """Resolve ``path`` to ``(pos, depth, boundary)``.

        ``boundary`` is the offset the addressed value must end at when it
        is known from a parent offset table (non-last sibling), else None.
        """
        if not isinstance(path, (tuple, list)):
            raise TypeError("path must be a tuple or list of int/str elements")
        data = self._data
        header = self._header
        pos = header.root_pos
        depth = 0
        boundary = None
        for element in path:
            if pos >= len(data):
                raise BoltError("truncated value")
            tag = data[pos]
            if tag == TAG_ARRAY:
                if depth >= MAX_DEPTH:
                    raise BoltError(f"nesting deeper than {MAX_DEPTH}")
                if isinstance(element, bool) or not isinstance(element, int):
                    raise TypeError("array path element must be an int index")
                count, base, offsets = _container_table(data, pos + 1)
                index = element + count if element < 0 else element
                if not 0 <= index < count:
                    raise IndexError(f"array index out of range: {element}")
                pos = base + offsets[index]
                boundary = base + offsets[index + 1] if index + 1 < count else None
            elif tag == TAG_MAP:
                if depth >= MAX_DEPTH:
                    raise BoltError(f"nesting deeper than {MAX_DEPTH}")
                if not isinstance(element, str):
                    raise TypeError("map path element must be a str key")
                count, base, offsets = _container_table(data, pos + 1)
                found = None
                for i, offset in enumerate(offsets):
                    key, value_pos = _decode_map_key(data, base + offset, header)
                    entry_boundary = base + offsets[i + 1] if i + 1 < count else None
                    if entry_boundary is not None and value_pos > entry_boundary:
                        raise BoltError("map entry overruns the next entry")
                    if key == element:
                        # Duplicate keys: last occurrence wins, as in loads().
                        found = (value_pos, entry_boundary)
                if found is None:
                    raise KeyError(element)
                pos, boundary = found
            elif tag == TAG_SCHEMA_RECORD:
                if depth >= MAX_DEPTH:
                    raise BoltError(f"nesting deeper than {MAX_DEPTH}")
                if not isinstance(element, str):
                    raise TypeError("schema record path element must be a str field")
                fields, present, values_pos = _schema_record_header(data, pos + 1, header)
                if element not in fields:
                    raise KeyError(element)
                target = fields.index(element)
                if not present[target]:
                    raise KeyError(element)
                cursor = values_pos
                for i, is_present in enumerate(present):
                    if i == target:
                        break
                    if is_present:
                        cursor = _skip_value(data, cursor, header, depth + 1)
                pos, boundary = cursor, None
            elif tag in _TAG_NAMES:
                raise TypeError(f"path continues into a {_TAG_NAMES[tag]} value")
            else:
                raise BoltError(f"unknown tag: 0x{tag:02x}")
            depth += 1
        return pos, depth, boundary

    def get(self, path=(), *, zero_copy=False):
        """Decode and return the value at ``path``.

        With ``zero_copy=True``, bytes values (including nested ones) are
        returned as ``memoryview`` slices of the original document instead
        of copied ``bytes``.
        """
        with _recursion_headroom():
            return self._get(path, zero_copy)

    def _get(self, path, zero_copy):
        pos, depth, boundary = self._walk(path)
        value, end = _decode_value(self._data, pos, self._header, depth, zero_copy)
        if boundary is not None and end != boundary:
            raise BoltError("value does not end where the next sibling begins")
        if not path and end != len(self._data):
            raise BoltError("trailing bytes after root value")
        return value

    def raw(self, path=()):
        """Zero-copy ``memoryview`` of the encoded bytes of the value at
        ``path``.  The slice shares memory with the input document."""
        with _recursion_headroom():
            return self._raw(path)

    def _raw(self, path):
        pos, depth, boundary = self._walk(path)
        end = _skip_value(self._data, pos, self._header, depth)
        if boundary is not None and end != boundary:
            raise BoltError("value does not end where the next sibling begins")
        if not path and end != len(self._data):
            raise BoltError("trailing bytes after root value")
        return self._data[pos:end]
