# Bolt Format Specification

```
Status:        Experimental (version 1)
Category:      Informational
Reference:     Python 3 standard-library implementation (bolt package)
Contract:      CONTRACT.md in this repository is the binding summary;
               this document expands it into a full specification.
```

> **Editorial note (slice B):** the worked-example hex in §12 was
> derived from CONTRACT.md (hand-checked against a throwaway encoder
> written from the contract text, not committed) because the core
> codec slice was being built in parallel. At integration the hex
> MUST be re-verified against the merged implementation and corrected
> if the implementation resolves any §15 ambiguity differently.

## Abstract

Bolt is a binary serialisation format for the JSON-like data model
(null, boolean, integer, float, string, bytes, array, string-keyed
map) with three additions aimed at how data is actually read back:

1. a **string dictionary** in the document header, so repeated strings
   — above all map keys — are stored once and referenced by id;
2. an optional **schema registry**, so homogeneous records can be
   stored as positional values with a presence bitmap instead of
   repeating field names per record, while remaining self-describing
   (the registry travels in the header);
3. **offset tables** on every array and map, so a reader can jump
   directly to an addressed element or entry and decode only that
   subtree, without parsing its siblings.

Bolt is schema-less by default: every value carries an inline type
tag. Schema mode is an encoding choice made by the writer; a reader
needs no out-of-band schema to decode either mode.

Bolt is not a compression format, carries no checksum, and is not
designed for streaming append. §13 compares it honestly with JSON,
MessagePack and CBOR, including where those formats are better.

## 1. Introduction

Most binary formats optimise for compactness and sequential decode.
Bolt additionally optimises for *partial* reads: given a document
already in memory (or memory-mapped), fetching `records[999].email`
should cost proportionally to the path length and the size of the
addressed value, not to the size of the document. The offset tables
that enable this cost 4 bytes per container element/entry, which is
the format's central trade-off and is discussed in §8.3 and §13.

The reference implementation is pure Python (standard library only).
The format is the contribution; no claim is made that the Python
implementation outperforms native libraries for other formats.

## 2. Terminology and conventions

The key words **MUST**, **MUST NOT**, **SHOULD**, **SHOULD NOT** and
**MAY** are to be interpreted as described in RFC 2119.

- **Document**: one complete Bolt byte string: header plus one root
  value.
- **Value**: a tagged, self-delimiting encoded item (§5).
- **Container**: an array (tag `0x08`) or map (tag `0x09`) value.
- **Dictionary**: the header string table (§6). **Interned string**:
  a value (tag `0x06`) referencing a dictionary entry by id.
- **Schema registry**: the header table of record shapes (§7).
  **Schema record**: a value (tag `0x0A`) holding positional field
  values for one registered schema.
- **uvarint**: unsigned LEB128 variable-length integer (§4.1).
- All multi-byte fixed-width integers are **little-endian** unless
  stated otherwise. All lengths and counts are in **bytes** or
  **elements** as stated, never in characters.
- Byte offsets in diagrams are from the start of the document unless
  stated otherwise. Hex is written `0xNN` or as space-separated pairs.

Points where CONTRACT.md is silent are not invented here: they are
collected in §15 as open questions, and the text says
"unspecified" at the relevant place.

## 3. Document layout

```
+--------+---------+-------+----------------+------------------+-----------+
| "BOLT" | version | flags | dictionary     | schema registry  | root value|
| 4 B    | 1 B = 1 | 1 B   | (if flag 0x01) | (if flag 0x02)   |           |
+--------+---------+-------+----------------+------------------+-----------+
```

| Field    | Size    | Contents                                             |
|----------|---------|------------------------------------------------------|
| magic    | 4 bytes | ASCII `B` `O` `L` `T` (`42 4F 4C 54`)               |
| version  | 1 byte  | `0x01` for this specification                        |
| flags    | 1 byte  | bit 0 (`0x01`): dictionary present; bit 1 (`0x02`): schema registry present; all other bits MUST be zero |
| dictionary | variable, optional | §6.1                                       |
| schema registry | variable, optional | §7.1                                  |
| root value | variable | exactly one value (§5); no trailing bytes         |

