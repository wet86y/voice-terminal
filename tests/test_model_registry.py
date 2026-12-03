from __future__ import annotations

import asyncio
import httpx
import json
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

from voice_terminal.config import AppConfig
from voice_terminal.model_registry.service import ModelRegistryError, ModelRegistryService


class FakeVault:
    def __init__(self, *, available: bool = True) -> None:
        self._available = available
        self.values: dict[str, str] = {}

    @property
    def available(self) -> bool:
        return self._available

    @property
    def diagnostic(self) -> str | None:
        return None if self._available else "test vault unavailable"

    def put(self, reference: str, secret: str) -> None:
        self.values[reference] = secret

    def get(self, reference: str) -> str | None:
        return self.values.get(reference)

    def delete(self, reference: str) -> None:
        self.values.pop(reference, None)


class ModelRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.model_dir = self.root / "models"
        (self.model_dir / "kws" / "sherpa-onnx-kws-zipformer-zh-en-3M").mkdir(parents=True)
        (self.model_dir / "kws" / "sherpa-onnx-kws-zipformer-zh-en-3M" / "tokens.txt").write_text("x", encoding="utf-8")
        self.applied: list[dict] = []

        async def apply(payload: dict) -> dict:
            self.applied.append(payload)
            return {"ok": True, "restarted": ["llm", "shadow_agent", "tts"]}

        self.service = ModelRegistryService(
            config=AppConfig(model_dir=self.model_dir),
            registry_path=self.root / "config" / "model-registry.json",
            vault=FakeVault(),
            apply_callback=apply,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_fixed_credentials_preserve_blank_input_and_never_echo_secrets(self) -> None:
        first = asyncio.run(self.service.save_fixed_credentials({"deepseek_api_key": "test-deepseek", "minimax_api_key": "test-minimax"}))
        self.assertTrue(first["providers"]["deepseek"]["configured"])
        self.assertNotIn("test-deepseek", json.dumps(first))
        self.assertNotIn("test-minimax", self.service.registry_path.read_text(encoding="utf-8"))
        asyncio.run(self.service.save_fixed_credentials({"deepseek_api_key": "updated-deepseek", "minimax_api_key": ""}))
        restored = asyncio.run(self.service.runtime_fixed_credentials())
        self.assertEqual(restored, {"DEEPSEEK_API_KEY": "updated-deepseek", "MINIMAX_API_KEY": "test-minimax"})
        self.assertEqual(self.applied, [])
        self.assertEqual(len(self.service.vault.values), 2)
        with self.assertRaises(ModelRegistryError):
            asyncio.run(self.service.save_fixed_credentials({"deepseek_api_key": "new", "model_id": "other-model"}))

    def test_failed_fixed_credential_write_preserves_previous_vault_and_registry(self) -> None:
        asyncio.run(self.service.save_fixed_credentials({"deepseek_api_key": "original"}))
        before = self.service.registry_path.read_bytes()
        with patch.object(self.service, "_write", side_effect=OSError("test write failure")):
            with self.assertRaises(OSError):
                asyncio.run(self.service.save_fixed_credentials({"deepseek_api_key": "replacement", "minimax_api_key": "new"}))
        self.assertEqual(self.service.registry_path.read_bytes(), before)
        self.assertEqual(asyncio.run(self.service.runtime_fixed_credentials()), {"DEEPSEEK_API_KEY": "original"})
        self.assertEqual(len(self.service.vault.values), 1)

    def test_managed_provider_credentials_are_scoped_to_data_root(self) -> None:
        request = {
            "name": "Shared test connection",
            "base_url": "https://provider.example/v1",
            "protocol": "manual",
            "capability": "llm",
            "api_key": "fake-secret-one",
            "model_id": "test-model",
        }
        vaults = [FakeVault(), FakeVault()]
        services = []
        for index, vault in enumerate(vaults):
            data_root = self.root / f"data-root-{index}"
            service = ModelRegistryService(
                config=AppConfig(model_dir=self.model_dir),
                registry_path=data_root / "config" / "model-registry.json",
                vault=vault,
            )

            async def successful_probe(_request: dict) -> dict:
                return {"ok": True, "discovery": "custom", "models": ["test-model"]}

            service._probe = successful_probe  # type: ignore[method-assign]
            services.append(service)

        asyncio.run(services[0].create_verified_provider(request))
        asyncio.run(services[1].create_verified_provider({**request, "api_key": "fake-secret-two"}))

        references = [service._load()["providers"][0]["credential_ref"] for service in services]
        self.assertNotEqual(references[0], references[1])
        self.assertEqual(vaults[0].get(references[0]), "fake-secret-one")
        self.assertEqual(vaults[1].get(references[1]), "fake-secret-two")

    def test_managed_provider_reuses_existing_credential_reference(self) -> None:
        request = {
            "name": "Existing test connection",
            "base_url": "https://existing.example/v1",
            "protocol": "manual",
            "capability": "llm",
            "api_key": "fake-secret-replacement",
            "model_id": "test-model",
        }

        async def successful_probe(_request: dict) -> dict:
            return {"ok": True, "discovery": "custom", "models": ["test-model"]}

        self.service._probe = successful_probe  # type: ignore[method-assign]
        asyncio.run(self.service.create_verified_provider(request))
        first_provider = self.service._load()["providers"][0]
        first_reference = first_provider["credential_ref"]
        self.assertEqual(self.service.vault.get(first_reference), "fake-secret-replacement")

        asyncio.run(self.service.create_verified_provider({**request, "api_key": "fake-secret-updated"}))
        second_provider = self.service._load()["providers"][0]
        self.assertEqual(second_provider["credential_ref"], first_reference)
        self.assertEqual(self.service.vault.get(first_reference), "fake-secret-updated")
        self.assertEqual(len(self.service.vault.values), 1)

    def test_deleting_last_model_keeps_credential_until_registry_commit(self) -> None:
        request = {"name": "Example", "base_url": "https://example.test", "protocol": "manual",
                   "capability": "llm", "model_id": "m", "api_key": "test-secret"}
        probe = {"ok": True, "discovery": "custom", "models": ["m"]}
        with patch.object(self.service, "_probe", new=AsyncMock(return_value=probe)):
            asyncio.run(self.service.create_verified_provider(request))
        registry = self.service._load()
        model_id = registry["models"][0]["id"]
        reference = registry["providers"][0]["credential_ref"]
        before = self.service.registry_path.read_bytes()
        with patch.object(self.service, "_write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            asyncio.run(self.service.delete_model(model_id))
        self.assertEqual(self.service.registry_path.read_bytes(), before)
        self.assertEqual(self.service.vault.get(reference), request["api_key"])
        asyncio.run(self.service.delete_model(model_id))
        self.assertIsNone(self.service.vault.get(reference))
        self.assertFalse(self.service._load()["models"])

    def test_llm_probe_requires_a_reply_in_the_selected_protocol(self) -> None:
        chat_reply = {"choices": [{"message": {"role": "assistant", "content": "OK"}}]}
        response_reply = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]}
        for protocol, response, expected in (
            ("manual", httpx.Response(204), False),
            ("manual", httpx.Response(200, text="<html>Gateway setup</html>"), False),
            ("manual", httpx.Response(302), False),
            ("manual", httpx.Response(200, json={"choices": []}), False),
            ("manual", httpx.Response(200, json=chat_reply), True),
            ("responses", httpx.Response(200, json=chat_reply), False),
            ("responses", httpx.Response(200, json=response_reply), True),
        ):
            with self.subTest(protocol=protocol, status=response.status_code, expected=expected):
                client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response))
                with patch("httpx.AsyncClient", return_value=client):
                    request = self.service._probe_llm("https://example.test", protocol, "dummy", "m")
                    if expected:
                        asyncio.run(request)
                    else:
                        with self.assertRaises(ModelRegistryError):
                            asyncio.run(request)

    def test_moved_registry_reuses_existing_credential_reference(self) -> None:
        request = {
            "name": "Migrated test connection",
            "base_url": "https://migrated.example/v1",
            "protocol": "manual",
            "capability": "llm",
            "api_key": "fake-secret-migrated",
            "model_id": "test-model",
        }
        vault = FakeVault()

        async def successful_probe(_request: dict) -> dict:
            return {"ok": True, "discovery": "custom", "models": ["test-model"]}

        old_root = self.root / "old-data-root"
        old_service = ModelRegistryService(
            config=AppConfig(model_dir=self.model_dir),
            registry_path=old_root / "config" / "model-registry.json",
            vault=vault,
        )
        old_service._probe = successful_probe  # type: ignore[method-assign]
        asyncio.run(old_service.create_verified_provider(request))
        old_provider = old_service._load()["providers"][0]
        old_reference = old_provider["credential_ref"]

        new_root = self.root / "new-data-root"
        new_registry_path = new_root / "config" / "model-registry.json"
        new_registry_path.parent.mkdir(parents=True)
        new_registry_path.write_bytes(old_service.registry_path.read_bytes())
        moved_service = ModelRegistryService(
            config=AppConfig(model_dir=self.model_dir),
            registry_path=new_registry_path,
            vault=vault,
        )
        moved_service._probe = successful_probe  # type: ignore[method-assign]

        asyncio.run(moved_service.create_verified_provider({**request, "api_key": "fake-secret-after-move"}))
        moved_provider = moved_service._load()["providers"][0]
        self.assertEqual(moved_provider["credential_ref"], old_reference)
        self.assertEqual(vault.get(old_reference), "fake-secret-after-move")
        self.assertEqual(len(vault.values), 1)

    def test_scan_is_scoped_and_hiding_persists_across_scan(self) -> None:
        first = asyncio.run(self.service.scan())
        local = next(item for item in first["models"] if item["capability"] == "local_kws")
        self.assertEqual(local["local_path"], str((self.model_dir / "kws" / "sherpa-onnx-kws-zipformer-zh-en-3M").resolve()))
        hidden = asyncio.run(self.service.hide(local["id"]))
        self.assertTrue(next(item for item in hidden["models"] if item["id"] == local["id"])["hidden"])
        rescanned = asyncio.run(self.service.scan())
        self.assertTrue(next(item for item in rescanned["models"] if item["id"] == local["id"])["hidden"])
        restored = asyncio.run(self.service.restore(local["id"]))
        self.assertFalse(next(item for item in restored["models"] if item["id"] == local["id"])["hidden"])

    def test_rescan_preserves_old_runtime_model_selected_by_active_role(self) -> None:
        scanned = asyncio.run(self.service.scan())
        registry = self.service._load()
        voice = next(row for row in scanned["models"] if row["name"] == "deepseek-flash")
        provider = next(row for row in registry["providers"] if row["id"] == voice["provider_id"])
        from voice_terminal.model_registry.service import _stable_id
        model_id = _stable_id("model", f"runtime/shadow/{provider['base_url']}/previous-model")
        registry["models"].append({**voice, "id": model_id, "name": "Shadow · previous-model", "model_id": "previous-model"})
        registry["assignments"]["voice_llm_model_id"] = model_id
        self.service._write(registry)
        result = asyncio.run(self.service.scan())
        self.assertEqual(result["assignments"]["voice_llm_model_id"], model_id)
        self.assertEqual(next(row["name"] for row in result["models"] if row["id"] == model_id), "previous-model")

    def test_apply_requires_confirmation_and_rejects_hiding_assigned_entry(self) -> None:
        scanned = asyncio.run(self.service.scan())
        voice = next(item for item in scanned["models"] if item["name"] == "deepseek-flash" and item["capability"] == "llm")
        self.assertFalse(any(item["name"].startswith("Shadow ·") for item in scanned["models"]))
        status = next(item for item in scanned["models"] if item["name"].startswith("状态汇报"))
        tts = scanned["tts_profiles"][0]
        self.assertEqual(scanned["assignments"]["tts_profile_id"], tts["id"])
        assignments = {"voice_llm_model_id": voice["id"], "status_llm_model_id": status["id"], "tts_profile_id": tts["id"], "role_settings": {"voice": {"reasoning_effort": "low", "max_context_tokens": 32768}, "status": {"reasoning_effort": "none", "max_context_tokens": 4096}}}
        assignments_without_tts = {key: value for key, value in assignments.items() if key != "tts_profile_id"}
        planned = asyncio.run(self.service.apply_assignments(assignments_without_tts, confirmed=False))
        self.assertTrue(planned["requires_confirmation"])
        with self.assertRaises(ModelRegistryError):
            asyncio.run(self.service.apply_assignments(
                {**assignments_without_tts, "tts_profile_id": "different-profile"},
                confirmed=False,
            ))
        applied = asyncio.run(self.service.apply_assignments(assignments_without_tts, confirmed=True))
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["assignments"]["tts_profile_id"], tts["id"])
        self.assertEqual(len(self.applied), 1)
        self.assertIn("status", self.applied[0])
        self.assertEqual(self.applied[0]["status"]["settings"]["reasoning_effort"], "none")
        self.assertEqual(self.applied[0]["tts"]["profile"]["model_id"], next(item["id"] for item in scanned["models"] if item["capability"] == "tts"))
        with self.assertRaises(ModelRegistryError):
            asyncio.run(self.service.hide(voice["id"]))

    def test_public_snapshot_never_contains_secret_field(self) -> None:
        snapshot = asyncio.run(self.service.scan())
        rendered = repr(snapshot).lower()
        self.assertNotIn("api_key", rendered)
        self.assertNotIn("super-secret", rendered)

        # The browser boundary remains safe even if an older registry placed
        # credential-shaped fields on a model or TTS profile instead of the
        # provider record.
        registry = self.service._load()
        registry["models"][0]["api_key"] = "super-secret"
        registry["tts_profiles"][0]["credential_ref"] = "private-ref"
        self.service._write(registry)
        rendered = repr(asyncio.run(self.service.snapshot())).lower()
        self.assertNotIn("super-secret", rendered)
        self.assertNotIn("private-ref", rendered)

    def test_v1_migration_merges_same_product_model_and_derives_shared_policy(self) -> None:
        registry = {
            "schema_version": 1,
            "providers": [
                {"id": "provider-llm", "name": "Managed LLM", "origin": "product_managed", "protocol": "deepseek", "base_url": "https://llm.example", "capabilities": ["llm"], "credential_ref": None, "credential_state": "stored"},
                {"id": "provider-tts", "name": "Managed TTS", "origin": "product_managed", "protocol": "minimax", "base_url": "https://tts.example", "capabilities": ["tts"], "credential_ref": None, "credential_state": "stored"},
            ],
            "models": [
                {"id": "voice-old", "name": "Shared voice", "model_id": "shared-model", "provider_id": "provider-llm", "capability": "llm", "origin": "product_managed", "verification": "verified", "health": "healthy"},
                {"id": "shadow-old", "name": "Shared shadow", "model_id": "shared-model", "provider_id": "provider-llm", "capability": "llm", "origin": "product_managed", "verification": "verified", "health": "healthy"},
                {"id": "status-old", "name": "Status", "model_id": "status-model", "provider_id": "provider-llm", "capability": "llm", "origin": "product_managed", "verification": "verified", "health": "healthy"},
                {"id": "tts-old", "name": "TTS", "model_id": "speech-model", "provider_id": "provider-tts", "capability": "tts", "origin": "product_managed", "verification": "verified", "health": "healthy"},
            ],
            "tts_profiles": [{"id": "tts-profile", "name": "Default", "model_id": "tts-old", "origin": "product_managed", "verification": "verified"}],
            "assignments": {
                "voice_llm_model_id": "voice-old",
                "shadow_llm_model_id": "shadow-old",
                "status_llm_model_id": "status-old",
                "tts_profile_id": "tts-profile",
                "role_settings": {
                    "voice": {"reasoning_effort": "low", "max_context_tokens": 131072},
                    "shadow": {"reasoning_effort": "max", "max_context_tokens": 262144},
                    "status": {"reasoning_effort": "none", "max_context_tokens": 32768},
                },
            },
            "hidden_model_ids": [],
        }
        self.service._write(registry)

        snapshot = asyncio.run(self.service.snapshot())
        shared = [item for item in snapshot["models"] if item.get("model_id") == "shared-model"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["max_context_tokens"], 262144)
        self.assertEqual(set(shared[0]["allowed_reasoning"]), {"off", "low", "high"})
        self.assertEqual(snapshot["assignments"]["voice_llm_model_id"], shared[0]["id"])
        self.assertNotIn("shadow_llm_model_id", snapshot["assignments"])
        self.assertNotIn("shadow_reasoning_effort", snapshot["assignments"])
        self.assertNotIn("shadow", snapshot["assignments"]["role_settings"])
        self.assertEqual(snapshot["schema_version"], 2)
        persisted = json.loads(self.service.registry_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["schema_version"], 2)
        self.assertEqual(persisted["assignments"]["policy_mode"], "legacy")
        self.assertNotIn("shadow_llm_model_id", persisted["assignments"])

    def test_model_policy_apply_uses_model_fields_and_failure_keeps_assignment(self) -> None:
        registry = self.service._empty()
        registry["providers"] = [
            {"id": "p-llm", "name": "LLM", "origin": "product_managed", "protocol": "deepseek", "base_url": "https://llm.example", "capabilities": ["llm"], "credential_ref": "ref-llm", "credential_state": "stored"},
            {"id": "p-tts", "name": "TTS", "origin": "product_managed", "protocol": "minimax", "base_url": "https://tts.example", "capabilities": ["tts"], "credential_ref": "ref-tts", "credential_state": "stored"},
        ]
        registry["models"] = [
            {"id": "voice", "name": "Voice", "model_id": "voice-model", "provider_id": "p-llm", "capability": "llm", "origin": "product_managed", "verification": "verified", "health": "healthy", "max_context_tokens": 131072, "allowed_reasoning": ["off", "low"]},
            {"id": "shadow", "name": "Shadow", "model_id": "shadow-model", "provider_id": "p-llm", "capability": "llm", "origin": "product_managed", "verification": "verified", "health": "healthy", "max_context_tokens": 262144, "allowed_reasoning": ["off", "medium", "high"]},
            {"id": "status", "name": "Status", "model_id": "status-model", "provider_id": "p-llm", "capability": "llm", "origin": "product_managed", "verification": "verified", "health": "healthy", "max_context_tokens": 32768, "allowed_reasoning": ["high"]},
            {"id": "tts", "name": "Speech", "model_id": "speech-model", "provider_id": "p-tts", "capability": "tts", "origin": "product_managed", "verification": "verified", "health": "healthy"},
        ]
        registry["tts_profiles"] = [{"id": "profile", "name": "Speech profile", "model_id": "tts", "origin": "product_managed", "verification": "verified", "output_format": "pcm"}]
        self.service._write(registry)
        self.service.vault.values.update({"ref-llm": "llm-secret", "ref-tts": "tts-secret"})

        normalized = asyncio.run(self.service.snapshot())
        model_ids = {item["model_id"]: item["id"] for item in normalized["models"]}
        voice_id = model_ids["voice-model"]
        shadow_id = model_ids["shadow-model"]
        status_id = model_ids["status-model"]
        tts_id = model_ids["speech-model"]

        assignments = {
            "voice_llm_model_id": voice_id,
            "shadow_llm_model_id": shadow_id,
            "status_llm_model_id": status_id,
            "tts_profile_id": "profile",
            "shadow_reasoning_effort": "medium",
        }
        applied = asyncio.run(self.service.apply_assignments(assignments, confirmed=True))
        self.assertTrue(applied["applied"])
        self.assertEqual(self.applied[0]["voice"]["settings"]["reasoning_effort"], "low")
        self.assertNotIn("shadow", self.applied[0])
        self.assertEqual(self.applied[0]["status"]["settings"]["reasoning_effort"], "none")
        self.assertEqual(self.applied[0]["tts"]["profile"]["model_id"], tts_id)
        self.assertEqual(self.applied[0]["voice"]["api_key"], "llm-secret")
        self.assertEqual(applied["assignments"]["policy_mode"], "model")
        self.assertNotIn("shadow_reasoning_effort", applied["assignments"])
        self.assertNotIn("shadow", applied["assignments"]["role_settings"])

        off_assignments = {**assignments, "shadow_reasoning_effort": "off"}
        applied_off = asyncio.run(self.service.apply_assignments(off_assignments, confirmed=True))
        self.assertTrue(applied_off["applied"])
        self.assertNotIn("shadow", self.applied[-1])
        self.assertNotIn("shadow_reasoning_effort", applied_off["assignments"])
        self.assertNotIn("shadow", applied_off["assignments"]["role_settings"])

        public = asyncio.run(self.service.snapshot())
        self.assertNotIn("llm-secret", repr(public))
        self.assertNotIn("tts-secret", repr(public))
        previous = public["assignments"]

        async def fail(_payload: dict) -> dict:
            return {"ok": False, "message": "provider unavailable"}

        self.service.apply_callback = fail
        failed = asyncio.run(self.service.apply_assignments({**assignments, "shadow_reasoning_effort": "high"}, confirmed=True))
        self.assertFalse(failed["applied"])
        self.assertEqual(failed["assignments"], previous)
        self.assertEqual(asyncio.run(self.service.snapshot())["assignments"], previous)

        incompatible = self.service._load()
        voice_entry = next(item for item in incompatible["models"] if item.get("model_id") == "voice-model")
        voice_entry["allowed_reasoning"] = ["off", "medium"]
        self.service._write(incompatible)
        with self.assertRaisesRegex(ModelRegistryError, "必须同时支持 off 和 low"):
            asyncio.run(self.service.apply_assignments(assignments, confirmed=True))

        with self.assertRaises(ModelRegistryError):
            asyncio.run(self.service.update_model(voice_id, {"provider_id": "other"}))
        with self.assertRaises(ModelRegistryError):
            asyncio.run(self.service.hide(voice_id))
        with self.assertRaises(ModelRegistryError):
            asyncio.run(self.service.delete_model(voice_id))
