import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess


def test_binary_worker_freezes_real_images_without_capturing_screen():
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    assert node, "测试机需要现有Node.js（脚本运行环境）"
    worker = subprocess.Popen([node, str(root / "modules/screen-observation/worker.mjs")], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root)
    def send(operation, data=b'', **fields):
        header = json.dumps({"operation": operation, "cycle_id": "test-cycle", "payload_bytes": len(data), **fields}).encode()
        worker.stdin.write(struct.pack('<I', len(header)) + header + data)
        worker.stdin.flush()
        messages = []
        while True:
            size = struct.unpack('<I', worker.stdout.read(4))[0]
            message = json.loads(worker.stdout.read(size))
            payload = worker.stdout.read(message["payload_bytes"])
            assert message['event'] != 'error', message
            messages.append((message, payload))
            if message['event'] == 'completed': return messages
    try:
        send('start')
        for n in range(2):
            messages = send('frame', bytes([50]) * (1050 * 600 * 3), t=n / 12,
                            captured_at=1700000000 + n / 12, device_time_us=round(n * 1e6 / 12))
        assert any(message['event'] == 'ready' for message, _ in messages)
        messages = send('freeze', request_id='request', through_seq=1)
        metadata, data = next((message['asset'], data) for message, data in messages if message['event'] == 'asset')
        assert hashlib.sha256(data).hexdigest() == metadata['sha256']
        assert (metadata['width'], metadata['height']) == (1050, 600)
        assert metadata['frames'][0]['captured_at'] == 1700000000
        assert data.startswith(b'\x89PNG\r\n\x1a\n')
        assert send('freeze', request_id='request', through_seq=1)[0][1] == data
        send('acknowledge', request_id='request')
        send('stop')
        worker.stdin.close()
        assert worker.wait(timeout=10) == 0
    finally:
        if worker.poll() is None:
            worker.kill(); worker.wait(timeout=10)
