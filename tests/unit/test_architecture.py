"""本体の依存方向と、検査が実行時の循環を捉えることを固定する。"""
import ast
import tempfile
import unittest
from pathlib import Path

from scripts.check_architecture import ROOT, import_graph, violations


class EvidenceBootstrapArchitecture(unittest.TestCase):
    def test_standalone_validators_agree_before_project_imports(self):
        files = ["field_story_evidence.py", "perf01_evidence.py", "quality_evidence.py"]
        definitions = (
            "_EarlyWindowsFileBasicInfo", "_early_change_time_ns",
            "_early_revision", "_early_import_source_state",
        )
        reference = {}
        for filename in files:
            tree = ast.parse((ROOT / "scripts" / filename).read_text(encoding="utf-8"))
            found = {
                node.name: ast.dump(node)
                for node in tree.body
                if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in definitions
            }
            with self.subTest(filename=filename):
                self.assertEqual(set(found), set(definitions))
                if filename == files[0]:
                    reference = found
                else:
                    for name in definitions:
                        self.assertEqual(found[name], reference[name], f"{filename}: {name}")


class ServerArchitecture(unittest.TestCase):
    def test_production_imports(self):
        self.assertEqual(violations(import_graph(ROOT / "server")), [])

    def test_lazy_relative_cycle_and_adapter_import(self):
        with tempfile.TemporaryDirectory() as folder:
            server = Path(folder) / "server"
            server.mkdir()
            (server / "__init__.py").touch()
            (server / "a.py").write_text("def build():\n    from . import b\n", encoding="utf-8")
            b = server / "b.py"
            b.write_text(
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import a\n",
                encoding="utf-8",
            )
            self.assertEqual(violations(import_graph(server)), [])
            with b.open("a", encoding="utf-8") as stream:
                stream.write("else:\n    from . import a\n    import fastapi\n")
            errors = violations(import_graph(server))
            self.assertIn("server.b -> fastapi", errors)
            self.assertTrue(any("import cycle:" in error for error in errors), errors)
