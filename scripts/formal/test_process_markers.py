"""Check PID publication and the identity of a recovered inference process."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import os
from threading import Event
from unittest.mock import patch

import pytest

from scripts.formal.inference_startup import Violation, block, check_slow_recovery
from scripts.formal.lesson_endurance import block_operation


@pytest.mark.parametrize("kind", ["asr", "mt"])
def test_recovery_evidence_requires_the_delayed_process_to_handle_the_first_utterance(kind):
    baseline = Path(__file__).with_name("inference_startup_baseline.json")
    cases = json.loads(baseline.read_text(encoding="utf-8"))["native"]
    case, = [c for c in cases if c["kind"] == kind and c["phase"] == "warmup" and not c["release_startup"]]
    pid = case["recovery_pid"]
    check_slow_recovery(case)
    assert case["recovery_pid"] == pid

    calls = [r for r in case["requests"] if r["pid"] == pid and r["arguments"]]
    calls[0]["pid"] = case["startup_pid"]
    with pytest.raises(Violation, match="startup_recovery_calls"):
        check_slow_recovery(case)
    case["requests"] = [r for r in case["requests"] if r["method"] != "slow_recovery"]
    with pytest.raises(RuntimeError, match="expected one delayed"):
        check_slow_recovery(case)


@pytest.mark.parametrize("publish,marker,release", [
    (lambda directory: block(directory, "startup"), "startup", "release-startup"),
    (lambda directory: block_operation(directory, "asr", 1), "entered-asr-1", "release-asr-1"),
])
def test_pid_is_complete_when_marker_becomes_visible(tmp_path, publish, marker, release):
    opened = Event()
    finish_write = Event()
    target = tmp_path / marker
    (tmp_path / release).touch()

    def held_write(path, text, *, encoding):
        with path.open("w", encoding=encoding) as stream:
            opened.set()
            if not finish_write.wait(5):
                raise TimeoutError("PID publication test did not release the writer")
            return stream.write(text)

    with patch.object(Path, "write_text", held_write), ThreadPoolExecutor(max_workers=1) as executor:
        writer = executor.submit(publish, tmp_path)
        try:
            assert opened.wait(5), "PID writer did not create its file"
            assert not target.exists(), f"published incomplete PID: {target.read_text(encoding='ascii')!r}"
        finally:
            finish_write.set()
            writer.result(timeout=5)
    assert int(target.read_text(encoding="ascii")) == os.getpid()
