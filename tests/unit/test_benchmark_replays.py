from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
from threading import Barrier

import pytest

from scripts import baseline, tune_hymt, tune_turn
from server.config import load_config


SAMPLE_CONFIG = """
mt:
  hy_mt2:
    temperature: 0.0
  cache_size: 512
turn:
  strategy: morph
server:
  http_port: 9191
"""


def write_report(directory: Path, marker: str | list, filename="2020-01-01-acceptance.json"):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(
        json.dumps({"results": [{"marker": marker}]}), encoding="utf-8"
    )


@pytest.fixture(params=[baseline, tune_hymt, tune_turn], ids=lambda module: module.__name__)
def replay(request, tmp_path, monkeypatch):
    module = request.param
    root = tmp_path / "repo"
    root.mkdir()
    config = root / "config.yaml"
    original = SAMPLE_CONFIG
    config.write_text(original, encoding="utf-8")
    monkeypatch.setattr(module, "ROOT", root)
    work = tmp_path / "reports"
    write_report(work, "stale")
    for name in ("before", "after"):
        for index in range(1, 4):
            write_report(work / f"{name}-{index}", "stale")

    def invoke(rounds=1):
        if module is baseline:
            return module.run_e2e(0.1, work)
        if module is tune_hymt:
            return module.run_e2e_ab(rounds, work)
        return module.run_e2e_ab(rounds, work, "morph")

    yield module, invoke, config, original
    assert config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("returncode", [0, 7])
def test_replay_without_new_report_rejects_old_reports(replay, monkeypatch, returncode):
    _, invoke, _, _ = replay
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, returncode)
    )
    assert invoke() is None


def test_failed_replay_rejects_even_new_report(replay, monkeypatch):
    _, invoke, _, _ = replay

    def fail(command, **kwargs):
        out = Path(command[command.index("--out-dir") + 1])
        write_report(out, "incomplete", "2030-01-01-acceptance.json")
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setattr(subprocess, "run", fail)
    assert invoke() is None


def test_repeated_replays_use_only_current_successful_results(replay, monkeypatch):
    module, invoke, config, original = replay
    destinations = []

    def succeed(command, **kwargs):
        out = Path(command[command.index("--out-dir") + 1])
        assert out.is_dir()
        assert not list(out.iterdir())
        assert out not in destinations
        destinations.append(out)
        write_report(out, str(len(destinations)), "2030-01-01-acceptance.json")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", succeed)
    first = invoke(rounds=2)
    assert config.read_text(encoding="utf-8") == original
    second = invoke(rounds=1)
    if module is baseline:
        assert first == {"marker": "1"}
        assert second == {"marker": "2"}
    elif module is tune_hymt:
        assert first == {
            "before": [{"marker": "1"}, {"marker": "3"}],
            "after": [{"marker": "2"}, {"marker": "4"}],
        }
        assert second == {"before": [{"marker": "5"}], "after": [{"marker": "6"}]}
    else:
        assert first == [
            {"label": "simple（#27 以前）", "runs": [{"marker": "1"}, {"marker": "3"}]},
            {"label": "morph", "runs": [{"marker": "2"}, {"marker": "4"}]},
        ]
        assert second == [
            {"label": "simple（#27 以前）", "runs": [{"marker": "5"}]},
            {"label": "morph", "runs": [{"marker": "6"}]},
        ]


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_replay_exception_leaves_shared_config_untouched(replay, monkeypatch, failure):
    module, invoke, config, original = replay
    mtime_ns = config.stat().st_mtime_ns
    passed_config = []

    def fail(command, **kwargs):
        assert config.read_text(encoding="utf-8") == original
        if module is not baseline:
            passed_config.append(Path(command[command.index("--config") + 1]))
            assert passed_config[0].is_file()
        raise failure

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(failure):
        invoke()
    assert config.stat().st_mtime_ns == mtime_ns
    assert all(not path.exists() for path in passed_config)


