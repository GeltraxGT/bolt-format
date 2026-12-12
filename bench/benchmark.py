"""Bolt vs JSON vs MessagePack-min benchmark.

Run from the repository root::

    python3 -m bench.benchmark            # or: python3 bench/benchmark.py

Prints a Markdown table and writes ``bench/results.json`` recording the
machine, Python version, dataset shapes, iteration counts and medians,
so numbers quoted elsewhere can be traced to an actual run.

Datasets (all deterministic; pseudo-random fields use a seeded RNG):

- ``small_object``       one small user object.
- ``records_1000``       an array of 1000 user-record dicts.
- ``nested_config``      a deeply nested configuration document.
- ``repeated_key_strings``
                         500 records sharing the same long keys and many
                         repeated string values (interning-friendly).

Metrics per format (Bolt, JSON, msgpack-min):

- encoded size in bytes,
- encode time (median of N runs),
- decode time (median of N runs),
- random-access time: fetch one field of the *last* record/section
  (``BoltView.get(path)`` vs ``json.loads(...)`` + indexing vs
  ``msgpack_min.loads(...)`` + indexing; median of N runs).  For JSON
  and MessagePack there is no random access, so the whole document is
  decoded on every access -- that asymmetry is exactly what the metric
  is meant to show, and it is labelled as such in the output.

Honesty notes: Bolt and msgpack-min here are pure-Python reference
implementations and JSON uses CPython's C accelerator, so timings say
more about these implementations than about the formats.  Sizes are a
property of the formats (plus encoder choices such as interning).
No superiority claim is made from these numbers alone.

Import behaviour: this module imports cleanly *without* the ``bolt``
package present (dataset builders and helpers stay usable in tests);
:func:`run_benchmark` / the CLI fail with a clear message if ``bolt``
cannot be imported, since Bolt is one of the formats being measured.
"""

from __future__ import annotations

import json
import platform
import random
import statistics
import sys
import time
from pathlib import Path

# Allow `python3 bench/benchmark.py` from the repo root as well as
# `python3 -m bench.benchmark`.
if __package__ in (None, ""):  # pragma: no cover - exercised via CLI
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from bench import msgpack_min
else:
    from . import msgpack_min

__all__ = [
    "build_datasets",
    "build_small_object",
    "build_records_1000",
    "build_nested_config",
    "build_repeated_key_strings",
    "run_benchmark",
    "format_markdown_table",
    "main",
    "SEED",
]

#: Fixed seed: every run benchmarks byte-identical datasets.
SEED = 20261212

RESULTS_PATH = Path(__file__).resolve().parent / "results.json"


# --------------------------------------------------------------------------
# Datasets (deterministic)
# --------------------------------------------------------------------------

_FIRST_NAMES = [
    "Ada", "Alan", "Amara", "Ben", "Cleo", "Dev", "Elin", "Farah",
    "Gopal", "Hana", "Iker", "Jaya", "Kofi", "Lena", "Mateo", "Nina",
    "Omar", "Priya", "Ruth", "Sven", "Tara", "Umar", "Vera", "Wren",
]
_LAST_NAMES = [
    "Sharma", "Okafor", "Lindqvist", "Garcia", "Kim", "Novak", "Haddad",
    "Iyer", "Mensah", "Tanaka", "Novikova", "Ali", "Berg", "Costa",
    "Dubey", "Eze", "Fischer", "Gill", "Hossain", "Ivanov",
]
_CITIES = [
    "Pune", "Lagos", "Oslo", "Madrid", "Seoul", "Prague", "Beirut",
    "Chennai", "Accra", "Kyoto", "Warsaw", "Karachi", "Bergen",
    "Lisbon", "Jaipur", "Enugu", "Berlin", "Ludhiana", "Dhaka", "Sofia",
]
_ROLES = ["admin", "editor", "viewer", "billing", "support"]


def _user_record(rng: random.Random, index: int) -> dict:
    first = rng.choice(_FIRST_NAMES)
    last = rng.choice(_LAST_NAMES)
    return {
        "id": index,
        "name": f"{first} {last}",
        "email": f"{first.lower()}.{last.lower()}{index}@example.com",
        "age": rng.randint(18, 80),
        "city": rng.choice(_CITIES),
        "role": rng.choice(_ROLES),
        "active": rng.random() < 0.85,
        "score": round(rng.uniform(0.0, 100.0), 3),
    }


