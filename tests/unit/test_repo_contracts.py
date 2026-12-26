"""リポジトリ契約（UI用語・ローカル完結・校内サイン・DOM/i18n・形式検証レジストリ）とその失敗検出を固定する。"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from scripts.check_repo_contracts import (
    ROOT,
    check_dom_and_i18n,
    check_form_control_labels,
    check_local_only_assets,
    check_markdown_links,
    check_signage_contract,
    check_web_terminology,
    check_web_xss_safety,
)
from scripts.formal.run import CHECKS, SYNC_COMMIT, FormalCheck, checks_for_paths, registry_violations


def _copy_web(dst: Path) -> Path:
    web = dst / "web"
    shutil.copytree(ROOT / "web", web)
    return web


class RepositoryContracts(unittest.TestCase):
    def test_web_terminology_is_clean(self):
        self.assertEqual(check_web_terminology(ROOT / "web"), [])

    def test_web_terminology_catches_internal_and_model_names(self):
        with tempfile.TemporaryDirectory() as folder:
            web = _copy_web(Path(folder))
            idx = web / "index.html"
            idx.write_text(idx.read_text(encoding="utf-8") + "\n<p>LinguaBridge Hy-MT2</p>\n", encoding="utf-8")
            errors = check_web_terminology(web)
            self.assertTrue(any("LinguaBridge" in e and "Live Translation" in e for e in errors), errors)
            self.assertTrue(any("hy-mt" in e.lower() and "翻訳モデル" in e for e in errors), errors)

    def test_local_only_assets_and_bundled_font(self):
        self.assertEqual(check_local_only_assets(ROOT / "web"), [])

    def test_local_only_catches_cdn_url_and_missing_font(self):
        with tempfile.TemporaryDirectory() as folder:
            web = _copy_web(Path(folder))
            idx = web / "index.html"
            idx.write_text(
                idx.read_text(encoding="utf-8") + '\n<link href="https://cdn.example.com/app.css">\n',
                encoding="utf-8",
            )
            (web / "fonts" / "AtkinsonHyperlegibleNext-wght.woff2").unlink()
            errors = check_local_only_assets(web)
            self.assertTrue(any("https://cdn.example.com/app.css" in e for e in errors), errors)
            self.assertTrue(any("AtkinsonHyperlegibleNext-wght.woff2" in e for e in errors), errors)

    def test_school_signage_design_contract(self):
        self.assertEqual(check_signage_contract(ROOT / "web"), [])

    def test_school_signage_catches_red_misuse_contrast_and_teacher_dark_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            web = _copy_web(Path(folder))
            signage = web / "signage.css"
            signage.write_text(
                signage.read_text(encoding="utf-8")
                .replace("--sign-ink: #000;", "--sign-ink: #FFF;")
                .replace(
                    ".plate.error { background: var(--jis-orange); }",
                    ".plate.error { background: var(--jis-red); }",
                ),
                encoding="utf-8",
            )
            teacher = web / "teacher.css"
            teacher.write_text(
                teacher.read_text(encoding="utf-8") + "\n@media (prefers-color-scheme: dark) { body { color: #fff; } }\n",
                encoding="utf-8",
            )
            errors = check_signage_contract(web)
            self.assertTrue(any("contrast" in e and "< 4.5:1" in e for e in errors), errors)
            self.assertTrue(any("var(--jis-red)" in e and ".plate.error" in e for e in errors), errors)
            self.assertTrue(any("teacher.css" in e and "light-only" in e for e in errors), errors)

    def test_dom_ids_and_i18n_keys_match(self):
        self.assertEqual(check_dom_and_i18n(ROOT / "web"), [])

    def test_dom_and_i18n_catches_missing_key_and_id(self):
        with tempfile.TemporaryDirectory() as folder:
            web = _copy_web(Path(folder))
            idx = web / "index.html"
            idx.write_text(
                idx.read_text(encoding="utf-8")
                .replace('id="cards"', 'id="caption-list"')
                .replace('data-i18n="close"', 'data-i18n="nonexistent_key"'),
                encoding="utf-8",
            )
            errors = check_dom_and_i18n(web)
            self.assertTrue(any("#cards" in e for e in errors), errors)
            self.assertTrue(any("nonexistent_key" in e for e in errors), errors)

    def test_form_control_labels_and_xss_safety(self):
        self.assertEqual(check_form_control_labels(ROOT / "web"), [])
        self.assertEqual(check_web_xss_safety(ROOT / "web"), [])
        with tempfile.TemporaryDirectory() as folder:
            web = _copy_web(Path(folder))
            teacher = web / "teacher.html"
            teacher.write_text(
                teacher.read_text(encoding="utf-8") + '\n<input id="orphan-input" type="text">\n',
                encoding="utf-8",
            )
            student_js = web / "student.js"
            student_js.write_text(
                student_js.read_text(encoding="utf-8") + "\ndocument.body.innerHTML = msg.text;\n",
                encoding="utf-8",
            )
            label_errs = check_form_control_labels(web)
            xss_errs = check_web_xss_safety(web)
            self.assertTrue(any("#orphan-input" in e for e in label_errs), label_errs)
            self.assertTrue(any("student.js" in e and "innerHTML" in e for e in xss_errs), xss_errs)

    def test_agent_doc_markdown_links_resolve(self):
        self.assertEqual(check_markdown_links(ROOT), [])
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            (tmp / "AGENTS.md").write_text("See [missing](docs/missing.md)\n", encoding="utf-8")
            errs = check_markdown_links(tmp)
            self.assertTrue(any("docs/missing.md" in e for e in errs), errs)

    def test_formal_registry_is_valid_and_routes_changed_files(self):
        self.assertEqual(registry_violations(ROOT), [])
        self.assertEqual(len(CHECKS), 34)
        names = {c.name for c in checks_for_paths(["web/teacher.js"])}
        self.assertIn("teacher-microphone", names)
        self.assertIn("teacher-recording-retry", names)
        publication_checks = checks_for_paths(["scripts/formal/isolated_publication.py"])
        self.assertLessEqual({
            "asr-overload-recovery", "classroom-language-demand", "idle-inference-recovery",
            "lesson-audio-boundary", "lesson-liveness", "live-audio-gap", "microphone-sample-rates",
            "morph-silence", "school-access", "teacher-audio-resume", "teacher-page-rejoin",
            "translation-backpressure",
        }, {c.name for c in publication_checks})
        for path, name in (
            ("tests/unit/test_inference_process.py", "inference-startup"),
            ("tests/integration/test_serving.py", "teacher-page-rejoin"),
            ("scripts/formal/inference_startup_baseline.json", "inference-startup"),
            ("scripts/formal/teacher_page_rejoin.py", "teacher-page-rejoin"),
        ):
            self.assertIn(name, {c.name for c in checks_for_paths([path])})
        bad = (FormalCheck(name="broken", script="scripts/formal/does_not_exist.py", targets=("server/nope.py",)),)
        errs = registry_violations(ROOT, bad)
        self.assertTrue(any("missing script" in e for e in errs), errs)

    def test_formal_baseline_requires_a_passing_run_at_the_sync_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            check = FormalCheck("sample", "check.py", ("source.py",), requirements="")
            (root / check.script).touch()
            (root / "source.py").touch()
            baseline = root / "check_baseline.json"
            self.assertTrue(registry_violations(root, (check,)))
            for revision, status in (("0" * 40, "PASS"), (SYNC_COMMIT, "FAIL"), (SYNC_COMMIT, "PASS")):
                with self.subTest(revision=revision, status=status):
                    baseline.write_text(json.dumps(dict(sync_commit=revision, status=status)), encoding="utf-8")
                    valid = not registry_violations(root, (check,))
                    self.assertEqual(valid, revision == SYNC_COMMIT and status == "PASS")


if __name__ == "__main__":
    unittest.main()
