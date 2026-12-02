# 项目隔离 DSH（代理执行宿主）控制台

Voice Terminal（语音终端）的项目插件使用第一方 DSH Bundle（功能包）`@voice-terminal/dsh-plugin`。后台任务在语音插件绑定的持久 DSH 根会话中执行。原生 DSH 定时任务和项目语音链路任务用途不同，按投递目标选择对应工具，规则见[连续性底座](../architecture/continuity-foundation.md)。

当前受管宿主目标、运行依赖和安装迁移规则见[DSH 包安装与迁移](dsh-npm-distribution.md)，插件源码、适配与构建流程见[DSH 插件维护手册](dsh-plugin-maintenance.md)。本指南说明控制台运行、权限及当前会话观察边界。

## 发行运行与源码准备

正式程序包携带 DSH（代理执行宿主）目标配置和已编译项目插件；宿主及其所需 Node.js（脚本解释器）由正式组件任务安装，优先复用兼容系统环境，按需准备工作区私有环境。用户无需准备 Git（源码工具）、pnpm（依赖管理工具）或宿主源码。组件安装、导入、更新及主动维护核对版本、兼容记录和完整摘要，普通启动只作对应轻量检查；运行产物与用户配置、会话和任务数据分开保存。安装与迁移细节统一见[DSH 包安装与迁移](dsh-npm-distribution.md)。

构建、组件封装和迁移见[桌面应用说明](desktop-application.md)。下面的安装与源码漂移检查用于开发机和构建机，不是在终端设备安装依赖的步骤。

## 安装与漂移校验

组件安装、导入和升级统一通过正式程序的 DSH 组件卡片执行。开发机需要核对当前源码与已安装产物时，可运行：

```powershell
pwsh -NoProfile -File .\scripts\setup-dsh.ps1 -ValidateOnly
```