def build_small_object() -> dict:
    """One small user object."""
    return _user_record(random.Random(SEED), 1)


def build_records_1000() -> list:
    """An array of 1000 user-record dicts (shared keys, mixed values)."""
    rng = random.Random(SEED + 1)
    return [_user_record(rng, i) for i in range(1000)]


def build_nested_config() -> dict:
    """A deeply nested, config-shaped document."""
    rng = random.Random(SEED + 2)
    services = {}
    for name in ("api", "worker", "scheduler", "gateway", "billing", "search"):
        services[name] = {
            "replicas": rng.randint(1, 8),
            "image": f"registry.example.com/{name}:1.{rng.randint(0, 9)}.{rng.randint(0, 20)}",
            "resources": {
                "cpu": rng.choice(["250m", "500m", "1", "2"]),
                "memory": rng.choice(["256Mi", "512Mi", "1Gi", "2Gi"]),
                "limits": {"cpu": "2", "memory": "4Gi"},
            },
            "env": {
                "LOG_LEVEL": rng.choice(["debug", "info", "warn"]),
                "FEATURE_FLAGS": ["search-v2", "new-checkout", "beta-reports"],
                "TIMEOUT_SECONDS": rng.choice([5, 10, 30, 60]),
            },
            "health": {
                "path": "/healthz",
                "interval_seconds": 10,
                "retries": 3,
                "checks": [
                    {"name": "db", "ok": True},
                    {"name": "cache", "ok": True},
                    {"name": "queue", "ok": rng.random() < 0.9},
                ],
            },
        }
    return {
        "version": 3,
        "environment": "production",
        "region": "ap-south-1",
        "services": services,
        "database": {
            "primary": {"host": "db-1.internal", "port": 5432, "pool": {"min": 2, "max": 20}},
            "replicas": [
                {"host": "db-2.internal", "port": 5432, "read_only": True},
                {"host": "db-3.internal", "port": 5432, "read_only": True},
            ],
            "backups": {"enabled": True, "schedule": "0 2 * * *", "retention_days": 30},
        },
        "logging": {"level": "info", "format": "json", "sinks": ["stdout", "file"]},
    }


def build_repeated_key_strings() -> list:
    """500 records with long repeated keys and repeated string values."""
    rng = random.Random(SEED + 3)
    statuses = ["pending_review", "approved", "rejected", "needs_information"]
    departments = ["engineering", "operations", "finance", "people_team"]
    return [
        {
            "employee_identifier": f"EMP-{i:05d}",
            "department_name": rng.choice(departments),
            "employment_status": rng.choice(statuses),
            "office_location_name": rng.choice(_CITIES),
            "manager_display_name": f"{rng.choice(_FIRST_NAMES)} {rng.choice(_LAST_NAMES)}",
            "cost_centre_code": rng.choice(["CC-100", "CC-200", "CC-300"]),
            "review_cycle_label": "2026-annual-review",
        }
        for i in range(500)
    ]


def build_datasets() -> dict:
    """Return ``{name: (value, access_path)}`` for every dataset.

    ``access_path`` addresses one field of the last record/section and
    is used for the random-access metric: a tuple of ``int`` array
    indices and ``str`` map keys, as accepted by ``BoltView.get``.
    """
    records = build_records_1000()
    repeated = build_repeated_key_strings()
    return {
        "small_object": (build_small_object(), ("email",)),
        "records_1000": (records, (len(records) - 1, "email")),
        "nested_config": (
            build_nested_config(),
            ("services", "search", "health", "checks", 2, "name"),
        ),
        "repeated_key_strings": (
            repeated,
            (len(repeated) - 1, "department_name"),
        ),
    }


# Iteration counts per dataset: enough runs for a stable median without
# making the 1000-record pure-Python codecs dominate the wall clock.
_DEFAULT_ITERATIONS = {
    "small_object": 500,
    "records_1000": 30,
    "nested_config": 200,
    "repeated_key_strings": 30,
}


# --------------------------------------------------------------------------
# Timing helpers
# --------------------------------------------------------------------------

def _median_seconds(fn, iterations: int) -> float:
    """Median wall time of *iterations* individual calls to ``fn()``."""
    samples = []
    for _ in range(iterations):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return statistics.median(samples)


def _index_path(value, path):
    for step in path:
        value = value[step]
    return value


