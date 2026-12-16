"""ローカル推論のオフロード先自動検出と安全な CPU フォールバック。

完全オフラインで動作し、外部通信や危険なネイティブ呼び出しを行わずに
導入済みランタイム（ONNX Runtime / llama.cpp）から利用可能なプロバイダーを判定する。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Literal

logger = logging.getLogger(__name__)

AsrDevice = Literal["cpu", "auto", "dml", "openvino"]
MtOffload = Literal["cpu", "auto", "gpu"]

CPU_PROVIDER = "CPUExecutionProvider"
DML_PROVIDER = "DmlExecutionProvider"
OPENVINO_PROVIDER = "OpenVINOExecutionProvider"
QNN_PROVIDER = "QNNExecutionProvider"

_ASR_AUTO_ORDER: tuple[str, ...] = (
    DML_PROVIDER,
    OPENVINO_PROVIDER,
    QNN_PROVIDER,
)

_ASR_DEVICE_PROVIDERS: dict[str, tuple[str, ...]] = {
    "dml": (DML_PROVIDER,),
    "openvino": (OPENVINO_PROVIDER,),
}

_PROVIDER_DEVICE_NAMES: dict[str, str] = {
    CPU_PROVIDER: "cpu",
    DML_PROVIDER: "dml",
    OPENVINO_PROVIDER: "openvino",
    QNN_PROVIDER: "qnn",
}


@dataclass(frozen=True)
class HardwareCapabilities:
    onnx_providers: tuple[str, ...]
    llama_gpu_offload: bool


def provider_to_device(provider: str) -> str:
    return _PROVIDER_DEVICE_NAMES.get(provider, provider.lower())


def available_onnx_providers() -> tuple[str, ...]:
    """導入済み onnxruntime で利用可能な ExecutionProvider 一覧を返す。"""
    try:
        import onnxruntime as ort  # type: ignore[import-untyped]

        providers = ort.get_available_providers()
        return tuple(str(provider) for provider in providers)
    except Exception:
        logger.debug("ONNX Runtime プロバイダーの検出に失敗したため CPU 扱いとします", exc_info=True)
        return (CPU_PROVIDER,)


def llama_supports_gpu_offload() -> bool:
    """導入済み llama_cpp が GPU オフロードに対応しているか返す。"""
    try:
        import llama_cpp

        probe = getattr(llama_cpp, "llama_supports_gpu_offload", None)
        if not callable(probe):
            return False
        return bool(probe())
    except Exception:
        logger.debug("GPU オフロード対応の検出に失敗したため CPU 扱いとします", exc_info=True)
        return False


def detect_hardware() -> HardwareCapabilities:
    return HardwareCapabilities(
        onnx_providers=available_onnx_providers(),
        llama_gpu_offload=llama_supports_gpu_offload(),
    )


def select_onnx_providers(
    device: AsrDevice,
    available: tuple[str, ...] | None = None,
) -> list[str]:
    """設定 device と利用可能プロバイダーから ONNX Runtime の providers 順序を返す。"""
    if device == "cpu":
        return [CPU_PROVIDER]
    detected = available_onnx_providers() if available is None else available
    detected_set = set(detected)
    candidates = _ASR_AUTO_ORDER if device == "auto" else _ASR_DEVICE_PROVIDERS.get(device, ())
    selected = [provider for provider in candidates if provider in detected_set]
    if not selected:
        if device != "auto":
            logger.warning(
                "音声認識のオフロード先 '%s' は利用できないため CPU にフォールバックします（利用可能: %s）",
                device,
                ", ".join(detected) or CPU_PROVIDER,
            )
        return [CPU_PROVIDER]
    return [selected[0], CPU_PROVIDER]


def select_llama_gpu_layers(
    offload: MtOffload,
    n_gpu_layers: int = 0,
    *,
    gpu_supported: bool | None = None,
) -> int:
    """設定 offload / n_gpu_layers とランタイム対応状況から実効 n_gpu_layers を返す。"""
    if offload == "cpu":
        return 0
    supported = llama_supports_gpu_offload() if gpu_supported is None else gpu_supported
    if not supported:
        if offload == "gpu":
            logger.warning(
                "翻訳モデルの GPU オフロードは現在の環境で利用できないため CPU にフォールバックします"
            )
        return 0
    return n_gpu_layers if n_gpu_layers != 0 else -1
