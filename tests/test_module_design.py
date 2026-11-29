"""Dependency direction and fingerprint-v1 compatibility at the public seam."""
import ast
import hashlib
from pathlib import Path
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import entity_index as index

GROUP = "bili_23191782"


class ModuleDesignTests(unittest.TestCase):
    def test_public_modules_do_not_import_command_entrypoints(self):
        commands = {"package_asr", "package_archive", "package_polished", "package_delta", "restore"}
        for name in ("entity_index", "release_metadata", "export_policy", "export_constants", "polished_export", "polished_delta"):
            with self.subTest(module=name):
                tree = ast.parse((SCRIPTS / (name + ".py")).read_text(encoding="utf-8"))
                imports = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imports.update(alias.name.split(".")[0] for alias in node.names)
                    elif isinstance(node, ast.ImportFrom):
                        imports.add((node.module or "").split(".")[0])
                self.assertFalse(imports & commands, imports & commands)
        # Index normalization must also stay independent from export workflows.
        tree = ast.parse((SCRIPTS / "entity_index.py").read_text(encoding="utf-8"))
        self.assertFalse(any(isinstance(n, ast.ImportFrom) and n.module == "export_policy"
                             for n in ast.walk(tree)))

    def test_fingerprint_v1_canonical_bytes_and_noise(self):
        source = {"id": 900, "title": "未明子", "view_count": 10,
                  "nested": '{"id":7,"content":"正文","like_count":100}',
                  "items": [{"content": "A", "updated_at": "old"}],
                  "cookie": "private", "subtitle_relpath": "a.srt"}
        canonical = '{"items":[{"content":"A"}],"nested":{"content":"正文","id":7},"title":"未明子"}'
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self.assertEqual(index.FINGERPRINT_VERSION, 1)
        self.assertEqual(index.content_digest(source), expected)
        source.update(id=1, view_count=999, subtitle_relpath="other.srt")
        self.assertEqual(index.content_digest(source), expected)
        source["title"] = "修订"
        self.assertNotEqual(index.content_digest(source), expected)

if __name__ == "__main__":
    unittest.main()
