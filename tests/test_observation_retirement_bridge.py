"""观察周期回收必须遵守宿主接口的独立请求结构，并核对回收确认。"""
import asyncio
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from voice_terminal.dsh.bridge import BRIDGE_PROTOCOL_VERSION, DshBridgeClient
from voice_terminal.screen_observation.service import ScreenObservationService


def test_observation_retirement_sends_only_cycle_identifier(tmp_path):
    async def run():
        client = DshBridgeClient(origin='http://127.0.0.1:3081', token='synthetic-token' * 4)
        service = ScreenObservationService(SimpleNamespace(), tmp_path)
        bodies = []

        def reply(request, **_kwargs):
            assert request.full_url.endswith('/host.observation.retire')
            body = json.loads(request.data)
            bodies.append(body)
            # 宿主级接口接受cycle_id（周期标识），不接受会话请求的协议与请求标识字段。
            accepted = body == {'cycle_id': 'synthetic-cycle'}
            return BytesIO(json.dumps({'protocol_version': BRIDGE_PROTOCOL_VERSION,
                'result': 'accepted' if accepted else 'conflict'}).encode())

        with patch('urllib.request.urlopen', side_effect=reply):
            await service._retire_dsh(client, 'synthetic-cycle')
        assert bodies == [{'cycle_id': 'synthetic-cycle'}]

    asyncio.run(run())


@pytest.mark.parametrize('rejected', [
    {'protocol_version': BRIDGE_PROTOCOL_VERSION, 'result': 'conflict'},
    {'protocol_version': 'unsupported', 'result': 'accepted'},
])
def test_rejected_observation_retirement_retries_before_accepting(tmp_path, rejected):
    async def run():
        client = DshBridgeClient(origin='http://127.0.0.1:3081', token='synthetic-token' * 4)
        client._request = AsyncMock(side_effect=[rejected,
            {'protocol_version': BRIDGE_PROTOCOL_VERSION, 'result': 'accepted'}])
        service = ScreenObservationService(SimpleNamespace(), tmp_path)
        with patch('voice_terminal.screen_observation.service.asyncio.sleep', new_callable=AsyncMock) as sleep:
            await service._retire_dsh(client, 'synthetic-cycle')
        assert client._request.await_count == 2
        assert all(call.args == ('POST', 'host.observation.retire', {'cycle_id': 'synthetic-cycle'})
                   for call in client._request.await_args_list)
        sleep.assert_awaited_once_with(.8)

    asyncio.run(run())


def test_retirement_failure_is_bounded_and_keeps_diagnostic_record(tmp_path, caplog):
    async def run():
        client = DshBridgeClient(origin='http://127.0.0.1:3081', token='synthetic-token' * 4)
        client._request = AsyncMock(return_value={'protocol_version': BRIDGE_PROTOCOL_VERSION, 'result': 'conflict'})
        service = ScreenObservationService(SimpleNamespace(), tmp_path)
        with patch('voice_terminal.screen_observation.service.asyncio.sleep', new_callable=AsyncMock) as sleep:
            await service._retire_dsh(client, 'synthetic-cycle')
        assert client._request.await_count == 3
        assert sleep.await_count == 2
        assert 'observation_retire_failed' in caplog.text
        assert 'synthetic-token' not in caplog.text

    asyncio.run(run())
