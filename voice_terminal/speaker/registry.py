from __future__ import annotations

from copy import copy
from functools import wraps
import json
import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ..core.events import utc_now_iso

try:  # numpy is already a runtime dependency of the audio stack.
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover - optional sidecar remains unavailable
    np = None  # type: ignore[assignment]


#: Minimum cosine between the stored frontend probe embedding and the one
#: produced by the running binary.  Anything below this means the features (or
#: the model weights) changed and every stored template is in a different
#: coordinate system.
PROBE_MATCH_THRESHOLD = 0.9999

#: Pairwise cosine below which three enrollment segments are considered to
#: disagree about who is speaking.  Same-speaker segments recorded minutes
#: apart through one device score well above this.
ENROLLMENT_SELF_SIMILARITY_MIN = 0.70

#: Shortest acceptable voiced speech per enrollment segment.
ENROLLMENT_MIN_SEGMENT_SPEECH_MS = 3000

#: Total voiced speech required across the whole enrollment.  Text-independent
#: verification services commonly ask for ~20 s of audio; we accept less but
#: not so little that the centroid is built from a couple of seconds.
ENROLLMENT_MIN_TOTAL_SPEECH_MS = 15000

#: Minimum voiced fraction of an enrollment segment when the WebRTC VAD
#: measured it.  Speech buried in noise (or a segment that is mostly silence)
#: produces a template dominated by the room, not the speaker.  Published
#: vendor guidance asks for 60%+; 50% is used here so that a normal continuous
#: reading is never rejected outright.
ENROLLMENT_MIN_SPEECH_RATIO = 0.50

#: Largest tolerated clipped-sample fraction in an enrollment segment.
ENROLLMENT_MAX_CLIPPED_RATIO = 0.005


@dataclass(frozen=True)
class SpeakerTemplate:
    template_id: str
    label: str
    quality: dict[str, Any]
    created_at: str
    include_in_centroid: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "label": self.label,
            "quality": dict(self.quality),
            "created_at": self.created_at,
            "include_in_centroid": self.include_in_centroid,
        }


