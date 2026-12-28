"""配布パッケージ（zip）を開発機でビルドする（#46、ADR 0001）。

    .venv\\Scripts\\python scripts\\build_package.py

埋め込み版 Python 3.12 に依存・コード・Web・配布用の既定の設定・同梱モデル・
VC++ ランタイムのインストーラー・版情報を載せた本体領域（app）を組み立て、
自己検証がすべて通ったときだけ zip にする:

  (1) 同梱したネイティブDLLの依存先が「同梱物・Windows 標準・VC++ ランタイム」のどれか
  (2) 実エンジンのネイティブモジュールを同梱の Python で import できる
  (3) 同梱の llama.cpp が CPU を判定して命令セットを選ぶ作りで（AVX-512 前提でない、#52）、
      同梱の Python で選択ASR/MTをロード・warmupし、選択MTで翻訳できる
  (4) 同梱の Python から、フェイクのエンジン構成と一時的なデータルートでサーバーを起動し、
      準備完了のエンドポイントが 200 を返す

llama-cpp-python は PyPI 向けのビルド済み wheel（AVX-512 前提）を使わず、開発機の .venv と同じ版の
ソースを LLAMA_CPP_CMAKE_ARGS でビルドして作業領域にキャッシュする（初回のみ。Visual Studio
Build Tools の C++ が必要）。

作業領域と出力先は既定で %LOCALAPPDATA%/LinguaBridge 配下（GB級のため OneDrive の外、plan.md R-08）。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
from http.client import HTTPConnection
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

sys.dont_write_bytecode = True

import psutil
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.download_models import HAAS_PACKAGE_NAME, SPECS, ModelSpec, download_one  # noqa: E402
from server.config import AppConfig, load_config  # noqa: E402

EMBED_PYTHON_VERSION = "3.12.10"
EMBED_PYTHON_URL = (
    f"https://www.python.org/ftp/python/{EMBED_PYTHON_VERSION}/"
    f"python-{EMBED_PYTHON_VERSION}-embed-amd64.zip"
)
# 初回取得時に記録した値。展開後の python.exe の署名（Python Software Foundation）も確かめる
EMBED_PYTHON_SHA256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
VC_REDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"

SPECS_BY_NAME = {spec.name: spec for spec in SPECS}
CORE_NATIVE_MODULES = ("llama_cpp", "onnxruntime")
NATIVE_MODULES = CORE_NATIVE_MODULES
OPTIONAL_MODEL_PACKAGES: dict[str, tuple[str, ...]] = {
    "reazonspeech": ("sherpa-onnx",),
    "kotoba": ("faster-whisper",),
    "whisper-small": ("faster-whisper",),
    "nllb": ("ctranslate2", "transformers", "sentencepiece"),
    "nllb-tokenizer": ("transformers", "sentencepiece"),
}
OPTIONAL_MODEL_NATIVE_MODULES: dict[str, tuple[str, ...]] = {
    "reazonspeech": ("sherpa_onnx",),
    "kotoba": ("ctranslate2",),
    "whisper-small": ("ctranslate2",),
    "nllb": ("ctranslate2",),
}

# 依存先として許す Windows 標準のDLL。まっさらな Windows 11 にあるものだけを並べる。
# 未知の依存でビルドが止まったら、それが本当に Windows 標準か確かめてから足すこと
WINDOWS_SYSTEM_DLLS = frozenset({
    "advapi32.dll", "avicap32.dll", "bcrypt.dll", "bcryptprimitives.dll", "cabinet.dll",
    "cfgmgr32.dll", "combase.dll", "comctl32.dll", "comdlg32.dll", "crypt32.dll",
    "cryptbase.dll", "dbghelp.dll", "dnsapi.dll", "dwmapi.dll", "dxgi.dll", "d3d11.dll",
    "d3d12.dll", "gdi32.dll", "gdiplus.dll", "imagehlp.dll", "imm32.dll", "iphlpapi.dll",
    "kernel32.dll", "kernelbase.dll", "mpr.dll", "msi.dll", "msvcrt.dll", "mswsock.dll",
    "ncrypt.dll", "netapi32.dll", "normaliz.dll", "ntdll.dll", "ole32.dll", "oleaut32.dll",
    "pdh.dll", "powrprof.dll", "propsys.dll", "psapi.dll", "rpcrt4.dll", "secur32.dll",
    "setupapi.dll", "shell32.dll", "shlwapi.dll", "ucrtbase.dll", "user32.dll", "userenv.dll",
    "uxtheme.dll", "version.dll", "winhttp.dll", "wininet.dll", "winmm.dll", "wintrust.dll",
    "ws2_32.dll", "wtsapi32.dll",
})
# API セット（UCRT を含む）は Windows 10 以降の標準
WINDOWS_API_SET_PREFIXES = ("api-ms-win-", "ext-ms-win-")
# vc_redist.x64.exe が入れるもの。初回処理で同梱のインストーラーから入れる
VC_RUNTIME_DLLS = frozenset({
    "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll",
    "msvcp140_2.dll", "msvcp140_atomic_wait.dll", "msvcp140_codecvt_ids.dll",
    "concrt140.dll", "vccorlib140.dll", "vcomp140.dll", "vcamp140.dll",
})

CODE_FILES = (
    "scripts/__init__.py", "scripts/run.ps1", "scripts/launcher.ps1", "scripts/make_cert.py",
    "scripts/diagnose_windows.ps1", "scripts/network_interfaces.ps1",
    "scripts/first_run_admin.ps1", "scripts/os_setup.ps1",
)
READY_TIMEOUT_S = 120

# 起動時に CPU を判定し、命令セットごとの ggml-cpu-*.dll から動くものを読む作り（#52）。
# AVX-512 の無い CPU でも動き、AVX-512 のある CPU では AVX-512 版を使う。
# GGML_BACKEND_DIR が無いと ggml-cpu-*.dll は wheel の bin\ に入り、llama_cpp\lib の隣に来ない。
# PATH 型で渡すと CMake がビルド時のカレント基準の絶対パスに変え、wheel の外に置かれるので STRING 型
LLAMA_CPP_CMAKE_ARGS = (
    "-DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON -DGGML_BACKEND_DIR:STRING=llama_cpp/lib -DGGML_NATIVE=OFF "
    "-DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_TOOLS=OFF -DLLAMA_BUILD_SERVER=OFF"
)
# llama.cpp の Web UI。ビルドに使わず、パスが長く MAX_PATH を超えて展開に失敗する
LLAMA_CPP_SKIPPED_SOURCE = "vendor/llama.cpp/tools/ui/"
CPU_VARIANT_DLL = re.compile(r"ggml-cpu-[\w.]+\.dll", re.IGNORECASE)
HYMT_SAMPLE = "こんにちは。"
LLAMA_PROBE = """\
import json, sys
import llama_cpp
from server.mt.hymt_engine import load_cpu_backends
load_cpu_backends()
print(json.dumps({"system_info": llama_cpp.llama_print_system_info().decode()}), flush=True)
"""


class BuildError(Exception):
    """ビルドを止める理由。メッセージはそのまま開発者に見せる。"""


@dataclass(frozen=True)
class ModelBinding:
    name: str
    field: str
    gguf: bool = False


@dataclass(frozen=True)
class EngineChoice:
    section: str
    engine: str
    label: str
    models: tuple[ModelBinding, ...]


ENGINE_CHOICES = (
    EngineChoice("asr", "sherpa", "ReazonSpeech（高速・句読点なし）",
                 (ModelBinding("reazonspeech", "asr.sherpa.model"),)),
    EngineChoice("asr", "faster-whisper", "Kotoba（精度重視・CPUではReazonSpeechより遅い）",
                 (ModelBinding("kotoba", "asr.model"),)),
    EngineChoice("asr", "faster-whisper", "Whisper small（多言語）",
                 (ModelBinding("whisper-small", "asr.model"),)),
    EngineChoice("asr", "haas-onnx", "Haas-ja Kizuna int8（既定）",
                 (ModelBinding(HAAS_PACKAGE_NAME, "asr.haas_onnx.model"),)),
    EngineChoice("mt", "hy-mt2", "Hy-MT2（品質重視）",
                 (ModelBinding("hy-mt2", "mt.hy_mt2.gguf_path", gguf=True),)),
    EngineChoice("mt", "nllb", "NLLB（翻訳品質の既知課題 #53・非商用限定）",
                 (ModelBinding("nllb", "mt.nllb.model_dir"),
                  ModelBinding("nllb-tokenizer", "mt.nllb.tokenizer_dir"))),
)
MODEL_DEPENDENCIES = {
    choice.models[0].name: tuple(binding.name for binding in choice.models[1:])
    for choice in ENGINE_CHOICES if len(choice.models) > 1
}


def _config_field(config: AppConfig, field: str):
    value = config
    for part in field.split("."):
        value = getattr(value, part)
    return value


@dataclass(frozen=True)
class MissingModel:
    spec: ModelSpec
    directory: Path
    reason: str


class MissingModels(BuildError):
    def __init__(self, models: tuple[MissingModel, ...]):
        self.models = models
        super().__init__("\n".join(
            f"{item.spec.name}: {item.directory}（{item.reason}）\n"
            f"取得: .venv\\Scripts\\python scripts/download_models.py --only {item.spec.name}"
            for item in models
        ))


class BuildCancelled(Exception):
    pass


# ---- 純粋な判定（tests/unit/test_build_package.py） ------------------------------------------


def _is_known_system_dependency(name: str) -> bool:
    return (
        name in WINDOWS_SYSTEM_DLLS
        or name in VC_RUNTIME_DLLS
        or name.startswith(WINDOWS_API_SET_PREFIXES)
    )


def unknown_dependencies(
    imports: Mapping[str, Iterable[str]], bundled: Iterable[str],
) -> dict[str, list[str]]:
    """モジュールごとの依存先のうち、同梱物・Windows 標準・VC++ ランタイムのどれでもないもの。"""
    known = {name.lower() for name in bundled}
    unknown: dict[str, list[str]] = {}
    for module, dependencies in imports.items():
        missing = [
            dep for dep in dependencies
            if dep.lower() not in known and not _is_known_system_dependency(dep.lower())
        ]
        if missing:
            unknown[module] = missing
    return unknown


def llama_cpu_problem(system_info: str, lib_files: Iterable[str]) -> str | None:
    """同梱の llama.cpp が、AVX-512 の無い CPU で落ちる作りなら理由と直し方（#52）。"""
    if any(CPU_VARIANT_DLL.fullmatch(name) for name in lib_files):
        return None  # 起動時に CPU を判定して ggml-cpu-*.dll を選ぶ作り
    if "AVX512 = 1" not in system_info:
        return None
    return (
        "同梱の llama.cpp は AVX-512 を前提にビルドされていて、CPU を判定して命令を選ぶ作りでもありません。\n"
        "AVX-512 の無い CPU（近年の Intel の一般向け CPU の多く）では、翻訳モデルの読み込みで\n"
        "STATUS_ILLEGAL_INSTRUCTION（0xc000001d）になり、生徒に字幕が届きません（#52）。\n"
        f"  llama_print_system_info(): {system_info.strip()}\n"
        "直し方: PyPI のビルド済み wheel を同梱しないこと。build_package.py は LLAMA_CPP_CMAKE_ARGS\n"
        "（GGML_BACKEND_DL=ON・GGML_CPU_ALL_VARIANTS=ON）でソースからビルドした wheel を入れる。\n"
        "引数を変えた場合は戻すか、少なくとも -DGGML_NATIVE=OFF -DGGML_AVX512=OFF にする"
    )