Rules:

- A decoder MUST reject a document whose magic is not `BOLT`, whose
  version it does not support, or which sets unknown flag bits.
- The dictionary, when present, comes before the schema registry.
  Schema field names (§7.1) may therefore reference dictionary
  entries.
- The root value is the last item in the document. A decoder MUST
  reject trailing bytes after the root value.
- The minimum document is 7 bytes (`BOLT`, version, flags, a one-byte
  root value such as null).

## 4. Primitive encodings

### 4.1 Unsigned varint (uvarint)

Unsigned LEB128: seven payload bits per byte, least-significant group
first, high bit set on every byte except the last.

```
value 300        ->  AC 02          (0x2C | 0x80, 0x02)
value 600        ->  D8 04
value 0          ->  00
value 127        ->  7F
value 128        ->  80 01
value 2^64 - 1   ->  FF FF FF FF FF FF FF FF FF 01   (10 bytes)
```

- Encoders MUST emit the **minimal** form (no leading zero groups;
  equivalently, the final byte MUST NOT be `0x00` unless the value is
  a single `0x00` byte).
- Decoders MUST reject non-minimal varints and varints that overflow
  the value's permitted range (§10). Values below 2^64 take at most
  10 bytes. Longer varints are only meaningful for the
  arbitrary-precision integer payload (§5.2); what bound, if any,
  applies there is an open question (§15).

### 4.2 Zigzag integers

Signed integers are mapped to unsigned values with zigzag encoding,
then written as a uvarint:

```
encode(n) = (n << 1)        if n >= 0
          = ((-n) << 1) - 1 if n <  0
```

(This is `(n << 1) ^ (n >> 63)` generalised to arbitrary precision.)

```
  n     zigzag   varint bytes
  0        0     00
 -1        1     01
  1        2     02
 -2        3     03
 63      126     7E
-64      127     7F
 64      128     80 01
300      600     D8 04
```

Small magnitudes of either sign therefore encode in one byte.

### 4.3 Fixed-width fields

- Floats: 8-byte little-endian IEEE-754 binary64 (§5.3).
- Container offsets: unsigned 32-bit little-endian (§8.1). A single
  container's element region is therefore at most 4 GiB; documents
  needing a larger single container are out of scope for version 1.

## 5. Value encoding

Every value begins with a one-byte tag:

| Tag    | Type          | Payload                                            |
|--------|---------------|----------------------------------------------------|
| `0x00` | null          | —                                                  |
| `0x01` | false         | —                                                  |
| `0x02` | true          | —                                                  |
| `0x03` | int           | zigzag varint (§4.2), arbitrary precision          |
| `0x04` | float64       | 8 bytes little-endian IEEE-754                     |
| `0x05` | string        | uvarint byte length + UTF-8 bytes                  |
| `0x06` | interned str  | uvarint dictionary id                              |
| `0x07` | bytes         | uvarint byte length + raw bytes                    |
| `0x08` | array         | uvarint count + count×u32 LE offsets + elements (§8)|
| `0x09` | map           | uvarint count + count×u32 LE offsets + entries (§8) |
| `0x0A` | schema record | uvarint schema id + presence bitmap + values (§7.2) |

A decoder MUST reject any other tag value. Tags `0x0B`–`0xFF` are
reserved for future versions; they are not extension points in
version 1 and MUST NOT be emitted.

### 5.1 Null and booleans

Tags `0x00`, `0x01`, `0x02` with no payload. (False and true are
separate tags rather than a payload byte, so each costs one byte
total and the tag alone determines the value.)

### 5.2 Integer (`0x03`)

Zigzag varint (§4.2). Arbitrary precision: values outside the 64-bit
range are permitted and simply take more varint bytes (10 bytes cover
the full signed/unsigned 64-bit range). There is no separate
small-int tag; the tag-plus-varint form costs 2 bytes for
−64 ≤ n ≤ 63, which is one byte more than MessagePack/CBOR fixints
(§13).

