"""本体の依存方向と、検査が実行時の循環を捉えることを固定する。"""
import tempfile
import unittest
from pathlib import Path

from scripts.check_architecture import ROOT, import_graph, violations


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