def pinned_version(frozen: str, distribution: str) -> str:
    """pip list --format=freeze の出力から、ある配布物の版。"""
    for line in frozen.splitlines():
        name, _, version = line.partition("==")
        if re.sub(r"[-_.]+", "-", name).lower() == distribution:
            return version.strip()
    raise BuildError(
        f"開発機の .venv に {distribution} がありません（.venv\\Scripts\\pip install -r requirements-dev.txt）"
    )


def _visible_files(directory: Path) -> list[Path]:
    """ダウンロード作業領域（.cache 等の隠しファイル）を除いたファイル。"""
    return sorted(
        path for path in directory.rglob("*")
        if path.is_file() and not any(part.startswith(".") for part in path.relative_to(directory).parts)
    )


def _spec_files(spec: ModelSpec, directory: Path) -> tuple[list[Path], str | None]:
    """モデルの目録（download_models.SPECS）と照合した同梱ファイルと、欠けているもの。"""
    if not directory.is_dir():
        return [], "フォルダがありません"
    files = _visible_files(directory)
    if spec.kind == "gguf":
        matches = [f for f in files if fnmatch.fnmatch(f.name.lower(), spec.gguf_pattern.lower())]
        if len(matches) > 1:
            raise BuildError(f"{spec.name}: {spec.gguf_pattern} の候補が複数あります")
        return (matches, None) if matches else ([], f"{spec.gguf_pattern} がありません")
    if spec.allow_patterns is None:
        for name in ("model.bin", "config.json"):
            if not (directory / name).is_file():
                return [], f"{name} がありません"
        return (files, None) if files else ([], "ファイルがありません")
    chosen: list[Path] = []
    for pattern in spec.allow_patterns:
        matches = [f for f in files if fnmatch.fnmatch(f.relative_to(directory).as_posix(), pattern)]
        if not matches:
            return [], f"{pattern} がありません"
        chosen.extend(matches)
    if spec.min_bytes is not None and sum(file.stat().st_size for file in chosen) < spec.min_bytes:
        return [], f"ファイルの合計サイズが {spec.min_bytes} bytes 未満です"
    return chosen, None


