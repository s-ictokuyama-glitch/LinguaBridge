from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier

import pytest

from scripts import baseline, replay_client, tune_hymt, tune_turn
from server.config import AppConfig, load_config


MORPH_LABEL = "morph check500 / start96 / force1000"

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
        return module.run_e2e_ab(rounds, work)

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
            {"label": MORPH_LABEL, "runs": [{"marker": "2"}, {"marker": "4"}]},
        ]
        assert second == [
            {"label": "simple（#27 以前）", "runs": [{"marker": "5"}]},
            {"label": MORPH_LABEL, "runs": [{"marker": "6"}]},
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
        turn = pool.submit(tune_turn.run_e2e_ab, 2, work_dir)
        hymt = pool.submit(tune_hymt.run_e2e_ab, 2, work_dir)
        turn_result = turn.result()
        hymt_result = hymt.result()

    after = {"marker": ["morph", 0.0, 512]}
    assert turn_result == [
        {"label": "simple（#27 以前）", "runs": [{"marker": ["simple", 0.0, 512]}] * 2},
        {"label": MORPH_LABEL, "runs": [after] * 2},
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
    assert tune_turn.run_e2e_ab(1, tmp_path / "runs") is None
    assert list((tmp_path / "runs").iterdir()) == []
    assert "strategy: morph" in capsys.readouterr().out


def test_turn_cli_labels_the_configuration_read_when_e2e_starts(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(SAMPLE_CONFIG, encoding="utf-8")
    out_dir = tmp_path / "runs"
    monkeypatch.setattr(tune_turn, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "tune_turn.py", "--repeat", "1", "--e2e-ab", "--e2e-rounds", "1",
        "--out-dir", str(out_dir),
    ])
    monkeypatch.setattr(tune_turn, "system_info", lambda: {
        "cpu": "test", "cores": 1, "threads": 1, "ram_gb": 8, "date": "2030-01-01",
    })

    def earlier_phase(*_args):
        config.write_text(
            SAMPLE_CONFIG.replace(
                "strategy: morph", "strategy: morph\n  morph:\n    check_silence_ms: 320",
            ),
            encoding="utf-8",
        )

    def replay(command, **_kwargs):
        out = Path(command[command.index("--out-dir") + 1])
        snapshot = Path(command[command.index("--config") + 1])
        measured = load_config(snapshot).turn.morph.check_silence_ms
        write_report(out, str(measured))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(tune_turn, "run_phase_subprocess", earlier_phase)
    monkeypatch.setattr(subprocess, "run", replay)
    assert tune_turn.main() == 0
    report = json.loads((out_dir / "2030-01-01-turn-detection.json").read_bytes())
    assert report["e2e"][1] == {
        "label": "morph check320 / start96 / force1000", "runs": [{"marker": "320"}],
    }


@pytest.mark.parametrize("mode", ["custom", "no-update", "default"])
def test_replay_cli_reports_the_pass_and_only_updates_the_default_when_enabled(
    tmp_path, monkeypatch, mode,
):
    root = tmp_path / "repo"
    root.mkdir()
    default = root / "config.yaml"
    default_bytes = b"mt:\n  engine: nllb\n"
    default.write_bytes(default_bytes)
    custom = tmp_path / "custom.yaml"
    custom_bytes = b"# exact bytes\r\nmt:\r\n  engine: nllb\r\n  cache_size: 7\r\n"
    custom.write_bytes(custom_bytes)
    arguments = ["replay_client.py", "--out-dir", "runs", "--engine", "hy-mt2"]
    if mode == "custom":
        arguments += ["--config", custom.name]
    elif mode == "no-update":
        arguments += ["--no-config-update"]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", arguments)
    monkeypatch.setattr(replay_client, "ROOT", root)
    monkeypatch.setattr(replay_client, "_assert_producer_modules_current", lambda: None)
    monkeypatch.setattr(replay_client, "system_info", lambda: {
        "cpu": "test", "cores": 1, "threads": 1, "ram_gb": 8, "os": "test", "date": "2030-01-01",
    })
    out = root / "runs"

    def begin(run_dir, *, arguments, config_input_sha256, **_kwargs):
        assert run_dir == out
        assert arguments["no_config_update"] is (mode != "default")
        if mode == "custom":
            assert arguments["config"] == {
                "source": str(custom), "snapshot": "_work/input-config.yaml",
            }
            assert (out / "_work/input-config.yaml").read_bytes() == custom_bytes
            assert config_input_sha256 == hashlib.sha256(custom_bytes).hexdigest()
        else:
            assert config_input_sha256 is None
            assert not (out / "_work/input-config.yaml").exists()

    def seal(_manifest, *, artifacts, **_kwargs):
        assert default.read_bytes() == default_bytes
        assert all(artifact.is_file() for artifact in artifacts)

    def run(engine, _args, _scratch, config, **_kwargs):
        if mode == "custom":
            assert load_config(config).mt.cache_size == 7
        return {
            "engine": engine, "minutes": 2, "students": 10, "latency": None, "memory": None,
            "captions": 1, "disconnects": 0, "reconnect_failures": 0, "crashes": 0,
            "verdict": {"passed": True}, "errors": [],
        }

    monkeypatch.setattr(replay_client, "begin_performance_run", begin)
    monkeypatch.setattr(replay_client, "complete_performance_run", seal)
    monkeypatch.setattr(replay_client, "run_engine_test", run)
    assert replay_client.main() == 0
    markdown = (out / "2030-01-01-acceptance.md").read_text(encoding="utf-8")
    assert "合格構成: 翻訳エンジン = hy-mt2" in markdown
    assert "config.yaml の既定に反映" not in markdown
    assert load_config(default).mt.engine == ("hy-mt2" if mode == "default" else "nllb")


@pytest.fixture
def classroom_config(tmp_path):
    config = AppConfig()
    classroom = tmp_path / "classroom"
    config.server.auto_cert = True
    config.server.cert_dir = str(classroom / "certs")
    config.server.cert_file = str(classroom / "teacher.pem")
    config.server.key_file = str(classroom / "teacher-key.pem")
    config.recording.out_dir = str(classroom / "sessions")
    config.recording.default_on = True
    return config


@pytest.mark.parametrize("auto_cert", [True, False])
def test_replay_config_isolates_certificates_and_recordings(tmp_path, classroom_config, auto_cert):
    classroom_config.server.auto_cert = auto_cert
    original = classroom_config.model_copy(deep=True)
    work = tmp_path / "run"
    work.mkdir()
    path = replay_client.write_config("hy-mt2", 21510, work, base_config=classroom_config)
    config = load_config(path)

    assert config.server.http_port == 21510
    assert not config.server.auto_cert
    for tls_file in (config.server.cert_path(), config.server.key_path()):
        assert tls_file.is_relative_to(work)
        assert tls_file.parent.is_dir()
        assert not tls_file.exists()
    assert config.recording.resolved_out_dir.is_relative_to(work)
    assert config.recording.default_on
    assert classroom_config == original


def test_lesson_asr_replay_does_not_publish_with_classroom_files(
    tmp_path, monkeypatch, classroom_config,
):
    from scripts import lesson_asr_benchmark

    original = classroom_config.model_copy(deep=True)
    monkeypatch.setattr(lesson_asr_benchmark, "load_profile", lambda *_: (classroom_config, object()))
    monkeypatch.setattr("server.publication.Publication", lambda server: server)
    monkeypatch.setattr("server.main.create_app", lambda config, server, **kw: (config, server))

    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: started.append(app))
    lesson_asr_benchmark.serve(tmp_path / "profile.yaml", 21511)
    (config, server), = started
    assert server.http_port == 21511
    assert not server.auto_cert
    assert server.cert_path() != original.server.cert_path()
    assert server.key_path() != original.server.key_path()
    assert config.recording.resolved_out_dir != original.recording.resolved_out_dir
    assert not config.recording.default_on


def test_turn_archive_reader_keeps_existing_directory_support(tmp_path):
    write_report(tmp_path / "before-1", "before")
    write_report(tmp_path / "after-1", "one")
    write_report(tmp_path / "after-2", "two")
    assert tune_turn.load_e2e_runs(tmp_path, "after") == [{"marker": "one"}, {"marker": "two"}]
