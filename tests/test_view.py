import unittest

import bolt
from bolt import BoltError, BoltView, Schema, dumps, loads

HEADER = b"BOLT\x01\x00"


def wrap_raw(view, raw):
    """Re-wrap a raw slice as a standalone document, carrying the
    dictionary over so interned strings inside it still resolve."""
    dictionary = view.dictionary
    if not dictionary:
        return HEADER + bytes(raw)
    header = bytearray(b"BOLT\x01\x01")
    header.append(len(dictionary))  # small counts only, in these tests
    for entry in dictionary:
        encoded = entry.encode("utf-8")
        header.append(len(encoded))
        header += encoded
    return bytes(header) + bytes(raw)


class TestViewBasics(unittest.TestCase):
    def setUp(self):
        self.value = {
            "users": [
                {"id": 1, "name": "Ada", "roles": ["admin", "dev"]},
                {"id": 2, "name": "Bo", "roles": []},
            ],
            "meta": {"count": 2, "blob": b"\x01\x02\x03"},
        }
        self.data = dumps(self.value)
        self.view = BoltView(self.data)

    def test_get_root_and_deep_paths(self):
        self.assertEqual(self.view.get(), self.value)
        self.assertEqual(self.view.get(("users", 0, "name")), "Ada")
        self.assertEqual(self.view.get(("users", 1, "roles")), [])
        self.assertEqual(self.view.get(("users", 0, "roles", 1)), "dev")
        self.assertEqual(self.view.get(("meta", "count")), 2)
        self.assertEqual(self.view.get(("meta", "blob")), b"\x01\x02\x03")
        self.assertEqual(type(self.view.get(("meta", "blob"))), bytes)

    def test_negative_index(self):
        self.assertEqual(self.view.get(("users", -1, "id")), 2)
        self.assertEqual(BoltView(dumps([10, 20, 30])).get((-1,)), 30)

    def test_list_path_accepted(self):
        self.assertEqual(self.view.get(["meta", "count"]), 2)

    def test_root_type(self):
        cases = [(None, "null"), (True, "bool"), (False, "bool"), (3, "int"),
                 (1.5, "float"), ("s", "string"), (b"b", "bytes"),
                 ([], "array"), ({}, "map")]
        for value, name in cases:
            with self.subTest(name=name):
                self.assertEqual(BoltView(dumps(value)).root_type(), name)
        schema_data = dumps({"id": 1}, schemas=[Schema("U", ["id"])])
        self.assertEqual(BoltView(schema_data).root_type(), "schema_record")

    def test_dictionary_and_schemas_properties(self):
        self.assertIn("users", self.view.dictionary)
        self.assertEqual(self.view.schemas, ())
        schema_view = BoltView(dumps({"id": 1}, schemas=[Schema("U", ["id", "name"])]))
        self.assertEqual(schema_view.schemas, (("id", "name"),))
        self.assertEqual(schema_view.dictionary, ())

    def test_path_errors(self):
        with self.assertRaises(IndexError):
            self.view.get(("users", 5))
        with self.assertRaises(IndexError):
            self.view.get(("users", -3))
        with self.assertRaises(KeyError):
            self.view.get(("missing",))
        with self.assertRaises(KeyError):
            self.view.get(("users", 0, "missing"))
        with self.assertRaises(TypeError):
            self.view.get(("users", "name"))
        with self.assertRaises(TypeError):
            self.view.get((0,))
        with self.assertRaises(TypeError):
            self.view.get(("meta", "count", 0))  # into a scalar
        with self.assertRaises(TypeError):
            self.view.get("users")  # path must be a tuple/list
        with self.assertRaises(TypeError):
            self.view.get(("users", True))  # bool is not an index


class TestViewSchemaRecords(unittest.TestCase):
    def setUp(self):
        schemas = [Schema("User", ["id", "name", "active", "score"])]
        self.value = [{"id": 1, "name": "Ada", "active": True},
                      {"id": 2, "score": 9.5}]
        self.view = BoltView(dumps(self.value, schemas=schemas))

    def test_get_schema_fields(self):
        self.assertEqual(self.view.get((0, "name")), "Ada")
        self.assertEqual(self.view.get((0, "active")), True)
        self.assertEqual(self.view.get((1, "score")), 9.5)
        self.assertEqual(self.view.get((1,)), {"id": 2, "score": 9.5})

    def test_absent_and_unknown_fields(self):
        with self.assertRaises(KeyError):
            self.view.get((1, "name"))  # in schema, not present
        with self.assertRaises(KeyError):
            self.view.get((0, "nope"))  # not in schema