@dataclass(frozen=True)
class BundleFile:
    source: Path
    relative: PurePosixPath
    bytes: int


@dataclass(frozen=True)
class BundledModel:
    spec: ModelSpec
    files: tuple[BundleFile, ...]
    required_by: tuple[str, ...]


@dataclass(frozen=True)
class BundlePlan:
    config_yaml: str
    models: tuple[BundledModel, ...]

    @property
    def total_bytes(self) -> int:
        return sum(file.bytes for model in self.models for file in model.files)


def _relative_path(value: str, field: str) -> PurePosixPath:
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or ":" in value or not path.parts:
        raise BuildError(f"{field}: モデル内の相対パスを指定してください: {value}")
    return path


def _check_packaged_dictionary(value: str | None, field: str) -> None:
    if not value:
        return
    relative = Path(value)
    source = ROOT / relative
    if (not relative.is_relative_to(Path("server")) or ".." in relative.parts
            or "__pycache__" in relative.parts or relative.suffix.lower() == ".pyc"
            or not source.resolve().is_relative_to((ROOT / "server").resolve())
            or not source.is_file()):
        raise BuildError(f"{field} は server/ 配下の同梱ファイルへの相対パスにしてください: {relative}")


def _load_build_config(config_path: Path, override: Path | None) -> AppConfig:
    for path in (config_path, override):
        if path is not None and not path.is_file():
            raise BuildError(f"設定ファイルがありません: {path}")
    try:
        return load_config(config_path, override=override)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise BuildError(f"設定を読み込めません: {exc}") from exc


def plan_bundle(
    config_path: Path, *, override: Path | None = None, models_dir: Path | None = None,
    include: tuple[str, ...] = (), exclude: tuple[str, ...] = (),
) -> BundlePlan:
    return _inspect_bundle(_load_build_config(config_path, override), models_dir=models_dir,
                           include=include, exclude=exclude)


def _check_model_links(directory: Path) -> None:
    for entry in (*directory.parents, directory, *directory.rglob("*")):
        if entry.is_symlink() or entry.is_junction():
            raise BuildError(f"モデル内のリンクは同梱できません: {entry}")


def _configured_choices(config: AppConfig) -> tuple[EngineChoice, ...]:
    if config.asr.engine == "haas-onnx" and config.asr.haas_onnx.quantization != "int8":
        raise BuildError("Haas-ja の配布には asr.haas_onnx.quantization: int8 を指定してください")
    choices = []
    for section in ("asr", "mt"):
        engine = getattr(config, section).engine
        candidates = [choice for choice in ENGINE_CHOICES
                      if choice.section == section and choice.engine == engine]
        if not candidates:
            raise BuildError(f"配布できない {section}.engine: {engine}")
        selected = None
        for choice in candidates:
            binding = choice.models[0]
            value = _config_field(config, binding.field)
            relative = _relative_path(value, binding.field)
            model_path = relative.parent if binding.gguf else relative
            if model_path.as_posix() == SPECS_BY_NAME[binding.name].subdir:
                selected = choice
                break
        if selected is None:
            field = candidates[0].models[0].field
            raise BuildError(f"{field}: 登録モデルと一致しないパスです: {_config_field(config, field)}")
        choices.append(selected)
    return tuple(choices)


def _distribution_values(config: AppConfig) -> dict:
    values = config.model_dump(mode="json")
    if "continue_threshold" not in config.vad.model_fields_set:
        del values["vad"]["continue_threshold"]
    return values


def _inspect_bundle(
    config: AppConfig, *, models_dir: Path | None = None,
    include: tuple[str, ...] = (), exclude: tuple[str, ...] = (),
) -> BundlePlan:
    root = (models_dir or config.models.resolved_dir).absolute()
    unknown = (set(include) | set(exclude)) - SPECS_BY_NAME.keys()
    if unknown:
        raise BuildError(f"未知のモデル名: {', '.join(sorted(unknown))}")
    if set(include) & set(exclude):
        raise BuildError("include/exclude に同じモデルがあります")
    required: dict[str, list[str]] = {}
    exact_gguf: Path | None = None
    for selected in _configured_choices(config):
        for binding in selected.models:
            relative = _relative_path(_config_field(config, binding.field), binding.field)
            model_path = relative.parent if binding.gguf else relative
            if model_path.as_posix() != SPECS_BY_NAME[binding.name].subdir:
                raise BuildError(f"{binding.field}: 登録モデルと一致しないパスです: {relative}")
            if binding.gguf:
                if relative.suffix.lower() != ".gguf":
                    raise BuildError(f"{binding.field}: GGUF を指定してください")
                exact_gguf = root / Path(relative)
            required.setdefault(binding.name, []).append(binding.field)
    for name in include:
        required.setdefault(name, []).append("--include-model")
    for name in tuple(required):
        for dependency in MODEL_DEPENDENCIES.get(name, ()):
            required.setdefault(dependency, []).append(f"{name} の依存")
    for name in exclude:
        if name in required:
            raise BuildError(f"{name} は {', '.join(required[name])} が必要としています。除外できません")
    if config.asr.engine == "haas-onnx":
        _check_packaged_dictionary(config.asr.haas_onnx.hotwords_file, "asr.haas_onnx.hotwords_file")
    if config.mt.engine == "hy-mt2":
        _check_packaged_dictionary(config.mt.glossary_file, "mt.glossary_file")
    if "reazonspeech" in required and config.asr.engine in ("haas-onnx", "sherpa"):
        if config.asr.engine == "haas-onnx":
            model_path = _relative_path(config.asr.sherpa.model, "asr.sherpa.model")
            if model_path.as_posix() != SPECS_BY_NAME["reazonspeech"].subdir:
                raise BuildError(f"asr.sherpa.model: 登録モデルと一致しないパスです: {model_path}")
        _check_packaged_dictionary(config.asr.sherpa.hotwords_file, "asr.sherpa.hotwords_file")
    models = []
    missing = []
    for name in sorted(required):
        spec = SPECS_BY_NAME[name]
        directory = root / spec.subdir
        _check_model_links(directory)
        if name == "hy-mt2" and exact_gguf is not None:
            found = [exact_gguf] if exact_gguf.is_file() else []
            problem = None if found else f"{exact_gguf.name} がありません"
        else:
            found, problem = _spec_files(spec, directory)
        if problem:
            missing.append(MissingModel(spec, directory, problem))
            continue
        files = []
        for source in sorted(set(found)):
            relative = source.relative_to(root)
            if not source.resolve().is_relative_to(root.resolve()):
                raise BuildError(f"モデル内のリンク/外部パスは同梱できません: {source}")
            files.append(BundleFile(source, PurePosixPath(relative.as_posix()), source.stat().st_size))
        models.append(BundledModel(spec, tuple(files), tuple(required[name])))
    if missing:
        raise MissingModels(tuple(missing))
    distribution = config.model_copy(deep=True)
    distribution.models.dir = "models/"
    return BundlePlan(yaml.safe_dump(_distribution_values(distribution), allow_unicode=True,
                                     sort_keys=False), tuple(models))


