import json
import math
import os
import random
import struct
import unittest

import bolt
from bolt import BoltError, Schema, dumps, loads

HEADER = b"BOLT\x01\x00"


def deep_equal(a, b):
    """Equality that treats NaN == NaN and distinguishes bool from int."""
    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) and math.isnan(b):
            return True
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(deep_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(deep_equal(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


class TestScalars(unittest.TestCase):
    def test_hand_computed_vectors(self):
        # Expected bytes computed by hand from CONTRACT.md, not via dumps().
        cases = [
            (None, HEADER + b"\x00"),
            (False, HEADER + b"\x01"),
            (True, HEADER + b"\x02"),
            (0, HEADER + b"\x03\x00"),
            (-1, HEADER + b"\x03\x01"),
            (1, HEADER + b"\x03\x02"),
            (63, HEADER + b"\x03\x7e"),
            (64, HEADER + b"\x03\x80\x01"),
            (-64, HEADER + b"\x03\x7f"),
            (-65, HEADER + b"\x03\x81\x01"),
            (1.0, HEADER + b"\x04\x00\x00\x00\x00\x00\x00\xf0\x3f"),
            ("hi", HEADER + b"\x05\x02hi"),
            ("", HEADER + b"\x05\x00"),
            (b"\x00\xff", HEADER + b"\x07\x02\x00\xff"),
            (b"", HEADER + b"\x07\x00"),
            ([], HEADER + b"\x08\x00"),
            ({}, HEADER + b"\x09\x00"),
            ([1, 2], HEADER + b"\x08\x02\x00\x00\x00\x00\x02\x00\x00\x00\x03\x02\x03\x04"),
            # {"a": 1}: dictionary flag, dictionary ["a"], map with interned key
            ({"a": 1}, b"BOLT\x01\x01\x01\x01a\x09\x01\x00\x00\x00\x00\x06\x00\x03\x02"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(dumps(value), expected)
                self.assertTrue(deep_equal(loads(expected), value))

    def test_bool_is_not_int(self):
        self.assertIs(loads(dumps(True)), True)
        self.assertIs(loads(dumps(1)), 1)
        self.assertEqual(type(loads(dumps(1))), int)

    def test_big_ints(self):
        for value in [2**63 - 1, -(2**63), 2**64, 2**200, -(2**200),
                      10**100, -(10**100) - 1, 2**50000, -(2**50000)]:
            with self.subTest(value=value):
                self.assertEqual(loads(dumps(value)), value)

    def test_floats_including_specials(self):
        # Choice: raw IEEE-754 binary64, so inf/-inf/NaN/-0.0 round-trip
        # bit-exactly. NaN is checked with isnan + bit pattern, not ==.
        for value in [0.0, -0.0, 3.141592653589793, -1.5e300, 5e-324,
                      float("inf"), float("-inf")]:
            with self.subTest(value=value):
                result = loads(dumps(value))
                self.assertEqual(struct.pack("<d", result), struct.pack("<d", value))
        result = loads(dumps(float("nan")))
        self.assertTrue(math.isnan(result))
        self.assertEqual(struct.pack("<d", result), struct.pack("<d", float("nan")))

    def test_unicode(self):
        for value in ["héllo", "🌍🚀", "é", "مرحبا", "日本語テスト",
                      "\x00\x01\x1f", "a" * 1000]:
            with self.subTest(value=value[:20]):
                self.assertEqual(loads(dumps(value)), value)
                self.assertEqual(loads(dumps({value: value})), {value: value})

    def test_bytes_and_bytearray(self):
        for value in [b"", b"\x00" * 100, bytes(range(256))]:
            self.assertEqual(loads(dumps(value)), value)
        self.assertEqual(loads(dumps(bytearray(b"abc"))), b"abc")
        self.assertEqual(type(loads(dumps(bytearray(b"abc")))), bytes)

    def test_tuple_decodes_as_list(self):
        self.assertEqual(loads(dumps((1, "a", (2,)))), [1, "a", [2]])

    def test_empty_containers_nested(self):
        value = {"a": [], "b": {}, "c": [[]], "d": [{}], "e": ""}
        self.assertEqual(loads(dumps(value)), value)

    def test_loads_input_types(self):
        data = dumps({"x": [1, 2]})
        self.assertEqual(loads(bytearray(data)), {"x": [1, 2]})
        self.assertEqual(loads(memoryview(data)), {"x": [1, 2]})
        with self.assertRaises(TypeError):
            loads("not bytes")

    def test_depth_limit(self):
        value = 1
        for _ in range(512):
            value = [value]
        self.assertEqual(loads(dumps(value)), value)
        with self.assertRaises(BoltError):
            dumps([value])


class TestFuzz(unittest.TestCase):
    def test_seeded_round_trip_fuzz(self):
        rng = random.Random(20261212)
        string_pool = ["", "a", "name", "héllo 🌍", "x" * 50, "status",
                       "active", "日本語", "name", "status"]

        def gen(depth):
            choices = ["none", "bool", "int", "bigint", "float", "str", "bytes"]
            if depth < 6:
                choices += ["list", "dict", "list", "dict"]
            kind = rng.choice(choices)
            if kind == "none":
                return None
            if kind == "bool":
                return rng.choice([True, False])
            if kind == "int":
                return rng.randint(-10**6, 10**6)
            if kind == "bigint":
                return rng.randint(-(2**130), 2**130)
            if kind == "float":
                return rng.choice([rng.uniform(-1e9, 1e9), float("inf"),
                                   float("-inf"), float("nan"), -0.0])
            if kind == "str":
                return rng.choice(string_pool)
            if kind == "bytes":
                return bytes(rng.randrange(256) for _ in range(rng.randrange(20)))
            if kind == "list":
                return [gen(depth + 1) for _ in range(rng.randrange(6))]
            return {
                rng.choice(string_pool) + str(i): gen(depth + 1)
                for i in range(rng.randrange(5))
            }

        for i in range(400):
            value = gen(0)
            with self.subTest(i=i):
                self.assertTrue(deep_equal(loads(dumps(value)), value))


class TestInterning(unittest.TestCase):
    def test_map_keys_interned_and_dictionary_order(self):
        data = dumps({"beta": 1, "alpha": {"beta": 2, "gamma": 3}})
        self.assertEqual(data[5] & 0x01, 0x01)
        self.assertEqual(bolt.BoltView(data).dictionary, ("beta", "alpha", "gamma"))

    def test_repeated_string_values_interned_single_not(self):
        repeated = dumps(["hello world", "hello world"])
        self.assertEqual(bolt.BoltView(repeated).dictionary, ("hello world",))
        single = dumps(["hello world"])
        self.assertEqual(single[5] & 0x01, 0)
        self.assertEqual(bolt.BoltView(single).dictionary, ())

    def test_key_and_value_share_dictionary_entry(self):
        data = dumps({"status": "status"})
        self.assertEqual(bolt.BoltView(data).dictionary, ("status",))
        self.assertEqual(loads(data), {"status": "status"})

    def test_interning_shrinks_repeated_key_payload(self):
        keys = ["customer_identifier", "account_status", "billing_address_line"]
        repeated = [{k: i for k in keys} for i in range(200)]
        unique = [{f"{k}_{i}": i for k in keys} for i in range(200)]
        repeated_size = len(dumps(repeated))
        # Same shape but un-internable keys, and JSON, are both far larger.
        self.assertLess(repeated_size, len(dumps(unique)) // 2)
        self.assertLess(repeated_size, len(json.dumps(repeated)) // 2)
        self.assertEqual(loads(dumps(repeated)), repeated)

    def test_repeated_string_values_shrink(self):
        value = ["a fairly long repeated string value"] * 100
        # Interned: one dictionary copy + 2 bytes per occurrence (+ the
        # 4-byte-per-element offset table), vs the full string each time.
        self.assertLess(len(dumps(value)), len(json.dumps(value)) // 4)
        self.assertEqual(loads(dumps(value)), value)


class TestSchemaMode(unittest.TestCase):
    def setUp(self):
        self.schemas = [Schema("User", ["id", "name", "active"]),
                        Schema("Point", ["x", "y"])]

    def test_schema_round_trip_without_out_of_band_schema(self):
        value = [{"id": 1, "name": "Ada", "active": True},
                 {"id": 2, "name": "Bo"},
                 {"x": 1.5, "y": -2.5},
                 {"unrelated": [1, 2]},
                 {}]
        data = dumps(value, schemas=self.schemas)
        self.assertEqual(data[5] & 0x02, 0x02)
        self.assertEqual(loads(data), value)
        view = bolt.BoltView(data)
        self.assertEqual(view.schemas, (("id", "name", "active"), ("x", "y")))

    def test_first_matching_schema_wins(self):
        schemas = [Schema("A", ["id", "name"]), Schema("B", ["id", "name", "extra"])]
        data = dumps({"id": 1}, schemas=schemas)
        # Root is a schema record for schema id 0.
        view = bolt.BoltView(data)
        self.assertEqual(view.root_type(), "schema_record")
        self.assertEqual(loads(data), {"id": 1})

    def test_subset_and_empty_dict_rules(self):
        # Non-empty subset -> record; empty dict -> map; superset -> map.
        self.assertEqual(bolt.BoltView(dumps({"id": 1}, schemas=self.schemas)).root_type(),
                         "schema_record")
        self.assertEqual(bolt.BoltView(dumps({}, schemas=self.schemas)).root_type(), "map")
        self.assertEqual(
            bolt.BoltView(dumps({"id": 1, "nope": 2}, schemas=self.schemas)).root_type(),
            "map")

    def test_schema_values_in_field_order(self):
        data = dumps({"active": False, "id": 7}, schemas=self.schemas)
        self.assertEqual(list(loads(data)), ["id", "active"])

    def test_wide_schema_bitmap(self):
        fields = [f"f{i}" for i in range(20)]
        value = {"f0": 0, "f7": 7, "f8": 8, "f19": 19}
        data = dumps(value, schemas=[Schema("Wide", fields)])
        self.assertEqual(loads(data), value)

    def test_schemas_passed_but_unused_still_registered(self):
        data = dumps([1, 2], schemas=self.schemas)
        self.assertEqual(data[5] & 0x02, 0x02)
        self.assertEqual(loads(data), [1, 2])

    def test_no_schemas_no_registry_flag(self):
        self.assertEqual(dumps({"id": 1})[5] & 0x02, 0)
        self.assertEqual(dumps({"id": 1}, schemas=[])[5] & 0x02, 0)

    def test_schema_validation(self):
        with self.assertRaises(ValueError):
            Schema("Bad", [])
        with self.assertRaises(ValueError):
            Schema("Bad", ["a", "a"])
        with self.assertRaises(TypeError):
            Schema("Bad", "abc")
        with self.assertRaises(TypeError):
            Schema("Bad", [1])
        with self.assertRaises(TypeError):
            dumps({}, schemas=[{"name": "x"}])
        with self.assertRaises(TypeError):
            dumps({}, schemas=Schema("User", ["id"]))


class TestEncodeErrors(unittest.TestCase):
    def test_unsupported_types(self):
        for value in [{1, 2}, object(), 1 + 2j]:
            with self.assertRaises(TypeError):
                dumps(value)
        with self.assertRaises(TypeError):
            dumps({1: "int key"})
        with self.assertRaises(TypeError):
            dumps({None: "none key"})

    def test_cycle_rejected_but_shared_reference_ok(self):
        cyclic = []
        cyclic.append(cyclic)
        with self.assertRaises(BoltError):
            dumps(cyclic)
        shared = {"x": 1}
        self.assertEqual(loads(dumps([shared, shared])), [{"x": 1}, {"x": 1}])

    def test_lone_surrogate_rejected(self):
        with self.assertRaises(BoltError):
            dumps("\ud800")


class TestVectors(unittest.TestCase):
    def test_vectors_file(self):
        path = os.path.join(os.path.dirname(__file__), "vectors.json")
        with open(path, encoding="utf-8") as handle:
            vectors = json.load(handle)
        self.assertIsInstance(vectors, list)
        names = {v["name"] for v in vectors}
        for required in ["null", "false", "true", "int", "float", "string",
                         "interned_string", "bytes", "array", "map",
                         "schema_record", "nested", "interned_map_keys"]:
            self.assertIn(required, names)
        for vector in vectors:
            with self.subTest(name=vector["name"]):
                value = vector["value"]
                if isinstance(value, dict) and set(value) == {"$bytes_hex"}:
                    value = bytes.fromhex(value["$bytes_hex"])
                schemas = None
                if "schemas" in vector:
                    schemas = [Schema(f"schema{i}", fields)
                               for i, fields in enumerate(vector["schemas"])]
                # Decoder parity and canonical-encoder parity (JS slice).
                self.assertTrue(deep_equal(loads(bytes.fromhex(vector["hex"])), value))
                self.assertEqual(dumps(value, schemas=schemas).hex(), vector["hex"])


if __name__ == "__main__":
    unittest.main()
