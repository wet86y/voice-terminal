import asyncio

from voice_terminal.screen_observation.clock import ObservationClock
from voice_terminal.devices.clock_sync import media_clock


def test_device_wall_clock_skew_does_not_replace_capture_time_with_arrival():
    async def run():
        clock = ObservationClock()
        origin = media_clock()
        device_origin = 10000000
        class Transport:
            async def request(self, operation):
                assert operation == "clock"
                return {"device_time_us": device_origin + round((media_clock() - origin) * 1000000)}
        await clock.synchronize(Transport(), initial=True)
        capture_us = device_origin - 5000000
        raw = {"coverage_window":{"device_from_us":capture_us-2_000_000,"device_to_us":capture_us},
               "from": 1., "to": 1., "frames": [{"captured_at": 1., "device_time_us": capture_us}]}
        row, pixels = clock.project([(raw, b"unchanged pixels")])[0]
        assert pixels == b"unchanged pixels"
        assert row["frames"][0]["client_captured_at"] == 1.
        assert row["client_time_range"] == [1., 1.]
        assert abs(row["from"] - (clock.wall_origin - 5.)) < .1
        assert row["to"] == row["from"]
        assert abs(row["audio_from"] - (clock.wall_origin - 7.)) < .1
        assert row["audio_to"] == row["to"]
        assert raw["frames"][0]["captured_at"] == 1.
        assert row["frames"][0]["clock_uncertainty_seconds"] >= 0
        gap = {"gap_id": 1, "from": 1., "to": 2., "device_from_us": capture_us,
               "device_to_us": capture_us + 2000000, "reason": "capture_error"}
        projected = clock.project_gaps([gap])[0]
        assert projected['client_time_range'] == [1., 2.]
        assert abs(projected['from'] - (clock.wall_origin - 5.)) < .1
        assert abs(projected['to'] - (clock.wall_origin - 3.)) < .1
        assert gap['from'] == 1. and projected['clock_uncertainty_seconds'] >= 0
        opened = clock.project_gaps([{**gap, 'to': None, 'device_to_us': None}])[0]
        assert opened['to'] is None
    asyncio.run(run())