def required_optional_packages(plan: BundlePlan) -> tuple[str, ...]:
    """同梱計画に含まれる任意エンジン用 pip パッケージ一覧（重複排除・順序安定）。"""
    packages: list[str] = []
    for model in plan.models:
        for pkg in OPTIONAL_MODEL_PACKAGES.get(model.spec.name, ()):
            if pkg not in packages:
                packages.append(pkg)
    return tuple(packages)


def required_native_modules(plan: BundlePlan) -> tuple[str, ...]:
    """同梱計画で import 検証すべきネイティブモジュール一覧。"""
    modules: list[str] = list(CORE_NATIVE_MODULES)
    for model in plan.models:
        for mod in OPTIONAL_MODEL_NATIVE_MODULES.get(model.spec.name, ()):
            if mod not in modules:
                modules.append(mod)
    return tuple(modules)


def non_commercial_models(plan: BundlePlan) -> tuple[str, ...]:
    """非商用ライセンス（CC-BY-NC 等）のモデル名一覧。"""
    return tuple(
        model.spec.name for model in plan.models
        if "NC" in model.spec.license.upper().split("-")
    )


def render_plan(plan: BundlePlan) -> str:
    lines = []
    for model in plan.models:
        size = sum(file.bytes for file in model.files)
        lines.append(f"{model.spec.name}: {size} bytes ({', '.join(model.required_by)})")
        lines.extend(f"  {file.relative}: {file.bytes} bytes <- {file.source}" for file in model.files)
    optional = required_optional_packages(plan)
    if optional:
        lines.append(f"任意エンジン追加パッケージ: {', '.join(optional)}")
    nc_models = non_commercial_models(plan)
    if nc_models:
        lines.append(
            f"[注意] 非商用ライセンス（CC-BY-NC 4.0）のモデルを含みます: {', '.join(nc_models)}。"
            "商用利用には使用しないでください。"
        )
    lines.append(f"モデルpayload合計: {plan.total_bytes} bytes（ZIP全体の容量ではありません）")
    return "\n".join(lines)


def _answer(prompt: str) -> str:
    answer = input(prompt).strip()
    if answer.lower() == "q":
        raise BuildCancelled
    return answer


def _numbers(prompt: str, count: int, *, multiple: bool = False) -> tuple[int, ...]:
    while True:
        answer = _answer(prompt)
        if not answer:
            return ()
        parts = answer.split(",") if multiple else [answer]
        if all(part.strip().isascii() and part.strip().isdigit() for part in parts):
            values = tuple(int(part.strip()) for part in parts)
            if all(1 <= value <= count for value in values):
                return tuple(dict.fromkeys(values))
        print(f"1〜{count} の番号を入力してください" + ("（複数はカンマ区切り）。" if multiple else "。"))


def _confirm(prompt: str) -> None:
    while True:
        answer = _answer(prompt + " [y/N、qで中止]: ").lower()
        if answer in ("y", "yes", "はい"):
            return
        if answer in ("", "n", "no", "いいえ"):
            raise BuildCancelled
        print("y または n を入力してください。")


def _interactive_config(config: AppConfig) -> tuple[AppConfig, tuple[str, ...]]:
    selected = config.model_copy(deep=True)
    print("配布パッケージの作成。Enterは現在設定を維持、qで中止します。")
    for section, title in (("asr", "音声認識"), ("mt", "翻訳")):
        choices = [choice for choice in ENGINE_CHOICES if choice.section == section]
        print(f"\n{title}（現在: {getattr(selected, section).engine}）")
        for number, choice in enumerate(choices, 1):
            licenses = ", ".join(dict.fromkeys(SPECS_BY_NAME[b.name].license for b in choice.models))
            print(f"  {number}. {choice.label} [{licenses}]")
        numbers = _numbers("番号 [Enter: 現在設定]: ", len(choices))
        if not numbers:
            continue
        choice = choices[numbers[0] - 1]
        getattr(selected, section).engine = choice.engine
        for binding in choice.models:
            if binding.gguf:
                continue
            parent, _, field = binding.field.rpartition(".")
            setattr(_config_field(selected, parent), field, SPECS_BY_NAME[binding.name].subdir)
        if choice.engine == "haas-onnx":
            selected.asr.haas_onnx.quantization = "int8"
            if selected.asr.haas_onnx.cpu_threads is None:
                selected.asr.haas_onnx.cpu_threads = 6
        if choice.models[0].name == "kotoba":
            profile = _load_build_config(ROOT / "config.yaml", ROOT / "config.accuracy.yaml")
            selected.vad.pre_roll_ms = profile.vad.pre_roll_ms
            print(f"Kotoba用のaccuracy profileを適用: vad.pre_roll_ms={selected.vad.pre_roll_ms}。"
                  "CPUでの認識はReazonSpeechより遅くなります。")
    active = {binding.name for choice in _configured_choices(selected) for binding in choice.models}
    print("\n追加同梱（起動エンジンは変わりません。Enter: なし）。NLLBは品質課題 #53 があります。")
    for number, spec in enumerate(SPECS, 1):
        dependencies = MODEL_DEPENDENCIES.get(spec.name, ())
        note = f"、依存 {', '.join(dependencies)} は自動追加" if dependencies else ""
        status = "（起動設定で同梱必須）" if spec.name in active else ""
        print(f"  {number}. {spec.name}{status} [{spec.license}]{note}")
    numbers = _numbers("番号（例 1,3） [Enter: なし]: ", len(SPECS), multiple=True)
    return AppConfig.model_validate(_distribution_values(selected)), tuple(SPECS[n - 1].name for n in numbers)


