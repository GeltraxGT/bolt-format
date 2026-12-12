# Bolt Format

A zero-copy binary serialisation format: schema-less with inline type tags,
optional schema mode, varint/zigzag integers, a string-interning dictionary,
and **random access into nested data without parsing the whole document**.

Crazy Concepts "Future Stack" — small working examples of production
theories: what if the wire format itself were redesigned for how data is
actually read back? Most reads touch one field of one record; Bolt's
container offset tables let a reader jump straight to it.

**Live byte visualiser:** https://geltraxgt.github.io/bolt-format/
**Specification:** [SPEC.md](SPEC.md) (RFC-style, worked examples verified
byte-for-byte against the implementation)
**Contract:** [CONTRACT.md](CONTRACT.md)

![Byte visualiser](docs/screenshots/visualiser.png)
![Encoding different objects](docs/screenshots/visualiser.gif)

## Design

```
+--------+---------+-------+----------------+------------------+-----------+
| "BOLT" | version | flags | dictionary     | schema registry  | root value|
| 4 B    | 1 B = 1 | 1 B   | (if flag 0x01) | (if flag 0x02)   |           |
+--------+---------+-------+----------------+------------------+-----------+
```

- **Inline type tags** (null/bool/int/float/string/interned/bytes/array/
  map/schema-record) — schema-less by default, like JSON/MessagePack.
- **Zigzag varints** for integers, arbitrary precision.
- **String interning**: map keys and repeated string values are stored once
  in a header dictionary and referenced by id. This is where Bolt pulls
  away from MessagePack on record-shaped data (see benchmark).
- **Offset tables**: every array/map stores u32 offsets to its elements, so
  `BoltView.get(("users", 999, "name"))` walks offsets and decodes only the
  addressed value. `view.raw(path)` returns a zero-copy `memoryview` slice.
- **Optional schema mode**: pass `Schema` definitions and matching dicts
  encode as compact records (presence bitmap + values, no keys on the wire);
  the registry travels in the header, so readers need nothing out-of-band.
- **Strict decoder**: malformed input (bad magic, non-minimal varints,
  out-of-bounds offsets, trailing bytes, depth > 512, …) always raises
  `BoltError`, with allocation guards on container counts.

```python
import bolt

data = bolt.dumps({"users": [{"id": 1, "name": "Ada"}, {"id": 2, "name": "Grace"}]})
bolt.loads(data)                                   # full decode
bolt.BoltView(data).get(("users", 1, "name"))      # 'Grace', siblings untouched
bolt.BoltView(data).raw(("users", 0))              # memoryview, zero-copy

user = bolt.Schema("User", ["id", "name", "email"])
data = bolt.dumps({"id": 7, "name": "Ada"}, schemas=[user])  # schema record
```

A JavaScript encoder/decoder in [`web/bolt.js`](web/bolt.js) mirrors the
format and reproduces the Python test vectors
([`tests/vectors.json`](tests/vectors.json)) byte-identically.

## Benchmark (honest)

Pure-Python Bolt and msgpack-min vs CPython's C-accelerated JSON.
Machine: Linux x86_64, CPython 3.12.3. Reproduce with
`python3 -m bench.benchmark` (writes `bench/results.json`).
`msgpack_min` is a minimal MessagePack-compatible subset written for this
comparison, not the native library.

| Dataset | Format | Size (bytes) | Encode (median) | Decode (median) | Random access, last field (median) |
|---|---|---:|---:|---:|---:|
| small_object | bolt | 169 | 37.9 µs | 27.6 µs | 35.3 µs |
| small_object | json | 136 | 8.5 µs | 3.8 µs | 3.9 µs |
| small_object | msgpack_min | 107 | 10.2 µs | 13.3 µs | 13.4 µs |
| records_1000 | bolt | 108,049 | 122.80 ms | 115.17 ms | **456.0 µs** |
| records_1000 | json | 137,592 | 3.97 ms | 2.49 ms | 9.51 ms |
| records_1000 | msgpack_min | 107,399 | 72.37 ms | 82.41 ms | 63.12 ms |
| nested_config | bolt | 2,318 | 815.1 µs | 860.7 µs | 159.1 µs |
| nested_config | json | 2,871 | 38.6 µs | 32.0 µs | 32.2 µs |
| nested_config | msgpack_min | 2,159 | 195.5 µs | 290.9 µs | 441.6 µs |
| repeated_key_strings | bolt | 39,321 | 14.50 ms | 13.43 ms | **221.2 µs** |
| repeated_key_strings | json | 119,856 | 1.14 ms | 798.7 µs | 801.2 µs |
| repeated_key_strings | msgpack_min | 105,358 | 10.33 ms | 18.31 ms | 6.98 ms |

Reading it straight:

- **Random access is the win**: reading the last record's field from a
  1000-record document takes 456 µs with Bolt vs 9.51 ms for JSON
  (full parse) — and the gap grows with document size, because Bolt's cost
  tracks path length, not document size.
- **Interning wins on repeated keys**: 39 KB vs 105 KB (msgpack-min) and
  120 KB (JSON) on the string-heavy dataset.
- **Bolt loses on small documents**: header + dictionary + offset tables
  make a small object 169 B vs msgpack's 107 B. Offset tables cost 4 B per
  element — scalar arrays pay for random access they may never use.
- **Python reference speed is not competitive** with C JSON for full
  encode/decode, and no claim is made against native MessagePack. The
  format is the contribution; a native implementation is future work.

## Honest limits

- Reference implementation only (Python stdlib + JS mirror); no native code,
  no streaming API, documents are whole-in-memory.
- Offset tables trade size for access: +4 B/element in every container.
- Map lookup by key is a scan of entry keys (offsets make entries skippable,
  but there is no key index); array access is O(1) per level.
- No integrity/authentication — Bolt is an encoding, not a secure container.
- Experimental v1: format may change; version byte exists for that reason.

## What it could become

- Native implementations (Rust/Go) where random access + zero-copy really
  pay off, and mmap-backed views over files larger than RAM.
- Optional per-container offset tables (only above a size threshold) to win
  back small-document size.
- A key index for large maps; schema evolution rules; compression layer
  negotiation in the header flags.
- Bolt as the payload format for the other Future Stack experiments
  (gateway messages, agent event logs).

## Development

```sh
python3 -m unittest discover -s tests -v   # 88 tests
python3 -m bench.benchmark                 # benchmark table + results.json
```

MIT licence. Crazy Concepts "Future Stack" — GeltraxGT.