### 5.3 Float (`0x04`)

IEEE-754 binary64, little-endian, always 8 payload bytes (9 with
tag). There is no float32 or half form in version 1, and integers
that happen to be whole numbers are still encoded with tag `0x03`
when the source value is an integer; the int/float distinction is
preserved. NaN and infinities are representable as their IEEE-754
bit patterns; whether a decoder preserves NaN payloads exactly is
implementation-defined (the Python reference passes through the
platform float).

### 5.4 String (`0x05`) and interned string (`0x06`)

Inline string: uvarint **byte** length followed by that many UTF-8
bytes. Decoders MUST reject invalid UTF-8. There is no NUL
termination; strings may contain U+0000.

Interned string: uvarint dictionary id (§6). Valid only when the
dictionary flag is set, and the id MUST be within the dictionary.
The two tags denote the same logical type; a decoder produces the
same string value for both.

### 5.5 Bytes (`0x07`)

Uvarint byte length plus raw bytes, no interpretation. Distinct from
string: a decoder MUST NOT UTF-8-validate the payload.

### 5.6 Array (`0x08`) and map (`0x09`)

See §8. Elements/entries are full tagged values. Map keys are
strings only (tags `0x05`/`0x06`); a decoder MUST reject a map entry
whose key has any other tag. Duplicate keys are permitted on the
wire; a full decoder keeps the **last** occurrence (JSON-like). How
duplicate keys behave under random access is unspecified (§15).

### 5.7 Schema record (`0x0A`)

See §7.2. Valid only when the schema-registry flag is set.

## 6. String dictionary and interning

### 6.1 Wire layout

```
+-------------------+---------------------------+---------------------------+
| uvarint count     | entry 0                   | entry 1        ...        |
|                   | uvarint len + UTF-8 bytes | uvarint len + UTF-8 bytes |
+-------------------+---------------------------+---------------------------+
```

Entry ids are 0-based in stored order. Entries are stored as raw
length-prefixed UTF-8 (no tag byte). A decoder MUST reject invalid
UTF-8 in an entry.

### 6.2 Interning rules (encoder)

The reference encoder interns a string when:

- it occurs as a **map key**, or
- the same string **value** occurs at least twice in the document.

Interned occurrences are written with tag `0x06`; all other strings
with tag `0x05`. Dictionary ids are assigned in **first-occurrence
order** (document order: depth-first, map key before its value).
A document with no interned strings MAY omit the dictionary entirely
(flag clear).

These are encoder rules, not wire validity rules: a decoder MUST
accept a document that interns a string used once, leaves a
dictionary entry unused, or stores a repeated string inline, as long
as ids are in range. (Whether duplicate dictionary entries are
permitted is unspecified, §15; decoders should not rely on
uniqueness.)

Rationale: map keys repeat across records in the common
array-of-records shape, so interning them unconditionally turns each
key occurrence into a 2-byte (tag + small id) reference. The cost is
the dictionary itself in the header, paid once per document.

## 7. Schema registry and records

### 7.1 Wire layout

```
+-------------------+---------------------------------------------------+
| uvarint count     | schema 0                | schema 1      ...       |
|                   | uvarint field_count     |                         |
|                   | field_count × string value (tag 0x05 or 0x06)     |
+-------------------+---------------------------------------------------+
```

Schema ids are 0-based in stored order. Each field name is a full
string value — inline (`0x05`) or interned (`0x06`) — so field names
can share the dictionary with map keys. Note the schema *name* (e.g.
`"User"` in the Python API) is **not** stored in the document; only
the ordered field names are. A decoder therefore reconstructs plain
maps, not named record types.

### 7.2 Schema record value

```
+--------+----------------+---------------------------+-------------------+
| 0x0A   | uvarint        | presence bitmap           | present values    |
|        | schema id      | ceil(field_count/8) bytes | in field order    |
+--------+----------------+---------------------------+-------------------+
```