@contextmanager
def _interactive_work_lock(work_dir: Path):
    work_dir.mkdir(parents=True, exist_ok=True)
    with (work_dir / "interactive.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BuildError(f"同じ作業領域で対話ビルドが実行中です: {work_dir}") from exc
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def interactive_build(
    config: AppConfig, *, models_dir: Path | None, work_dir: Path, out_dir: Path,
    include: tuple[str, ...] = (), exclude: tuple[str, ...] = (), plan_only: bool = False,
) -> Path | None:
    config, extras = _interactive_config(config)
    folder = _answer(f"\nZIPの出力フォルダー [Enter: {out_dir}]: ")
    if folder:
        out_dir = Path(os.path.expandvars(folder.strip('"'))).expanduser()
    out_dir = out_dir.absolute()
    print(f"出力先: {out_dir}（実ビルド時に固有サブフォルダーを作成）")
    print(f"起動設定: ASR={config.asr.engine}, MT={config.mt.engine}, "
          f"vad.pre_roll_ms={config.vad.pre_roll_ms}")
    try:
        plan = _inspect_bundle(config, models_dir=models_dir, include=include + extras, exclude=exclude)
    except MissingModels as missing:
        print("\n選択モデルが不足しています。取得前の正確なbytesは不明です。")
        for item in missing.models:
            print(f"  {item.spec.name} [{item.spec.license}]: {item.directory}（{item.reason}）")
        if plan_only:
            print("プレビューのため取得・書き込みは行いません。")
            raise
        _confirm("表示した不足モデルだけをダウンロードしますか？")
        root = (models_dir or config.models.resolved_dir).absolute()
        for item in missing.models:
            _check_model_links(item.directory)
            try:
                download_one(item.spec, root)
            except Exception as exc:
                raise BuildError(f"{item.spec.name} の取得に失敗しました: {exc}") from exc
        plan = _inspect_bundle(config, models_dir=models_dir, include=include + extras, exclude=exclude)
    print("\n" + render_plan(plan))
    if plan_only:
        print("プレビュー完了。取得・書き込みは行いません。")
        return None
    _confirm("この設定とモデルでビルドを開始しますか？")
    out_dir.mkdir(parents=True, exist_ok=True)
    run_out = Path(tempfile.mkdtemp(prefix="build-", dir=out_dir))
    return build(work_dir, run_out, plan)


# ---- ビルドの各段階 --------------------------------------------------------------------------


def _step(message: str) -> None:
    print(f"\n=== {message} ===", flush=True)


def _run(command: list[str], what: str, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(command, **kwargs)
    if result.returncode != 0:
        raise BuildError(f"{what} に失敗しました（終了コード {result.returncode}）")
    return result


def _download(url: str, dest: Path) -> Path:
    """dest が無ければ取得する（作業領域にキャッシュし、再ビルドでは取りに行かない）。"""
    if dest.is_file():
        print(f"キャッシュを使用: {dest}")
        return dest
    print(f"取得: {url}")
    partial = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(url, timeout=120) as response, partial.open("wb") as out:
            shutil.copyfileobj(response, out)
    except (OSError, urllib.error.URLError) as exc:
        raise BuildError(f"{url} を取得できませんでした: {exc}") from exc
    partial.replace(dest)
    return dest


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def install_embedded_python(cache: Path, python_dir: Path) -> Path:
    archive = _download(EMBED_PYTHON_URL, cache / Path(EMBED_PYTHON_URL).name)
    if _sha256(archive) != EMBED_PYTHON_SHA256:
        archive.unlink()
        raise BuildError(f"{archive.name} のハッシュが固定値と一致しません（取得し直してください）")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(python_dir)
    # 埋め込み版は ._pth で sys.path を固定する。site-packages と app（コードの置き場）を足し、
    # site を有効にする（依存パッケージの .pth を処理させる）
    python = python_dir / "python.exe"
    _require_signature(python, "Python Software Foundation")
    (pth,) = python_dir.glob("python3*._pth")
    lines = [line for line in pth.read_text(encoding="utf-8").splitlines() if "import site" not in line]
    pth.write_text("\n".join([*lines, "Lib\\site-packages", "..", "import site", ""]), encoding="utf-8")
    return python


def venv_frozen() -> str:
    return _run(
        [sys.executable, "-m", "pip", "list", "--format=freeze", "--exclude-editable",
         "--disable-pip-version-check"],
        "開発機の依存の版の取得", capture_output=True, encoding="utf-8",
    ).stdout


def _pypi_sdist(distribution: str, version: str) -> tuple[str, str]:
    url = f"https://pypi.org/pypi/{distribution}/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            release = json.load(response)
    except (OSError, urllib.error.URLError) as exc:
        raise BuildError(f"{url} を取得できませんでした: {exc}") from exc
    for item in release["urls"]:
        if item["packagetype"] == "sdist":
            return item["url"], item["digests"]["sha256"]
    raise BuildError(f"{distribution} {version} のソース配布物が PyPI にありません")


def build_llama_cpp_wheel(cache: Path, version: str) -> Path:
    """LLAMA_CPP_CMAKE_ARGS で llama-cpp-python をソースからビルドする（#52）。

    版と引数ごとにキャッシュし、再ビルドでは同じ wheel を使う。
    """
    key = hashlib.sha256(LLAMA_CPP_CMAKE_ARGS.encode("utf-8")).hexdigest()[:8]
    wheels = cache / f"llama-cpp-python-{version}-{key}"
    built = sorted(wheels.glob("llama_cpp_python-*.whl"))
    if built:
        print(f"キャッシュを使用: {built[0]}")
        return built[0]
    url, sha256 = _pypi_sdist("llama-cpp-python", version)
    sdist = _download(url, cache / Path(url).name)
    if _sha256(sdist) != sha256:
        sdist.unlink()
        raise BuildError(f"{sdist.name} のハッシュが PyPI の値と一致しません（取得し直してください）")
    source_root = cache / "llama-cpp-python-src"
    shutil.rmtree(source_root, ignore_errors=True)
    with tarfile.open(sdist) as archive:
        members = [
            member for member in archive.getmembers()
            if LLAMA_CPP_SKIPPED_SOURCE not in member.name
        ]
        archive.extractall(source_root, members=members, filter="data")
    (source,) = source_root.iterdir()
    print(f"llama-cpp-python {version} をビルド（数十分。CMAKE_ARGS={LLAMA_CPP_CMAKE_ARGS}）")
    result = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(source), "--no-deps", "-w", str(wheels),
         "--disable-pip-version-check",
         f"--config-settings=build-dir={cache / 'llama-cpp-python-build'}"],
        env={**os.environ, "CMAKE_ARGS": LLAMA_CPP_CMAKE_ARGS},
    )
    built = sorted(wheels.glob("llama_cpp_python-*.whl"))
    if result.returncode != 0 or not built:
        raise BuildError(
            f"llama-cpp-python のビルドに失敗しました（終了コード {result.returncode}）。"
            "Visual Studio Build Tools 2022 の「C++ によるデスクトップ開発」が要ります"
        )
    return built[0]


