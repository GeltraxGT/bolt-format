"""Tests for the benchmark slice: msgpack_min and benchmark datasets.

These tests must pass *without* the ``bolt`` package present (the core
codec slice may not have landed yet): everything bolt-dependent is
guarded with ``skipUnless`` on a successful import.
"""

import math
import unittest

from bench import benchmark, msgpack_min

try:
    import bolt
    # The scaffold package may exist before the core codec lands, so
    # availability means the contract API is actually present.
    BOLT_AVAILABLE = all(hasattr(bolt, name) for name in ("dumps", "loads", "BoltView"))
except ImportError:
    BOLT_AVAILABLE = False


class MsgpackKnownVectorsTest(unittest.TestCase):
    """Byte-exact vectors from the MessagePack specification formats."""

    VECTORS = [
        (None, "c0"),
        (False, "c2"),
        (True, "c3"),
        (0, "00"),
        (1, "01"),
        (127, "7f"),                    # largest positive fixint
        (128, "cc80"),                  # uint 8
        (255, "ccff"),
        (256, "cd0100"),                # uint 16
        (65535, "cdffff"),
        (65536, "ce00010000"),          # uint 32
        (2**32 - 1, "ceffffffff"),
        (2**32, "cf0000000100000000"),  # uint 64
        (2**64 - 1, "cfffffffffffffffff"),
        (-1, "ff"),                     # negative fixint
        (-32, "e0"),                    # smallest negative fixint
        (-33, "d0df"),                  # int 8
        (-128, "d080"),
        (-129, "d1ff7f"),               # int 16
        (-32768, "d18000"),
        (-32769, "d2ffff7fff"),         # int 32
        (-(2**31), "d280000000"),
        (-(2**31) - 1, "d3ffffffff7fffffff"),  # int 64
        (-(2**63), "d38000000000000000"),
        (1.5, "cb3ff8000000000000"),    # float 64
        (0.0, "cb0000000000000000"),
        ("", "a0"),                     # fixstr
        ("a", "a161"),
        ("hello", "a568656c6c6f"),
        ("é", "a2c3a9"),                # 2-byte UTF-8 in fixstr
        (b"", "c400"),                  # bin 8
        (b"\x00\xff", "c40200ff"),
        ([], "90"),                     # fixarray
        ([1, 2], "920102"),
        ([1, [2, 3]], "9201920203"),
        ({}, "80"),                     # fixmap
        ({"a": 1}, "81a16101"),
        ({"a": [1, None, True]}, "81a1619301c0c3"),
    ]

    def test_encode_vectors(self):
        for value, hex_bytes in self.VECTORS:
            with self.subTest(value=value):
                self.assertEqual(msgpack_min.dumps(value).hex(), hex_bytes)

    def test_decode_vectors(self):
        for value, hex_bytes in self.VECTORS:
            with self.subTest(hex=hex_bytes):
                self.assertEqual(msgpack_min.loads(bytes.fromhex(hex_bytes)), value)

    def test_long_formats(self):
        # str 8 / str 16 boundaries (length counts UTF-8 bytes).
        self.assertEqual(msgpack_min.dumps("x" * 31)[:1], b"\xbf")
        self.assertEqual(msgpack_min.dumps("x" * 32)[:2], b"\xd9\x20")
        self.assertEqual(msgpack_min.dumps("x" * 255)[:2], b"\xd9\xff")
        self.assertEqual(msgpack_min.dumps("x" * 256)[:3], b"\xda\x01\x00")
        # bin 16, array 16, map 16 markers.
        self.assertEqual(msgpack_min.dumps(b"\x00" * 256)[:3], b"\xc5\x01\x00")
        self.assertEqual(msgpack_min.dumps([0] * 16)[:3], b"\xdc\x00\x10")
        self.assertEqual(
            msgpack_min.dumps({f"k{i}": i for i in range(16)})[:3], b"\xde\x00\x10"
        )

    def test_float32_decode(self):
        # float 32 (0xca) is accepted on decode even though the encoder
        # always emits float 64.
        self.assertEqual(msgpack_min.loads(bytes.fromhex("ca3fc00000")), 1.5)


class MsgpackRoundTripTest(unittest.TestCase):
    def test_round_trips(self):
        values = [
            None, True, False, 0, -1, 2**63, -(2**63), 3.25, -0.0,
            "", "héllo wörld ✓", "x" * 1000, b"", b"\x00" * 300,
            [], [1, "two", 3.0, None, [True], {"k": b"v"}],
            {}, {"nested": {"deep": [{"a": 1}, {"b": [2, 3]}]}},
            list(range(100)),
            {f"key-{i}": i for i in range(50)},
        ]
        for value in values:
            with self.subTest(value=repr(value)[:40]):
                self.assertEqual(msgpack_min.loads(msgpack_min.dumps(value)), value)

    def test_tuple_decodes_as_list(self):
        self.assertEqual(msgpack_min.loads(msgpack_min.dumps((1, 2))), [1, 2])

    def test_bytes_like_input(self):
        data = msgpack_min.dumps({"a": 1})
        self.assertEqual(msgpack_min.loads(bytearray(data)), {"a": 1})
        self.assertEqual(msgpack_min.loads(memoryview(data)), {"a": 1})

    def test_nan_and_inf_round_trip(self):
        for value in (math.inf, -math.inf):
            self.assertEqual(msgpack_min.loads(msgpack_min.dumps(value)), value)
        self.assertTrue(math.isnan(msgpack_min.loads(msgpack_min.dumps(math.nan))))


