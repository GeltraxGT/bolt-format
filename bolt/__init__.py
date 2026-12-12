"""Bolt Format — zero-copy binary serialisation (reference implementation).

Public API (see CONTRACT.md):

- ``dumps(obj, *, schemas=None) -> bytes``
- ``loads(data) -> object`` (bytes / bytearray / memoryview)
- ``BoltView(data)`` with ``.get(path=(), *, zero_copy=False)``,
  ``.raw(path=())``, ``.root_type()``, ``.dictionary``, ``.schemas``
- ``Schema(name, fields)``
- ``BoltError`` (subclass of ``ValueError``)

Supported Python types: None, bool, int (arbitrary precision), float,
str, bytes, list/tuple (encoded as array, decoded as list), dict with
str keys.
"""

from .codec import BoltError, Schema, dumps, loads
from .view import BoltView

__version__ = "0.1.0"

__all__ = ["BoltError", "BoltView", "Schema", "dumps", "loads", "__version__"]
