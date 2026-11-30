"""持续观察设置；工程采样和容量基线集中在模块内。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class ScreenObservationConfig:
    enabled: bool = False  # enabled（允许主语音模型按需开启屏幕陪伴；设置本身不启动采集）。
    memory_window_seconds: int = 600  # memory_window_seconds（近期成品内存驻留秒数）。
    memory_limit_mib: int = 50  # memory_limit_mib（拼图及字幕内存上限，兆二进制字节）。
    archive_limit_mib: int = 1024  # archive_limit_mib（回合成品及外部副本总容量上限）。

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("持续屏幕观察开关必须是布尔值")
        for name, low, high in (("memory_window_seconds", 0, 86400),
                                ("memory_limit_mib", 0, 1024), ("archive_limit_mib", 1, 65536)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name}（观察存储配置）须为{low}至{high}的整数")
        if self.memory_limit_mib > self.archive_limit_mib:
            raise ValueError("观察内存上限不能超过回合总容量")
