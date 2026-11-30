# 项目 DSH 基线

Voice Terminal 选定的 DeepSeek Harness（DSH，代理执行宿主）目标版本为预发布版
`dsh-v0.2.2-rc.5`，提交号为
`9c2670d3bce5275e0d1610272958121af87787bb`。这不是稳定版；升级必须显式更新锁定文件、许可证快照和回归检查，
不追踪浮动版本。当前源码将 Bridge（桥接）、Wake Tasks（项目唤醒任务）和 Shadow preset（影子代理预设）合并为
`@voice-terminal/dsh-plugin`（统一功能包）源码版本 0.2.4，Bridge protocol（桥接协议）仍为 2.0。组件职责、兼容契约和维护门槛见
[DSH 插件维护手册](../../docs/guides/dsh-plugin-maintenance.md)。构建记录格式为 6；实际安装、分发和公开发行状态见[当前交付](../../docs/releases/current-release.md)，不从下方早期部署数字推断当前状态。

## 早期部署记录（2026-10-05 至 2026-10-07）

2026-10-07 已完成项目内统一包安装迁移，117 个原有数据文件摘要核对一致；该次迁移未重新发布便携程序。以下部署目录和测试数字仅保留当期语境，不作为当前路径或验证门槛。

项目宿主于 2026-10-05 完成首次源码及便携桌面部署，并完成共存修复部署；当期宿主版本不代表上方现行锁定目标，当时三个项目功能包均为 0.1.1。
当次便携应用位于 `apps/20261005-dsh-task-coexist`；首次部署目录为 `apps/20261005-dsh020rc2`。DSH component（DSH 组件）标识为
`639ed015-e7dd1315c977`；构建编号仅保留在当期清单。现行固定目录、资料保护与覆盖事务见[本地目录与覆盖发布](../../docs/guides/local-layout.md)，该现行指南不充当早期部署的原始验收回执。

首次部署、共存修复前的测试结果：backend（后端）666 passed（通过）、17 skipped（跳过）；frontend（前端）64 passed（通过）；
Bridge（桥接插件）22 passed（通过）；Wake Tasks（唤醒任务插件）3 passed（通过）；official DSH tests
（DSH 官方测试）102 passed（通过）。本次共存修复另有 backend（后端）671 passed（通过）、17 skipped（跳过），Bridge（桥接插件）22 passed（通过）及 Wake Tasks（唤醒任务插件）4 passed（通过）。frontend（前端）64 passed（通过）、typecheck（类型检查）、build（构建）和 official DSH tests（DSH 官方测试）102 passed（通过）沿用首次部署记录，本次修复未改动这些部分。

## 当前维护入口

工具选择和投递目标见[连续性底座](../../docs/architecture/continuity-foundation.md)与[DSH 插件维护手册](../../docs/guides/dsh-plugin-maintenance.md)。

组件安装、更新与修复通过正式程序的 DSH 组件卡片执行。`scripts/setup-dsh.ps1` 是源码准备和内部维护工具，直接操作当前工作区的生产宿主及配置，不是隔离开发环境，也不替代组件卡片。只核对安装状态可使用 PowerShell 7 的
`pwsh -NoProfile -File scripts/setup-dsh.ps1 -ValidateOnly`。官方源码和项目专属 DSH_HOME（DSH 数据目录）
分别位于 Git（版本控制）忽略的 `.local/build/dsh/source/`（唯一上游源码缓存）和 `.local/data/dsh/`（唯一代理持久数据）。
实际业务只使用 `.local/runtimes/dsh/`（生产宿主），不在源码缓存内保留第二套代理状态。
项目插件随 `.local/app/`（当前程序）更新；DSH 运行组件由正式组件任务按锁定目标准备候选、校验并事务启用，成功后回收事务旧组件；程序本体覆盖发布不代替组件升级。
升级不制作源码、模型或环境备份；重要用户数据只保留一份滚动备份，规则见[本地目录与覆盖发布](../../docs/guides/local-layout.md)。

正式 `shadow-agent`（影子执行代理）由 `integrations/dsh/voice-terminal/preset/shadow-agent/` 维护。
插件构建将该配置合入统一 Bundle（功能包）的组合补丁，安装到 Web
profile（网页配置），并通过 `agent-preset-registry`（Agent 预设注册器）的 `default`（部署默认预设字段）
设为默认项。当前 DSH 不再读取 DSH_HOME（数据目录）中旧版 `.agent-presets/` 目录；该目录即使为回退保留，也不会注册预设。

项目 DSH Web Host（DSH 网页服务）由 Voice Server（语音服务）管理，受管启动使用系统分配的回环端口，实际地址经统一宿主端点表发布。
从桌面程序打开 Voice Terminal，再使用工作台“后台协作”面板底部的“代理控制台”入口取得一次性访问地址；
直接访问实际端口、不带 launch token（临时访问令牌）时不能完成网页授权。不要收藏、记录或分享带
`?token=` 的完整地址。

`voice-terminal-shadow-bridge`（保留的桥接加载行与设置命名空间）使用 DSH v0.2.2-rc.5 的公开插件接口。
设置页面继续使用 `configForms`（设置表单服务）；旧的 `settingsScope` 接口已移除。页面注册受服务
生命周期控制，避免服务尚未就绪时插件启动失败。

## RC 0.2.2 升级基线

宿主与官方配套包统一锁定 0.2.2-rc.5；项目功能包为 0.2.4，Bridge 协议保持 2.0。Node.js 至少 24.9.0；无合格系统环境或缺少 npm 时，正式组件任务按需准备 `node.lock.json` 指定的 24.22.3 Windows x64 完整包。普通启动不下载环境，不改变全局 Node 或已有环境绑定。

项目功能包使用 Cordis `~4.1.0`、Loader `~1.1.0`、Schemastery `~3.19.0` 和 Zod `4.6.6`。工具执行采用公开批量接口，按 `callId`（调用标识）关联结果；异步审批恢复使用所属代理作用域的官方原生执行器。会话投影在插件初始化时异步注册并持有类型化句柄，不在主语音普通派发路径增加初始化等待。完整接口边界见[插件维护手册](../../docs/guides/dsh-plugin-maintenance.md#rc-022-接口适配)。

官方 Web profile（网页配置）提供宿主级 Schedule（自动化任务）服务和自动化任务页；标准预设及项目预设提供 `schedule_create/list/view/edit`（创建、列出、查看、编辑），编辑入口也处理暂停、恢复和删除。官方任务可投递到已有对话、首次创建后复用的新对话，或每次创建的新对话，不再限定于创建会话。仅保留在旧会话日志中的官方提醒不会自动调度，需要时按官方入口重新创建。

项目 `wake_task_*`（唤醒任务）与简易 `schedule_wake`（创建唤醒任务）仍使用自己的存储和投递目标，到期投递给当前语音主线关联的 DSH 会话。项目任务不导入官方任务，官方自动化也不覆盖项目任务；旧项目任务继续通过既有迁移读取。项目预设合并官方具名／多层子代理、工作流、搜索及标准工具，保留项目身份、权限边界与用户已有选择。会话格式仍为 V4，项目任务格式无需升级。

完整的安装、设置、运行和故障说明见 [`docs/guides/dsh-console.md`](../../docs/guides/dsh-console.md)。许可证快照位于
[许可快照目录](licenses/README.md)，其中的上游相对引用统一绑定锁定提交，同步方法及来源核对见该目录说明。
