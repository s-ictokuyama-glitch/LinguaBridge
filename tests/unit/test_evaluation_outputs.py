import json
import sys
import wave
from unittest.mock import Mock

import pytest
import yaml

from scripts import lesson_asr_eval as evaluation, qa_package_smoke as smoke


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "input.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(3200))
    return path


def destination(tmp_path, source, link):
    if not link:
        return source
    output = tmp_path / "alias.json"
    output.hardlink_to(source)
    return output


@pytest.mark.parametrize("link", [False, True])
@pytest.mark.parametrize("source", ["cli", "profile", "audio", "outputs", "model"])
def test_evaluation_keeps_input_files_and_distinct_outputs(tmp_path, monkeypatch, audio, source, link):
    words = tmp_path / "words.txt"
    words.write_text("緯度\n経度\n", encoding="utf-8")
    model = tmp_path / "models" / "haas-ja-onecompression" / "manifest.json"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"{}")
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({
        "models": {"dir": str(tmp_path / "models")},
        "asr": {"haas_onnx": {"hotwords_file": str(words) if source == "profile" else None}},
    }), encoding="utf-8")
    args = ["lesson_asr_eval", str(audio), "--config-override", str(profile)]
    target = words
    if source == "cli":
        args += ["--hotwords", str(words)]
    elif source == "audio":
        target = audio
    elif source == "outputs":
        args += ["--out", str(target)]
    elif source == "model":
        target = model
    before = target.read_bytes()
    args += ["--candidate-out", str(destination(tmp_path, target, link))]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(evaluation, "segments", lambda *_: [])
    build = Mock()
    monkeypatch.setattr(evaluation, "build_asr_engine", build)
    code = evaluation.main()
    assert target.read_bytes() == before
    assert code == 1
    build.assert_not_called()


@pytest.mark.parametrize("link", [False, True])
@pytest.mark.parametrize("source", ["audio", "app", "data"])
def test_smoke_report_cannot_replace_a_test_input(tmp_path, monkeypatch, audio, source, link):
    package = tmp_path / "package"
    target = audio
    if source != "audio":
        target = package / source / "config.yaml"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"{}")
    before = target.read_bytes()
    output = destination(tmp_path, target, link)
    monkeypatch.setattr(sys, "argv", ["smoke", "--package-dir", str(package),
                                     "--wav", str(audio), "--expected-utterances", "1", "--json", str(output)])
    run = Mock(return_value={"status": "PASS"})
    monkeypatch.setattr(smoke, "run_smoke", run)
    with pytest.raises(SystemExit) as error:
        smoke.main()
    assert error.value.code == 2
    assert target.read_bytes() == before
    run.assert_not_called()


def test_separate_result_can_be_updated(tmp_path, monkeypatch, audio):
    result = tmp_path / "report.json"
    result.write_bytes(b"old report")
    content = audio.read_bytes()
    monkeypatch.setattr(sys, "argv", ["smoke", "--stage-current", "--wav", str(audio),
                                      "--expected-utterances", "1", "--json", str(result)])
    monkeypatch.setattr(smoke, "run_smoke", lambda **_: {"status": "PASS"})
    assert smoke.main() == 0
    assert json.loads(result.read_text(encoding="utf-8")) == {"status": "PASS"}
    monkeypatch.setattr(sys, "argv", ["lesson_asr_eval", str(audio), "--out", str(result)])
    monkeypatch.setattr(evaluation, "segments", lambda *_: [])
    monkeypatch.setattr(evaluation, "build_asr_engine", Mock())
    assert evaluation.main() == 0
    assert json.loads(result.read_text(encoding="utf-8")) == {}
    assert audio.read_bytes() == content
