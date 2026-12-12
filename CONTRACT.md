# Bolt Format — binding contract

Crazy Concepts "Future Stack". GeltraxGT only. Python stdlib reference
implementation. The format is the contribution; Python speed is not claimed
to beat native libraries. Honest benchmarks only.

## The format (v1)

A Bolt document is a byte string:

```
+--------+---------+-------+----------------+------------------+-----------+
| "BOLT" | version | flags | dictionary     | schema registry  | root value|
| 4 B    | 1 B = 1 | 1 B   | (if flag 0x01) | (if flag 0x02)   |           |
+--------+---------+-------+----------------+------------------+-----------+
```

- flags bit 0 (0x01): string dictionary present.
- flags bit 1 (0x02): schema registry present.
- Dictionary: `uvarint count`, then per entry `uvarint byte_len` + UTF-8 bytes.
  Entry ids are 0-based in stored order.
- Schema registry: `uvarint count`, then per schema `uvarint field_count`,
  then per field a string value (tag 0x05 or 0x06) naming the field.
  Schema ids are 0-based in stored order.

### Value encoding (schema-less mode, inline type tags)

| Tag  | Type          | Payload                                            |
|------|---------------|----------------------------------------------------|
| 0x00 | null          | —                                                  |
| 0x01 | false         | —                                                  |
| 0x02 | true          | —                                                  |
| 0x03 | int           | zigzag varint (arbitrary precision, ≤ 10 bytes for 64-bit range; longer allowed) |
| 0x04 | float64       | 8 bytes little-endian IEEE-754                     |
| 0x05 | string        | uvarint byte_len + UTF-8 bytes                     |
| 0x06 | interned str  | uvarint dictionary id                              |
| 0x07 | bytes         | uvarint byte_len + raw bytes                       |
| 0x08 | array         | uvarint count + count×u32 LE offsets + elements    |
| 0x09 | map           | uvarint count + count×u32 LE offsets + entries     |
| 0x0A | schema record | uvarint schema id + presence bitmap + values        |

- Varints are unsigned LEB128, max 10 bytes for values < 2^64; encoders MUST
  emit minimal form; decoders MUST reject non-minimal or overflowing varints.
- Zigzag: `encode(n) = (n << 1) ^ (n >> 63)` generalised to arbitrary
  precision as `(n << 1) if n >= 0 else ((-n << 1) - 1)`.
- Container offsets are relative to the byte immediately after the offset
  table. Array offset i points at element i's tag. Map offset i points at
  entry i's key tag; an entry is key value (string or interned tag) followed
  by the value. Offsets MUST be strictly increasing and inside the document.
- Schema record: presence bitmap is `ceil(field_count/8)` bytes, bit i
  (LSB-first within each byte) set means field i is present; present values
  follow in field order. Only valid when the schema registry flag is set.
- Map keys are strings only (tags 0x05/0x06). Duplicate keys: decoder keeps
  the last occurrence (documented, JSON-like).

### String interning

The encoder interns a string when it occurs as a map key, or when the same
string value occurs at least twice in the document. Interned occurrences use
tag 0x06. First-occurrence order defines dictionary ids. A document with no
interned strings MAY omit the dictionary (flag clear).

### Schema mode

`Schema(name, fields)` describes a record shape. When the caller passes
schemas to `dumps`, any dict whose key set is a subset of a schema's fields
(and non-empty intersection) is encoded as a schema record using the first
matching schema. Decoders reconstruct dicts from the registry in the header —
no out-of-band schema needed to read.

### Random access / zero-copy view

`BoltView(data)` parses only the header. `view.get(path)` walks container
offset tables (path elements are int indices for arrays, str keys for maps
and schema records) and decodes only the addressed value; sibling subtrees
are never decoded. `view.raw(path)` returns a `memoryview` slice of the
encoded value bytes (zero-copy). Bytes values decode to `bytes`; via
`view.get` they may be returned as `memoryview` if `zero_copy=True`.

### Errors

All malformed input raises `bolt.BoltError` (subclass of ValueError):
bad magic, unsupported version, unknown flag bits, truncated data,
non-minimal/overflowing varint, unknown tag, dictionary/schema id out of
range, container offset out of bounds or non-increasing, invalid UTF-8,
nesting deeper than 512, trailing bytes after the root value.
Decoders must bounds-check every read; no input may cause a hang or
unbounded allocation (container count is checked against remaining bytes).

## Public API (bolt/__init__.py)

- `dumps(obj, *, schemas=None) -> bytes`
- `loads(data) -> object`  (accepts bytes / bytearray / memoryview)
- `BoltView(data)` with `.get(path=(), *, zero_copy=False)`, `.raw(path=())`,
  `.root_type()`, `.dictionary`, `.schemas`
- `Schema(name, fields)`
- `BoltError`
- Supported Python types: None, bool, int, float, str, bytes, list/tuple
  (encoded as array, decoded as list), dict with str keys.

## Slices

- **A (core)**: `bolt/codec.py`, `bolt/view.py`, `bolt/__init__.py`,
  `tests/test_codec.py`, `tests/test_view.py`, `tests/test_malformed.py`.
  Round-trip fuzz (seeded), random access correctness, malformed rejection,
  schema mode, interning, test vectors exported to `tests/vectors.json`
  (name, JSON value, hex) for cross-language parity.
- **B (spec + bench)**: `SPEC.md` (RFC-style: abstract, terminology, byte
  layout diagrams, encoding rules, random-access algorithm, security
  considerations, worked examples with real hex from the implementation),
  `bench/msgpack_min.py` (minimal MessagePack-compatible encoder/decoder
  subset, labelled as such), `bench/benchmark.py` (datasets: small object,
  1000-record array, nested config, repeated-key string-heavy; metrics:
  size, encode/decode median time, random-access time for last record field;
  Bolt vs JSON vs msgpack-min; writes `bench/results.json` + prints table),
  `tests/test_bench.py` (msgpack round-trip + known vectors, benchmark smoke).
- **C (web)**: `web/index.html`, `web/bolt.js` (JS encoder/decoder mirroring
  this contract, parity with tests/vectors.json), `web/style.css` — byte-level
  visualiser: JSON input → Bolt bytes hex with colour-coded regions
  (header/dictionary/tags/payload/offsets), JSON comparison size, random
  access demo readout. No external resources. Loading state, error state.
  `tests/test_web_contract.py` (files exist, no external URLs, vectors file
  referenced).

## Verification bar

- `python3 -m unittest discover -s tests -v` green on Python 3.10 + 3.12 (CI).
- Benchmark numbers in README come from an actual run of bench/benchmark.py
  on the recording machine, labelled with machine/Python version.
- Demo page verified in headless Chromium, zero page errors, JS encoder
  output byte-identical to Python for the shipped vectors.
- Fresh clone tests green; live Pages 200.