@pytest.mark.parametrize("replay", [tune_hymt, tune_turn], indirect=True, ids=["hymt", "turn"])
@pytest.mark.parametrize("failure", ["nonzero", "missing", "empty"])
def test_incomplete_ab_round_does_not_return_partial_comparison(replay, monkeypatch, capsys, failure):
    _, invoke, _, _ = replay
    calls = 0

    def run(command, **kwargs):
        nonlocal calls
        calls += 1
        out = Path(command[command.index("--out-dir") + 1])
        if calls == 3:
            if failure == "nonzero":
                write_report(out, "incomplete", "2030-01-01-acceptance.json")
                return subprocess.CompletedProcess(command, 7)
            if failure == "empty":
                (out / "2030-01-01-acceptance.json").write_text(
                    '{"results": []}', encoding="utf-8"
                )
            return subprocess.CompletedProcess(command, 0)
        write_report(out, str(calls), "2030-01-01-acceptance.json")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert invoke(rounds=2) is None
    log = capsys.readouterr().out
    assert "=== e2e before round 2/2 ===" in log
    assert ("失敗 (exit 7)" in log) == (failure == "nonzero")
    assert ("レポートが出ていない" in log) == (failure == "missing")


def test_concurrent_comparisons_keep_their_config_snapshot(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(SAMPLE_CONFIG, encoding="utf-8")
    changed = SAMPLE_CONFIG.replace("http_port: 9191", "http_port: 9292")
    for module in (tune_hymt, tune_turn):
        monkeypatch.setattr(module, "ROOT", tmp_path)

    alternate = Barrier(2)
    seen = {False: [], True: []}
    outputs = []

    def run(command, *, capture_output, **kwargs):
        out = Path(command[command.index("--out-dir") + 1])
        snapshot = Path(command[command.index("--config") + 1])
        assert "--no-config-update" in command
        outputs.append(out)
        seen[capture_output].append(snapshot)
        alternate.wait(timeout=5)
        if len(seen[True]) == 1 and capture_output:
            assert config.read_text(encoding="utf-8") == SAMPLE_CONFIG
            config.write_text(changed, encoding="utf-8")
        alternate.wait(timeout=5)
        active = load_config(snapshot)
        assert active.server.http_port == 9191
        values = [
            active.turn.strategy, active.mt.hy_mt2.temperature, active.mt.cache_size,
        ]
        write_report(out, values)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    work_dir = tmp_path / "runs"
    with ThreadPoolExecutor(max_workers=2) as pool:
        turn = pool.submit(tune_turn.run_e2e_ab, 2, work_dir, "morph")
        hymt = pool.submit(tune_hymt.run_e2e_ab, 2, work_dir)
        turn_result = turn.result()
        hymt_result = hymt.result()

    after = {"marker": ["morph", 0.0, 512]}
    assert turn_result == [
        {"label": "simple（#27 以前）", "runs": [{"marker": ["simple", 0.0, 512]}] * 2},
        {"label": "morph", "runs": [after] * 2},
    ]
    assert hymt_result == {
        "before": [{"marker": ["morph", 0.7, 0]}] * 2,
        "after": [after] * 2,
    }
    assert len(set(outputs)) == len(outputs) == 8
    snapshots = {*seen[True], *seen[False]}
    assert len(snapshots) == 4
    assert all(not path.exists() for path in snapshots)
    assert config.read_text(encoding="utf-8") == changed


def test_comparison_rejects_unexpected_config_value(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(
        SAMPLE_CONFIG.replace("strategy: morph", "strategy: simple # strategy: morph"),
        encoding="utf-8",
    )
    monkeypatch.setattr(tune_turn, "ROOT", tmp_path)
    assert tune_turn.run_e2e_ab(1, tmp_path / "runs", "morph") is None
    assert list((tmp_path / "runs").iterdir()) == []
    assert "strategy: morph" in capsys.readouterr().out


def test_turn_archive_reader_keeps_existing_directory_support(tmp_path):
    write_report(tmp_path / "before-1", "before")
    write_report(tmp_path / "after-1", "one")
    write_report(tmp_path / "after-2", "two")
    assert tune_turn.load_e2e_runs(tmp_path, "after") == [{"marker": "one"}, {"marker": "two"}]