class _SpeakerProfile:
    """Local, atomic single-user profile store; raw enrollment audio is never saved."""

    SCHEMA_VERSION = 2

    def __init__(self, root: Path, *, model_id: str, expected_frontend: str | None) -> None:
        self.root = root
        self.path = self.root / "registry.json"
        self.templates_dir = self.root / "templates"
        self.probe_path = self.root / "probe.npy"
        self.model_id = model_id
        self._expected_frontend = expected_frontend
        self.model_version = model_id
        self.user_id = "owner"
        self.user_name = "主人"
        self.templates: dict[str, SpeakerTemplate] = {}
        self.centroid: tuple[float, ...] = ()
        self.vector_dim = 0
        self.warning: str | None = None
        self.stale = False
        self.stale_reason: str | None = None
        self._stored_fingerprint: dict[str, Any] | None = None
        self._runtime_fingerprint: dict[str, Any] | None = None
        self._vectors: dict[str, tuple[float, ...]] = {}
        self._references: tuple[tuple[str, tuple[float, ...]], ...] = ()
        self._invalid_probe = False
        self._index_present = False
        self.reviewed = False
        self._damaged = False
        self._legacy = False

    # ------------------------------------------------------------- fingerprint
    def set_runtime_fingerprint(self, fingerprint: Mapping[str, Any] | None,
                                probe: Sequence[float] | None = None) -> None:
        """Declare which feature frontend/model the running process uses.

        Called by Voice Server once the native model is available.  Profiles
        recorded by a different frontend are marked stale instead of being
        silently compared in the wrong coordinate system: that failure mode
        looks like "everyone is rejected" and is impossible to diagnose from
        the scores alone.
        """
        if fingerprint:
            value = {str(key): fingerprint[key] for key in sorted(fingerprint)}
            if probe:
                value["probe"] = list(probe)
            self._runtime_fingerprint = value
        else:
            self._runtime_fingerprint = None
        self._refresh_stale()

    def _probe_cosine(self) -> float | None:
        """Cosine between the stored probe and the running one, if both exist."""
        stored = (self._stored_fingerprint or {}).get("probe")
        current = (self._runtime_fingerprint or {}).get("probe")
        if np is None or stored is None or current is None:
            return None
        try:
            a = np.asarray(stored, dtype=np.float32)
            b = np.asarray(current, dtype=np.float32)
            if a.ndim != 1 or not a.size or a.shape != b.shape:
                return None
            denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
            if not np.isfinite(denominator) or denominator <= 1e-8:
                return None
            result = float(np.dot(a, b) / denominator)
            return result if np.isfinite(result) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def _refresh_stale(self) -> None:
        stored = self._stored_fingerprint
        runtime = self._runtime_fingerprint
        self.stale = False
        self.stale_reason = None
        if self.warning or not self.templates:
            return
        if self._invalid_probe:
            self.stale, self.stale_reason = True, "invalid_fingerprint"
            return
        if self._index_present and stored is None:
            # A schema-1 profile predates fingerprinting entirely.
            self.stale = True
            self.stale_reason = "profile_schema_upgraded"
            return
        if stored is not None and str(stored.get("model_id") or "") != self.model_id:
            self.stale, self.stale_reason = True, "speaker_model_changed"
            return
        if stored is not None and runtime is None and self._expected_frontend is not None:
            if stored.get("frontend_version") != self._expected_frontend:
                self.stale, self.stale_reason = True, "feature_frontend_changed"
            return
        if runtime is None or stored is None:
            # No runtime fingerprint declared (unit tests, offline tooling) or
            # nothing enrolled yet: leave the profile usable.
            return
        if str(stored.get("frontend_version") or "") != str(runtime.get("frontend_version") or ""):
            self.stale = True
            self.stale_reason = "feature_frontend_changed"
            return
        if str(stored.get("model_id") or "") != str(runtime.get("model_id") or ""):
            self.stale = True
            self.stale_reason = "speaker_model_changed"
            return
        cosine = self._probe_cosine()
        if cosine is None:
            if runtime.get("probe"):
                # The running process can prove itself numerically but the
                # profile cannot: treat it as unverifiable rather than assume
                # it matches.
                self.stale = True
                self.stale_reason = "profile_missing_probe"
            return
        if cosine < PROBE_MATCH_THRESHOLD:
            self.stale = True
            self.stale_reason = "feature_numeric_mismatch"

    @property
    def available(self) -> bool:
        return bool(not self.stale and self.centroid and self._vectors)

    @property
    def registration_notice(self) -> str:
        if not self.reviewed:
            return ""
        if (self._damaged or self.warning or self.stale or self._legacy
                or len(self._vectors) != len(self.templates) or self.templates and not self.centroid):
            reason = "部分声纹模板不可用" if self.available else "主人声纹资料不可用"
            return f"{reason}，请在「设置 → 识别与修订」中重新登记声纹。"
        return ""

    @property
    def centroid_template_count(self) -> int:
        return sum(1 for item in self.templates.values() if item.include_in_centroid)

    def load(self) -> None:
        self.reviewed = True
        had_registration = bool(self.templates or self._damaged)
        self.templates = {}
        self._vectors = {}
        self._references = ()
        self._invalid_probe = False
        self._damaged = False
        self._legacy = False
        self.centroid = ()
        self.vector_dim = 0
        self.warning = None
        self._stored_fingerprint = None
        self.user_id = "owner"
        self.user_name = "主人"
        self._index_present = False
        try:
            self._legacy = (self.root.parent / "registry.json").is_file()
            if not self.path.is_file():
                self._damaged = had_registration or next(self.templates_dir.glob("*.npy"), None) is not None
                self._refresh_stale()
                return
            self._index_present = True
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                raise ValueError("speaker profile schema mismatch")
            schema = raw.get("schema_version")
            if schema not in {1, self.SCHEMA_VERSION}:
                raise ValueError("speaker profile schema mismatch")
            stored_model_id = str(raw.get("model_id") or self.model_id)
            if stored_model_id != self.model_id:
                raise ValueError("speaker profile model mismatch")
            user = raw.get("user") if isinstance(raw.get("user"), Mapping) else {}
            stored_user_id = str(user.get("user_id") or "owner")
            if stored_user_id != "owner":
                raise ValueError("speaker profile only supports the fixed owner user")
            self.user_id = "owner"
            self.user_name = str(user.get("display_name") or "主人")[:80]
            for item in raw.get("templates", []):
                if not isinstance(item, Mapping):
                    self._damaged = True
                    continue
                template_id = str(item.get("template_id") or "")
                if not self._valid_template_id(template_id):
                    self._damaged = True
                    continue
                template = SpeakerTemplate(
                    template_id=template_id,
                    label=str(item.get("label") or "自定义")[:80],
                    quality=dict(item.get("quality") or {}) if isinstance(item.get("quality"), Mapping) else {},
                    created_at=str(item.get("created_at") or ""),
                    include_in_centroid=item.get("include_in_centroid") is not False,
                )
                self.templates[template_id] = template
            raw_dim = raw.get("vector_dim")
            if isinstance(raw_dim, int) and raw_dim > 0:
                self.vector_dim = raw_dim
            fingerprint = raw.get("feature_fingerprint")
            self._stored_fingerprint = dict(fingerprint) if isinstance(fingerprint, Mapping) else None
            if schema == 1:
                # Preserve the vectors for inspection but never score against
                # them: they were produced by a different feature frontend.
                self._stored_fingerprint = None
            elif self._stored_fingerprint is not None and np is not None:
                probe_dim = self._stored_fingerprint.get("embedding_dim")
                try:
                    probe = np.load(self.probe_path, allow_pickle=False).reshape(-1)
                    norm = float(np.linalg.norm(probe))
                    if not np.isfinite(norm) or norm <= 1e-8 or (probe_dim and probe.size != probe_dim):
                        raise ValueError("声纹指纹样本无效")
                    self._stored_fingerprint["probe"] = [float(x) for x in probe]
                except FileNotFoundError:
                    self._invalid_probe = bool(probe_dim)
                except Exception:
                    self._invalid_probe = True
            # The centre is derived from the template files every time.  A
            # crash between vector/registry replacement must never leave a
            # stale centre being used for a later identity decision.
            self.rebuild_centroid(persist=False)
            self._legacy = self._legacy and not self.centroid
        except Exception as exc:
            self.warning = f"声纹资料无法读取，已按未注册处理：{type(exc).__name__}"
            self.templates = {}
            self.centroid = ()
            self._stored_fingerprint = None
        try:
            self._refresh_stale()
        except (TypeError, ValueError, OverflowError):
            self.stale = True
            self.stale_reason = "invalid_fingerprint"

    @staticmethod
    def _valid_template_id(value: str) -> bool:
        # IDs are generated UUID4 hex strings.  Reject path separators and
        # arbitrary registry input before it is ever joined to templates_dir.
        return len(value) == 32 and all(char in "0123456789abcdef" for char in value)

    def snapshot(self) -> dict[str, Any]:
        count = self.centroid_template_count
        notice = self.registration_notice
        warning = self.warning or notice or None
        if warning is None and self.templates and count < 2:
            warning = "只有 1 组模板纳入主声纹中心，建议至少保留 2 组以提高稳定性。"
        return {
            "available": self.available,
            "schema_version": self.SCHEMA_VERSION,
            "user": {"user_id": self.user_id, "display_name": self.user_name},
            "model_id": self.model_id,
            "model_version": self.model_version,
            "vector_dim": self.vector_dim,
            "template_count": len(self.templates),
            "centroid_template_count": count,
            "templates": [item.to_payload() for item in self.templates.values()],
            "warning": warning,
            "stale": self.stale,
            "stale_reason": "speaker_model_changed" if self._legacy else self.stale_reason,
            "feature_fingerprint": ({
                key: value for key, value in (self._stored_fingerprint or {}).items() if key != "probe"
            } or None),
            "runtime_fingerprint": ({
                key: value for key, value in (self._runtime_fingerprint or {}).items() if key != "probe"
            } or None),
            "needs_reenrollment": bool(notice),
            "registration_notice": notice,
        }

    def vectors(self, *, include_centroid: bool = True, scoring: bool = False) -> Sequence[tuple[str, tuple[float, ...]]]:
        if scoring:
            if not self.available:
                return ()
            return self._references if include_centroid else self._references[1:]
        result = [("centroid", self.centroid)] if include_centroid and self.centroid else []
        result.extend(self._vectors.items())
        return result

    @staticmethod
    def _normalize(vector: Any) -> Any:
        if np is None:
            return vector
        value = np.asarray(vector, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(value))
        return value / norm if norm > 1e-8 else value

    @classmethod
    def _validated_normalize(cls, vector: Any) -> Any:
        """Normalize one embedding and reject empty, non-finite, or zero data.

        A zero vector is technically non-empty and JSON/NumPy can persist it,
        but it can never participate in cosine matching.  Rejecting it here
        keeps a successful enrollment from advertising an unusable profile.
        """

        if np is None:
            raise RuntimeError("numpy unavailable")
        normalized = cls._normalize(vector)
        value = np.asarray(normalized, dtype=np.float32).reshape(-1)
        if not value.size or not np.isfinite(value).all():
            raise ValueError("声纹向量为空或包含无效数值")
        if float(np.linalg.norm(value)) <= 1e-8:
            raise ValueError("声纹向量不能是零向量")
        return value

    def _write_json(self, payload: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".speaker-registry-", suffix=".json", dir=str(self.root))
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self._index_present = True
            self._damaged = self._legacy = False
            self.reviewed = True
        finally:
            temporary.unlink(missing_ok=True)

    def _write_probe(self, probe: Sequence[float]) -> None:
        if np is None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".speaker-probe-", suffix=".npy", dir=str(self.root))
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            np.save(temporary, np.asarray(probe, dtype=np.float32), allow_pickle=False)
            os.replace(temporary, self.probe_path)
        finally:
            temporary.unlink(missing_ok=True)

    def _save_enrollment(self, probe: Sequence[float] | None, *, update_probe: bool) -> None:
        if not update_probe:
            self._write_json(self._payload())
            return
        backup = None
        if self.probe_path.is_file():
            backup = self.probe_path.with_name(f".probe-{uuid4().hex}.npy")
            try:
                shutil.copyfile(self.probe_path, backup)
            except OSError:
                backup.unlink(missing_ok=True)
                raise
        try:
            if probe:
                self._write_probe(probe)
            else:
                self.probe_path.unlink(missing_ok=True)
            self._write_json(self._payload())
        except BaseException:
            if backup is not None:
                os.replace(backup, self.probe_path)
            else:
                self.probe_path.unlink(missing_ok=True)
            raise
        if backup is not None:
            try:
                backup.unlink()
            except OSError:
                logging.getLogger(__name__).warning("speaker.probe_backup_cleanup_failed")

    def _payload(self) -> dict[str, Any]:
        fingerprint = None
        if self._stored_fingerprint:
            fingerprint = {key: value for key, value in self._stored_fingerprint.items() if key != "probe"}
        return {
            "schema_version": self.SCHEMA_VERSION,
            "user": {"user_id": self.user_id, "display_name": self.user_name},
            "model_id": self.model_id,
            "model_version": self.model_version,
            "vector_dim": self.vector_dim,
            "centroid": list(self.centroid),
            "templates": [item.to_payload() for item in self.templates.values()],
            "feature_fingerprint": fingerprint,
        }

    def _write_vector(self, template_id: str, vector: Any) -> tuple[float, ...]:
        if np is None:
            raise RuntimeError("numpy unavailable")
        self.templates_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{template_id}-", suffix=".npy", dir=str(self.templates_dir))
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            stored = self._normalize(vector)
            np.save(temporary, stored, allow_pickle=False)
            os.replace(temporary, self.templates_dir / f"{template_id}.npy")
            return tuple(float(x) for x in stored)
        finally:
            temporary.unlink(missing_ok=True)

    def rebuild_centroid(self, *, persist: bool = True) -> tuple[float, ...]:
        self._vectors = {}
        expected_dim = self.vector_dim or None
        for template_id, template in self.templates.items():
            try:
                vector = np.asarray(np.load(self.templates_dir / f"{template_id}.npy", allow_pickle=False),
                                    dtype=np.float32).reshape(-1)
                norm = float(np.linalg.norm(vector))
                if (not vector.size or not np.isfinite(norm) or norm <= 1e-8
                        or expected_dim is not None and vector.size != expected_dim):
                    continue
                self._vectors[template_id] = tuple(float(x) for x in vector)
                if template.include_in_centroid:
                    expected_dim = int(vector.size)
            except Exception:
                continue  # 单份资料损坏，仍然检查下一个登记模板。
        self._rebuild_from_memory()
        if persist:
            self._write_json(self._payload())
        return self.centroid

    def _rebuild_from_memory(self) -> None:
        candidates = [(key, value) for key, value in self._vectors.items() if self.templates[key].include_in_centroid]
        self.centroid = ()
        if candidates:
            mean = np.mean(np.asarray([vector for _, vector in candidates], dtype=np.float32), axis=0)
            norm = float(np.linalg.norm(mean))
            if np.isfinite(norm) and norm > 1e-8:
                self.centroid = tuple(float(x) for x in mean / norm)
        self.vector_dim = len(self.centroid)
        self._references = (("centroid", self.centroid), *candidates) if self.centroid else ()

    def replace_templates(self, samples: list[tuple[str, Any, Mapping[str, Any]]], *,
                          display_name: str = "主人",
                          fingerprint: Mapping[str, Any] | None = None,
                          probe: Sequence[float] | None = None) -> dict[str, Any]:
        if not samples:
            raise ValueError("至少需要一段有效声纹样本")
        if len(samples) > 8:
            raise ValueError("单用户声纹模板最多 8 组")
        old_ids = set(self.templates)
        next_templates: dict[str, SpeakerTemplate] = {}
        self.user_name = str(display_name or "主人")[:80]
        self._vectors = {}
        written: set[str] = set()
        new_dimension: int | None = None
        try:
            for label, vector, quality in samples:
                template_id = uuid4().hex
                normalized = self._validated_normalize(vector)
                dimension = int(np.asarray(normalized).reshape(-1).size)
                if new_dimension is None:
                    new_dimension = dimension
                if dimension != new_dimension or (self.vector_dim and dimension != self.vector_dim):
                    raise ValueError("声纹向量维度与现有资料不兼容")
                self._vectors[template_id] = self._write_vector(template_id, normalized)
                written.add(template_id)
                next_templates[template_id] = SpeakerTemplate(
                    template_id=template_id,
                    label=str(label or "自定义")[:80],
                    quality=dict(quality),
                    created_at=utc_now_iso(),
                )
            self.templates = next_templates
            self._damaged = self._legacy = False
            self.vector_dim = int(new_dimension or 0)
            if fingerprint is not None:
                self._stored_fingerprint = {str(key): fingerprint[key] for key in sorted(fingerprint)}
                self._invalid_probe = False
                if probe:
                    self._stored_fingerprint["probe"] = [float(x) for x in probe]
            self._rebuild_from_memory()
            if not self.centroid:
                raise ValueError("无法从这些模板重建主声纹中心")
            self.warning = None
            self._refresh_stale()
            self._save_enrollment(probe, update_probe=fingerprint is not None)
        except Exception:
            for template_id in written:
                (self.templates_dir / f"{template_id}.npy").unlink(missing_ok=True)
            raise
        for stale in old_ids - set(next_templates):
            try:
                (self.templates_dir / f"{stale}.npy").unlink(missing_ok=True)
            except OSError:
                # The new registry is already committed; an orphaned old
                # vector is harmless because it is not referenced by JSON.
                pass
        return self.snapshot()

    def add_template(self, label: str, vector: Any, quality: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if len(self.templates) >= 8:
            raise ValueError("单用户声纹模板最多 8 组")
        template_id = uuid4().hex
        normalized = self._validated_normalize(vector)
        dimension = int(np.asarray(normalized).reshape(-1).size)
        if not dimension or (self.vector_dim and dimension != self.vector_dim):
            raise ValueError("声纹向量维度与现有资料不兼容")
        if not np.isfinite(np.asarray(normalized, dtype=np.float32)).all():
            raise ValueError("声纹向量包含无效数值")
        self._vectors = {**self._vectors, template_id: self._write_vector(template_id, normalized)}
        try:
            self.templates = dict(self.templates)
            self.templates[template_id] = SpeakerTemplate(
                template_id=template_id, label=str(label or "自定义")[:80],
                quality=dict(quality or {}), created_at=utc_now_iso(),
            )
            self.vector_dim = dimension
            self._rebuild_from_memory()
            if not self.centroid:
                raise ValueError("无法重建主声纹中心")
            self._write_json(self._payload())
            self.warning = None
        except Exception:
            (self.templates_dir / f"{template_id}.npy").unlink(missing_ok=True)
            raise
        return self.snapshot()

    def delete_template(self, template_id: str) -> dict[str, Any]:
        if template_id not in self.templates:
            raise ValueError("声纹模板不存在")
        vector_path = self.templates_dir / f"{template_id}.npy"
        backup_path: Path | None = None
        try:
            # Move the vector aside while the new registry is committed.  A
            # failed JSON write can therefore restore both halves of the
            # profile without exposing a missing referenced file.
            if vector_path.is_file():
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix=f".{template_id}-delete-", suffix=".npy", dir=str(self.templates_dir),
                )
                os.close(descriptor)
                backup_path = Path(temporary_name)
                os.replace(vector_path, backup_path)
            self.templates = dict(self.templates)
            self.templates.pop(template_id)
            self._vectors = dict(self._vectors)
            self._vectors.pop(template_id, None)
            self._rebuild_from_memory()
            self._write_json(self._payload())
            if backup_path is not None:
                try:
                    backup_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.warning = None
            return self.snapshot()
        except Exception:
            if backup_path is not None and backup_path.exists() and not vector_path.exists():
                os.replace(backup_path, vector_path)
            if backup_path is not None:
                backup_path.unlink(missing_ok=True)
            raise

    def set_template_centroid(self, template_id: str, include: bool) -> dict[str, Any]:
        """Toggle whether one retained template contributes to the centre."""

        template = self.templates.get(template_id)
        if template is None:
            raise ValueError("声纹模板不存在")
        if template.include_in_centroid is bool(include):
            return self.snapshot()
        self.templates = dict(self.templates)
        self.templates[template_id] = SpeakerTemplate(
            template_id=template.template_id,
            label=template.label,
            quality=dict(template.quality),
            created_at=template.created_at,
            include_in_centroid=bool(include),
        )
        if not any(item.include_in_centroid for item in self.templates.values()):
            raise ValueError("至少需要一个模板纳入主声纹中心")
        self._rebuild_from_memory()
        if not self.centroid:
            raise ValueError("无法重建主声纹中心")
        self._write_json(self._payload())
        self.warning = None
        return self.snapshot()