- Bit *i* of the bitmap (LSB-first within each byte: field 0 is bit 0
  of byte 0, field 8 is bit 0 of byte 1) set means field *i* is
  present.
- Present values follow in field order, each a full tagged value.
  Absent fields occupy no bytes — this is how sparse/optional fields
  are represented, distinct from a field present with value null.
- A record is valid only when the registry flag is set and the schema
  id is in range. Behaviour for bitmap bits set beyond `field_count`
  is unspecified (§15); encoders MUST NOT set them.
- Schema records have **no offset table**: fields are positional and
  present values are laid out sequentially. Random access to a field
  (§9) scans the present values before it, skipping each by its
  encoded length, rather than jumping via an offset. Records are
  expected to be small enough that this is cheap; the saving versus
  a map is the per-record key references and offset table.

### 7.3 When the encoder emits records (schema mode)

`Schema(name, fields)` in the reference API describes a record shape.
When schemas are passed to the encoder, any map whose key set is a
subset of a schema's fields, with non-empty intersection, is encoded
as a schema record using the **first** matching schema. Maps matching
no schema are encoded as ordinary maps (§8), so schema and
schema-less values mix freely in one document. Decoders reconstruct
maps from the registry in the header; no out-of-band schema is needed
to read, and a reader that does not know the schema still gets the
field names.

## 8. Containers and offset tables

### 8.1 Wire layout

Array:

```
+--------+----------------+-------------------------+----------------------+
| 0x08   | uvarint count  | count × u32 LE offsets  | element 0 | elem 1 … |
+--------+----------------+-------------------------+----------------------+
                              ^                         ^
                              |                         |
                    offsets are relative to ----+       |
                    the byte after the table    +-------+
                    offset 0 = 0 (first element, in a
                    contiguously-encoded container)
```

Map: identical framing with tag `0x09`; offset *i* points at entry
*i*'s **key tag**. An entry is a key value (tag `0x05`/`0x06`)
immediately followed by the value. There is no separate value offset:
the value begins where the key encoding ends.

### 8.2 Offset rules

- Offsets are relative to the byte immediately after the offset
  table (the start of the element/entry region).
- Offsets MUST be **strictly increasing** and MUST point **inside
  the document**. A decoder MUST reject violations. (Strictly
  increasing also implies each element/entry occupies at least one
  byte, which every tagged value does.)
- The reference encoder lays elements out contiguously in order, so
  offset 0 is 0 and each offset is the sum of the encoded lengths
  before it. Whether a decoder must accept gaps between elements,
  a non-zero first offset, or elements whose bytes extend beyond the
  next offset / beyond the container's own extent (while staying
  inside the document) is unspecified (§15). Encoders MUST NOT
  produce such layouts.
- Empty containers have count 0, no offset table, and no element
  region: `08 00` / `09 00`.

### 8.3 Cost

The table costs 4 bytes per element/entry plus the count varint.
For an array of small integers this can exceed the payload
(e.g. `[1, 2, 3]` is 19 bytes of root value, §12.2). For an array of
records it is 4 bytes per record to buy O(1) jump to any record.
This trade is the format's defining choice; §13 states where it
loses.

Because offsets must be known before the table is written, an
encoder must buffer each container's elements (or encode twice).
Bolt is therefore not a streaming-write format in the way
MessagePack/CBOR are.

## 9. Random access

### 9.1 Model

A random-access reader (reference: `BoltView`) parses only the
header (magic, version, flags, dictionary, schema registry) up
front. `get(path)` then walks container offset tables — path elements
are integer indices for arrays and string keys for maps and schema
records — and decodes only the addressed value. Sibling subtrees are
never decoded. `raw(path)` returns the addressed value's encoded
bytes as a zero-copy view (`memoryview` in the reference).

### 9.2 Algorithm