def install_dependencies(
    site_packages: Path,
    work_dir: Path,
    frozen: str,
    llama_wheel: Path,
    *,
    optional_packages: Iterable[str] = (),
) -> None:
    # 開発機の Python（3.12・win_amd64）の pip で、同じ ABI の wheel だけを同梱先に入れる。
    # 版は開発機の .venv に入っているもの（テストを通した版）に揃える。
    # 標準構成では requirements.txt のみ同梱し、未使用エンジン・非商用 NLLB 依存は除外する。
    # llama-cpp-python だけは、同じ版をソースからビルドした wheel を渡す（#52）
    constraints = work_dir / "constraints.txt"
    constraints.write_text(frozen, encoding="utf-8")
    extras = tuple(optional_packages)
    for pkg in extras:
        pinned_version(frozen, pkg)
    cmd = [
        sys.executable, "-m", "pip", "install", "--target", str(site_packages),
        "--only-binary=:all:", "--no-warn-script-location", "--disable-pip-version-check",
        "-r", str(ROOT / "requirements.txt"), "-c", str(constraints), str(llama_wheel),
        *extras,
    ]
    _run(cmd, "依存パッケージの同梱")
    # --target では wheel のデータ領域・コンソールスクリプトが site-packages\bin に落ちる。
    # 読み込まれない（llama_cpp は llama_cpp\lib の DLL を使う）うえ、llama.cpp の CLI 用
    # llama-common.dll は同梱しない OpenSSL に依存するので運ばない
    shutil.rmtree(site_packages / "bin", ignore_errors=True)


def copy_code(app: Path, stage: Path) -> None:
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(ROOT / "server", app / "server", ignore=ignore)
    shutil.copytree(ROOT / "web", app / "web", ignore=ignore)
    for relative in CODE_FILES:
        target = app / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    shutil.copy2(ROOT / "start.bat", stage / "start.bat")


def write_distribution_config(plan: BundlePlan, dest: Path) -> None:
    dest.write_bytes(plan.config_yaml.encode("utf-8"))


def copy_models(plan: BundlePlan, dest: Path) -> None:
    expected = {file.relative.as_posix(): file.bytes for model in plan.models for file in model.files}
    for model in plan.models:
        for file in model.files:
            if file.source.stat().st_size != file.bytes:
                raise BuildError(f"計画後にモデルのサイズが変わりました: {file.source}")
            target = dest / Path(file.relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file.source, target)
    actual = {path.relative_to(dest).as_posix(): path.stat().st_size for path in dest.rglob("*") if path.is_file()}
    if actual != expected:
        raise BuildError("コピーしたモデルのファイル集合/サイズが計画と一致しません")
    manifest = {
        model.spec.name: {
            "repo_id": model.spec.repo_id, "license": model.spec.license,
            "note": model.spec.note, "path": model.spec.subdir,
            "files": [file.relative.as_posix() for file in model.files],
            "bytes": sum(file.bytes for file in model.files),
            **model.spec.provenance(),
        }
        for model in plan.models
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_vc_redist(cache: Path, dest: Path) -> None:
    installer = _download(VC_REDIST_URL, cache / "vc_redist.x64.exe")
    try:
        _require_signature(installer, "Microsoft Corporation")
    except BuildError:
        installer.unlink()  # 次のビルドで取り直す
        raise
    shutil.copy2(installer, dest)


def _require_signature(path: Path, organization: str) -> None:
    """Authenticode 署名が有効で、署名者が organization であること。"""
    signature = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         f"$s = Get-AuthenticodeSignature -LiteralPath '{path}'; "
         "\"$($s.Status)|$($s.SignerCertificate.Subject)\""],
        env={key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"},
        capture_output=True, encoding="utf-8",
    ).stdout.strip()
    status, _, subject = signature.partition("|")
    if status != "Valid" or f"O={organization}" not in subject:
        raise BuildError(f"{path.name} の署名を確認できませんでした: {signature or '取得失敗'}")


def git_commit() -> tuple[str, bool]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, encoding="utf-8", check=True
        ).stdout.strip()

    try:
        return git("rev-parse", "HEAD"), bool(git("status", "--porcelain"))
    except (OSError, subprocess.CalledProcessError) as exc:
        raise BuildError(f"コミットを取得できませんでした: {exc}") from exc


def write_version(app: Path, built_at: datetime, commit: str, dirty: bool, plan: BundlePlan) -> dict:
    version = {
        "built_at": built_at.isoformat(timespec="seconds"),
        "commit": commit,
        "dirty": dirty,  # 未コミットの変更を含んだビルドか
        "python": EMBED_PYTHON_VERSION,
        "models": [model.spec.name for model in plan.models],
        "optional_packages": list(required_optional_packages(plan)),
        "non_commercial_models": list(non_commercial_models(plan)),
        "model_bytes": plan.total_bytes,
        "config_sha256": hashlib.sha256(plan.config_yaml.encode("utf-8")).hexdigest(),
    }
    (app / "version.json").write_text(json.dumps(version, indent=2), encoding="utf-8")
    return version


# ---- 自己検証 --------------------------------------------------------------------------------


def native_imports(app: Path) -> tuple[dict[str, list[str]], list[str]]:
    """同梱した全ネイティブモジュールの import テーブルと、同梱物のファイル名。"""
    import pefile  # type: ignore[import-untyped]

    binaries = [p for p in app.rglob("*") if p.suffix.lower() in {".dll", ".pyd", ".exe"}]
    imports: dict[str, list[str]] = {}
    for binary in binaries:
        if binary.suffix.lower() == ".exe":
            continue  # vc_redist などのインストーラー・ランチャーは読み込まれるモジュールではない
        try:
            pe = pefile.PE(str(binary), fast_load=True)
            pe.parse_data_directories(
                directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]]
            )
        except pefile.PEFormatError as exc:
            raise BuildError(f"DLL を解析できません: {binary}: {exc}") from exc
        imports[binary.relative_to(app).as_posix()] = [
            entry.dll.decode("ascii", "replace") for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", [])
        ]
        pe.close()
    return imports, [binary.name for binary in binaries]


def verify_dll_dependencies(app: Path) -> None:
    imports, bundled = native_imports(app)
    unknown = unknown_dependencies(imports, bundled)
    if unknown:
        lines = [f"  {module}: {', '.join(deps)}" for module, deps in sorted(unknown.items())]
        raise BuildError(
            "同梱物・Windows 標準・VC++ ランタイムのどれでもない依存先があります"
            "（サーバーPCで DLL が見つからず止まります）:\n" + "\n".join(lines)
        )
    print(f"DLL 依存: {len(imports)} モジュールすべて既知の依存先のみ")