class TestViewRawAndZeroCopy(unittest.TestCase):
    def setUp(self):
        self.value = {"users": [{"id": 1, "name": "Ada"}, {"id": 2, "name": "Bo"}],
                      "blob": b"\xaa\xbb"}
        self.data = dumps(self.value)
        self.view = BoltView(self.data)

    def test_raw_root_is_whole_document_body(self):
        raw = self.view.raw()
        self.assertIsInstance(raw, memoryview)
        self.assertEqual(loads(wrap_raw(self.view, raw)), self.value)

    def test_raw_slices_redecode(self):
        for path, expected in [(("users",), self.value["users"]),
                               (("users", 0), self.value["users"][0]),
                               (("users", 1, "name"), "Bo"),
                               (("users", 0, "id"), 1),
                               (("blob",), b"\xaa\xbb")]:
            with self.subTest(path=path):
                raw = self.view.raw(path)
                self.assertEqual(loads(wrap_raw(self.view, raw)), expected)
                self.assertEqual(self.view.get(path), expected)

    def test_raw_is_zero_copy(self):
        backing = bytearray(dumps([111, 222]))
        view = BoltView(backing)
        raw = view.raw((0,))
        self.assertIs(raw.obj, backing)
        # Mutating the backing store is visible through the slice.
        # Layout: 6 header + tag/count/offset-table (10) = element at 16.
        before = bytes(raw)
        backing[17] ^= 0x02
        self.assertNotEqual(bytes(raw), before)

    def test_zero_copy_bytes(self):
        value = self.view.get(("blob",), zero_copy=True)
        self.assertIsInstance(value, memoryview)
        self.assertEqual(bytes(value), b"\xaa\xbb")
        self.assertIs(value.obj, self.data)
        nested = self.view.get((), zero_copy=True)
        self.assertIsInstance(nested["blob"], memoryview)
        plain = self.view.get(("blob",))
        self.assertEqual(type(plain), bytes)

    def test_view_accepts_bytearray_and_memoryview(self):
        self.assertEqual(BoltView(bytearray(self.data)).get(("blob",)), b"\xaa\xbb")
        self.assertEqual(BoltView(memoryview(self.data)).get(("blob",)), b"\xaa\xbb")
        padded = b"".join(bytes([b, 0]) for b in self.data)
        strided = memoryview(padded)[::2]
        self.assertEqual(BoltView(strided).get(("blob",)), b"\xaa\xbb")
        with self.assertRaises(TypeError):
            BoltView("nope")


class TestViewPartialValidation(unittest.TestCase):
    """Random access must not decode siblings: a corrupt sibling does not
    block reading a good value, while loads() rejects the document."""

    def test_corrupt_array_sibling_not_decoded(self):
        # [1, <unknown tag 0xFF>] built by hand.
        data = HEADER + b"\x08\x02\x00\x00\x00\x00\x02\x00\x00\x00\x03\x02\xff"
        self.assertEqual(BoltView(data).get((0,)), 1)
        self.assertEqual(bytes(BoltView(data).raw((0,))), b"\x03\x02")
        with self.assertRaises(BoltError):
            loads(data)
        with self.assertRaises(BoltError):
            BoltView(data).get((1,))

    def test_corrupt_map_sibling_value_not_decoded(self):
        # {"a": 1, "b": <unknown tag>} with dictionary ["a", "b"].
        data = (b"BOLT\x01\x01\x02\x01a\x01b"
                b"\x09\x02\x00\x00\x00\x00\x04\x00\x00\x00"
                b"\x06\x00\x03\x02"      # "a": 1
                b"\x06\x01\xff")          # "b": <corrupt>
        self.assertEqual(BoltView(data).get(("a",)), 1)
        with self.assertRaises(BoltError):
            loads(data)

    def test_trailing_bytes_checked_at_root_only(self):
        data = dumps([1, 2]) + b"\x00"
        view = BoltView(data)  # construction parses only the header
        self.assertEqual(view.get((1,)), 2)
        with self.assertRaises(BoltError):
            view.get()
        with self.assertRaises(BoltError):
            view.raw()

    def test_unknown_root_tag(self):
        view = BoltView(HEADER + b"\xff")
        with self.assertRaises(BoltError):
            view.root_type()
        with self.assertRaises(BoltError):
            view.get()


if __name__ == "__main__":
    unittest.main()
