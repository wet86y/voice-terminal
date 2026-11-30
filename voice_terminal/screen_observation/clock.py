"""观察采集时钟：复用设备媒体时钟映射，保留客户端原始墙钟证据。"""
from __future__ import annotations

import time
from copy import deepcopy

from ..devices.clock_sync import DeviceClockMapper, media_clock


class ObservationClock:
    def __init__(self):
        self.mapper = DeviceClockMapper()
        self.wall_origin, self.media_origin = time.time(), media_clock()
        self.next_sync = 0.

    async def synchronize(self, transport, *, initial=False):
        sent = media_clock()
        reply = await transport.request("clock")
        received = media_clock()
        moment = reply.get("device_time_us")
        self.mapper.observe(host_send=sent, host_receive=received,
                            device_receive_us=moment, device_send_us=moment)
        self.next_sync = media_clock() + 10.

    def due(self):
        return media_clock() >= self.next_sync

    def project_span(self, device_from_us: int, device_to_us: int) -> tuple[float, float, float]:
        """映射观察材料的设备单调起止时间及最大映射误差。"""
        now = media_clock()
        start, start_error = self.mapper.map_time(device_from_us, now=now)
        end, end_error = self.mapper.map_time(device_to_us, now=now)
        return (self.wall_origin + start - self.media_origin,
                self.wall_origin + end - self.media_origin, max(start_error, end_error))

    def project(self, materials):
        """用真实采集单调时刻映射统一查询时间，不能使用文件到达时间。"""
        result = []
        now = media_clock()
        for metadata, pixels in materials:
            row = deepcopy(metadata)
            row["client_time_range"] = [row["from"], row["to"]]
            for frame in row["frames"]:
                mapped, uncertainty = self.mapper.map_time(frame["device_time_us"], now=now)
                frame["client_captured_at"] = frame["captured_at"]
                frame["captured_at"] = self.wall_origin + mapped - self.media_origin
                frame["clock_uncertainty_seconds"] = uncertainty
            row["from"] = min(frame["captured_at"] for frame in row["frames"])
            row["to"] = max(frame["captured_at"] for frame in row["frames"])
            window = row.get("coverage_window", row.get("audio_window"))
            if isinstance(window, dict):
                row["audio_from"], row["audio_to"], _ = self.project_span(
                    window["device_from_us"], window["device_to_us"])
            result.append((row, pixels))
        return result

    def project_gaps(self, gaps):
        """缺口端点同样按设备时钟映射，未闭合缺口不伪造结束时间。"""
        result = deepcopy(gaps)
        now = media_clock()
        for row in result:
            row["client_time_range"] = [row["from"], row.get("to")]
            uncertainty = []
            for endpoint, field in (("from", "device_from_us"), ("to", "device_to_us")):
                value = row.get(field)
                if type(value) is int and value >= 0:
                    mapped, error = self.mapper.map_time(value, now=now)
                    row[endpoint] = self.wall_origin + mapped - self.media_origin
                    uncertainty.append(error)
            row["clock_uncertainty_seconds"] = max(uncertainty) if uncertainty else None
        return result
