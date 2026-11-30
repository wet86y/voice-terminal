import hashlib
import struct
import zlib

import pytest

from voice_terminal.screen_observation import ObservationArchive, ObservationExpired


def add(store, key, times):
    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))
    data = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\x00' + bytes([len(key), 0, 0]))) + chunk(b'IEND', b''))
    return store.add({"asset_id": key, "cycle_id": "cycle", "from": min(times), "to": max(times),
                      "frames": [{"captured_at": t} for t in times], "bytes": len(data), "width": 1, "height": 1,
                      "sha256": hashlib.sha256(data).hexdigest()}, data)


def test_nearest_range_and_lease_survive_close(tmp_path):
    store = ObservationArchive(tmp_path, "cycle")
    add(store, "a", [10, 20]); add(store, "b", [30])
    assert store.query(at=15)["assets"][0]["asset_id"] == "a"
    assert store.query(at=9999)["assets"][0]["asset_id"] == "b"
    assert [r["asset_id"] for r in store.query(start=15, end=30)["assets"]] == ["a", "b"]
    with store.lease(["a"]) as held:
        store.close()
        assert held[0][1].startswith(b'\x89PNG')
        assert store.path.exists()
        with pytest.raises(ObservationExpired): store.query(at=15)
    assert not store.path.exists()


def test_capacity_conflict_and_naive_time_rejected(tmp_path):
    store = ObservationArchive(tmp_path, "cycle", capacity_bytes=100)
    add(store, "a", [10])
    with pytest.raises(BufferError): add(store, "b", [20])
    with pytest.raises(ValueError): store.query(at="2026-11-22T12:00:00")
    with pytest.raises(ValueError): store.add({"asset_id": "a", "cycle_id": "other"}, b'')
    store.close()


def test_archive_and_dsh_copies_share_one_budget_with_idempotent_reservations(tmp_path):
    from tests.test_observation_coordinator import material
    first, raw = material(1)
    credit = len(raw) + 2 * (798 * 450 * 4 + 4096)
    store = ObservationArchive(tmp_path, 'cycle', capacity_bytes=len(raw) + credit)
    store.add(first, raw)
    assert store.reserve_external('host-a', ['1']) == credit
    assert store.reserve_external('host-a', ['1', '1']) == credit
    assert store.status()['external_reserved_bytes'] == credit
    with pytest.raises(BufferError):
        store.reserve_external('host-b', ['1'])
    second, pixels = material(2)
    with pytest.raises(BufferError):
        store.add(second, pixels)
    assert store.status()['assets'] == 1
    assert store.status()['external_reserved_bytes'] == credit
    with store.lease(['1']) as rows:
        assert rows[0][1] == raw
    store.close()
    assert store.status()['external_reserved_bytes'] == 0


def test_hard_process_exit_leaves_no_cycle_pixels_on_disk(tmp_path):
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys
    from tests.test_observation_coordinator import material
    row, data = material(1)
    script = """import json,os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from voice_terminal.screen_observation.archive import ObservationArchive
root=Path(sys.argv[2]);archive=ObservationArchive(root,'cycle')
archive.add(json.loads(sys.argv[3]),bytes.fromhex(sys.argv[4]))
(root/'directory.txt').write_text(str(archive.path),encoding='utf-8')
os._exit(0)
"""
    result = subprocess.run([sys.executable, '-I', '-B', '-c', script,
        str(Path(__file__).resolve().parents[1]), str(tmp_path), json.dumps(row), data.hex()],
        capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    assert result.returncode == 0, result.stderr.decode('utf-8', 'replace')
    directory = Path((tmp_path / 'directory.txt').read_text(encoding='utf-8'))
    assert directory.is_relative_to(tmp_path)
    assert not any(directory.iterdir()), '强制退出后原图应由操作系统随句柄回收'