```
resolve(data, header, path):
    pos = offset of root value
    for step in path:
        tag = data[pos]
        if tag == 0x08:                       # array
            require step is an int index
            count, table = read count varint at pos+1, then count u32s
            require 0 <= step < count
            pos = (end of table) + table[step]
        elif tag == 0x09:                     # map
            require step is a string key
            count, table = read count varint at pos+1, then count u32s
            for i in 0 .. count-1:            # keys only; values skipped
                entry = (end of table) + table[i]
                key, value_pos = read string at entry   # 0x05 or 0x06
                if key == step: pos = value_pos; break
            else: key not found (error, §10)
        elif tag == 0x0A:                     # schema record
            require step is a string key
            schema_id, bitmap = read varint + bitmap at pos+1
            fields = registry[schema_id]
            require step in fields and its presence bit set
            pos = first present value
            for each present field before step:
                pos += encoded_length(value at pos)   # skip, don't decode
        else:
            error: path continues into a scalar
    return pos
```

Notes:

- Array steps are O(1) jumps. Map steps scan entry keys via the
  offset table — each probe reads only the key (values are skipped
  by jumping to the next entry offset, never decoded) — so a map
  lookup is O(entries) key comparisons but touches no value bytes.
  There is no hash index in version 1.
- `encoded_length` for skipping a value: scalars from their tag and
  length prefix; containers from their table plus the extent of the
  last element/entry; schema records by summing present values.
  This assumes contiguous layout (§8.2); with gaps permitted the
  extent of a container would be ambiguous, which is one reason
  §15 lists gap handling as an open question.
- `get(())` (empty path) addresses the root. Decoding the addressed
  value is an ordinary §5 decode of that subtree.
- Bytes values decode to `bytes`; with `zero_copy=True` the
  reference may return a `memoryview` instead. `raw(path)` never
  copies.
- A random-access reader SHOULD validate offsets it actually
  follows (bounds, strictly increasing where it relies on it) but is
  not required to validate subtrees it never visits. Full-document
  validation is the job of a full decode.

## 10. Error handling

All malformed input raises `bolt.BoltError` (a subclass of
`ValueError` in the reference). A decoder MUST reject:

- bad magic; unsupported version; unknown flag bits;
- truncated data (any read past the end of the document);
- non-minimal or overflowing varints (§4.1);
- unknown value tags (§5);
- dictionary or schema ids out of range, or an interned-string /
  schema-record tag when the corresponding header section is absent;
- container offsets out of bounds or not strictly increasing (§8.2);
- map keys that are not strings;
- invalid UTF-8 in strings or dictionary entries;
- nesting deeper than **512** levels;
- trailing bytes after the root value.

Decoders must bounds-check every read; no input may cause a hang or
unbounded allocation (§11). The error *type* for a random-access
miss (missing key, index out of range, path into a scalar) is
unspecified in CONTRACT.md (§15); the reference implementation's
choice should be recorded here at integration.

## 11. Security considerations

Bolt documents are untrusted input in any network-facing use. The
format's random-access features make validation discipline matter
more, not less: offsets are pointers, and counts are allocation
hints. A conforming decoder:

- **Bounds-checks every read** against the document length before
  slicing, including header sections, varint continuations, string/
  bytes payloads, bitmaps and offset tables.
- **Checks container counts against remaining bytes before
  allocating**: every element/entry occupies at least one byte and
  every offset-table entry 4 bytes, so a count whose table alone
  exceeds the remaining document is malformed. The same applies to
  dictionary count (each entry ≥ 1 length byte), schema count and
  field counts (each field ≥ 1 tag byte), and string/bytes lengths.
  A count or length field MUST NOT drive an allocation larger than
  the input that declared it.
- **Validates offsets**: strictly increasing, inside the document
  (§8.2). An offset must never be trusted as a length; the value at
  the target is still tag- and bounds-checked when read. Readers
  that skip values by computed extent (§9.2) must check the computed
  extent stays inside the document.
- **Caps nesting depth at 512** (§10) so recursive decoders cannot
  be stack-exhausted by `08 01 00000000 08 01 …` nesting. Note the
  cap must be enforced *before* the host language's own recursion
  limit: implementations with multi-frame-per-level recursion may
  need an explicit depth counter checked on entry (as the reference
  does) rather than relying on catching stack overflow.
