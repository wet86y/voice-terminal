"""Versioned local TTS voice library (本地语音音色库)."""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime, timezone
from fractions import Fraction
import io
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Mapping
from uuid import uuid4


MAX_IMPORT_BYTES = 20 * 1024 * 1024
MAX_REFERENCE_SECONDS = 15.0
DESIGN_INFERENCE_STEPS = 30  # DESIGN_INFERENCE_STEPS（样音制作步数）：独立于正式播报设置。
DESIGN_GENERATION_RECIPE = "voxcpm2-full-decode-v2"  # DESIGN_GENERATION_RECIPE（样音生成配方版本）：混合创作不叠加续写提示。
# MIN_REFERENCE_SECONDS（参考音频下限）：官方「5 秒规则」要求至少 5 秒，
# 并给出 5–30 秒的实用区间；低于 5 秒的音色质量官方不背书。
# 上限 15 秒不是模型限制：audio.cpp 的 AudioVAE 编码器预留容量
# `encoder_sample_capacity = 240000`（16 kHz × 15 秒）是硬上限，超出即抛错；
# 可用会话选项 `voxcpm2.audiovae_encoder_sample_capacity` 提高（实测 960000
# 可处理 30 秒参考音频），但会增大编码器图与显存占用，故默认保持 15 秒。
MIN_REFERENCE_SECONDS = 5.0
ALLOWED_IMPORT_EXTENSIONS = {".wav", ".mp3", ".flac", ".ogg"}
VOICE_MODELS = {"voxcpm1", "voxcpm2"}
LIBRARY_MODELS = VOICE_MODELS | {"aniflive"}  # LIBRARY_MODELS（可保存参考音色的模型）。
_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_LOCAL_PATH_RE = re.compile(r"(?:(?:[A-Za-z]:[\\/]|\\\\)[^\s,;\"'<>|]+|(?<![\w.])/(?:[^\s,;\"'<>|]+))")


def safe_voice_diagnostic(value: Any, fallback: str = "本地音色操作失败，请检查音频和模型状态。") -> str:
    """移除错误信息中的本机绝对路径后再送回界面。"""
    text = " ".join(str(value or "").split())
    if not text:
        return fallback
    text = _LOCAL_PATH_RE.sub("本机资源路径", text)
    return text[:500] or fallback


class VoiceLibraryError(ValueError):
    """音色条目、版本或素材无效。"""


class VoiceRevisionConflict(VoiceLibraryError):
    """音色编辑基于过期版本。"""


class VoiceDeleteConflict(VoiceLibraryError):
    """音色仍被一个或多个本地模型启用。"""


@dataclass(frozen=True)
class ResolvedLocalTtsVoice:
    """ResolvedLocalTtsVoice（已解析的逐请求音色快照）。"""

    model: str
    native_model_id: str
    voice_id: str | None
    revision: int | None
    reference_path: Path | None
    reference_text: str
    style_description: str
    emotion: str | None = None
    reference_mode: str = "voice"  # reference_mode（参考模式）：voice 或 design。
    is_preview: bool = False
    voice_source: str = "legacy"  # voice_source（音色来源）：design、import、recording 或 legacy。
    reference_language: str = "zh"  # reference_language（参考录音语言）。
    references: tuple = ()  # references（冻结的情绪参考资料）。
    base_model_id: str | None = None  # base_model_id（所属基础模型编号）。


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _remote_import_ledger_key(binding: Mapping[str, Any]) -> str:
    """验证远程 TTS 导入绑定字段并生成 transfer_id/purpose 幂等键。"""
    required = {
        "transfer_id", "device_id", "connection_generation", "executor_generation",
        "parent_request_id", "model_id", "purpose", "filename", "expected_bytes", "expected_sha256",
    }
    if not isinstance(binding, Mapping) or set(binding) != required:
        raise VoiceLibraryError("远程音频导入票据字段不完整。")
    transfer_id = binding.get("transfer_id")
    device_id = binding.get("device_id")
    parent_request_id = binding.get("parent_request_id")
    model_id = binding.get("model_id")
    purpose = binding.get("purpose")
    filename = binding.get("filename")
    expected_bytes = binding.get("expected_bytes")
    expected_sha256 = binding.get("expected_sha256")
    from .settings import valid_local_model
    if (not isinstance(transfer_id, str) or not _ID_RE.fullmatch(transfer_id)
            or not isinstance(device_id, str) or not 1 <= len(device_id) <= 128
            or any(not (character.isascii() and (character.isalnum() or character in "._:-")) for character in device_id)
            or type(binding.get("connection_generation")) is not int or binding["connection_generation"] < 1
            or type(binding.get("executor_generation")) is not int or binding["executor_generation"] < 1
            or not isinstance(parent_request_id, str) or not 1 <= len(parent_request_id) <= 128
            or any(not (character.isascii() and (character.isalnum() or character in "._:-")) for character in parent_request_id)
            or not valid_local_model(model_id)
            or purpose not in {"asset", "source", "source_and_asset"}
            or not isinstance(filename, str) or not filename or len(filename) > 240
            or Path(filename).name != filename or "/" in filename or "\\" in filename
            or any(ord(character) < 32 for character in filename)
            or type(expected_bytes) is not int or not 1 <= expected_bytes <= MAX_IMPORT_BYTES
            or not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)):
        raise VoiceLibraryError("远程音频导入票据身份、代次、用途、文件名、大小或摘要无效。")
    return f"{transfer_id}:{purpose}"