# --------------------------------------------------------------------------
# Benchmark
# --------------------------------------------------------------------------

def _import_bolt():
    try:
        import bolt
    except ImportError as exc:
        raise RuntimeError(
            "benchmark requires the `bolt` package (dumps/loads/BoltView), "
            "which could not be imported. Run from the repository root "
            "after the core codec slice has landed. "
            f"Original import error: {exc}"
        ) from exc
    missing = [name for name in ("dumps", "loads", "BoltView") if not hasattr(bolt, name)]
    if missing:
        raise RuntimeError(
            f"imported `bolt` is missing required API: {', '.join(missing)} "
            "(expected bolt.dumps, bolt.loads and bolt.BoltView per CONTRACT.md)"
        )
    return bolt


def run_benchmark(iterations: dict | None = None) -> dict:
    """Run all datasets x formats and return the results structure.

    ``iterations`` optionally overrides the per-dataset run counts
    (used by tests to keep the smoke run fast).
    """
    bolt = _import_bolt()
    counts = dict(_DEFAULT_ITERATIONS)
    if iterations:
        counts.update(iterations)

    results = {
        "machine": platform.machine(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "seed": SEED,
        "notes": (
            "Bolt and msgpack-min are pure-Python reference implementations; "
            "JSON uses CPython's C accelerator. Random access for JSON and "
            "msgpack-min decodes the whole document per access (neither "
            "format supports random access); Bolt uses BoltView.get(path)."
        ),
        "datasets": {},
    }

    for name, (value, path) in build_datasets().items():
        n = counts[name]
        expected = _index_path(value, path)

        codecs = {
            "bolt": {
                "encode": lambda v=value: bolt.dumps(v),
                "decode": bolt.loads,
                "access": lambda data, p=path: bolt.BoltView(data).get(p),
            },
            "json": {
                "encode": lambda v=value: json.dumps(v, separators=(",", ":")).encode("utf-8"),
                "decode": lambda data: json.loads(data.decode("utf-8")),
                "access": lambda data, p=path: _index_path(json.loads(data.decode("utf-8")), p),
            },
            "msgpack_min": {
                "encode": lambda v=value: msgpack_min.dumps(v),
                "decode": msgpack_min.loads,
                "access": lambda data, p=path: _index_path(msgpack_min.loads(data), p),
            },
        }

        entry = {"access_path": list(path), "iterations": n, "formats": {}}
        for fmt, codec in codecs.items():
            encoded = codec["encode"]()
            # Correctness gate: a fast wrong answer is not a benchmark.
            if codec["decode"](encoded) != value:
                raise AssertionError(f"{fmt} round-trip mismatch on dataset {name}")
            if codec["access"](encoded) != expected:
                raise AssertionError(f"{fmt} random-access mismatch on dataset {name}")
            entry["formats"][fmt] = {
                "size_bytes": len(encoded),
                "encode_median_s": _median_seconds(codec["encode"], n),
                "decode_median_s": _median_seconds(lambda c=codec, d=encoded: c["decode"](d), n),
                "random_access_median_s": _median_seconds(
                    lambda c=codec, d=encoded: c["access"](d), n
                ),
            }
        results["datasets"][name] = entry

    return results


def _fmt_us(seconds: float) -> str:
    if seconds < 0.001:
        return f"{seconds * 1e6:,.1f} µs"
    return f"{seconds * 1e3:,.2f} ms"


def format_markdown_table(results: dict) -> str:
    lines = [
        f"Machine: {results['platform']} ({results['machine']}), "
        f"{results['python_implementation']} {results['python_version']}",
        "",
        "| Dataset | Format | Size (bytes) | Encode (median) | Decode (median) | Random access, last field (median) |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for name, entry in results["datasets"].items():
        for fmt, m in entry["formats"].items():
            lines.append(
                f"| {name} | {fmt} | {m['size_bytes']:,} "
                f"| {_fmt_us(m['encode_median_s'])} "
                f"| {_fmt_us(m['decode_median_s'])} "
                f"| {_fmt_us(m['random_access_median_s'])} |"
            )
    lines += ["", f"_{results['notes']}_"]
    return "\n".join(lines)


def main(argv=None) -> int:
    try:
        results = run_benchmark()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(format_markdown_table(results))
    RESULTS_PATH.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"\nWrote {RESULTS_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