- **Rejects non-minimal varints**, so each value has one canonical
  encoding; this avoids malleability where byte equality is used
  for hashing/signing. (Full canonicalisation also depends on
  dictionary assignment and map key order, which are encoder
  choices; Bolt does not claim a deterministic encoding profile in
  version 1, unlike CBOR's deterministic mode.)
- **Validates UTF-8** in strings and dictionary entries, and treats
  dictionary/schema ids as untrusted indices (range-check before
  lookup).
- Provides **no integrity or authenticity**: there is no checksum or
  MAC. Applications needing tamper evidence must wrap the document
  (e.g. sign the byte string) — the canonical-varint rule helps but
  is not a substitute.
- Is **not compression**: repeated structure is deduplicated only
  for strings via the dictionary. Do not feed Bolt output to a
  decompressor expecting bomb protection, and do not assume a small
  document decodes to a small object graph beyond the bounds above
  (a document of N bytes decodes to at most O(N) values, since every
  value occupies at least one byte — but shared dictionary strings
  mean the *expanded* string bytes can exceed N; e.g. one long
  dictionary entry referenced by many interned values. Decoders
  materialising all strings should account for that expansion.)

## 12. Worked examples

Hex below is the complete document. See the editorial note at the
top: derived from CONTRACT.md, to be re-verified against the merged
reference implementation at integration.

### 12.1 Scalars (no dictionary, no registry: flags `0x00`)

```
null        42 4f 4c 54 01 00 00
true        42 4f 4c 54 01 00 02
false       42 4f 4c 54 01 00 01
0           42 4f 4c 54 01 00 03 00          zigzag(0) = 0
-1          42 4f 4c 54 01 00 03 01          zigzag(-1) = 1
63          42 4f 4c 54 01 00 03 7e          zigzag(63) = 126
-64         42 4f 4c 54 01 00 03 7f          zigzag(-64) = 127
300         42 4f 4c 54 01 00 03 d8 04       zigzag(300) = 600 = D8 04
1.5         42 4f 4c 54 01 00 04 00 00 00 00 00 00 f8 3f
"hi"        42 4f 4c 54 01 00 05 02 68 69    used once, not a key: inline
b"\x00\xff" 42 4f 4c 54 01 00 07 02 00 ff
[]          42 4f 4c 54 01 00 08 00
{}          42 4f 4c 54 01 00 09 00
```

### 12.2 Array `[1, 2, 3]`

```
42 4f 4c 54 01 00                      header: BOLT, v1, no dictionary/registry
08                                     array tag
03                                     count = 3
00 00 00 00  02 00 00 00  04 00 00 00  offsets 0, 2, 4 (u32 LE)
03 02  03 04  03 06                    elements: int 1, int 2, int 3
```

Full: `42 4f 4c 54 01 00 08 03 00 00 00 00 02 00 00 00 04 00 00 00 03 02 03 04 03 06`
(25 bytes; JSON `[1,2,3]` is 7 — see §8.3.)

### 12.3 Map `{"a": 1}` (key interned)

```
42 4f 4c 54 01 01     header: BOLT, v1, flags 0x01 (dictionary present)
01                    dictionary count = 1
01 61                 entry 0: length 1, "a"
09                    map tag
01                    count = 1
00 00 00 00           offset[0] = 0
06 00                 key: interned string id 0 ("a")
03 02                 value: int 1
```

Full: `42 4f 4c 54 01 01 01 01 61 09 01 00 00 00 00 06 00 03 02` (18 bytes.)

### 12.4 Repeated string value `["x", "x"]` (value interning)

`"x"` occurs twice, so it is interned even though it is not a key:

```
42 4f 4c 54 01 01 01 01 78              header + dictionary ["x"]
08 02                                   array, count 2
00 00 00 00  02 00 00 00                offsets 0, 2
06 00  06 00                            interned id 0, interned id 0
```

Full: `42 4f 4c 54 01 01 01 01 78 08 02 00 00 00 00 02 00 00 00 06 00 06 00`

### 12.5 Map `{"name": "Ada", "age": 36}`

Keys interned in first-occurrence order (`name` = 0, `age` = 1);
`"Ada"` occurs once and is not a key, so it stays inline:

```
42 4f 4c 54 01 01                       header, dictionary present
02                                      dictionary count = 2
04 6e 61 6d 65                          entry 0: "name"
03 61 67 65                             entry 1: "age"
09 02                                   map, count 2
00 00 00 00  07 00 00 00                offsets 0, 7
06 00  05 03 41 64 61                   entry 0: key id 0, "Ada" (7 bytes)
06 01  03 48                            entry 1: key id 1, int 36 (zigzag 72)
```

Full: `42 4f 4c 54 01 01 02 04 6e 61 6d 65 03 61 67 65 09 02 00 00 00 00 07 00 00 00 06 00 05 03 41 64 61 06 01 03 48`
(37 bytes; compact JSON `{"name":"Ada","age":36}` is 23. The
dictionary pays off when keys repeat, not for a single small object.)

### 12.6 Schema record

Schema `User(id, name)`, value `{"id": 7}` — `name` absent. Field
names shown inline (`0x05`); interning them via the dictionary is
also permitted by §7.1 (see §15):

```
42 4f 4c 54 01 02                       header, flags 0x02 (registry present)
01                                      schema count = 1
02                                      schema 0: field_count = 2
05 02 69 64                             field 0: "id"
05 04 6e 61 6d 65                       field 1: "name"
0a                                      schema record tag
00                                      schema id 0
01                                      presence bitmap: bit 0 set, bit 1 clear
03 0e                                   field "id": int 7 (zigzag 14)
```

Full: `42 4f 4c 54 01 02 01 02 05 02 69 64 05 04 6e 61 6d 65 0a 00 01 03 0e`
(23 bytes for one record; each further `{"id": n}` record in the same
document costs 5 bytes: `0a 00 01 03 <varint>`.)

## 13. Comparison with JSON, MessagePack and CBOR

Design-level comparison only. Measured size/time numbers for this
repository's datasets come from `bench/benchmark.py` (Bolt vs JSON vs
a minimal MessagePack subset) and are recorded with machine/Python
version in `bench/results.json`; they describe these Python
implementations, not the formats in the abstract.