def _clean_env() -> dict[str, str]:
    """開発機の Python 設定を同梱の Python に持ち込まない。"""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}


def verify_native_modules(python: Path, modules: Iterable[str] = CORE_NATIVE_MODULES) -> None:
    module_list = tuple(modules)
    _run(
        [str(python), "-B", "-c", f"import {', '.join(module_list)}"],
        f"同梱の Python での import（{', '.join(module_list)}）",
        env=_clean_env(),
    )
    print(f"import: {', '.join(module_list)}")


def verify_llama_cpp(app: Path, python: Path) -> None:
    result = subprocess.run(
        [str(python), "-B", "-c", LLAMA_PROBE, str(app / "config.yaml"), HYMT_SAMPLE],
        env=_clean_env(), capture_output=True, encoding="utf-8", errors="replace",
    )
    reports: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if line.startswith("{"):
            reports.update(json.loads(line))
    lib_files = [path.name for path in (app / "python" / "Lib" / "site-packages" / "llama_cpp" / "lib").iterdir()]
    if "system_info" in reports:
        problem = llama_cpu_problem(reports["system_info"], lib_files)
        if problem is not None:
            raise BuildError(problem)
    if result.returncode != 0 or not reports.get("system_info"):
        raise BuildError(
            f"同梱の Python で llama.cpp の CPU 対応を確認できませんでした（終了コード {result.returncode}）:\n"
            + (result.stdout + result.stderr)[-4000:]
        )
    variants = sum(1 for name in lib_files if CPU_VARIANT_DLL.fullmatch(name))
    kind = f"CPU 判定版（{variants} 種の ggml-cpu-*.dll）" if variants else "CPU 判定なし・AVX-512 不使用"
    print(f"llama.cpp: {kind}。この開発機での命令セット: {reports['system_info'].strip()}")



SELECTED_ENGINES_PROBE = """\
import json, sys
from server.config import load_config
from server.engines import build_asr_engine, build_mt_engine
config = load_config(sys.argv[1])
asr = build_asr_engine(config)
asr.warmup()
del asr
active_asr = config.asr.engine
manifest = config.models.resolved_dir / "manifest.json"
bundled = json.loads(manifest.read_text(encoding="utf-8"))
if active_asr == "haas-onnx" and "reazonspeech" in bundled:
    config.asr.engine = "sherpa"
    reazon = build_asr_engine(config)
    reazon.warmup()
    del reazon
    config.asr.engine = active_asr
mt = build_mt_engine(config)
mt.warmup()
translation = mt.translate(sys.argv[2], config.language_codes[0])
assert isinstance(translation, str) and translation.strip(), "翻訳が空です"
print(json.dumps({"asr": config.asr.engine, "mt": config.mt.engine, "translation": translation}), flush=True)
"""


