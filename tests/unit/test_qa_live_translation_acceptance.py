"""受入検査の記録判定。画面と受信は固定し、JSONL と Markdown は製品の保存処理を通す。"""
from collections import defaultdict
import json
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
import wave

import pytest

from server.caption_history import Translation, Utterance
from server.recorder import SessionRecorder


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/qa_live_translation_acceptance.py"


def run_acceptance(tmp_path, monkeypatch, case):
    data = tmp_path / "data"
    data.mkdir()
    instance = {"data_dir": str(data), "url": "http://test.invalid"}
    config = {"asr": {"engine": "haas-onnx"}, "mt": {"engine": "hy-mt2"}, "vad": {"engine": "silero"}}
    for name, payload in (("instance", instance), ("effective-config", config)):
        (tmp_path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    for name in ("01.wav", "03.wav", "07.wav"):
        with wave.open(str(tmp_path / name), "wb") as writer:
            writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            writer.writeframes(bytes(320))

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, "{}", ""))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--run-dir", str(tmp_path), "--fixture-dir", str(tmp_path)])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    api = MagicMock()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    browser = api.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
    browser.version = "test"
    callbacks = {}
    cards = {"teacher": [], "en": [], "zh": []}
    contexts = []
    controls = defaultdict(MagicMock)
    for role in cards:
        context = MagicMock()
        contexts.append(context)
        page = context.new_page.return_value
        callbacks[role] = {}
        ws = SimpleNamespace(on=callbacks[role].__setitem__)
        page.on.side_effect = lambda event, fn, ws=ws: fn(ws) if event == "websocket" else None
        if role == "teacher":
            page.locator.side_effect = controls.__getitem__
            page.evaluate.return_value = {"micReady": True, "audio": "running"}
        page.locator("body").aria_snapshot.return_value = ""
        page.locator("#transcript li").all_text_contents.side_effect = cards[role].copy
        page.locator("#cards .card").evaluate_all.side_effect = lambda _, role=role: cards[role].copy()
    browser.new_context.side_effect = contexts
    recorder = SessionRecorder(data / "sessions", ["en", "zh"])

    def deliver(seq, ja, en, zh):
        callbacks["teacher"]["framesent"](bytes(320))
        final = {"type": "asr_final", "seq": seq, "ja": ja, "asr_ms": 10}
        callbacks["teacher"]["framereceived"](json.dumps(final))
        cards["teacher"].append(f"#{seq} {ja}")
        utterance = Utterance(seq, seq, seq + 0.5, ja, asr_ms=10)
        if seq == 2:
            recorder.add(utterance)
            if case != "no-append":
                recorder.append_utterance(utterance)
        elif case == f"off-{seq}":
            recorder.append_utterance(utterance)
        translations = {"zh": zh, "en": en} if case == "zh-first" else {"en": en, "zh": zh}
        for lang, text in translations.items():
            card = {"seq": seq, "ja": ja, "text": text}
            cards[lang].append(card)
            caption = {**card, "type": "caption", "lang": lang, "created_at": utterance.created_at.isoformat()}
            if seq == 2 and lang == "en" and case == "wrong-frame":
                caption["text"] = "Wrong textbook 42"
            callbacks[lang]["framereceived"](json.dumps(caption))
            utterance.translations[lang] = Translation(lang, text, "hy-mt2", mt_ms=20)
            if seq == 2 and case != "no-append" and not (case == "missing-update" and lang == "en"):
                recorder.append_translation(utterance, lang)

    def finish():
        folder = recorder.write()
        if case == "wrong-markdown":
            (folder / "transcript.en.md").write_text("- wrong page Textbook 42\n", encoding="utf-8")

    controls["#start-btn"].click.side_effect = lambda: deliver(1, "植物", "Plant", "植物")
    controls["#record-toggle"].check.side_effect = lambda: deliver(2, "教科書42", "Textbook 42", "课本42")
    controls["#record-toggle"].uncheck.side_effect = lambda: deliver(3, "質問", "Question", "问题")
    controls["#end-confirm-btn"].click.side_effect = finish
    with pytest.raises(SystemExit) as exit_status:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    result = json.loads((tmp_path / "audio-recording/result.json").read_text(encoding="utf-8"))
    assert exit_status.value.code == (0 if result["status"] == "pass" else 1)
    return result


@pytest.mark.parametrize("case", ["en-first", "zh-first"])
def test_accepts_live_updates_and_one_compacted_entry(tmp_path, monkeypatch, case):
    result = run_acceptance(tmp_path, monkeypatch, case)
    assert result["status"] == "pass", result.get("error")
    assert [entry["seq"] for entry in result["saved_entries"]] == [2]


@pytest.mark.parametrize("case", ["no-append", "missing-update", "off-1", "off-3", "wrong-frame", "wrong-markdown"])
def test_rejects_broken_recording_or_mismatched_delivery(tmp_path, monkeypatch, case):
    result = run_acceptance(tmp_path, monkeypatch, case)
    assert result["status"] == "fail"
    if case == "wrong-markdown":
        assert "04-ended" in result["snapshots"]
    else:
        assert "04-ended" not in result["snapshots"]
