"""Contract tests for Slice C (web visualiser).

These are static checks only: the JS codec itself is verified headlessly
in Node against hand-derived vectors and, at integration time, against
tests/vectors.json from the Python reference implementation.
"""

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"

# Built by concatenation so this file never itself contains an external
# URL literal that a repo-wide scan could mistake for a resource.
EXTERNAL_SCHEMES = ("http" + "://", "https" + "://")


def read_web(name):
    return (WEB_DIR / name).read_text(encoding="utf-8")


class TestWebFilesExist(unittest.TestCase):
    def test_slice_c_files_exist(self):
        for name in ("index.html", "bolt.js", "style.css"):
            with self.subTest(file=name):
                self.assertTrue((WEB_DIR / name).is_file(),
                                f"web/{name} is missing")

    def test_no_external_resource_references(self):
        for path in sorted(WEB_DIR.rglob("*")):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for scheme in EXTERNAL_SCHEMES:
                with self.subTest(file=path.name, scheme=scheme):
                    self.assertNotIn(
                        scheme, text,
                        f"web/{path.name} references an external resource",
                    )


class TestBoltJsApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bolt_js = read_web("bolt.js")

    def test_codec_functions_present(self):
        for name in ("encode", "decode", "viewGet", "encodeWithRegions"):
            with self.subTest(function=name):
                self.assertIn(name, self.bolt_js)

    def test_browser_and_node_exports(self):
        self.assertIn("window", self.bolt_js)
        self.assertIn("Bolt", self.bolt_js)
        self.assertIn("module.exports", self.bolt_js)

    def test_parity_vectors_referenced(self):
        # CONTRACT.md slice C: the web slice references the vectors file
        # used for cross-language parity checking.
        combined = self.bolt_js + read_web("index.html")
        self.assertIn("tests/vectors.json", combined)


class TestIndexHtml(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = read_web("index.html")

    def test_references_bolt_js_and_style_css(self):
        self.assertIn("bolt.js", self.index)
        self.assertIn("style.css", self.index)

    def test_loading_and_error_states_present(self):
        self.assertIn("loading", self.index.lower())
        self.assertIn('role="alert"', self.index)

    def test_accessible_controls_present(self):
        self.assertIn('for="json-input"', self.index)
        self.assertIn('for="path-input"', self.index)


if __name__ == "__main__":
    unittest.main()
