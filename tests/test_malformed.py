import random
import struct
import unittest

from bolt import BoltError, BoltView, dumps, loads

HEADER = b"BOLT\x01\x00"


def doc(body, flags=0):
    return b"BOLT\x01" + bytes([flags]) + body


def container(tag, payloads, offsets=None):
    if offsets is None:
        offsets, position = [], 0
        for payload in payloads:
            offsets.append(position)
            position += len(payload)
    table = b"".join(struct.pack("<I", o) for o in offsets)
    return bytes([tag, len(payloads)]) + table + b"".join(payloads)


class TestMalformed(unittest.TestCase):
    def assertMalformed(self, data):
        with self.assertRaises(BoltError, msg=data.hex()):
            loads(data)

    def test_bolt_error_is_value_error(self):
        self.assertTrue(issubclass(BoltError, ValueError))

    def test_bad_magic_version_flags(self):
        for data in [b"", b"BOL", b"BOLT", b"BOLT\x01", b"XXXX\x01\x00\x00",
                     b"bolt\x01\x00\x00", b"BOLT\x00\x00\x00", b"BOLT\x02\x00\x00",
                     b"BOLT\x01\x04\x00", b"BOLT\x01\x80\x00", b"BOLT\x01\xff\x00"]:
            self.assertMalformed(data)

    def test_truncated(self):
        cases = [
            HEADER,                                   # no root value
            HEADER + b"\x03\x80",                     # unterminated varint
            HEADER + b"\x04\x00\x00\x00",             # short float64
            HEADER + b"\x05\x05ab",                   # short string
            HEADER + b"\x05",                         # missing string length
            HEADER + b"\x07\x03\x01",                 # short bytes
            HEADER + b"\x08\x02\x00\x00\x00",         # short offset table
            HEADER + b"\x08",                         # missing count
            doc(b"\x01\x05ab", flags=0x01),           # truncated dictionary entry
            doc(b"\x02\x01a", flags=0x01),            # dictionary count > entries
            # schema registry present, record bitmap missing
            doc(b"\x01\x01\x05\x01x" + b"\x0a\x00", flags=0x02),
            # schema registry truncated mid-field
            doc(b"\x01\x01\x05\x03x", flags=0x02),
        ]
        for data in cases:
            self.assertMalformed(data)

    def test_non_minimal_varints(self):
        cases = [
            HEADER + b"\x03\x80\x00",                 # int payload
            HEADER + b"\x05\x80\x00",                 # string length
            HEADER + b"\x08\x80\x00",                 # container count
            doc(b"\x80\x00\x00", flags=0x01),         # dictionary count
            doc(b"\x01\x01a\x06\x80\x00", flags=0x01),  # interned id
        ]
        for data in cases:
            self.assertMalformed(data)

    def test_overflowing_varints(self):
        cases = [
            # string length: 10th varint byte carries more than bit 63
            HEADER + b"\x05" + b"\xff" * 9 + b"\x02",
            # string length: varint continues past 10 bytes
            HEADER + b"\x05" + b"\x80" * 10 + b"\x01",
            # container count overflowing 64 bits
            HEADER + b"\x08" + b"\xff" * 9 + b"\x7f",
        ]
        for data in cases:
            self.assertMalformed(data)

    def test_unknown_tag(self):
        for tag in [0x0B, 0x10, 0x7F, 0xFF]:
            self.assertMalformed(HEADER + bytes([tag]))
        self.assertMalformed(HEADER + container(0x08, [b"\x00", b"\x0b"]))

    def test_dictionary_id_out_of_range(self):
        self.assertMalformed(HEADER + b"\x06\x00")  # no dictionary at all
        self.assertMalformed(doc(b"\x01\x01a\x06\x01", flags=0x01))
        # interned id out of range inside the schema registry
        self.assertMalformed(doc(b"\x01\x01a\x01\x01\x06\x05\x00", flags=0x03))

    def test_schema_id_out_of_range_and_missing_registry(self):
        self.assertMalformed(HEADER + b"\x0a\x00\x00")  # no registry flag
        # registry with one schema ["x"], record claims schema id 1
        self.assertMalformed(doc(b"\x01\x01\x05\x01x\x0a\x01\x00", flags=0x02))
        # registry flag set but zero schemas, record claims id 0
        self.assertMalformed(doc(b"\x00\x0a\x00", flags=0x02))

    def test_container_offsets(self):
        int1, int2 = b"\x03\x02", b"\x03\x04"
        cases = [
            HEADER + container(0x08, [int1], offsets=[100]),   # out of bounds
            HEADER + container(0x08, [int1], offsets=[2]),     # == end of doc
            HEADER + container(0x08, [int1, int2], offsets=[0, 0]),  # not increasing
            HEADER + container(0x08, [int1, int2], offsets=[2, 1]),  # decreasing
            HEADER + container(0x08, [int1], offsets=[1]) + b"\x00",  # first != 0 (gap)
            # gap between elements: offsets say element 2 starts at 3
            HEADER + b"\x08\x02" + struct.pack("<II", 0, 3) + int1 + b"\x00" + int2,
            # overlap: element 2 starts inside element 1
            HEADER + b"\x08\x02" + struct.pack("<II", 0, 1) + int1 + int2,
            # map entry gap
            doc(b"\x01\x01a" + b"\x09\x02" + struct.pack("<II", 0, 5)
                + b"\x06\x00\x03\x02\x00\x00" + b"\x06\x00\x03\x04", flags=0x01),
        ]
        for data in cases:
            self.assertMalformed(data)

    def test_invalid_utf8(self):
        cases = [
            HEADER + b"\x05\x01\xff",
            HEADER + b"\x05\x02\xc3\x28",               # bad continuation
            HEADER + b"\x05\x03\xed\xa0\x80",           # surrogate half
            doc(b"\x01\x01\xff\x00", flags=0x01),       # in dictionary
            doc(b"\x01\x01\x05\x01\xff\x00", flags=0x02),  # in schema field name
            # in a map key
            HEADER + container(0x09, [b"\x05\x01\xff\x00"]),
        ]
        for data in cases:
            self.assertMalformed(data)

    def test_depth_limit(self):
        def nested(depth):
            body = b"\x00"
            for _ in range(depth):
                body = b"\x08\x01\x00\x00\x00\x00" + body
            return HEADER + body

        value = loads(nested(512))
        for _ in range(512):
            value = value[0]
        self.assertIsNone(value)
        self.assertMalformed(nested(513))
        self.assertMalformed(nested(5000))

    def test_trailing_bytes(self):
        self.assertMalformed(dumps(1) + b"\x00")
        self.assertMalformed(dumps([1, 2]) + b"junk")
        self.assertMalformed(HEADER + b"\x00\x00")

    def test_count_vs_remaining_guards(self):
        # Huge counts in tiny documents must be rejected immediately,
        # without trying to allocate for them.
        huge = b"\x80\x80\x80\x80\x10"  # uvarint 2**32
        cases = [
            HEADER + b"\x08" + huge,                    # array count
            HEADER + b"\x09" + huge,                    # map count
            doc(huge, flags=0x01),                      # dictionary count
            doc(huge, flags=0x02),                      # schema count
            doc(b"\x01" + huge, flags=0x02),            # schema field count
            HEADER + b"\x05" + b"\xff" * 9 + b"\x01",   # string length 2**64-1
            HEADER + b"\x07" + b"\xff" * 9 + b"\x01",   # bytes length 2**64-1
            HEADER + b"\x08\xff\xff\x03",               # array count 65535, no table
        ]
        for data in cases:
            self.assertMalformed(data)

    def test_map_key_must_be_string(self):
        for key in [b"\x03\x02", b"\x00", b"\x07\x01a", b"\x08\x00"]:
            self.assertMalformed(HEADER + container(0x09, [key + b"\x00"]))

    def test_schema_registry_and_bitmap_rules(self):
        registry = b"\x01\x01\x05\x01x"  # one schema, fields ["x"]
        cases = [
            # padding bits set in presence bitmap (field absent)
            doc(registry + b"\x0a\x00\xfe", flags=0x02),
            # padding bits set (field present, value follows)
            doc(registry + b"\x0a\x00\x03\x00", flags=0x02),
            # duplicate field names in one schema
            doc(b"\x01\x02\x05\x01x\x05\x01x\x00", flags=0x02),
            # field name is not a string tag
            doc(b"\x01\x01\x03\x02\x00", flags=0x02),
        ]
        for data in cases:
            self.assertMalformed(data)

    def test_duplicate_map_keys_last_wins(self):
        # Documented behaviour, not an error.
        data = doc(b"\x01\x01a" + container(0x09, [b"\x06\x00\x03\x02",
                                                   b"\x06\x00\x03\x04"]),
                   flags=0x01)
        self.assertEqual(loads(data), {"a": 2})
        self.assertEqual(BoltView(data).get(("a",)), 2)

    def test_view_rejects_bad_header(self):
        for data in [b"", b"XXXX\x01\x00\x00", b"BOLT\x09\x00\x00",
                     b"BOLT\x01\x04\x00", HEADER]:
            with self.assertRaises(BoltError):
                BoltView(data)

    def test_mutation_fuzz_never_crashes(self):
        # Seeded mutations/truncations of a valid document: loads must
        # either succeed or raise BoltError -- never anything else, and
        # never hang or allocate unboundedly.
        rng = random.Random(0xB017)
        original = dumps({"users": [{"id": 1, "name": "Ada", "tags": ["x", "y"]}],
                          "blob": b"\x01\x02", "n": 123456})
        for _ in range(3000):
            data = bytearray(original)
            for _ in range(rng.randrange(1, 4)):
                if data:
                    data[rng.randrange(len(data))] = rng.randrange(256)
            if rng.random() < 0.3 and data:
                data = data[:rng.randrange(len(data))]
            try:
                loads(bytes(data))
            except BoltError:
                pass


if __name__ == "__main__":
    unittest.main()
