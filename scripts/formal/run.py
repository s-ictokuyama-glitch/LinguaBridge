"""有界検証 (scripts/formal) のレジストリと変更ファイルからのルーティング実行 CLI。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
SYNC_COMMIT = "91dd1bb4fbc7a49c28c5bfbe1f2a4a501187d0a8"


@dataclass(frozen=True)
class FormalCheck:
    name: str
    script: str
    targets: tuple[str, ...]
    requirements: str = "scripts/formal/requirements.txt"
    runner: str = "python"  # "python" | "node"
    baseline_files: tuple[str, ...] = ()

    def matches(self, changed_path: str) -> bool:
        norm = changed_path.replace("\\", "/").lstrip("./")
        if norm == self.script or norm in self.baselines():
            return True
        for target in self.targets:
            t = target.rstrip("/")
            if norm == t or norm.startswith(t + "/"):
                return True
        return False

    def baselines(self) -> tuple[str, ...]:
        script = Path(self.script)
        names = self.baseline_files or (f"{script.stem}_baseline.json",)
        return tuple(script.with_name(name).as_posix() for name in names)

    def command(self, python_exe: str | None = None) -> list[str]:
        if self.runner == "node":
            return ["node", self.script, "--mutation-check"]
        exe = python_exe or sys.executable
        return [exe, "-X", "utf8", "-B", self.script, "--mutation-check"]


CHECKS: tuple[FormalCheck, ...] = (
    FormalCheck(
        name="asr-backlog",
        script="scripts/formal/asr_backlog.py",
        targets=("server/asr_backlog.py", "server/audio/vad.py", "server/pipeline.py"),
    ),
    FormalCheck(
        name="asr-overload-recovery",
        script="scripts/formal/asr_overload_recovery.py",
        targets=(
            "scripts/formal/asr_overload_real.py",
            "scripts/formal/isolated_publication.py",
            "config.yaml",
            "server",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_liveness_real.py",
            "scripts/formal/lesson_endurance.py",
            "scripts/make_fixture_audio.ps1",
        ),
    ),
    FormalCheck(
        name="caption-recovery",
        script="scripts/formal/caption_recovery.py",
        targets=(
            "server/ws_protocol.py",
            "server/caption_delivery.py",
            "server/pipeline.py",
            "server/lesson.py",
            "server/roster.py",
            "server/delivery.py",
            "server/caption_history.py",
            "server/config.py",
            "server/mt/fake_engine.py",
            "server/mt/cache.py",
            "server/mt/filler.py",
            "server/inference.py",
            "scripts/formal/caption_recovery_view.cjs",
            "web/caption-recovery.js",
            "web/student.js",
        ),
    ),
    FormalCheck(
        name="classroom-language-demand",
        script="scripts/formal/classroom_language_demand.py",
        targets=(
            "config.yaml",
            "server",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_audio_boundary_real.py",
            "scripts/formal/classroom_language_mutations.py",
            "scripts/formal/isolated_publication.py",
            "scripts/make_fixture_audio.ps1",
        ),
    ),
    FormalCheck(
        name="client-delivery",
        script="scripts/formal/client_delivery.py",
        targets=(
            "server/delivery.py",
            "server/roster.py",
            "server/config.py",
            "server/caption_delivery.py",
        ),
    ),
    FormalCheck(
        name="continuous-speech",
        script="scripts/formal/continuous_speech.py",
        targets=(
            "server",
            "config.yaml",
            "scripts/formal/silero_contract.py",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
        ),
    ),
    FormalCheck(
        name="haas-decode",
        script="scripts/formal/haas_decode.py",
        targets=("server", "config.yaml", "scripts/formal/lesson_liveness.py"),
    ),
    FormalCheck(
        name="hymt-translation",
        script="scripts/formal/hymt_translation.py",
        targets=("server", "config.yaml", "scripts/formal/lesson_liveness.py"),
    ),
    FormalCheck(
        name="idle-inference-recovery",
        script="scripts/formal/idle_inference_recovery.py",
        targets=("server", "config.yaml", "scripts/formal"),
    ),
    FormalCheck(
        name="inference-lifecycle",
        script="scripts/formal/inference_lifecycle.py",
        targets=(
            "server/inference.py",
            "server/pipeline.py",
            "server/caption_delivery.py",
            "server/main.py",
            "server/engines.py",
            "server/asr/",
            "server/config.py",
            "config.yaml",
            "tests/unit/test_inference.py",
        ),
        requirements="",
    ),
    FormalCheck(
        name="inference-startup",
        script="scripts/formal/inference_startup.py",
        targets=(
            "server/inference_process.py",
            "tests/unit/test_inference_process.py",
            "server/inference.py",
            "server/pipeline.py",
            "server/caption_delivery.py",
            "server/main.py",
            "server/engines.py",
            "server/config.py",
            "config.yaml",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
        ),
    ),
    FormalCheck(
        name="lesson-audio-boundary",
        script="scripts/formal/lesson_audio_boundary.py",
        targets=(
            "config.yaml",
            "web/audio-worklet.js",
            "server",
            "scripts/formal",
            "scripts/make_fixture_audio.ps1",
        ),
    ),
    FormalCheck(
        name="lesson-endurance",
        script="scripts/formal/lesson_endurance.py",
        targets=(
            "server",
            "config.yaml",
            "scripts/formal/lesson_liveness.py",
            "scripts/replay_client.py",
            "scripts/acceptance.py",
            "scripts/performance_evidence.py",
            "tests/unit/test_inference.py",
        ),
    ),
    FormalCheck(
        name="lesson-liveness",
        script="scripts/formal/lesson_liveness.py",
        targets=(
            "server/pipeline.py",
            "server/caption_delivery.py",
            "server/audio",
            "server/asr_backlog.py",
            "server/inference.py",
            "server/turn/assembler.py",
            "server/caption_history.py",
            "server/mt/cache.py",
            "server/roster.py",
            "server/delivery.py",
            "server/config.py",
            "server/main.py",
            "server/engines.py",
            "server/inference_process.py",
            "server/asr/haas_onnx_engine.py",
            "server/asr/hallucination.py",
            "server/asr/hotwords.py",
            "server/mt/hymt_engine.py",
            "server/mt/filler.py",
            "server/mt/languages.py",
            "server/mt/glossary.py",
            "server/turn/boundary.py",
            "server/hardware.py",
            "server/ws_protocol.py",
            "scripts/formal/lesson_liveness_real.py",
            "scripts/formal/lesson_liveness_view.py",
            "scripts/formal/isolated_publication.py",
            "config.yaml",
            "web/index.html",
            "web/student.js",
            "web/caption-recovery.js",
        ),
    ),
    FormalCheck(
        name="lesson-recording",
        script="scripts/formal/lesson_recording.py",
        baseline_files=("baseline.json",),
        targets=(
            "server/lesson.py",
            "server/pipeline.py",
            "server/roster.py",
            "server/delivery.py",
            "server/mt/fake_engine.py",
            "server/recorder.py",
            "server/recording_files.py",
            "server/recording_windows.py",
            "server/caption_history.py",
            "server/asr_backlog.py",
            "server/turn/assembler.py",
            "server/config.py",
            "server/asr/fake_engine.py",
            "server/inference.py",
            "server/caption_delivery.py",
        ),
    ),
    FormalCheck(
        name="live-audio-gap",
        script="scripts/formal/live_audio_gap.py",
        targets=("config.yaml", "server", "scripts/formal", "scripts/make_fixture_audio.ps1"),
    ),
    FormalCheck(
        name="microphone-sample-rates",
        script="scripts/formal/microphone_sample_rates.py",
        targets=(
            "web/audio-worklet.js",
            "web/teacher.js",
            "server",
            "config.yaml",
            "scripts/formal",
            "scripts/make_fixture_audio.ps1",
        ),
        requirements="",
    ),
    FormalCheck(
        name="morph-lesson",
        script="scripts/formal/morph_lesson.py",
        targets=(
            "server",
            "config.yaml",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
        ),
    ),
    FormalCheck(
        name="morph-silence",
        script="scripts/formal/morph_silence.py",
        targets=("config.yaml", "server", "scripts/formal"),
    ),
    FormalCheck(
        name="school-access",
        script="scripts/formal/school_access.py",
        targets=(
            "scripts/formal/school_access_mutations.py",
            "scripts/formal/isolated_publication.py",
            "scripts/make_cert.py",
            "server/recording_windows.py",
            "server/config.py",
            "server/network.py",
            "server/publication.py",
            "server/certificates.py",
            "server/connection.py",
            "server/lesson.py",
            "server/roster.py",
            "server/rate_limit.py",
            "server/main.py",
            "server/ws_protocol.py",
            "server/source_access.py",
            "server/serving.py",
        ),
        requirements="scripts/formal/school_access_requirements.txt",
    ),
    FormalCheck(
        name="silero-lesson",
        script="scripts/formal/silero_lesson.py",
        baseline_files=("silero_lesson_baseline.json", "silero_native_baseline.json"),
        targets=(
            "server",
            "config.yaml",
            "requirements.txt",
            "scripts/formal/silero_contract.py",
            "scripts/formal/silero_native.py",
            "scripts/formal/requirements-silero.txt",
            "scripts/formal/morph_lesson.py",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
        ),
    ),
    FormalCheck(
        name="slow-student-continuity",
        script="scripts/formal/slow_student_continuity.py",
        targets=(
            "server",
            "config.yaml",
            "scripts/formal/morph_lesson.py",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
        ),
    ),
    FormalCheck(
        name="student-continuity",
        script="scripts/formal/student_continuity.py",
        targets=(
            "server",
            "config.yaml",
            "scripts/formal/morph_lesson.py",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
        ),
    ),
    FormalCheck(
        name="teacher-audio",
        script="scripts/formal/teacher_audio.py",
        baseline_files=("teacher_audio_baseline.json", "teacher_audio_browser_baseline.json"),
        targets=(
            "scripts/formal/teacher_audio.cjs",
            "scripts/formal/teacher_audio_browser.py",
            "web/teacher.js",
            "web/audio-worklet.js",
            "server",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
            "scripts/qa_native_browser.py",
            "scripts/qa_teacher_capture.js",
            "scripts/qa_browser.py",
            "tests/helpers.py",
            "web/student.js",
        ),
    ),
    FormalCheck(
        name="teacher-audio-resume",
        script="scripts/formal/teacher_audio_resume.py",
        targets=("web/teacher.js", "web/audio-worklet.js", "config.yaml", "server", "scripts/formal"),
    ),
    FormalCheck(
        name="teacher-continuity",
        script="scripts/formal/teacher_continuity.py",
        targets=(
            "server",
            "scripts/formal/morph_lesson.py",
            "scripts/formal/lesson_liveness.py",
            "scripts/formal/lesson_endurance.py",
        ),
    ),
    FormalCheck(
        name="teacher-lifecycle",
        script="scripts/formal/teacher_lifecycle.py",
        targets=(
            "server/lesson.py",
            "server/roster.py",
            "server/delivery.py",
            "server/pipeline.py",
            "server/main.py",
            "server/connection.py",
            "server/config.py",
            "server/ws_protocol.py",
        ),
    ),
    FormalCheck(
        name="teacher-microphone",
        script="scripts/formal/teacher_microphone.cjs",
        targets=("web/teacher.js",),
        requirements="",
        runner="node",
    ),
    FormalCheck(
        name="teacher-page-rejoin",
        script="scripts/formal/teacher_page_rejoin.py",
        targets=("config.yaml", "web", "server", "tests/integration/test_serving.py",
                 "scripts/formal/isolated_publication.py",
                 "scripts/formal/teacher_rejoin_media.js", "scripts/formal/lesson_audio_boundary_real.py"),
        requirements="scripts/formal/teacher_page_rejoin_requirements.txt",
    ),
    FormalCheck(
        name="teacher-recording-retry",
        script="scripts/formal/teacher_recording_retry.py",
        targets=(
            "scripts/formal/teacher_recording_retry.cjs",
            "server/caption_delivery.py",
            "web/teacher.js",
            "server/connection.py",
            "server/lesson.py",
            "server/recorder.py",
            "server/recording_files.py",
            "server/recording_windows.py",
            "server/roster.py",
            "server/delivery.py",
            "server/pipeline.py",
            "server/caption_history.py",
            "server/ws_protocol.py",
        ),
    ),
    FormalCheck(
        name="translation-backpressure",
        script="scripts/formal/translation_backpressure.py",
        targets=("config.yaml", "server", "scripts/formal", "scripts/make_fixture_audio.ps1"),
    ),
    FormalCheck(
        name="turn-assembly",
        script="scripts/formal/turn_assembly.py",
        targets=(
            "server/turn/assembler.py",
            "server/turn/boundary.py",
            "server/pipeline.py",
            "server/lesson.py",
            "server/config.py",
        ),
        requirements="",
    ),
    FormalCheck(
        name="vad-segmentation",
        script="scripts/formal/vad_segmentation.py",
        targets=("server/audio/vad.py", "server/pipeline.py"),
        requirements="",
    ),
    FormalCheck(
        name="ws-teacher-ingress",
        script="scripts/formal/ws_teacher_ingress.py",
        baseline_files=("ws_teacher_ingress_school_access_baseline.json",),
        targets=(
            "server/connection.py",
            "server/lesson.py",
            "server/roster.py",
            "server/rate_limit.py",
            "server/main.py",
            "server/ws_protocol.py",
            "server/source_access.py",
            "server/serving.py",
        ),
    ),
)

CHECKS_BY_NAME: dict[str, FormalCheck] = {c.name: c for c in CHECKS}


def checks_for_paths(paths: list[str]) -> list[FormalCheck]:
    matched = []
    for check in CHECKS:
        if any(check.matches(p) for p in paths):
            matched.append(check)
    return matched


def registry_violations(root: Path = ROOT, checks: tuple[FormalCheck, ...] = CHECKS) -> list[str]:
    errors: list[str] = []
    seen_names: set[str] = set()
    seen_scripts: set[str] = set()
    for check in checks:
        if check.name in seen_names:
            errors.append(f"duplicate check name: {check.name}")
        seen_names.add(check.name)
        if check.script in seen_scripts:
            errors.append(f"duplicate script in registry: {check.script}")
        seen_scripts.add(check.script)

        script_path = root / check.script
        if not script_path.is_file():
            errors.append(
                f"{check.name}: missing script {check.script} "
                f"(add the script or remove its entry in scripts/formal/run.py)"
            )
            continue

        if check.requirements and not (root / check.requirements).is_file():
            errors.append(
                f"{check.name}: missing requirements file {check.requirements}"
            )

        if not check.targets:
            errors.append(f"{check.name}: targets must not be empty")
        for target in check.targets:
            if not (root / target).exists():
                errors.append(
                    f"{check.name}: target path does not exist: {target} "
                    f"(update targets in scripts/formal/run.py)"
                )

        text = script_path.read_text(encoding="utf-8", errors="replace")
        match = re.search(r'SYNC_COMMIT\s*=\s*"([0-9a-f]{40})"', text)
        if match and match.group(1) != SYNC_COMMIT:
            errors.append(
                f"{check.name}: SYNC_COMMIT mismatch ({match.group(1)} != {SYNC_COMMIT}); "
                f"update scripts/formal/run.py SYNC_COMMIT or re-sync {check.script}"
            )

        for filename in check.baselines():
            path = root / filename
            try:
                baseline = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                errors.append(f"{check.name}: cannot read {filename}: {exc}")
                continue
            if not isinstance(baseline, dict) or baseline.get("sync_commit") != SYNC_COMMIT:
                errors.append(f"{check.name}: {filename} must match SYNC_COMMIT {SYNC_COMMIT}")
            elif baseline.get("status") != "PASS":
                errors.append(f"{check.name}: {filename} does not record a passing run")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="登録済みの有界検証を一覧表示")
    parser.add_argument("--check", action="store_true", help="レジストリの整合性を検証")
    parser.add_argument("--for", dest="paths", nargs="+", help="変更ファイルに該当する検証を表示")
    parser.add_argument("--git-diff", metavar="REF", help="git diff REF の変更ファイルから該当検証を選択")
    parser.add_argument("--name", nargs="+", help="名前で検証を選択")
    parser.add_argument("--run", action="store_true", help="選択した検証を実行する")
    args = parser.parse_args(argv)

    if args.check:
        errs = registry_violations(ROOT)
        for e in errs:
            print(e, file=sys.stderr)
        if not errs:
            print(f"OK: {len(CHECKS)} formal checks verified")
        return int(bool(errs))

    if args.list:
        for c in CHECKS:
            print(f"{c.name:28s} {c.script:42s} targets={len(c.targets)} baselines={','.join(c.baselines())}")
        return 0

    selected: list[FormalCheck] = []
    if args.name:
        for n in args.name:
            if n not in CHECKS_BY_NAME:
                print(f"unknown check: {n}", file=sys.stderr)
                return 2
            selected.append(CHECKS_BY_NAME[n])
    else:
        changed = list(args.paths or [])
        if args.git_diff:
            out = subprocess.check_output(
                ["git", "diff", "--name-only", args.git_diff],
                cwd=ROOT,
                text=True,
            )
            changed.extend(line.strip() for line in out.splitlines() if line.strip())
        if changed:
            selected = checks_for_paths(changed)
        else:
            parser.print_help()
            return 0

    for c in selected:
        cmd_str = " ".join(c.command())
        print(f"{c.name}: {cmd_str}")
        if args.run:
            proc = subprocess.run(c.command(), cwd=ROOT)
            if proc.returncode != 0:
                return proc.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