def _collapse_description(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise VoiceLibraryError(f"{field}（描述）必须为文字。")
    result = " ".join(value.strip().split())
    if len(result) > limit:
        raise VoiceLibraryError(f"{field}（描述）最多为 {limit} 个字符。")
    if any(char in result for char in "()（）"):
        raise VoiceLibraryError(f"{field}（描述）不能包含圆括号（半角 () 或全角（））。")
    return result


def _safe_text(value: Any, field: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise VoiceLibraryError(f"{field}（文字）必须为字符串。")
    result = value.strip()
    if len(result) > limit:
        raise VoiceLibraryError(f"{field}（文字）最多为 {limit} 个字符。")
    if required and not result:
        raise VoiceLibraryError(f"{field}（文字）不能为空。")
    return result


class VoiceLibrary:
    """本地音频素材和不可变音色版本的原子存储。"""

    def __init__(self, root: Path, *, model: str | None = None, defer_gc: bool = False) -> None:
        self.model = model  # model（库所属模型）：生产库必须绑定模型。
        self._leases: dict[str, int] = {}  # leases（在途素材引用计数）。
        self.root = Path(root).resolve()
        self.assets_dir = self.root / "assets"
        self.index_path = self.root / "index.json"
        self._lock = threading.RLock()
        self._check_assets_directory()
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True)
        self._index = self._read_index()
        if not defer_gc:
            self.collect_garbage()

    def _check_assets_directory(self):
        """回收及读写均不穿透 assets（素材目录）的联接或符号链接。"""
        if self.assets_dir.is_symlink() or self.assets_dir.resolve() != self.assets_dir:
            raise VoiceLibraryError("音色素材目录不能是目录联接或符号链接。")

    @staticmethod
    def _empty_index() -> dict[str, Any]:
        return {"schema_version": 1, "assets": {}, "voices": {}, "migrations": {}}

    def _read_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return self._empty_index()
        try:
            value = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise VoiceLibraryError("音色库索引损坏；原文件已保留，请修复后再操作。") from exc
        if (not isinstance(value, dict) or value.get("schema_version") not in {1, 2}
                or not isinstance(value.get("assets"), dict)
                or not isinstance(value.get("voices" if value.get("schema_version") == 1 else "models"), dict)
                or not isinstance(value.get("migrations"), dict)):
            raise VoiceLibraryError("音色库索引格式无效；原文件已保留，请修复后再操作。")
        return value

    def _save_index(self, value: dict[str, Any]) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".index-", suffix=".json.tmp", dir=str(self.root),
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.index_path)
            self._index = value
        finally:
            temporary.unlink(missing_ok=True)

    def _asset_path(self, asset_id: str) -> Path:
        self._check_assets_directory()
        if not isinstance(asset_id, str) or not _ID_RE.fullmatch(asset_id):
            raise VoiceLibraryError("asset_id（音频素材标识）无效。")
        candidate = self.assets_dir / f"{asset_id}.wav"
        if candidate.is_symlink():
            raise VoiceLibraryError("音频素材不能是符号链接。")
        path = candidate.resolve()
        if not path.is_relative_to(self.assets_dir):
            raise VoiceLibraryError("音频素材标识无效。")
        return path

    @staticmethod
    def _normalize_audio(data: bytes, filename: str, *, minimum: float = MIN_REFERENCE_SECONDS,
                         maximum: float = MAX_REFERENCE_SECONDS) -> tuple[bytes, int]:
        extension = Path(filename or "").suffix.lower()
        if extension not in ALLOWED_IMPORT_EXTENSIONS:
            raise VoiceLibraryError("仅支持 WAV、MP3、FLAC 或 OGG 音频。")
        if not data:
            raise VoiceLibraryError("音频文件为空。")
        if len(data) > MAX_IMPORT_BYTES:
            raise OverflowError("音频文件超过 20 MiB。")
        try:
            import numpy as np
            import soundfile as sf
            from scipy.signal import resample_poly

            samples, source_rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
        except Exception as exc:
            raise VoiceLibraryError(f"音频无法严格解码：{type(exc).__name__}。") from exc
        if source_rate <= 0 or samples.size == 0 or not np.isfinite(samples).all():
            raise VoiceLibraryError("音频采样数据无效。")
        duration = samples.shape[0] / float(source_rate)
        if not minimum <= duration <= maximum:
            raise VoiceLibraryError(f"导入音频长度必须为 {minimum:g}–{maximum:g} 秒。")
        mono = samples.mean(axis=1, dtype=np.float32)
        if source_rate != 16000:
            ratio = Fraction(16000, int(source_rate))
            mono = resample_poly(mono, ratio.numerator, ratio.denominator).astype(np.float32, copy=False)
        mono = np.clip(mono, -1.0, 1.0)
        rms = float(np.sqrt(np.mean(np.square(mono), dtype=np.float64)))
        clipped = float(np.mean(np.abs(mono) >= 0.999))
        if rms < 0.003:
            raise VoiceLibraryError("音频接近静音，请选择更清晰的录音。")
        if clipped > 0.05:
            raise VoiceLibraryError("音频存在明显削波，请降低录音音量后重试。")
        output = io.BytesIO()
        sf.write(output, mono, 16000, format="WAV", subtype="PCM_16")
        return output.getvalue(), round(len(mono) * 1000 / 16000)

    @staticmethod
    def _validate_pcm(pcm: bytes, sample_rate: int = 16000) -> tuple[bytes, int]:
        if not isinstance(pcm, bytes) or len(pcm) < 2 or len(pcm) % 2:
            raise VoiceLibraryError("PCM（脉冲编码音频）素材无效。")
        duration = len(pcm) / 2 / sample_rate
        # 生成候选不受官方"参考音频至少 5 秒"约束：试音正文本身就短，
        # 样音只要求非空且不超过上限。它随后作为正式克隆的参考素材使用，
        # 而编码器对短参考按零填充处理，长度不足不影响可用性。
        if not 0.0 < duration <= MAX_REFERENCE_SECONDS:
            raise VoiceLibraryError("候选音频长度必须大于 0 且不超过 15 秒。")
        try:
            import numpy as np

            values = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(np.square(values), dtype=np.float64)))
            clipped = float(np.mean(np.abs(values) >= 0.999))
        except Exception as exc:
            raise VoiceLibraryError("PCM 音频格式无效。") from exc
        if rms < 0.003:
            raise VoiceLibraryError("音频接近静音，请重新录制或生成。")
        if clipped > 0.05:
            raise VoiceLibraryError("音频存在明显削波，请降低录音音量后重试。")
        return pcm, round(duration * 1000)

    def put_import(self, data: bytes, filename: str) -> dict[str, Any]:
        """严格解码用户上传并保存标准化素材。"""
        limits = {"minimum": 3.0, "maximum": 10.0} if self.model == "aniflive" else {}
        normalized, duration_ms = self._normalize_audio(data, filename, **limits)
        asset = self._put_wav(normalized, duration_ms)
        if self.model == "aniflive":
            # 原始采样率副本供参考频谱提取；16 kHz（千赫兹）主副本用于转写。
            import soundfile as sf
            import numpy as np
            samples, rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
            mono = np.clip(np.rint(samples.mean(axis=1) * 32768), -32768, 32767).astype("<i2")
            self.put_high_fidelity_pcm(asset["asset_id"], mono.tobytes(), sample_rate=int(rate))
        return asset

    def put_pcm(self, pcm: bytes, *, sample_rate: int = 16000) -> dict[str, Any]:
        """保存已经由音频适配器重采样的单声道 16-bit PCM。"""
        if sample_rate != 16000:
            raise VoiceLibraryError("本地音色素材必须为 16 kHz。")
        pcm, duration_ms = self._validate_pcm(pcm, sample_rate)
        try:
            import numpy as np
            import soundfile as sf

            samples = np.frombuffer(pcm, dtype="<i2")
            output = io.BytesIO()
            sf.write(output, samples, sample_rate, format="WAV", subtype="PCM_16")
        except Exception as exc:
            raise VoiceLibraryError("无法写入标准 WAV 音频素材。") from exc
        return self._put_wav(output.getvalue(), duration_ms)

    def _put_wav(self, data: bytes, duration_ms: int) -> dict[str, Any]:
        asset_id = uuid4().hex
        destination = self._asset_path(asset_id)
        temporary = self.assets_dir / f".{asset_id}.wav.tmp"
        with self._lock:
            try:
                with temporary.open("wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, destination)
                updated = json.loads(json.dumps(self._index))
                updated["assets"][asset_id] = {
                    "created_at": _utc_now(), "duration_ms": duration_ms,
                    "sample_rate": 16000, "channels": 1, "format": "wav",
                }
                self._save_index(updated)
            except Exception:
                temporary.unlink(missing_ok=True)
                destination.unlink(missing_ok=True)
                raise
        return {"asset_id": asset_id, **updated["assets"][asset_id]}

    def high_fidelity_path(self, asset_id: str) -> Path | None:
        """high_fidelity_path（高保真素材路径）：原生采样率的旁路副本，可能不存在。

        转写使用 16 kHz（千赫兹）主素材；AnifLive（本地语音）的参考处理使用
        原采样率副本，避免导入时改变参考频谱。缺失时使用主素材。
        """
        with self._lock:
            metadata = self._index["assets"].get(asset_id)
            if not isinstance(metadata, dict) or not metadata.get("high_fidelity"):
                return None
        path = self._high_fidelity_path(asset_id)
        return path if path.is_file() else None

    def _high_fidelity_path(self, asset_id: str) -> Path:
        return self._asset_path(asset_id).with_suffix(".hifi.wav")

    def _source_path(self, asset_id: str) -> Path:
        path = self._asset_path(asset_id).with_suffix('.source')
        if path.is_symlink():
            raise VoiceLibraryError('来源音频不能是符号链接。')
        return path

    def put_source(self, data: bytes, filename: str) -> dict[str, Any]:
        """保留待裁剪或待校对的原始参考素材。"""
        extension = Path(filename).suffix.lower()
        if extension not in ALLOWED_IMPORT_EXTENSIONS or not data or len(data) > MAX_IMPORT_BYTES:
            raise VoiceLibraryError('来源录音格式无效或超过 20 MiB（二进制兆字节）。')
        asset_id = uuid4().hex
        destination = self._source_path(asset_id)
        temporary = self.assets_dir / ('.' + asset_id + '.source.tmp')
        with self._lock:
            try:
                with temporary.open('xb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
                updated = json.loads(json.dumps(self._index))
                updated['assets'][asset_id] = {'created_at': _utc_now(), 'format': 'source',
                    'extension': extension, 'size_bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                self._save_index(updated)
            except Exception:
                temporary.unlink(missing_ok=True)
                destination.unlink(missing_ok=True)
                raise
        return {'asset_id': asset_id, **updated['assets'][asset_id]}

    @staticmethod
    def remote_import_asset_id(transfer_id: str, purpose: str, role: str) -> str:
        """按固定 DFT 票据、导入用途和素材角色稳定派生 asset_id。"""
        if not _ID_RE.fullmatch(transfer_id) or purpose not in {"asset", "source", "source_and_asset"}:
            raise VoiceLibraryError("远程音频导入幂等编号无效。")
        if role not in {"asset", "source"}:
            raise VoiceLibraryError("远程音频导入素材角色无效。")
        material = f"voice-terminal-tts-import-v1\0{transfer_id}\0{purpose}\0{role}".encode("ascii")
        return hashlib.sha256(material).hexdigest()[:32]

    def get_remote_import_result(self, binding: Mapping[str, Any]) -> dict[str, Any] | None:
        """读取已提交远程音频导入的幂等回执；binding 必须完全匹配原票据。"""
        key = _remote_import_ledger_key(binding)
        with self._lock:
            ledger = self._index.get("migrations", {}).get("remote_asset_imports", {})
            row = ledger.get(key) if isinstance(ledger, dict) else None
            if row is None:
                return None
            if not isinstance(row, dict) or row.get("binding") != dict(binding):
                raise VoiceLibraryError("transfer_id/purpose 已提交到其他设备、代次或音频文件。")
            result = row.get("result")
            if not isinstance(result, dict):
                raise VoiceLibraryError("远程音频导入幂等回执损坏。")
            if binding["purpose"] == "source":
                public_roles = {"asset": "source"}
            elif binding["purpose"] == "source_and_asset":
                public_roles = {"asset": "asset", "source": "source"}
            else:
                public_roles = {"asset": "asset"}
            if set(result) != set(public_roles):
                raise VoiceLibraryError("远程音频导入幂等回执用途字段不匹配。")
            for key_name, role in public_roles.items():
                entry = result[key_name]
                if not isinstance(entry, dict) or entry.get("asset_id") != self.remote_import_asset_id(
                    str(binding["transfer_id"]), str(binding["purpose"]), role,
                ):
                    raise VoiceLibraryError("远程音频导入的稳定素材编号不匹配。")
                stored = self._index.get("assets", {}).get(entry["asset_id"])
                if not isinstance(stored, dict) or not isinstance(stored.get("remote_import"), dict):
                    raise VoiceLibraryError("远程音频导入素材索引不存在。")
                if stored["remote_import"].get("binding") != dict(binding) or stored["remote_import"].get("role") != role:
                    raise VoiceLibraryError("远程音频导入素材已绑定其他票据。")
                path = self._source_path(entry["asset_id"]) if role == "source" else self._asset_path(entry["asset_id"])
                if not path.is_file():
                    raise VoiceLibraryError("远程音频导入的原素材文件缺失。")
                expected_file_sha = stored["remote_import"].get("stored_sha256")
                if not isinstance(expected_file_sha, str) or hashlib.sha256(path.read_bytes()).hexdigest() != expected_file_sha:
                    raise VoiceLibraryError("远程音频导入的已登记素材摘要不匹配。")
            return json.loads(json.dumps(result))

    def commit_remote_import(
        self,
        data: bytes,
        *,
        model_id: str,
        purpose: str,
        filename: str,
        transfer_id: str,
        device_id: str,
        connection_generation: int,
        executor_generation: int,
        parent_request_id: str,
        expected_bytes: int,
        expected_sha256: str,
    ) -> dict[str, Any]:
        """在单次 VoiceLibrary（音色库）索引事务中幂等写入远程 TTS 音频素材。"""
        binding = {
            "transfer_id": transfer_id,
            "device_id": device_id,
            "connection_generation": connection_generation,
            "executor_generation": executor_generation,
            "parent_request_id": parent_request_id,
            "model_id": model_id,
            "purpose": purpose,
            "filename": filename,
            "expected_bytes": expected_bytes,
            "expected_sha256": expected_sha256,
        }
        _remote_import_ledger_key(binding)
        if (not isinstance(data, bytes) or not data or len(data) != expected_bytes
                or len(data) > MAX_IMPORT_BYTES
                or hashlib.sha256(data).hexdigest() != expected_sha256):
            raise VoiceLibraryError("远程音频数据长度或 SHA-256 与 DFT 文件票据不匹配。")
        existing = self.get_remote_import_result(binding)
        if existing is not None:
            return existing

        roles = {"asset", "source"} if purpose == "source_and_asset" else {purpose}
        prepared: dict[str, dict[str, Any]] = {}
        if "asset" in roles:
            limits = {"minimum": 3.0, "maximum": 10.0} if self.model == "aniflive" else {}
            normalized, duration_ms = self._normalize_audio(data, filename, **limits)
            asset_metadata = {
                "created_at": _utc_now(),
                "duration_ms": duration_ms,
                "sample_rate": 16000,
                "channels": 1,
                "format": "wav",
                "sha256": hashlib.sha256(normalized).hexdigest(),
            }
            high_fidelity = None
            if self.model == "aniflive":
                try:
                    import numpy as np
                    import soundfile as sf
                    samples, rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
                    mono = np.clip(np.rint(samples.mean(axis=1) * 32768), -32768, 32767).astype("<i2")
                    output = io.BytesIO()
                    sf.write(output, mono, int(rate), format="WAV", subtype="PCM_16")
                    high_bytes = output.getvalue()
                except Exception as exc:
                    raise VoiceLibraryError("无法生成原采样率参考音频副本。") from exc
                high_fidelity = {
                    "data": high_bytes,
                    "metadata": {
                        "sample_rate": int(rate),
                        "channels": 1,
                        "duration_ms": round(len(mono) / 2 / int(rate) * 1000),
                        "format": "wav",
                        "sha256": hashlib.sha256(high_bytes).hexdigest(),
                    },
                }
            prepared["asset"] = {
                "asset_id": self.remote_import_asset_id(transfer_id, purpose, "asset"),
                "data": normalized,
                "metadata": asset_metadata,
                "high_fidelity": high_fidelity,
            }
        if "source" in roles:
            extension = Path(filename).suffix.lower()
            if extension not in ALLOWED_IMPORT_EXTENSIONS:
                raise VoiceLibraryError("仅支持 WAV、MP3、FLAC 或 OGG 来源录音。")
            prepared["source"] = {
                "asset_id": self.remote_import_asset_id(transfer_id, purpose, "source"),
                "data": data,
                "metadata": {
                    "created_at": _utc_now(),
                    "format": "source",
                    "extension": extension,
                    "size_bytes": len(data),
                    "sha256": expected_sha256,
                },
                "high_fidelity": None,
            }

        key = _remote_import_ledger_key(binding)
        created_files: list[Path] = []
        temporary_files: list[Path] = []

        def ensure_bytes(destination: Path, payload: bytes) -> bool:
            if destination.is_symlink():
                raise VoiceLibraryError("远程 TTS 音频素材不能是符号链接。")
            if destination.exists():
                if not destination.is_file() or destination.read_bytes() != payload:
                    raise VoiceLibraryError("稳定远程素材编号已被不同内容占用。")
                return False
            temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
            temporary_files.append(temporary)
            with temporary.open("xb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            created_files.append(destination)
            temporary_files.remove(temporary)
            return True

        with self._lock:
            prior = self.get_remote_import_result(binding)
            if prior is not None:
                return prior
            updated = json.loads(json.dumps(self._index))
            assets = updated.setdefault("assets", {})
            migrations = updated.setdefault("migrations", {})
            ledger = migrations.setdefault("remote_asset_imports", {})
            if key in ledger:
                raise VoiceLibraryError("远程音频导入幂等记录已被不同请求占用。")
            result: dict[str, Any] = {}
            try:
                for role, item in prepared.items():
                    asset_id = item["asset_id"]
                    remote_metadata = {
                        "binding": binding,
                        "role": role,
                        "stored_sha256": item["metadata"].get("sha256"),
                        "high_fidelity_sha256": (
                            item["high_fidelity"]["metadata"]["sha256"] if item["high_fidelity"] else None
                        ),
                    }
                    previous = assets.get(asset_id)
                    if previous is not None:
                        if not isinstance(previous, dict) or previous.get("remote_import") != remote_metadata:
                            raise VoiceLibraryError("稳定远程素材编号已绑定另一 DFT 导入票据。")
                    if role == "source":
                        destination = self._source_path(asset_id)
                    else:
                        destination = self._asset_path(asset_id)
                    ensure_bytes(destination, item["data"])
                    if item["high_fidelity"] is not None:
                        high_path = self._high_fidelity_path(asset_id)
                        ensure_bytes(high_path, item["high_fidelity"]["data"])
                    if previous is None:
                        assets[asset_id] = {
                            **item["metadata"],
                            "remote_import": remote_metadata,
                            **({
                                "high_fidelity": {
                                    key_name: value for key_name, value in item["high_fidelity"]["metadata"].items()
                                    if key_name != "sha256"
                                }
                            } if item["high_fidelity"] is not None else {}),
                        }
                    public_metadata = {
                        key_name: value for key_name, value in assets[asset_id].items()
                        if key_name != "remote_import"
                    }
                    public_role = "asset" if purpose == "source" and role == "source" else role
                    result[public_role] = {"asset_id": asset_id, **public_metadata}
                ledger[key] = {"binding": binding, "result": result}
                self._save_index(updated)
            except Exception:
                for temporary in temporary_files:
                    temporary.unlink(missing_ok=True)
                for destination in created_files:
                    destination.unlink(missing_ok=True)
                raise
        return json.loads(json.dumps(result))

    def put_high_fidelity_pcm(self, asset_id: str, pcm: bytes, *, sample_rate: int,
                              channels: int = 1) -> dict[str, Any]:
        """保存原生采样率旁路副本；只登记元数据，主素材与索引引用不变。"""
        if not isinstance(pcm, bytes) or len(pcm) < 2 or len(pcm) % 2:
            raise VoiceLibraryError("PCM（脉冲编码音频）素材无效。")
        rate = int(sample_rate)
        if rate <= 0:
            raise VoiceLibraryError('原始参考音频采样率必须为正数。')
        if (rate <= 16000 and (self.model != 'aniflive' or rate == 16000)) or int(channels) != 1:
            # AnifLive（本地语音）也保留低于 16 kHz 的原始参考，不把上采样当作原录音。
            return {}
        try:
            import numpy as np
            import soundfile as sf
            samples = np.frombuffer(pcm, dtype="<i2")
            output = io.BytesIO()
            sf.write(output, samples, int(sample_rate), format="WAV", subtype="PCM_16")
            payload = output.getvalue()
        except Exception as exc:
            raise VoiceLibraryError("无法写入高保真 WAV 音频素材。") from exc
        destination = self._high_fidelity_path(asset_id)
        temporary = self.assets_dir / f".{asset_id}.hifi.wav.tmp"
        with self._lock:
            if asset_id not in self._index["assets"]:
                raise FileNotFoundError("音频素材不存在。")
            try:
                with temporary.open("wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, destination)
                updated = json.loads(json.dumps(self._index))
                updated["assets"][asset_id]["high_fidelity"] = {
                    "sample_rate": int(sample_rate), "channels": int(channels),
                    "duration_ms": round(len(pcm) / 2 / int(sample_rate) * 1000),
                    "format": "wav",
                }
                self._save_index(updated)
            except Exception:
                temporary.unlink(missing_ok=True)
                destination.unlink(missing_ok=True)
                raise
        return dict(updated["assets"][asset_id]["high_fidelity"])

    def asset_path(self, asset_id: str) -> Path:
        with self._lock:
            if asset_id not in self._index["assets"]:
                raise FileNotFoundError("音频素材不存在。")
            path = self._asset_path(asset_id)
            if not path.is_file():
                raise FileNotFoundError("音频素材文件缺失。")
            return path

    def asset_bytes(self, asset_id: str) -> bytes:
        with self._lock:
            metadata = self._index['assets'].get(asset_id)
            if isinstance(metadata, dict) and metadata.get('format') == 'source':
                return self._source_path(asset_id).read_bytes()
        return self.asset_path(asset_id).read_bytes()

    def playback_source(self, asset_id: str) -> tuple[Path, str | None]:
        """playback_source（试听素材及登记摘要）：支持原始录音，优先使用高保真副本。"""
        if not isinstance(asset_id, str):
            raise VoiceLibraryError("asset_id（音频素材标识）无效。")
        with self._lock:
            metadata = self._index["assets"].get(asset_id)
            if not isinstance(metadata, dict):
                raise FileNotFoundError("音频素材不存在。")
            if metadata.get("format") == "source":
                path = self._source_path(asset_id)
                digest = metadata.get("sha256")
            else:
                primary = self.asset_path(asset_id)
                high_fidelity = self.high_fidelity_path(asset_id)
                path = high_fidelity or primary
                remote_import = metadata.get("remote_import")
                digest_key = "high_fidelity_sha256" if high_fidelity else "stored_sha256"
                digest = remote_import.get(digest_key) if isinstance(remote_import, dict) else None
            if path.is_symlink() or not path.resolve().is_relative_to(self.assets_dir):
                raise VoiceLibraryError("试听素材必须保存在音色库中。")
            if not path.is_file():
                raise FileNotFoundError("音频素材文件缺失。")
            return path, digest

    def asset_media_type(self, asset_id: str) -> str:
        with self._lock:
            metadata = self._index['assets'].get(asset_id)
            if not isinstance(metadata, dict):
                raise FileNotFoundError('音频素材不存在。')
            return {'.mp3': 'audio/mpeg', '.flac': 'audio/flac', '.ogg': 'audio/ogg'}.get(metadata.get('extension'), 'audio/wav')

    def clip_source(self, asset_id: str, start_ms: int, end_ms: int) -> dict[str, Any]:
        """从原始录音提取工作参考；转写必须重新确认。"""
        if type(start_ms) is not int or type(end_ms) is not int or start_ms < 0 or not 3000 <= end_ms - start_ms <= 10000:
            raise VoiceLibraryError('参考片段必须为 3–10 秒，开始时间不能为负。')
        data = self.asset_bytes(asset_id)
        try:
            import soundfile as sf
            with sf.SoundFile(io.BytesIO(data)) as source:
                first = round(start_ms * source.samplerate / 1000)
                last = round(end_ms * source.samplerate / 1000)
                if first >= last or last > len(source):
                    raise VoiceLibraryError('参考片段超出原录音时长。')
                source.seek(first)
                samples = source.read(last - first, dtype='float32', always_2d=True)
                output = io.BytesIO()
                sf.write(output, samples, source.samplerate, format='WAV', subtype='PCM_16')
            return self.put_import(output.getvalue(), 'reference.wav')
        except (VoiceLibraryError, OverflowError):
            raise
        except Exception as exc:
            raise VoiceLibraryError('来源录音无法裁剪。') from exc

    def _normalize_voice(self, payload: Mapping[str, Any], *, source: str | None = None) -> dict[str, Any]:
        if self.model and payload.get("model", self.model) != self.model:
            raise VoiceLibraryError("model（音色模型归属）与当前音色库不一致。")
        source = source or payload.get("source")
        if self.model in {"voxcpm1", "aniflive"} and (source == "design" or payload.get("design_description")):
            raise VoiceLibraryError("当前模型仅支持参考音频克隆。")
        if source not in {"import", "recording", "design", "legacy"}:
            raise VoiceLibraryError("source（音色来源）无效。")
        reference_asset_id = payload.get("reference_asset_id")
        if not isinstance(reference_asset_id, str) or not _ID_RE.fullmatch(reference_asset_id):
            raise VoiceLibraryError("reference_asset_id（参考音频标识）无效。")
        reference_text = _safe_text(payload.get("reference_text", ""), "reference_text", 2000)
        if self.model in {"voxcpm1", "aniflive"} and not reference_text:
            raise VoiceLibraryError("当前模型必须填写准确的参考转写。")
        style = _collapse_description(payload.get("style_description", ""), "style_description", 300)
        normalized: dict[str, Any] = {
            "name": _safe_text(payload.get("name"), "name", 80, required=True),
            "source": source,
            "reference_asset_id": reference_asset_id,
            "reference_text": reference_text,
            "style_description": style,
        }
        if self.model == "aniflive":
            language = payload.get("reference_language", "zh")
            registered = payload.get('default_reference_registered', True)
            if not isinstance(registered, bool):
                raise VoiceLibraryError('default_reference_registered（默认参考登记状态）必须为布尔值。')
            if 'default_reference_registered' in payload:
                normalized['default_reference_registered'] = registered
            if payload.get('default_reference_id'):
                if not isinstance(payload['default_reference_id'], str) or not _ID_RE.fullmatch(payload['default_reference_id']):
                    raise VoiceLibraryError('default_reference_id（默认参考编号）无效。')
                normalized['default_reference_id'] = payload['default_reference_id']
            if language not in {"zh", "yue", "en", "ja", "ko"}:
                raise VoiceLibraryError("reference_language（参考录音语言）无效。")
            normalized["reference_language"] = language
            if "references" in payload:
                records = payload["references"]
                if not isinstance(records, list) or len(records) > 100:
                    raise VoiceLibraryError("references（情绪参考）必须是最多 100 项的列表。")
                entries = []
                keys = set()
                ids = set()
                for raw in records:
                    if not isinstance(raw, Mapping):
                        raise VoiceLibraryError("情绪参考条目格式无效。")
                    ref_id = raw.get("id") or uuid4().hex
                    asset = raw.get("asset_id")
                    source_asset = raw.get('source_asset_id')
                    status = raw.get('status', 'ready')
                    tag = raw.get("tag")
                    lang = raw.get("reference_language", "zh")
                    strength = raw.get("intensity", 0.5)
                    if not isinstance(ref_id, str) or not _ID_RE.fullmatch(ref_id) or ref_id in ids:
                        raise VoiceLibraryError("情绪参考编号无效或重复。")
                    if status not in {'ready', 'pending'}:
                        raise VoiceLibraryError('情绪参考状态无效。')
                    if (asset is not None and (not isinstance(asset, str) or not _ID_RE.fullmatch(asset))
                            or source_asset is not None and (not isinstance(source_asset, str) or not _ID_RE.fullmatch(source_asset))
                            or status == 'ready' and asset is None
                            or status == 'pending' and source_asset is None and not raw.get('error')):
                        raise VoiceLibraryError("情绪参考音频编号无效。")
                    if not isinstance(tag, str) or tag in {'default', 'base_internal'} or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", tag):
                        raise VoiceLibraryError("情绪标记必须是小写字母、数字、下划线或短横线。")
                    if lang not in ({"zh", "yue", "en", "ja", "ko"} if status == 'ready' else {"", "zh", "yue", "en", "ja", "ko"}):
                        raise VoiceLibraryError("情绪参考语言无效。")
                    if isinstance(strength, bool) or not isinstance(strength, (int, float)) or not math.isfinite(strength) or not 0 <= strength <= 1:
                        raise VoiceLibraryError("情绪参考强度必须在 0 至 1 之间。")
                    key = (tag, lang, float(strength))
                    if key in keys:
                        raise VoiceLibraryError("同一情绪标记、语言及强度不能重复。")
                    ids.add(ref_id)
                    keys.add(key)
                    provenance = raw.get('provenance', {})
                    if not isinstance(provenance, dict) or len(json.dumps(provenance, ensure_ascii=False)) > 8192:
                        raise VoiceLibraryError('情绪参考来源信息无效。')
                    verification = raw.get('verification_source', 'automatic')
                    if verification not in {'automatic', 'automatic_transcription', 'manual'}:
                        raise VoiceLibraryError('verification_source（参考校验来源）无效。')
                    entries.append({"id": ref_id, "kind": "reference", "asset_id": asset, "source_asset_id": source_asset, "tag": tag,
                                    "name": _safe_text(raw.get("name", tag), "name", 80, required=True),
                                    "intensity": float(strength), "reference_language": lang,
                                    "reference_text": _safe_text(raw.get("reference_text", ""), "reference_text", 2000, required=status == 'ready'),
                                    'status': status, 'error': _safe_text(raw.get('error') or '', 'error', 500),
                                    'verification_source': verification, 'provenance': provenance})
                normalized["references"] = entries
                selected = normalized.get('default_reference_id')
                chosen = next((row for row in entries if row['id'] == selected), None)
                if registered and chosen is not None:
                    if chosen['status'] != 'ready':
                        raise VoiceLibraryError('默认参考尚未就绪；请先取消默认登记再修改为待完善资料。')
                    normalized.update(reference_asset_id=chosen['asset_id'], reference_text=chosen['reference_text'],
                                      reference_language=chosen['reference_language'])
        source_asset_id = payload.get("source_reference_asset_id")  # 原始克隆素材；reference_asset_id 为确认后的目标样音。
        if source_asset_id is not None:
            if source != "design" or not isinstance(source_asset_id, str) or not _ID_RE.fullmatch(source_asset_id):
                raise VoiceLibraryError("source_reference_asset_id（克隆源音频标识）仅用于可控音色设计。")
            normalized["source_reference_asset_id"] = source_asset_id
        normalized["source_reference_text"] = _safe_text(payload.get("source_reference_text", ""), "source_reference_text", 2000)
        if source == "design":
            description = _collapse_description(payload.get("design_description", ""), "design_description", 500)
            model = payload.get("design_model", "voxcpm2")
            if model != "voxcpm2":
                raise VoiceLibraryError("design_model（音色设计模型）必须为 voxcpm2。")
            design_text = _safe_text(payload.get("design_text", reference_text), "design_text", 2000, required=True)
            if self.model and not reference_text:
                raise VoiceLibraryError("请填写目标样音实际发音的准确转写。")
            steps = payload.get("inference_steps", 20)
            if type(steps) is not int or not 1 <= steps <= 30:
                raise VoiceLibraryError("inference_steps（推理步数）必须为 1–30 的整数。")
            if not description:
                raise VoiceLibraryError("design_description（音色设计描述）不能为空。")
            normalized.update({
                "design_description": description, "design_model": "voxcpm2", "design_text": design_text,
                "inference_steps": payload.get("inference_steps", 20),
            })
            if "generation_recipe" in payload:
                normalized["generation_recipe"] = _safe_text(payload["generation_recipe"], "generation_recipe", 100, required=True)
            if self.model:
                provenance = self._index["assets"].get(reference_asset_id, {}).get("design_provenance")
                expected = self.design_signature(normalized)
                if provenance != expected:
                    raise VoiceLibraryError("设计样音与当前参数不一致，请重新试音后保存。")
        return normalized

    def create_voice(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        voice = self._normalize_voice(payload)
        with self._lock:
            if voice["reference_asset_id"] not in self._index["assets"]:
                raise FileNotFoundError("参考音频素材不存在。")
            if any(item is not None and item not in self._index['assets'] for row in voice.get('references', []) for item in (row['asset_id'], row['source_asset_id'])):
                raise FileNotFoundError("情绪参考音频素材不存在。")
            if voice.get("source_reference_asset_id") and voice["source_reference_asset_id"] not in self._index["assets"]:
                raise FileNotFoundError("克隆源音频素材不存在。")
            voice_id = uuid4().hex
            if self.model == 'aniflive':
                voice.setdefault('default_reference_id', uuid4().hex)  # default_reference_id（基础参考的稳定编号）。
                if hasattr(self, 'model_id'):
                    voice['base_model_id'] = self.model_id  # base_model_id（所属基础模型）。
            revision = {**voice, "revision": 1, "created_at": _utc_now()}
            updated = json.loads(json.dumps(self._index))
            updated["voices"][voice_id] = {"latest_revision": 1, "revisions": {"1": revision}}
            self._save_index(updated)
            return {"id": voice_id, **revision}

    def update_voice(self, voice_id: str, expected_revision: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(voice_id, str) or not _ID_RE.fullmatch(voice_id):
            raise FileNotFoundError("音色条目不存在。")
        with self._lock:
            current = self._index["voices"].get(voice_id)
            if current is None:
                raise FileNotFoundError("音色条目不存在。")
            if type(expected_revision) is not int or expected_revision != current["latest_revision"]:
                raise VoiceRevisionConflict("音色版本已更新，请刷新条目后再保存。")
            previous = current['revisions'][str(expected_revision)]
            if self.model == 'aniflive' and 'references' not in payload and 'references' in previous:
                payload = {**payload, 'references': previous['references']}
            if self.model == 'aniflive' and 'default_reference_registered' not in payload and 'default_reference_registered' in previous:
                payload = {**payload, 'default_reference_registered': previous['default_reference_registered']}
            if self.model == 'aniflive' and 'default_reference_id' not in payload and previous.get('default_reference_id'):
                payload = {**payload, 'default_reference_id': previous['default_reference_id']}
            if (self.model == 'aniflive' and previous.get('default_reference_registered', True)
                    and any(row['id'] == previous.get('default_reference_id') for row in previous.get('references', []))
                    and payload.get('default_reference_registered', True)
                    and not any(row.get('id') == previous['default_reference_id'] for row in payload.get('references', []))):
                raise VoiceLibraryError('请先取消默认参考登记，再删除对应参考录音。')
            voice = self._normalize_voice(payload)
            if self.model == 'aniflive':
                voice.setdefault('default_reference_id', previous.get('default_reference_id') or hashlib.sha256(
                    ('base-reference:' + voice_id).encode()).hexdigest()[:32])
                if hasattr(self, 'model_id'):
                    voice['base_model_id'] = self.model_id
            if voice["reference_asset_id"] not in self._index["assets"]:
                raise FileNotFoundError("参考音频素材不存在。")
            if any(item is not None and item not in self._index['assets'] for row in voice.get('references', []) for item in (row['asset_id'], row['source_asset_id'])):
                raise FileNotFoundError("情绪参考音频素材不存在。")
            if voice.get("source_reference_asset_id") and voice["source_reference_asset_id"] not in self._index["assets"]:
                raise FileNotFoundError("克隆源音频素材不存在。")
            revision_no = int(expected_revision) + 1
            revision = {**voice, "revision": revision_no, "created_at": _utc_now()}
            updated = json.loads(json.dumps(self._index))
            updated["voices"][voice_id]["latest_revision"] = revision_no
            updated["voices"][voice_id]["revisions"][str(revision_no)] = revision
            if (updated.get("active_voice") or {}).get("voice_id") == voice_id:
                updated["active_voice"] = {"voice_id": voice_id, "revision": revision_no}
            if (updated.get("default_voice") or {}).get("voice_id") == voice_id:
                updated["default_voice"] = {"voice_id": voice_id, "revision": revision_no}
            self._save_index(updated)
            return {"id": voice_id, **revision}

    def get_voice(self, voice_id: str, revision: int | None = None) -> dict[str, Any]:
        with self._lock:
            value = self._index["voices"].get(voice_id)
            if value is None:
                raise FileNotFoundError("音色条目不存在。")
            revision_no = value["latest_revision"] if revision is None else revision
            record = value["revisions"].get(str(revision_no))
            if not isinstance(record, dict):
                raise FileNotFoundError("音色版本不存在。")
            return {"id": voice_id, **json.loads(json.dumps(record))}

    def list_voices(self, active_by_model: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        active_by_model = active_by_model or {}
        with self._lock:
            result = []
            for voice_id, value in self._index["voices"].items():
                latest = int(value["latest_revision"])
                record = value["revisions"][str(latest)]
                active: dict[str, Any] = {}
                for model in VOICE_MODELS:
                    selected = active_by_model.get(model)
                    if isinstance(selected, Mapping) and selected.get("voice_id") == voice_id:
                        active[model] = {
                            "revision": selected.get("revision"),
                            "is_latest": selected.get("revision") == latest,
                        }
                asset = self._index["assets"].get(record["reference_asset_id"], {})
                result.append({
                    "id": voice_id, "latest_revision": latest, **json.loads(json.dumps(record)),
                    "model": self.model,
                    "is_default": (self._index.get("default_voice") or {}).get("voice_id") == voice_id,
                    "enabled": ((self.active_selection or {}).get("voice_id") == voice_id and record.get('default_reference_registered') is not False) if self.model else bool(active),
                    "duration_ms": asset.get("duration_ms"), "active_by_model": active,
                    "source_reference_duration_ms": self._index["assets"].get(record.get("source_reference_asset_id"), {}).get("duration_ms"),
                    "compatibility": {
                        "voxcpm1": {"supported": True, "requires_reference_text": True,
                                    "ready": bool(record.get("reference_text"))},
                        "voxcpm2": {"supported": True, "requires_reference_text": True,
                                    "ready": bool(record.get("reference_text", "").strip())},
                    },
                })
            return result

    def resolve(self, model: str, selection: Mapping[str, Any] | None, *, emotion: str | None = None,
                is_preview: bool = False) -> ResolvedLocalTtsVoice:
        if model not in LIBRARY_MODELS:
            raise VoiceLibraryError("local_model（本地语音模型）无效。")
        if self.model is not None and model != self.model:
            raise VoiceLibraryError("音色库与请求模型不匹配。")
        if not isinstance(selection, Mapping):
            raise VoiceLibraryError("尚未配置可用音色，请先导入或创建音色并启用。")
        voice = self.get_voice(str(selection.get("voice_id") or ""), selection.get("revision"))
        if model == 'aniflive' and voice.get('default_reference_registered') is False:
            raise VoiceLibraryError('模型默认合成参考未登记，请在参考音频中选择一段已就绪录音并设为默认。')
        path = self.asset_path(voice["reference_asset_id"])
        if not voice.get("reference_text", "").strip():
            raise VoiceLibraryError("请先填写参考音频的准确转写，再启用或使用克隆音色。")
        native_id = "aniflive" if model == "aniflive" else "voxcpm1-stream" if model == "voxcpm1" else "voxcpm2-stream"
        return ResolvedLocalTtsVoice(
            model=model, native_model_id=native_id, voice_id=voice["id"], revision=voice["revision"],
            reference_path=path, reference_text=voice.get("reference_text", ""),
            style_description="", emotion=None,  # 已确认样音承载固定音色与语气，不再逐句注入描述。
            reference_mode="voice", is_preview=is_preview,
            voice_source=str(voice.get("source") or "legacy"),
            reference_language=voice.get("reference_language", "zh"),
            references=tuple({key: row[key] for key in ('id', 'asset_id', 'tag', 'name', 'intensity', 'reference_language', 'reference_text')}
                             for row in voice.get('references', []) if row.get('status', 'ready') == 'ready'
                             and row['id'] != voice.get('default_reference_id')
                             and row['asset_id'] != voice['reference_asset_id']),
        )

    def resolve_design(self, description: str, *, emotion: str | None = None,
                       is_preview: bool = False) -> ResolvedLocalTtsVoice:
        description = _collapse_description(description, "design_description", 500)
        if not description:
            raise VoiceLibraryError("design_description（音色设计描述）不能为空。")
        return ResolvedLocalTtsVoice(
            model="voxcpm2", native_model_id="voxcpm2-stream", voice_id=None, revision=None,
            reference_path=None, reference_text="", style_description=description,
            emotion=emotion, reference_mode="design", is_preview=is_preview, voice_source="design",
        )

    def resolve_draft(self, model: str, payload: Mapping[str, Any], *, emotion: str | None = None,
                      is_preview: bool = True) -> ResolvedLocalTtsVoice:
        """解析未保存的克隆草稿，不把其内容写入正式音色或启用选择。"""
        if self.model is not None and model != self.model:
            raise VoiceLibraryError("音色草稿属于另一模型。")
        if payload.get("reference_mode") == "design" or (
            payload.get("source") == "design" and not payload.get("reference_asset_id")
        ):
            if model != "voxcpm2":
                raise VoiceLibraryError("VoxCPM1（第一代模型）不支持音色设计。")
            return self.resolve_design(
                str(payload.get("design_description") or payload.get("style_description") or ""),
                emotion=emotion, is_preview=is_preview,
            )
        voice = self._normalize_voice(payload)
        with self._lock:
            if voice["reference_asset_id"] not in self._index["assets"]:
                raise FileNotFoundError("参考音频素材不存在。")
            if any(row['asset_id'] not in self._index['assets'] for row in voice.get('references', []) if row['status'] == 'ready'):
                raise FileNotFoundError('情绪参考音频素材不存在。')
            path = self.asset_path(voice["reference_asset_id"])
        if model == "voxcpm1" and not voice["reference_text"]:
            raise VoiceLibraryError("VoxCPM1（第一代本地语音模型）需要填写参考音频转写文本。")
        return ResolvedLocalTtsVoice(
            model=model, native_model_id="aniflive" if model == "aniflive" else "voxcpm1-stream" if model == "voxcpm1" else "voxcpm2-stream",
            voice_id=None, revision=None, reference_path=path,
            reference_text=voice["reference_text"], style_description="",
            emotion=None, reference_mode="voice", is_preview=is_preview,
            voice_source=str(voice.get("source") or "import"),
            reference_language=voice.get("reference_language", "zh"),
            references=tuple({key: row[key] for key in ('id', 'asset_id', 'tag', 'name', 'intensity', 'reference_language', 'reference_text')}
                             for row in voice.get('references', []) if row.get('status', 'ready') == 'ready'
                             and row['id'] != voice.get('default_reference_id')
                             and row['asset_id'] != voice['reference_asset_id']),
        )

    def delete_voice(self, voice_id: str, active_by_model: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            if (self._index.get("default_voice") or {}).get("voice_id") == voice_id:
                raise VoiceDeleteConflict("默认音色用于稳定回退，不能删除。")
            if self.model and (self._index.get("active_voice") or {}).get("voice_id") == voice_id:
                self.activate(None)
            active_by_model = active_by_model or {}
            references = [model for model, item in active_by_model.items()
                          if isinstance(item, Mapping) and item.get("voice_id") == voice_id]
            if references:
                raise VoiceDeleteConflict("该音色仍被以下模型启用，先切换这些模型的音色后才能删除：" + "、".join(references))
            if voice_id not in self._index["voices"]:
                raise FileNotFoundError("音色条目不存在。")
            updated = json.loads(json.dumps(self._index))
            del updated["voices"][voice_id]
            self._save_index(updated)
            self.collect_garbage()

    def migration_record(self) -> dict[str, Any] | None:
        with self._lock:
            value = self._index["migrations"].get("default_voice")
            return dict(value) if isinstance(value, dict) else None

    def set_migration_record(self, voice_id: str, revision: int) -> None:
        with self._lock:
            updated = json.loads(json.dumps(self._index))
            updated["migrations"]["default_voice"] = {
                "voice_id": voice_id, "revision": revision, "completed_at": _utc_now(),
            }
            self._save_index(updated)

    def collect_garbage(self, *, max_age_seconds: float = 24 * 60 * 60) -> None:
        """仅清理超过 24 小时且不被任一版本引用的素材。"""
        if self._index.get('schema_version') != 1:
            raise VoiceLibraryError('多模型音色索引必须通过模型音色库路由回收，已保留全部素材。')
        self._check_assets_directory()
        now = datetime.now(timezone.utc).timestamp()
        referenced = {
            revision.get(field)
            for voice in self._index.get("voices", {}).values()
            for revision in voice.get("revisions", {}).values()
            for field in ("reference_asset_id", "source_reference_asset_id")
        }
        referenced.update(row.get(field) for voice in self._index.get('voices', {}).values()
                          for revision in voice.get('revisions', {}).values()
                          for row in revision.get('references', []) if isinstance(row, dict)
                          for field in ('asset_id', 'source_asset_id'))
        with self._lock:
            updated = json.loads(json.dumps(self._index))
            changed = False
            for asset_id, metadata in list(updated["assets"].items()):
                created = metadata.get("created_at")
                try:
                    age = now - datetime.fromisoformat(str(created).replace("Z", "+00:00")).timestamp()
                except (TypeError, ValueError):
                    age = 0
                if asset_id not in referenced and not self._leases.get(asset_id) and age > max_age_seconds:
                    self._asset_path(asset_id).unlink(missing_ok=True)
                    self._high_fidelity_path(asset_id).unlink(missing_ok=True)
                    self._source_path(asset_id).unlink(missing_ok=True)
                    del updated["assets"][asset_id]
                    changed = True
            if changed:
                self._save_index(updated)
            # 兼容旧版本只移除主素材和索引时留下的无主高保真副本。
            for path in self.assets_dir.glob("*.hifi.wav"):
                if path.is_symlink() or path.resolve().parent != self.assets_dir:
                    continue
                asset_id = path.name.removesuffix(".hifi.wav")
                if (_ID_RE.fullmatch(asset_id) and asset_id not in updated["assets"]
                        and not self._leases.get(asset_id)
                        and now - path.stat().st_mtime > max_age_seconds):
                    path.unlink(missing_ok=True)
            for temporary in self.root.glob(".index-*.json.tmp"):
                try:
                    if now - temporary.stat().st_mtime > max_age_seconds:
                        temporary.unlink(missing_ok=True)
                except OSError:
                    continue

    @staticmethod
    def design_signature(payload: Mapping[str, Any]) -> dict[str, Any]:
        """design_signature（候选来源）：按保存规则规范化源转写，再绑定样音输入。"""
        signature = {key: payload.get(key) for key in (
            "design_description", "design_text", "source_reference_asset_id", "source_reference_text", "inference_steps")}
        # source_reference_text（克隆源转写）：试音打标与保存校验统一去除首尾空白。
        signature["source_reference_text"] = _safe_text(payload.get("source_reference_text", ""), "source_reference_text", 2000)
        if "generation_recipe" in payload:
            signature["generation_recipe"] = payload["generation_recipe"]  # generation_recipe（实际生成配方）。
        return signature

    def mark_design(self, asset_id: str, payload: Mapping[str, Any]) -> None:
        with self._lock:
            self.asset_path(asset_id)
            updated = json.loads(json.dumps(self._index))
            updated["assets"][asset_id]["design_provenance"] = self.design_signature(payload)
            self._save_index(updated)

    @property
    def active_selection(self) -> dict[str, Any] | None:
        with self._lock:
            value = self._index.get("active_voice") or self._index.get("default_voice")
            return dict(value) if value else None

    def activate(self, selection: Mapping[str, Any] | None) -> dict[str, Any] | None:
        with self._lock:
            if self.model == "aniflive" and selection is None:
                updated = json.loads(json.dumps(self._index))
                updated["active_voice"] = None  # 空选择恢复当前基底包内置参考。
                self._save_index(updated)
                return None
            chosen = dict(selection or self._index.get("default_voice") or {})
            self.resolve(self.model, chosen)
            updated = json.loads(json.dumps(self._index))
            updated["active_voice"] = chosen
            self._save_index(updated)
            return chosen

    def set_default_reference(self, voice_id: str, expected_revision: int, reference_id: str | None) -> dict[str, Any]:
        """切换模型默认参考；录音记录保留，运行时情绪候选排除默认录音。"""
        if self.model != 'aniflive':
            raise VoiceLibraryError('仅本地语音参考库支持设置模型默认参考。')
        with self._lock:
            voice = self.get_voice(voice_id)
            if type(expected_revision) is not int or voice['revision'] != expected_revision:
                raise VoiceRevisionConflict('音色版本已更新，请刷新后重试。')
            entries = list(voice.get('references', []))
            # 旧版本基础参考补成独立记录，保留其原编号及素材，不丢失旧默认。
            base_id = voice.get('default_reference_id') or hashlib.sha256(('base-reference:' + voice_id).encode()).hexdigest()[:32]
            if voice.get('default_reference_registered', True) and not any(row['id'] == base_id for row in entries):
                entries.append({'id': base_id, 'name': '原基础参考', 'tag': 'base_' + base_id[:12],
                    'asset_id': voice['reference_asset_id'], 'source_asset_id': None,
                    'reference_text': voice['reference_text'], 'reference_language': voice.get('reference_language', 'zh'),
                    'intensity': .5, 'status': 'ready', 'error': '', 'verification_source': 'manual', 'provenance': {}})
            payload = {**voice, 'references': entries, 'default_reference_registered': reference_id is not None}
            if reference_id is not None:
                row = next((item for item in entries if item['id'] == reference_id), None)
                if not row or row.get('status') != 'ready' or not row.get('asset_id'):
                    raise VoiceLibraryError('默认参考必须是本模型内已就绪的参考录音。')
                self.asset_path(row['asset_id'])
                payload.update(default_reference_id=row['id'], reference_asset_id=row['asset_id'],
                               reference_text=row['reference_text'], reference_language=row['reference_language'])
            result = self.update_voice(voice_id, expected_revision, payload)
            updated = json.loads(json.dumps(self._index))
            updated['default_voice'] = {'voice_id': voice_id, 'revision': result['revision']}
            updated['active_voice'] = dict(updated['default_voice'])
            updated['migrations']['default_reference_choice'] = {'source': 'manual', 'registered': reference_id is not None}
            self._save_index(updated)
            return result

    def register_default(self, data: bytes, transcript: str, *, language: str = 'zh', registered: bool = True) -> dict[str, Any]:
        """register_default（登记默认项）：完整素材就绪后才写入启用选择。"""
        with self._lock:
            if self._index.get("default_voice"):
                voice = self.get_voice(self._index["default_voice"]["voice_id"])
                if voice.get('default_reference_registered') is False:
                    return voice  # 未登记是合法状态；不能把验收参考再次自动设为默认。
                try:
                    self.asset_path(voice["reference_asset_id"])
                except FileNotFoundError:
                    # 只能原位恢复同一默认素材；用户更换过默认样音时保留原引用并明确报错。
                    normalized, duration_ms = self._normalize_audio(data, "default.wav")
                    seed = self._index["migrations"].get("default_seed", {})
                    matches_seed = (seed.get("asset_id") == voice["reference_asset_id"]
                                    and seed.get("sha256") == hashlib.sha256(normalized).hexdigest()) if seed else (
                                        voice.get("source") == "legacy" and voice.get("revision") == 1)
                    if voice.get("reference_text") != transcript or not matches_seed:
                        raise VoiceLibraryError("默认音色参考音频缺失，请重新导入原参考音频。")
                    asset_id = voice["reference_asset_id"]
                    destination = self._asset_path(asset_id)
                    temporary = destination.with_name(f".{asset_id}-{uuid4().hex}.tmp")
                    try:
                        with temporary.open("wb") as handle:
                            handle.write(normalized)
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.replace(temporary, destination)
                        updated = json.loads(json.dumps(self._index))
                        updated["assets"].setdefault(asset_id, {
                            "created_at": _utc_now(), "duration_ms": duration_ms,
                            "sample_rate": 16000, "channels": 1, "format": "wav",
                        })
                        self._save_index(updated)
                    finally:
                        temporary.unlink(missing_ok=True)
                return voice
            asset = self.put_import(data, "default.wav")
            voice = self.create_voice({"name": "默认音色" if registered else "模型参考音频", "source": "legacy", "reference_asset_id": asset["asset_id"], "reference_text": transcript, "reference_language": language,
                                       **({'default_reference_registered': False} if not registered else {})})
            updated = json.loads(json.dumps(self._index))
            selection = {"voice_id": voice["id"], "revision": voice["revision"]}
            updated["default_voice"] = selection
            updated.setdefault("active_voice", selection)
            # default_seed（默认种子来源）：asset_id（原素材编号）及 sha256（规范化音频摘要）。
            updated["migrations"]["default_seed"] = {"asset_id": asset["asset_id"],
                "sha256": hashlib.sha256(self.asset_bytes(asset["asset_id"])).hexdigest()}
            # default_source（来源默认配置）：恢复时创建新版本，历史版本继续保留。
            updated["migrations"]["default_source"] = {"voice_id": voice["id"], "revision": voice["revision"], "references": []}
            self._save_index(updated)
            return voice

    def restore_default(self) -> dict[str, Any]:
        """从登记的来源创建默认音色新版本，并启用该版本。"""
        with self._lock:
            source = self._index['migrations'].get('default_source')
            if not isinstance(source, dict):
                raise VoiceLibraryError('没有可核实的模型默认来源，请先同步模型参考。')
            voice_id = source['voice_id']
            seed = self.get_voice(voice_id, source['revision'])
            current = self.get_voice(voice_id)
            restored = self.update_voice(voice_id, current['revision'], {**seed, 'references': source.get('references', [])})
            self.activate({'voice_id': voice_id, 'revision': restored['revision']})
            return restored

    def pin(self, snapshot: ResolvedLocalTtsVoice):
        """pin（在途引用）：删除条目后也不回收正在使用的参考素材。"""
        assets = {snapshot.reference_path.stem} if snapshot.reference_path else set()
        assets.update(row['asset_id'] for row in snapshot.references)
        if assets:
            with self._lock:
                for asset_id in assets:
                    self.asset_path(asset_id)  # 素材已回收时拒绝建立失效租约。
                for asset_id in assets:
                    self._leases[asset_id] = self._leases.get(asset_id, 0) + 1
        def release():
            if assets:
                with self._lock:
                    for asset_id in assets:
                        self._leases[asset_id] = max(0, self._leases.get(asset_id, 0) - 1)
        return release

    @contextmanager
    def snapshot_guard(self):
        """snapshot_guard（快照保护）：解析参考素材与建立会话租约必须原子完成。"""
        with self._lock:
            yield


class _ScopedVoiceLibrary(VoiceLibrary):
    """按基础模型查看共享素材与独立音色版本。"""
    def __init__(self, owner, model_id):
        self.owner = owner
        self.model_id = model_id
        self.model = 'aniflive'
        self.root = owner.shared.root
        self.assets_dir = owner.shared.assets_dir
        self.index_path = owner.shared.index_path
        self._lock = owner.shared._lock
        self._leases = owner.shared._leases

    @property
    def _index(self):
        value = self.owner.shared._index
        bucket = value['models'][self.model_id]
        return {'schema_version': 1, 'assets': value['assets'], **bucket}

    def _save_index(self, value):
        shared = json.loads(json.dumps(self.owner.shared._index))
        shared['assets'] = value['assets']
        shared['models'][self.model_id] = {key: item for key, item in value.items()
                                            if key not in {'schema_version', 'assets'}}
        self.owner.shared._save_index(shared)

    def _normalize_voice(self, payload, *, source=None):
        if payload.get('model') == self.model_id:
            payload = {**payload, 'model': 'aniflive'}
        return super()._normalize_voice(payload, source=source)

    def list_voices(self, active_by_model=None):
        rows = super().list_voices(active_by_model)
        for row in rows:
            row['model'] = self.model_id
        return rows

    def resolve(self, model, selection, **kwargs):
        from dataclasses import replace
        if model not in {'aniflive', self.model_id}:
            raise VoiceLibraryError('音色库与请求模型不匹配。')
        return replace(super().resolve('aniflive', selection, **kwargs), base_model_id=self.model_id)

    def resolve_draft(self, model, payload, **kwargs):
        from dataclasses import replace
        if model not in {'aniflive', self.model_id}:
            raise VoiceLibraryError('音色库与请求模型不匹配。')
        return replace(super().resolve_draft('aniflive', payload, **kwargs), base_model_id=self.model_id)

    def collect_garbage(self, *, max_age_seconds=24 * 60 * 60):
        """共享素材必须同时核对全部模型及历史音色版本。"""
        with self._lock:
            all_voices = [voice for bucket in self.owner.shared._index['models'].values()
                          for voice in bucket.get('voices', {}).values()]
            referenced = set()
            for voice in all_voices:
                for revision in voice.get('revisions', {}).values():
                    referenced.update(revision.get(key) for key in ('reference_asset_id', 'source_reference_asset_id'))
                    referenced.update(row.get(field) for row in revision.get('references', []) if isinstance(row, dict)
                                      for field in ('asset_id', 'source_asset_id'))
            updated = json.loads(json.dumps(self.owner.shared._index))
            now = datetime.now(timezone.utc).timestamp()
            changed = False
            for asset_id, metadata in list(updated['assets'].items()):
                try:
                    age = now - datetime.fromisoformat(str(metadata.get('created_at')).replace('Z', '+00:00')).timestamp()
                except (ValueError, TypeError):
                    continue
                if asset_id not in referenced and not self._leases.get(asset_id) and age > max_age_seconds:
                    self._asset_path(asset_id).unlink(missing_ok=True)
                    self._high_fidelity_path(asset_id).unlink(missing_ok=True)
                    self._source_path(asset_id).unlink(missing_ok=True)
                    del updated['assets'][asset_id]
                    changed = True
            if changed:
                self.owner.shared._save_index(updated)


class ModelVoiceLibraries:
    """ModelVoiceLibraries（音色库路由）：仅开放 AnifLive，旧库原件保持离线。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.shared = VoiceLibrary(self.root / 'aniflive' / 'voices', model='aniflive', defer_gc=True)
        self.libraries = {}
        with self.shared._lock:
            old = self.shared._index
            if old['schema_version'] == 1:
                from ..compatibility import migrate_tts_voice_index
                value = migrate_tts_voice_index(self.root, old, self.shared.index_path)
                self.shared._save_index(value)
        # 初始化当前本地模型的轻量路由，不触碰旧 VoxCPM（旧语音模型）资料。
        self.for_model('aniflive')

    def _current_model(self):
        try:
            settings = json.loads((self.root.parent / 'config' / 'product-settings.json').read_text(encoding='utf-8'))
            value = settings.get('tts', {}).get('local_model')
            if value in self.shared._index['models']:
                return value
        except (OSError, ValueError, TypeError):
            pass
        models = self.shared._index['models']
        return 'aniflive' if 'aniflive' in models else next(iter(models), 'aniflive')

    def for_model(self, model: str) -> VoiceLibrary:
        if model == 'aniflive':
            model = self._current_model()
        from .settings import valid_local_model
        if model != 'aniflive' and not valid_local_model(model):
            raise VoiceLibraryError("model（音色所属模型）无效。")
        with self.shared._lock:
            if model not in self.shared._index['models']:
                updated = json.loads(json.dumps(self.shared._index))
                updated['models'][model] = {'voices': {}, 'migrations': {}}
                self.shared._save_index(updated)
            if model not in self.libraries:
                self.libraries[model] = _ScopedVoiceLibrary(self, model)
        return self.libraries[model]

    def resolve(self, model, selection, **kwargs):
        return self.for_model(model).resolve(model, selection, **kwargs)

    def resolve_draft(self, model, payload, **kwargs):
        return self.for_model(model).resolve_draft(model, payload, **kwargs)

    def selections(self):
        # _save_index publishes a fresh index only after the atomic file
        # commit.  Capture that immutable committed view instead of waiting
        # for a background writer's disk I/O on the live snapshot path.
        index = self.shared._index
        return {
            model: dict(selected) if selected else None
            for model, bucket in index['models'].items()
            for selected in [bucket.get('active_voice') or bucket.get('default_voice')]
        }

    def selected_voice(self, model: str):
        """Project an already registered selection from the existing index.

        Display does not re-open asset files.  The real resolve/prepare/pin
        boundaries still check the selected asset before it is used.
        """
        index = self.shared._index
        bucket = index['models'].get(model)
        if bucket is None:
            return None
        selection = bucket.get('active_voice') or bucket.get('default_voice')
        if not selection:
            return None
        stored = bucket['voices'].get(selection['voice_id'])
        if stored is None:
            raise FileNotFoundError('音色条目不存在。')
        revision = selection.get('revision')
        if revision is None:
            revision = stored['latest_revision']
        record = stored['revisions'].get(str(revision))
        if not isinstance(record, dict):
            raise FileNotFoundError('音色版本不存在。')
        if record['reference_asset_id'] not in index['assets']:
            raise FileNotFoundError('音频素材不存在。')
        return {'id': selection['voice_id'], **json.loads(json.dumps(record))}

    def pin(self, snapshot):
        return self.for_model(snapshot.base_model_id or snapshot.model).pin(snapshot)