| Aspect | Bolt v1 | JSON | MessagePack | CBOR (RFC 8949) |
|---|---|---|---|---|
| Kind | binary, tagged values | text | binary, tagged values | binary, major types |
| Header | 6 B + optional dictionary/registry | none | none | none |
| Map keys | strings only | strings only | any type | any type |
| Repeated keys | dictionary, 2 B/reference after first | repeated in full | repeated in full | repeated (stringref is an extension) |
| Records | schema registry + positional values + presence bitmap | objects | maps (or arrays by convention) | maps/arrays by convention |
| Random access | offset tables; jump to element, scan map keys | none (full parse) | none (full parse) | none (full parse) |
| Container overhead | 4 B/element offset table | brackets/commas | 1–5 B/container | 1–9 B/container, indefinite lengths allowed |
| Small int | 2 B (tag + varint) | 1+ chars | 1 B fixint | 1 B |
| Float | float64 only, 9 B | decimal text | float32/64 | half/float32/float64 |
| Bytes type | yes | no (base64 by convention) | bin type | byte string |
| Arbitrary-precision int | yes (varint) | implementation-defined | no (64-bit) | bignum via tags |
| Streaming write | no (offsets need buffering) | yes | yes | yes (incl. indefinite) |
| Streaming/partial read | yes, by design (§9) | no | no | no |
| Extensibility | reserved tags, version byte | n/a | ext types + timestamp | tag registry (IANA) |
| Deterministic encoding | not claimed (§11) | not standardised | smallest-int convention | deterministic mode defined |

