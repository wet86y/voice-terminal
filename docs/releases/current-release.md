# 交付状态查询

按实际清单确认交付状态。同一产品版本可能有多个构建。核对时同时读取版本、构建编号及适用的程序包摘要。

| 范围 | 权威来源 |
| --- | --- |
| 各设备已安装程序 | 在对应设备检查 `.local/app/release.json`。普通用户工作区对应 `app/release.json`。 |
| 候选程序包 | `.local/build/program-package/package-info.json`，记录构建和程序包摘要。 |
| 本地分发安装器 | `.local/releases/installer/delivery.json`，将安装器身份与内嵌程序包对应起来。维护副本查对应工作区的 `maintenance/installer.json`。 |
| 公开发行 | 查发行标签与公开 `delivery.json`、`update.json`。本机最近核验回执为 `.local/cache/reports/release-public-latest.json`。 |
| 未打包源码 | Git 提交与工作区差异。源码回归、候选组包、实际安装及实机验收分别记录。 |

维护者在 `.local/reports/current/current-release.md` 更新内部台账，在 `.local/reports/current/known-issues.md` 更新开放问题。旧交付、测试范围及原始证据从 `.local/reports/archive/README.md` 查阅。以上本机记录的保存方式见[文档写入与保留](../development/documentation.md#写入与保留)。

公开版本说明见[发行文档索引](../README.md#交付)。交付步骤与核验入口见[同包交付流程](../development/desktop-pipeline.md)和[GitHub 发行流程](../development/github-release.md)。