def _committed_edit(method):
    @wraps(method)
    def update(store, *args, **kwargs):
        with store._write_lock:
            # 失败的事务也可能在回滚前短暂移开文件，旧盘点同样需要作废。
            store._revision += 1
            candidate = copy(store._current)
            result = method(candidate, *args, **kwargs)
            store._current = candidate
            return result
    return update


class SpeakerProfileStore:
    """同一个存储对象发布已提交的资料版本；评分和状态读取都不取文件写锁。"""
    SCHEMA_VERSION = _SpeakerProfile.SCHEMA_VERSION

    def __init__(self, root: Path, *, model_id: str = "campplus-zh-cn-common",
                 expected_frontend: str | None = None, defer_load: bool = False,
                 previously_registered: bool = False):
        self._write_lock = threading.Lock()
        self._revision = 0
        folder = root.absolute() if defer_load else root.resolve()
        self._current = _SpeakerProfile(folder, model_id=model_id, expected_frontend=expected_frontend)
        self._current._damaged = previously_registered  # 新模型首次复核时区分已有登记失效与从未登记。
        if not defer_load:
            self.load()

    def __getattr__(self, name):
        # 只读操作绑定到同一已提交版本，所有写入口在下方显式登记。
        return getattr(self._current, name)

    @property
    def available(self) -> bool:
        return self._current.available

    def prepare(self):
        # 后台盘点不占用写锁。若正式编辑已开始，先从其提交后的版本起步。
        with self._write_lock:
            revision, candidate = self._revision, copy(self._current)
        candidate.load()
        return revision, candidate

    def publish(self, prepared) -> bool:
        revision, candidate = prepared
        if not self._write_lock.acquire(blocking=False):
            return False
        try:
            if self._revision != revision:
                return False
            previous_notice = self._current.registration_notice
            self._current = candidate
            self._revision += 1
        finally:
            self._write_lock.release()
        if candidate.registration_notice and candidate.registration_notice != previous_notice:
            logging.getLogger(__name__).warning("speaker.profile_unavailable 资料不可用 model=%s", candidate.model_id)
        return True

    def load(self):
        while True:
            if self.publish(self.prepare()):
                return

    set_runtime_fingerprint = _committed_edit(_SpeakerProfile.set_runtime_fingerprint)
    rebuild_centroid = _committed_edit(_SpeakerProfile.rebuild_centroid)
    replace_templates = _committed_edit(_SpeakerProfile.replace_templates)
    add_template = _committed_edit(_SpeakerProfile.add_template)
    delete_template = _committed_edit(_SpeakerProfile.delete_template)
    set_template_centroid = _committed_edit(_SpeakerProfile.set_template_centroid)