Honest summary:

- **Where Bolt's design helps**: array-of-records documents read
  partially or repeatedly (offset tables + interned keys), and
  homogeneous records where schema mode removes per-record keys
  while staying self-describing.
- **Where it loses**: small documents (6-byte header, dictionary,
  4 B/element offsets — §12.2, §12.5), arrays of scalars (offset
  table dwarfs payload), streaming producers, and anywhere a mature
  ecosystem matters — MessagePack and CBOR have implementations,
  tooling and (for CBOR) an IETF standard and tag registry that Bolt
  does not.
- **Versus JSON**: Bolt is binary and typed (bytes, int/float
  distinction, arbitrary-precision ints) and supports partial
  reads; JSON is human-readable, universally supported, and smaller
  for tiny documents. Neither has comments or a schema language
  built in.
- No claim is made that Bolt is generally smaller or faster than
  MessagePack/CBOR. For a single small object it is typically
  larger; the benchmark datasets exist to measure the shapes where
  the trade differs, not to declare a winner.

## 14. Versioning

- The version byte is `0x01`. A decoder MUST reject versions it does
  not support rather than guessing.
- Unknown flag bits MUST be rejected (§3), so future header sections
  cannot be silently misread by version-1 readers — a document using
  them needs a version bump (or a flag bit that version-1 readers
  reject, which is the same protection).
- Reserved tags `0x0B`–`0xFF` MUST be rejected by version-1
  decoders. Assigning one is a format change requiring a version
  bump unless it is purely additive in a way old readers can safely
  reject — which rejection already guarantees.
- Within version 1, encoder choices (interning beyond the §6.2
  minimum, schema matching, map key order) may vary between
  implementations; decoders MUST accept any layout satisfying
  §§3–8. Byte-identical output across implementations is therefore
  not guaranteed, except where test vectors pin a specific encoder's
  choices.

## 15. Open questions (contract ambiguities)

Found while writing this specification from CONTRACT.md; each needs
a decision recorded here and, where behaviour is observable, a test
vector. Until decided, implementations should not rely on either
reading.

1. **Schema field-name interning.** §7.1 permits field names as
   `0x05` or `0x06`, but §6.2's interning rule mentions map keys and
   repeated values only. Does the reference encoder intern field
   names (they repeat if several schemas share a field, or a field
   name also occurs as a map key)? §12.6 assumes inline.
2. **Dictionary edge cases.** Empty dictionary with flag set
   (count 0)? Duplicate entries? Unused entries are accepted per
   §6.2's encoder/decoder split, but the contract does not say so
   explicitly.
3. **Offset-table slack.** Gaps between elements, non-zero first
   offset, element extents overlapping the next element or running
   past the container's end while staying inside the document
   (§8.2). This also determines whether container extent (§9.2
   skipping, `raw(path)`) is well-defined for such documents.
4. **Presence bitmap spare bits.** Bits beyond `field_count` set:
   reject, or ignore (§7.2)?
5. **Duplicate map keys under random access.** Full decode keeps
   the last (§5.6); does `get` return the first or last match?
6. **Random-access error types.** Missing key / index out of range /
   path into a scalar / absent schema field: `BoltError`, or
   `KeyError`/`IndexError`/`TypeError` (§10)?
7. **Arbitrary-precision varint bound.** §4.1 caps values < 2^64 at
   10 bytes and §5.2 allows longer, but no maximum length or
   "overflowing" definition is given for huge integers — a decoder
   needs *some* bound to avoid unbounded work on a megabyte-long
   varint (§11).
8. **`root_type()` vocabulary.** The API exposes it; the contract
   does not enumerate the return values (tag names? Python types?).
9. **Schema matching details.** Empty map (empty intersection is
   excluded, so `{}` never becomes a record — confirm), nested maps
   matching schemas, and whether schemas with duplicate field names
   are rejected at construction.
10. **Float edge cases.** NaN payload preservation, and whether
    `-0.0` round-trips distinctly (it does at the byte level).