脚本使用 UTF-8（统一字符编码）源码，由 PowerShell 7 的 `pwsh` 运行。`-ValidateOnly`（仅校验）检查固定宿主身份、Node 环境、插件运行包、浏览器入口、预设及安装状态，不部署。其他模式属于直接操作生产宿主及配置的源码维护工具，不替代正式组件任务。修改插件输入后，先按[插件维护手册](dsh-plugin-maintenance.md#构建与项目安装)构建和验证，再经正式程序发布及必要的组件更新部署；不能用重启掩盖构建指纹漂移。

运行时 freshness check（新鲜度校验）覆盖统一插件的全部源码、预设、包清单、组件声明、构建与检查脚本、
宿主补丁、两套类型配置及 `scripts/build-dsh-client.mjs`（浏览器构建脚本）。文档和测试不参与启动检查。
产物 hash（哈希值）覆盖实际加载的包清单、Cordis patch（配置补丁）、组件声明和完整编译目录，包括 source map（源码映射）。

当前 DSH 的 Agent 预设只从 Cordis Bundle（Cordis 功能包）中的 `@deepseek-ai/dsh-agent-preset`
声明加载，不再扫描 DSH_HOME 的 `.agent-presets/<id>/` 目录。安装脚本从
`integrations/dsh/voice-terminal/preset/shadow-agent/` 生成统一功能包中的预设声明，并将正式预设注册到 Web
profile；profile patch（配置补丁）使用 `agent-preset-registry`（Agent 预设注册器）的 `default`（默认预设字段）。
旧运行数据中的唯一内容已保全到迁移导入区；旧目录验收后回收。

## 打开 DSH 界面

先从[独立应用入口](application-lifecycle.md)启动 Voice Terminal，再使用工作台“后台协作”面板底部的“代理控制台”入口。服务端 DSH（代理执行宿主）就绪后，本机和已配对客户端都由各自原生程序打开系统默认浏览器；关闭网页不会结束服务端后台代理。
服务端本机入口请求带访问令牌的 launch URL（启动地址）。远程客户端则建立独立受保护的回环网页入口，经现有配对通道整体转发原生网页、插件界面、实时连接和附件；客户端不安装 DSH、Python（后端解释器）或模型。
DSH Web Host（网页服务）默认只监听回环地址，端口由系统分配（`config/default.yaml` 的 `dsh.port: 0`）；DSH 把实际端口报告给统一宿主，受管入口返回带临时令牌的实际地址。直接访问实际端口时，必须使用受管入口生成的临时访问令牌。

远程网页使用原生程序分配的 127/8（本机回环网段）独立主机地址和动态端口，登录后显示干净根地址；DSH 启动令牌和上游凭据保留在服务端。可同时打开多个标签页访问同一服务端会话、插件和设置。两端同步升级，不为旧协议提供降级；断开、撤销、切换目标或 DSH 重启后需重新打开入口，已发送业务不自动重试。实现与验收范围见[远程 DSH 原生网页转发](../architecture/remote-dsh-console.md)。

不要收藏、复制给他人或写入日志带有 `?token=` 的完整地址。

若界面显示 `Failed to load plugins`（插件加载失败），并提示
`@voice-terminal/dsh-plugin: pending`（插件等待服务），先确认 DSH 设置页服务已经就绪，再执行以下校验：

```powershell
pwsh -NoProfile -File .\scripts\setup-dsh.ps1 -ValidateOnly
```

该命令确认 Node Bundle（Node.js 插件运行包）和浏览器插件页与锁定版本一致。目标 RC 使用
`configForms`（设置表单服务）；旧版 `settingsScope`（设置作用域接口）已移除。Bridge（插件桥接层）通过 `configForms.whileServed(...)`
（仅在设置服务可用时注册页面）延迟注册设置页，因此不应把 `settingsScope` 当作回退接口。

若设置侧栏已出现 `Voice Terminal`，但右侧内容为空，并且浏览器控制台报告 React error #130
（React 渲染错误：组件类型未定义），请检查 Bridge 使用的 UI icon export（界面图标导出）是否属于锁定 DSH 版本。
当前图标导出以锁定宿主版本为准；当前页面使用 `IconChevronDownOutlineRegular` 和
`IconFolderCloseRegular`。修改浏览器插件后需按维护手册重新构建、验证并发布程序，再从 Voice Terminal 工作台的“代理控制台”入口重新打开
DSH，以载入新产物和新的 launch token（临时访问令牌）。

## Voice Terminal 插件设置

DSH 启动后，在设置侧栏“Agent 预设”下方打开独立的 `Voice Terminal` 页面。Bridge（插件桥接层）优先复用已保存且有效的工作区，
不会额外登记运行目录下的空工作区。没有有效选择时，便携程序在 `VOICE_DATA_DIR`（用户数据目录）下确保
`workspace`（工作目录）存在；源码与正式业务统一使用 `.local/data/workspace`（持久工作区），不再按程序版本生成工作区登记。之后可为语音新会话选择 DSH 已注册的工作区，
工作区菜单使用 DSH 原生控件且不会切换当前工作区或会话。模型与推理强度直接读写 DSH 的同一份全局配置，
选项由宿主正式模型目录提供；切换模型、供应方配置变化或宿主重连后更新目录，不维护插件专属等级。
这里修改模型会同步更新 DSH 全局选择，新建语音会话逐次读取该选择，无需重启。

在同一页的“推理强度”下方可切换 **预调研监控代理**。开关直接读写独立预搜索模块已有的 `voice-terminal-presearch.enabled`，初始默认关闭。此前已通过配置启用的用户会看到开关处于开启状态。修改会立即应用到当前语音会话，其他打开的设置页也会同步显示。

开启后，监控代理可按语音上下文发起预调研，根代理可使用卡片和研究任务工具。关闭会停用调研卡操作和研究任务入口，中断进行中的研究并暂停排队任务。已保存的卡片在重新开启后可继续使用。根代理仍可通过同一阅读入口查阅[设备资料](device-window-control.md#设备资料与被动采集)。

工作区设置使用 `voice-terminal-shadow-bridge` namespace（命名空间），持久化字段如下：

| 字段 | 中文说明 | 用途 |
| --- | --- | --- |
| `workspaceId` | 选择的工作区标识 | 指向 DSH 已注册的工作区；仅影响新语音会话的 `cwd`（会话工作目录）。 |
| `defaultWorkspaceId` | 项目默认工作区标识 | Bridge 维护的有效默认登记；需要创建备用目录时，便携程序使用稳定用户数据目录中的 `workspace`（工作目录）。 |
| `fallbackNotice` | 回退提示状态 | 记录工作区不可用原因，并在设置页提示。 |

模型字段 `provider`（供应方）、`model`（模型标识）和 `reasoningEffort`（推理强度）保存到宿主
`agent-default-model`（全局模型设置）条目，经官方设置表单的版本校验提交。旧插件覆盖值不再读取或写入，
升级保留 DSH 现有全局选择。插件工作区只应用于 Voice Terminal 触发的新 `session.open`（会话打开请求）；
已有或恢复的语音会话保留其原有工作目录与模型，已打开的普通 DSH 会话也保留自己的会话选择。
已保存工作区失效时回退到项目默认 `workspace`（工作区），Bridge 会记录诊断并在设置页提示。
新建会话须成功挂接工作区后才会接受语音唤醒；目录创建、注册或挂接失败会拒绝
本次语音会话启动。

普通停止／开始、程序重启、模型组件重新初始化和 DSH（后台执行宿主）恢复均复用当前 Voice（语音）与 DSH（后台代理）绑定。
恢复先查询 `session.state`（当前绑定状态）：已有活动绑定直接接回；宿主重启丢失内存绑定时使用
`session.resume`（恢复持久会话），不会对已有身份再次调用 `session.open`（创建会话）。关闭语音组件只取消执行并保留绑定；
手动重置、清除及双方共同静默一小时交接均保留 DSH（后台代理）会话标识，只推进语音逻辑身份与 `epoch`（上下文代次）。
项目先将两侧本轮记录保存到 `.local/data/history/archives/`（成对历史归档目录），再通过 `session.reset`（同会话上下文重置）
持久替换模型可见上下文。重置和静默交接继续携带整理后的衔接材料；清除不再携带旧上下文。DSH 自身的完整原始事件仍留在
`.local/data/dsh/sessions/`（后台持久会话目录），普通运行日志不承担会话归档。
DSH 原生聊天页按最近一次重置边界显示本轮消息、工具轨迹和回合导航，到达本轮起点后隐藏旧历史加载入口；
刷新或重连也不会重新显示旧轮次。未关联语音重置边界的普通 DSH 会话沿用原生完整历史展示。
已打开的 DSH 网页在后继重置边界到达时刷新一次，重新接回同一持久会话。根代理、监控和私有研究代理统一切换到新语音代次；普通子代理随旧根执行作用域结算并归档，避免接续旧上下文。任一扩展代理的上下文提交失败时，重置报告失败并保留事务供重试。

每次使用或恢复绑定时检查原会话。明确消失或已在 DSH 内原生归档时，程序直接创建新会话并保存新绑定，保留原生归档状态；
连接超时、记录损坏、权限或占用错误不触发替代。新候选编号先持久化，创建失败后沿用同一候选重试。映射结构仍为第二版，
可选 `session_created`（后台身份已创建）字段在旧映射中缺省为真，无需重写既有资料。恢复操作不再次发出历史
`wake`（任务激活）请求；绑定切换也不重放旧动作。

统一功能包中的
`voice-terminal-wake-tasks`（语音终端唤醒任务组件）随程序交付。任意 DSH 根会话均可使用 `wake_task_create/list/update/delete`
（创建、列出、更新、删除语音链路任务工具），或用 `schedule_wake`（创建简易唤醒任务）和
`cancel_wake`（取消简易唤醒任务）管理项目任务。官方 `schedule_create/list/view/edit`
（创建、列出、查看、编辑自动化任务工具）由宿主自动化提供，须由当前代理预设装配后才可调用，不能只凭自动化任务页可用判断模型具备这些工具；编辑入口也支持暂停、恢复与删除，名称与项目工具不同。
项目任务与创建会话的生命周期无关。创建时的 DSH 文本上下文快照保存在项目任务记录中，默认不注入；
任务模型可通过 `read_wake_reference`（读取冻结参考工具）按需读取。

项目任务到期后，插件经桥接层在 Voice 会话交接锁（防止旧会话被唤醒的互斥锁）内解析当前关联的 DSH
主线，并用普通 `user/message`（用户消息）投递任务。创建任务的会话不作为投递目标；如果旧主线已退役，
任务转投当前主线。暂时无法解析或投递时保留任务并重试。Voice Terminal（语音终端）主设置中的
“唤醒任务”页只读取项目任务目录。官方 Schedule（自动化任务）保存在宿主调度存储，可投递到已有或新建对话，
由独立自动化任务页管理；它不会经过 Voice 会话交接锁或 Voice 持久信箱。

Wake Tasks（唤醒任务插件）只把旧 Voice `wake-tasks.json`（旧语音任务文件）中的可转换记录迁入项目任务目录；
已有项目任务及历史保持不变。它不读取或导入官方 Schedule（自动化任务），也不替官方迁移旧任务。目标 RC 的网页配置已提供宿主自动化服务和页面，不再以旧实验功能包作为启用入口；用户已有选择通过正式更新保留，项目唤醒任务不要求关闭官方自动化。

DSH 模型需要通知 Voice 时，必须显式调用 `publish_voice_event`（投递语音事件工具），写入 Voice
持久信箱（可在进程重启后恢复的事件队列）。事件不要求预先存在唤醒标识或上下文版本；重复事件按
`event_id`（事件标识）去重，省略该字段时插件按 DSH 会话标识和 `callId`（工具调用标识）生成稳定标识。
Voice 停止监听时，事件保留到下次手动启动处理，不会自动打开语音监听；
普通 DSH 助手正文不会自动转成语音事件。完整工具字段、规则格式和交接恢复行为见
[跨会话衔接与 DSH 定时任务](../architecture/continuity-foundation.md)。

项目私有运行数据位于 `.local/build/dsh`：

- `source`：固定上游源码和构建物；
- `home`：项目 DSH_HOME、正式/retired Session、Harness 设置和凭据；
- `session-mappings.json`：不含正文、凭据或 token 的 Voice↔DSH 映射；
- `build-state.json`：不含秘密的构建与 hash 审计；
- `web.dump-config.yml`：最后一次受管配置展开结果。

## 通信与安全边界

DSH 固定只听回环地址（默认 `127.0.0.1`，端口由系统分配，实际地址以宿主登记为准）。Voice Server 每次启动生成独立 Bridge Bearer token，仅通过受管
子进程环境交给 Bundle；它与浏览器 launch token、DSH Cookie 和模型 API key完全分离。Bridge
路由和 Voice 内部回调都拒绝非 loopback（本机回环地址）和错误 token（访问令牌）。有会话边界的
上下文与生命周期操作继续校验 Session（会话）、epoch（会话代次）及 revision（上下文版本）；定时任务
只允许投递当前未退役主线。`publish_voice_event`（投递语音事件工具）通过桥接鉴权、事件标识去重和
退役会话校验，但不要求预先建立 Voice activation（语音激活）或匹配上下文版本。

Voice 模型向后台仍只发送无正文的 `request_shadow({"request": true})`（固定后台唤醒）；本地 `continue_listening`（继续倾听）不发送到后台。Voice Terminal 是唯一权威上下文
源；Bundle 先强制注入带来源、epoch、revision 的完整 snapshot/连续 update，再唤醒根 Agent。
DSH 已经处于运行/推理状态时，后续 `request_shadow` 只同步 Voice 的最新权威上下文，不会创建第二个
activation、打断模型或取消工具。下一个 `next-step` 安全点之前，连续 delta 会按 revision 合并为一条
待处理输入并保留该窗口内的全部 frames；snapshot 会覆盖尚未 claim 的旧输入。消息已被安全点 claim
后才会进入下一个窗口，完全重复的 revision/digest 不会再次注入。上下文更新的传输超时会通过
`session.state` 核对并以同一 request ID 幂等重试，不能仅凭丢失的 HTTP 响应判定 DSH 失败。

实验性 `experimental_context_gate_enabled`（上下文门禁开关）关闭时完全沿用上述直通行为。开启后，
运行中后续 `request_shadow` 的新正文仍先同步到 DSH 插件，侧载模型只判断何时将其排入模型消息。
有意义的正文合并到当前步骤；暂缓的正文在当前激活的唯一终态后，以新 `activation_id`（激活标识）
作为下一回合消息交付，并标记延迟来源。同一区间可在每次新请求时重新判断，不限制暂缓次数。
插件的 `context.snapshot/update`（上下文快照／更新）仅在显式携带
`guidance_delivery: "hold"`（仅同步暂存）时停止立即注入；字段缺省仍使用原路径。
`context.guidance`（引导决策操作）按激活与版本幂等放行或暂缓；`session.state`（会话状态）
报告 `queued_revision`（已排队版本）、`claimed_revision`（已领取版本）与
`deferred_revision`（暂缓版本），用于传输重试核对。结构化 `dsh.context_gate` 日志记录
判断、版本区间、队列目标、终态交接和失败放行，不包含权威正文或访问凭据。

## 模型、工具与可见性

旧配置里的 `shadow_agent.backend: native` 在加载时按 DSH 处理。原有语音会话归档仍可读取。语音根会话及预搜索插件管理的监控和卡片代理共用项目压缩器，输入软预算分别为 512K、272K 和 272K。DSH 网页中独立创建的会话沿用宿主的压缩行为。[各角色的压缩预算](../architecture/context-and-tools.md#dsh-受管会话的节点压缩)

正式 preset 继承固定版 `standard` 的完整默认工具组，包括文件、Shell、Web、任务、Skills、目标、
workflow 和子代理；Bridge 不调用 `tools.restrict()`。受管进程默认
`DSH_PERMISSION_MODE=read-only`，实际允许/拒绝由官方 Harness 权限面板人工控制。

DSH 全局模型、provider、reasoning 和凭据仍由 Harness UI 管理；Voice Terminal 插件设置只为
语音触发的新 DSH 会话提供工作区。Voice 设置还管理主语音、TTS（语音合成）及语音审批和上下文引导所用的辅助模型。DSH 不再使用独立状态总结模型，直接将已校验的思考、工具、输出及计划／进度作
[最多五槽的本地裁剪](../architecture/bridge-2.0-protocol.md#dsh-活动直接观察)，每次主语音请求从内存读取
`shadow.activity_observation`（当前后台观察），二等信箱只通知新变化，消费后仍可读取当前快照。
该区明确注明不进入主语音对话历史、历史摘要或会话交接，出现不代表已经播报，思考与计划不证明执行成功；
运行结束后清理，正式信息、审批和终态继续走原入口。旧状态观察供应商配置仍供既有审批证据判断及可选上下文门禁复用。

正式 Session 在官方 DSH UI 中显示本轮 Voice 权威上下文的精简语义文本，消息头采用
`VOICE AUTHORITATIVE CONTEXT r<revision> (snapshot|delta)`；角色、校正和事实边界见[Shadow 上下文投影](../architecture/context-and-tools.md#shadow)。
reset 取消并结算旧 Turn，在同一持久 DSH Session 内替换模型上下文，
并同步推进聊天显示边界；旧 activation 的迟到事件继续拒绝。恢复旧交接事务而退役独立 Session 时，
同步执行 DSH 原生归档，旧会话退出普通列表。

## 故障边界

应用模式下，DSH 是语音服务管理器拥有的委托组件。应用宿主在语音服务开始监听后请求启动 DSH，汇总状态并统一调度退出；关闭网页或 DSH 控制台页面不会结束应用。托盘和“系统运行”页退出同一应用实例，语音服务收到命名事件后通过私有标准输入管道触发 DSH 原有正常清理流程。应用进入退出状态后禁止自动重启。

“系统运行”页可手动恢复失败的 DSH；恢复会重置自动重启计数，并验证桥接与关联会话。恢复后的语音服务保持待机，不自动重播语音或重新执行旧模型动作。独立后端调试继续沿用语音服务原来的启动与关闭链路。

配置了固定端口且被现有进程占用，或 DSH 报告启动地址后端口未开始监听时，Runtime Manager 拒绝附着或按启动失败处理。DSH 异常退出只做有限自动重启，达到上限后标记
unavailable；Voice 主链继续运行，并且不会为同一 Voice Session自动切到 native。首次 activation 无法
建立、显式协议拒绝，或状态核对与一次幂等重试仍无法确认且 Bridge 确实不可用时，系统才产生一次真实
`failed`。活跃 activation 的单次引导传输超时会保留当前 activation 并后台重同步；只要随后收到有效
activity/result 就恢复健康，不把瞬时超时升级为持久 `ERROR`。业务上的“没有结果”由根 Agent选择
澄清、result 或 no-action。

产品顶栏通过 Voice Server取得一次性 launch URL；不要收藏、记录或分享带 `?token=` 的地址。
Session upload、DeepSeek Session Log 和 OTel 保持禁用。固定上游许可证快照位于
`config/dsh/licenses/`。

排查提示：控制台「对话」页在启动时就显示为空（「轨迹」页仍有内容、普通会话刷新后也不恢复）
时，先看浏览器控制台是否有 `event feed subscriber failed: TypeError: Cannot read properties of
null (reading 'kind')`。该报错说明存储中存在 `turn/end` 的 `reason` 为空值的会话，先运行
`node scripts/dsh-diagnose/find-null-kind-rows.mjs` 检查。受影响会话应先备份，再使用
`node scripts/dsh-diagnose/purge-poisoned-sessions.mjs` 从活动目录移出并重新建立 Voice（语音）绑定，
不要直接改写 DSH JSONL（逐行 JSON 日志）。插件通过 `exec.concludeTurn`（结束当前回合）在产生端
处理终端工具回合，细节见
[插件维护手册](dsh-plugin-maintenance.md)的「必须保持的兼容契约」。