def verify_selected_engines(app: Path, python: Path) -> None:
    result = subprocess.run(
        [str(python), "-B", "-c", SELECTED_ENGINES_PROBE, str(app / "config.yaml"), HYMT_SAMPLE],
        env=_clean_env(),
        capture_output=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        raise BuildError(
            f"選択ASR/MTのロード・warmup・翻訳に失敗しました（終了コード {result.returncode}）:\n"
            + (result.stdout + result.stderr)[-4000:]
        )
    print(result.stdout.strip())


def server_ports() -> tuple[int, int]:
    with socket.socket() as http, socket.socket() as https:
        http.bind(("127.0.0.1", 0))
        https.bind(("127.0.0.1", 0))
        return http.getsockname()[1], https.getsockname()[1]


def owned_server_port(server: subprocess.Popen, url: str) -> int:
    """仮想環境のランチャーでは、子プロセスが実際に待ち受ける。"""
    target = urllib.parse.urlsplit(url)
    port = target.port
    if target.hostname != "127.0.0.1" or not port:
        raise ValueError("自己検証専用のループバック URL が必要です")
    try:
        root = psutil.Process(server.pid)
        for process in (root, *root.children(recursive=True)):
            connections = getattr(process, "net_connections", None) or process.connections
            if any(
                conn.status == psutil.CONN_LISTEN
                and conn.laddr in (("127.0.0.1", port), ("0.0.0.0", port))
                for conn in connections(kind="tcp4")
            ) and server.poll() is None:
                return port
    except psutil.NoSuchProcess:
        pass
    raise ConnectionError(f"自己検証サーバーがポート {port} で待ち受けていません")


def probe_server(server: subprocess.Popen, url: str, timeout: float) -> tuple[int, bytes]:
    port = owned_server_port(server, url)
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", urllib.parse.urlsplit(url).path)
        with connection.getresponse() as response:
            return response.status, response.read()
    finally:
        connection.close()


def _advertise_ip() -> str:
    from server.network import list_addresses

    usable = [item.ip for item in list_addresses() if item.usable]
    if not usable:
        raise BuildError("自己検証でサーバーを起動するには、稼働中のネットワークが1つ必要です")
    return usable[0]


def verify_server_ready(app: Path, python: Path) -> None:
    http_port, https_port = server_ports()
    with tempfile.TemporaryDirectory(prefix="linguabridge-selfcheck-") as temp:
        data = Path(temp)
        override = data / "config.yaml"
        override.write_text(
            f"server: {{ http_port: {http_port}, https_port: {https_port}, "
            "cert_dir: certs, cert_file: cert.pem, key_file: key.pem }\n"
            "asr: { engine: fake }\nmt: { engine: fake }\n",
            encoding="utf-8",
        )
        log = data / "server.log"
        with log.open("wb") as out:
            server = subprocess.Popen(
                [str(python), "-B", "-m", "server.main",
                 "--config", str(app / "config.yaml"), "--config-override", str(override),
                 "--data-root", str(data), "--advertise-ip", _advertise_ip()],
                cwd=data, env=_clean_env(), stdout=out, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            try:
                status = _wait_ready(f"http://127.0.0.1:{http_port}/ready", server)
            finally:
                children = []
                try:
                    try:
                        children = psutil.Process(server.pid).children(recursive=True)
                    except psutil.NoSuchProcess:
                        pass
                finally:
                    try:
                        try:
                            server.kill()
                        finally:
                            server.wait(timeout=30)
                    finally:
                        _, alive = psutil.wait_procs(children, timeout=30)
                        if alive:
                            for child in alive:
                                try:
                                    child.kill()
                                except psutil.Error:
                                    pass
                            _, remaining = psutil.wait_procs(alive, timeout=30)
                            raise BuildError(
                                "自己検証サーバーの子プロセスが終了期限を超えました"
                                f"（強制終了後の残存PID: {[child.pid for child in remaining]}）"
                            )
        if status != 200:
            raise BuildError(
                f"同梱の Python でサーバーが準備完了になりませんでした（/ready: {status}）。ログ:\n"
                + log.read_text(encoding="utf-8", errors="replace")[-4000:]
            )
    print(f"サーバー: /ready 200（フェイクのエンジン構成・一時的なデータルート）")


def _wait_ready(url: str, server: subprocess.Popen) -> int | str:
    deadline = time.monotonic() + READY_TIMEOUT_S
    status: int | str = "応答なし"
    while time.monotonic() < deadline:
        if server.poll() is not None:
            return f"プロセスが終了（終了コード {server.returncode}）"
        try:
            status, _ = probe_server(server, url, timeout=2)
            if status == 200:
                return status
        except OSError as exc:
            status = str(exc)
        time.sleep(0.5)
    return f"{READY_TIMEOUT_S}秒以内に 200 にならず（最後: {status}）"


# ---- zip 化 ----------------------------------------------------------------------------------


def write_zip(stage: Path, dest: Path) -> None:
    partial = dest.with_suffix(".zip.part")
    with zipfile.ZipFile(partial, "w", allowZip64=True) as bundle:
        for path in sorted(stage.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(stage)
            # モデルは圧縮が効かないので格納のみ（ビルド時間を抑える）
            method = zipfile.ZIP_STORED if relative.parts[:2] == ("app", "models") else zipfile.ZIP_DEFLATED
            bundle.write(path, relative.as_posix(), compress_type=method)
    partial.replace(dest)


def build(work_dir: Path, out_dir: Path, plan: BundlePlan) -> Path:
    built_at = datetime.now(timezone.utc).astimezone()
    commit, dirty = git_commit()
    cache = work_dir / "cache"
    stage = work_dir / "stage"
    app = stage / "app"
    cache.mkdir(parents=True, exist_ok=True)
    if stage.exists():
        shutil.rmtree(stage)
    app.mkdir(parents=True)

    frozen = venv_frozen()
    _step("llama-cpp-python（CPU 判定版）")
    llama_wheel = build_llama_cpp_wheel(cache, pinned_version(frozen, "llama-cpp-python"))
    _step(f"埋め込み版 Python {EMBED_PYTHON_VERSION}")
    python = install_embedded_python(cache, app / "python")
    _step("依存パッケージ")
    optional_packages = required_optional_packages(plan)
    if optional_packages:
        install_dependencies(
            app / "python" / "Lib" / "site-packages",
            work_dir,
            frozen,
            llama_wheel,
            optional_packages=optional_packages,
        )
    else:
        install_dependencies(app / "python" / "Lib" / "site-packages", work_dir, frozen, llama_wheel)
    _step("コード・Web・既定の設定")
    copy_code(app, stage)
    write_distribution_config(plan, app / "config.yaml")
    _step("モデル")
    copy_models(plan, app / "models")
    _step("VC++ ランタイムのインストーラー")
    fetch_vc_redist(cache, app / "vc_redist.x64.exe")
    _step("版情報")
    version = write_version(app, built_at, commit, dirty, plan)
    print(json.dumps(version, ensure_ascii=False))

    _step("自己検証 (1) ネイティブDLLの依存")
    verify_dll_dependencies(app)
    _step("自己検証 (2) 実エンジンのネイティブモジュール")
    native_modules = required_native_modules(plan)
    if native_modules == CORE_NATIVE_MODULES:
        verify_native_modules(python)
    else:
        verify_native_modules(python, native_modules)
    _step("自己検証 (3) llama.cpp の CPU 対応")
    verify_llama_cpp(app, python)
    verify_selected_engines(app, python)
    _step("自己検証 (4) 同梱の Python でサーバーの準備完了")
    verify_server_ready(app, python)

    _step("zip 化")
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = "-dirty" if dirty else ""
    dest = out_dir / f"LiveTranslation-{built_at:%Y%m%d-%H%M}-{commit[:7]}{suffix}.zip"
    write_zip(stage, dest)
    return dest


def main() -> int:
    local = Path(os.path.expandvars("%LOCALAPPDATA%")) / "LinguaBridge"
    parser = argparse.ArgumentParser(
        description="配布パッケージの zip をビルドする（#46）",
        epilog="モデル名: " + ", ".join(SPECS_BY_NAME),
    )
    parser.add_argument("--work-dir", type=Path, default=None,
                        help="作業領域（取得物のキャッシュと組み立て中の app）")
    parser.add_argument("--out-dir", type=Path, default=local / "dist", help="zip の出力先")
    parser.add_argument("--models-dir", type=Path, default=None,
                        help="同梱するモデルの取得元（既定: config.yaml の models.dir）")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml", help="基底設定")
    parser.add_argument("--config-override", type=Path, help="基底設定へ重ねる部分設定")
    parser.add_argument("--include-model", action="append", default=[], metavar="NAME", help="追加同梱（複数可。nllbはtokenizerも追加）")
    parser.add_argument("--exclude-model", action="append", default=[], metavar="NAME", help="同梱禁止（必須モデルならエラー）")
    parser.add_argument("--plan", action="store_true", help="通信・書込なしでローカル同梱計画とbytesを表示")
    parser.add_argument("--interactive", action="store_true", help="日本語で起動モデル・追加同梱・出力先を選ぶ")
    args = parser.parse_args()
    work_dir = args.work_dir or local / ("build-interactive" if args.interactive else "build")
    try:
        if args.interactive:
            config = _load_build_config(args.config, args.config_override)
            kwargs = dict(models_dir=args.models_dir, work_dir=work_dir, out_dir=args.out_dir,
                          include=tuple(args.include_model), exclude=tuple(args.exclude_model),
                          plan_only=args.plan)
            if args.plan:
                dest = interactive_build(config, **kwargs)
            else:
                with _interactive_work_lock(work_dir):
                    dest = interactive_build(config, **kwargs)
            if dest is None:
                return 0
        else:
            plan = plan_bundle(args.config, override=args.config_override, models_dir=args.models_dir,
                               include=tuple(args.include_model), exclude=tuple(args.exclude_model))
            print(render_plan(plan))
            if args.plan:
                return 0
            dest = build(work_dir, args.out_dir, plan)
        print(f"\n完了: {dest}（{dest.stat().st_size / 1e9:.2f} GB）")
    except (BuildCancelled, EOFError, KeyboardInterrupt):
        print("\n中止しました。")
        return 0
    except (BuildError, OSError, ValueError, yaml.YAMLError) as exc:
        print(f"\n[ビルド失敗] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
