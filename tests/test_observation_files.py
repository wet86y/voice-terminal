import asyncio
import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from voice_terminal.screen_observation.files import CycleFiles
from voice_terminal.screen_observation import ObservationExpired


def test_parallel_requests_share_upload_and_retirement_waits_for_last_lease(tmp_path):
    async def scenario():
        uploaded, deleted = [], []
        async def upload(data, mime):
            uploaded.append((data, mime))
            await asyncio.sleep(0)
            return {"id": f"file-api-{len(uploaded)}", "expires_at": time.time() + 600}
        async def delete(identifier): deleted.append(identifier)
        files = CycleFiles(tmp_path, "test-scope", upload=upload, delete=delete)
        files.start_cycle("cycle")
        with files.lease("cycle"):
            first, second = await asyncio.gather(files.resolve("cycle", b"pixels", "image/png"), files.resolve("cycle", b"pixels", "image/png"))
            assert first == second and len(uploaded) == 1
            files.retire_cycle("cycle")
            await files.flush()
            assert deleted == []
            assert await files.resolve("cycle", b"pixels", "image/png") == first
            with pytest.raises(ObservationExpired):
                with files.lease("cycle"): pass
        await files.flush()
        assert deleted == [first]
        assert not files.records
        assert "pixels" not in files.path.read_text(encoding="utf-8")
    asyncio.run(scenario())


def test_crash_receipts_recover_without_loading_images_and_do_not_cross_scope(tmp_path):
    async def scenario():
        upload = AsyncMock(return_value={"id": "file-api-owned", "expires_at": time.time() + 600})
        delete = AsyncMock()
        files = CycleFiles(tmp_path, "old-account", upload=upload, delete=delete)
        files.start_cycle("cycle")
        with files.lease("cycle"):
            await files.resolve("cycle", b"private pixels", "image/png")
        assert "private pixels" not in files.path.read_text(encoding="utf-8")
        other = CycleFiles(tmp_path, "other-account", upload=upload, delete=delete)
        await other.drain()
        delete.assert_not_awaited()
        recovered = CycleFiles(tmp_path, "old-account", upload=upload, delete=delete)
        await recovered.drain()
        delete.assert_awaited_once_with("file-api-owned")
        assert json.loads(recovered.path.read_text(encoding="utf-8"))["files"] == []
    asyncio.run(scenario())


def test_failed_delete_is_bounded_and_remains_for_restart(tmp_path):
    async def scenario():
        upload = AsyncMock(return_value={"id": "file-api-owned", "expires_at": time.time() + 600})
        delete = AsyncMock(side_effect=OSError("offline"))
        files = CycleFiles(tmp_path, "scope", upload=upload, delete=delete)
        files.start_cycle("cycle")
        with files.lease("cycle"):
            await files.resolve("cycle", b"pixels", "image/png")
        with patch('voice_terminal.screen_observation.files.asyncio.sleep', new_callable=AsyncMock):
            files.retire_cycle("cycle")
            await files.flush()
        assert delete.await_count == 3
        assert len(json.loads(files.path.read_text(encoding="utf-8"))["files"]) == 1
    asyncio.run(scenario())