class MsgpackErrorTest(unittest.TestCase):
    def test_rejects_malformed(self):
        bad = [
            b"",                    # empty
            b"\xc1",                # never-used marker
            b"\x92\x01",            # truncated array
            b"\xa5hel",             # truncated str
            b"\x81\xa1a",           # truncated map value
            b"\x01\x02",            # trailing bytes
            b"\xc4\x05\x00",        # truncated bin
            b"\xa1\xff",            # invalid UTF-8 in str
            b"\xd4\x00\x00",        # fixext: outside the subset
            b"\xc7\x00\x00",        # ext 8: outside the subset
            b"\xdc\xff\xff",        # array count beyond remaining bytes
        ]
        for data in bad:
            with self.subTest(data=data.hex()):
                with self.assertRaises(msgpack_min.MsgpackError):
                    msgpack_min.loads(data)

    def test_encode_rejects_out_of_range_int(self):
        for value in (2**64, -(2**63) - 1):
            with self.assertRaises(OverflowError):
                msgpack_min.dumps(value)

    def test_encode_rejects_non_string_keys_and_types(self):
        with self.assertRaises(msgpack_min.MsgpackError):
            msgpack_min.dumps({1: "one"})
        with self.assertRaises(msgpack_min.MsgpackError):
            msgpack_min.dumps(object())

    def test_depth_limit(self):
        deep = current = []
        for _ in range(msgpack_min.MAX_DEPTH + 10):
            child = []
            current.append(child)
            current = child
        with self.assertRaises(msgpack_min.MsgpackError):
            msgpack_min.dumps(deep)
        with self.assertRaises(msgpack_min.MsgpackError):
            msgpack_min.loads(b"\x91" * (msgpack_min.MAX_DEPTH + 10) + b"\xc0")


class BenchmarkDatasetsTest(unittest.TestCase):
    def test_datasets_are_deterministic(self):
        self.assertEqual(benchmark.build_datasets(), benchmark.build_datasets())

    def test_dataset_shapes(self):
        datasets = benchmark.build_datasets()
        self.assertEqual(
            set(datasets),
            {"small_object", "records_1000", "nested_config", "repeated_key_strings"},
        )
        small, small_path = datasets["small_object"]
        self.assertIsInstance(small, dict)
        self.assertEqual(small_path, ("email",))

        records, records_path = datasets["records_1000"]
        self.assertEqual(len(records), 1000)
        self.assertEqual(records_path, (999, "email"))
        self.assertTrue(all(isinstance(r, dict) for r in records))
        self.assertEqual(records[999]["id"], 999)

        config, config_path = datasets["nested_config"]
        self.assertIn("services", config)
        value = config
        for step in config_path:
            value = value[step]
        self.assertIsInstance(value, str)

        repeated, repeated_path = datasets["repeated_key_strings"]
        self.assertEqual(len(repeated), 500)
        self.assertEqual(repeated_path, (499, "department_name"))
        # The point of this dataset: identical long keys in every record.
        key_sets = {tuple(sorted(r)) for r in repeated}
        self.assertEqual(len(key_sets), 1)

    def test_datasets_encode_with_baselines(self):
        # JSON and msgpack-min must handle every dataset even when bolt
        # is absent, so the benchmark harness itself is exercised.
        import json

        for name, (value, path) in benchmark.build_datasets().items():
            with self.subTest(dataset=name):
                self.assertEqual(json.loads(json.dumps(value)), value)
                self.assertEqual(msgpack_min.loads(msgpack_min.dumps(value)), value)
                expected = value
                for step in path:
                    expected = expected[step]
                self.assertIsNotNone(expected)


@unittest.skipUnless(BOLT_AVAILABLE, "bolt package not present (core slice not merged)")
class BenchmarkWithBoltTest(unittest.TestCase):
    def test_benchmark_smoke(self):
        results = benchmark.run_benchmark(
            iterations={name: 2 for name in benchmark.build_datasets()}
        )
        self.assertIn("python_version", results)
        self.assertIn("machine", results)
        for name, entry in results["datasets"].items():
            with self.subTest(dataset=name):
                self.assertEqual(set(entry["formats"]), {"bolt", "json", "msgpack_min"})
                for metrics in entry["formats"].values():
                    self.assertGreater(metrics["size_bytes"], 0)
                    self.assertGreaterEqual(metrics["encode_median_s"], 0)
                    self.assertGreaterEqual(metrics["decode_median_s"], 0)
                    self.assertGreaterEqual(metrics["random_access_median_s"], 0)
        table = benchmark.format_markdown_table(results)
        self.assertIn("| Dataset | Format |", table)
        self.assertIn("records_1000", table)


@unittest.skipIf(BOLT_AVAILABLE, "bolt is present; missing-bolt message not applicable")
class BenchmarkWithoutBoltTest(unittest.TestCase):
    def test_clear_import_failure_message(self):
        with self.assertRaises(RuntimeError) as ctx:
            benchmark.run_benchmark()
        self.assertIn("bolt", str(ctx.exception))
        self.assertIn("BoltView", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
