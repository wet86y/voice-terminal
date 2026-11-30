"""Speaker model factory（声纹模型工厂）：select an optional embedding backend."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .engine import SpeakerModelError
from .native import CamPlusPlusFunAsrEngine, SpeakerEngine

# CAMPPLUS_MODEL_ID（CAM++模型编号）：正式声纹模型的固定中文通用模型身份。
CAMPPLUS_MODEL_ID = "campplus-zh-cn-common"


def create_speaker_engine(
    model_id: str,
    model_path: str | Path,
    *,
    sample_rate: int = 16000,
    model_version: str = "",
    device: str = "cpu",
    fallback_device: str = "cpu",
) -> SpeakerEngine:
    """按当前正式模型编号与本地权重路径创建声纹引擎。

    The native backend exposes the ``load``/``embed_pcm``/``probe_embedding``
    contract（接口约定：加载、提取嵌入、计算探测向量）。

    参数：
        model_id（模型编号）：稳定的配置和声纹档案身份。
        model_path（模型文件路径）：CAM++原生权重位置。
        sample_rate（采样率）：输入 PCM（脉冲编码调制）音频采样率。
        model_version（模型版本）：用于区分模型导出版本的标识。
        device（计算设备）：期望的 CPU（中央处理器）或 CUDA（显卡计算）后端。
        fallback_device（回退设备）：期望后端不可用时使用的设备。

    返回：实现上述统一接口的原生 CAM++ 声纹引擎。
    """
    common: dict[str, Any] = {
        "model_path": Path(model_path),
        "sample_rate": sample_rate,
        "model_version": model_version,
        "device": device,
        "fallback_device": fallback_device,
    }
    if model_id == CAMPPLUS_MODEL_ID:
        return CamPlusPlusFunAsrEngine(**common)
    raise SpeakerModelError(f"unsupported speaker model_id（声纹模型编号）: {model_id}")


__all__ = [
    "CAMPPLUS_MODEL_ID",
    "create_speaker_engine",
]
