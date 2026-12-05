# 项目内 DSH 插件维护手册

本手册维护项目内 DeepSeek Harness（DSH，代理执行宿主）集成。唯一安装包为 `@voice-terminal/dsh-plugin`（语音终端功能包），项目插件源码版本为 `0.2.4`，桥接协议版本为 `2.0`。上游宿主锁定预发布版 `dsh-v0.2.2-rc.5`，提交号 `9c2670d3bce5275e0d1610272958121af87787bb`；三种版本分别管理，不以插件版本推断宿主或协议版本。源码版本不代表已经覆盖当前正式安装。

源码唯一入口是 [`integrations/dsh/voice-terminal/`](../../integrations/dsh/voice-terminal/README.md)。运行源码、产物和数据分别位于项目 `.local/build/dsh/source`（官方源码）、`.local/build/dsh/bundles/voice-terminal`（统一插件产物）及 `.local/data/dsh`（项目数据目录）。本流程不安装或维护用户级 DSH，不变更语音端的后端选择，也不发布桌面程序。

新增、包装或扩展工具时，必须按[工具接入与分布式适配规范](../development/tool-integration.md)明确职责归属，并接入当前[统一设备执行合同](../architecture/device-execution.md)。会话、调度、授权与业务资料仍由服务端持有，设备能力复用统一作用域、权限及真实回执，不能只接核心主机实现。

## 本地插件部署与迁移

项目插件以本地 `link:./bundles/voice-terminal`（本地功能包依赖）登记到 Web profile，实体位于该 profile 的 `bundles/voice-terminal`。启动前的配置准备同步编译产物，并在工作线程中将 `node_modules/@voice-terminal/dsh-plugin` 接到该实体；不在普通语音派发中安装依赖。正式程序中的模板也使用 `bundles/voice-terminal`，只包含普通文件，不携带开发机绝对联接。迁移保留用户补丁、其他插件及功能包选择，只替换本项目受管包的旧加载位置。该受管插件实体属于可重建产物，不进入滚动用户数据备份。

不能把此私有包声明为普通 npm 版本并直接复制到 `node_modules`：官方插件入口会调用 pnpm，pnpm 可能将手工副本移入 `.ignored`，随后向注册表请求这个未公开的包，导致其他插件安装失败及桥接丢失。安装回归需覆盖经官方入口添加其他本地插件、正常及冻结重装、安装失败后桥接仍可解析，以及工作区搬迁后的重新接入。

本地依赖来源遵循[锁定版本官方插件安装文档](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/docs/user/develop/basic/publish.zh.md)。现有 profile 的普通版本依赖随程序的配置准备迁移为本地链接；仅切换 npm 镜像、重装宿主或把 `.ignored` 中的副本搬回去不能替代该迁移。首次迁移后如需生成完整 pnpm 锁，先通过官方入口正常执行 `install`，再使用冻结锁重装；链接单独丢失时，启动前配置准备会重新接入，也可在明确需要重建依赖时通过官方入口执行 `install --force`。不在正常语音请求中运行这些安装操作。

正式模板、兼容记录和桌面辅助脚本均从 `config/dsh/profile/bundles/voice-terminal` 取文件；模板内不生成 `node_modules` 链接。运行配置档中的链接在本机创建，工作区搬迁后由配置准备重新绑定。修复在采用更新后的源码入口或正式程序包后生效，独立 DSH 验证不代表已经覆盖当前正式程序。

## 组件职责与边界

`components.json`（组件声明）使用 `schema_version`（声明格式版本）、`id`（组件标识）、`description`（中文职责）、`entry`（源码入口）、`runtime_entry`（安装产物入口）、`loader_id`（宿主加载行标识）和 `depends_on`（组件依赖列表）。源码入口用于维护检查，运行入口用于发布闭包检查；安装产物不包含 TypeScript（静态类型语言）源码。

| 组件 | 源码入口，相对于插件目录 | 负责内容 | 生命周期所有者 |
| --- | --- | --- | --- |
| `bridge`（桥接） | `src/bridge/plugin.ts` | 会话绑定、上下文合并与门禁、根代理工具（含统一资料阅读、观察回顾、交互原文与悬浮图文）、回执、观察、工作区及模型设置 | 桥接插件上下文及绑定的根代理 |
| `device-control`（设备控制） | `src/device-control/plugin.ts` | 向当前绑定根代理登记设备工具（以正式注册入口为准），支持本机及已配对设备的桌面观察、音频控制、原始附件传输及回执查询；文件、搜索、命令和文档走统一执行适配 | 设备控制加载器与当前桥接绑定 |
| `wake-tasks`（项目唤醒任务） | `src/wake-tasks/plugin.ts` | 8 个任务及语音事件工具、任务接口、持久化、旧项目任务迁移、定时投递 | 任务插件上下文及任务服务 |
| `presearch`（独立预搜索） | `src/presearch/plugin.ts` | 私有监控分支、卡片绑定研究、固定低强度官方联网与文档适配、已有卡片工具及资料库 | 独立研究插件上下文及根会话公开生命周期 |
| `client`（浏览器界面） | `src/client/index.ts` | 设置页、消息渲染、语言资源和界面插槽 | 浏览器插件上下文及服务期间注册 |
| `preset`（代理预设） | `preset/shadow-agent/agent.cordis.yml` | 工具选择、根与研究会话的节点压缩预算、子代理及工作流 | 官方代理预设注册器 |
| `shared`（共享契约） | `src/shared/protocol.ts` | 协议、稳定标识、鉴权、网络传输、取消作用域、设置契约、生成提示词 | 使用它的组件 |

```mermaid
graph LR
  B[bridge 桥接] --> S[shared 共享契约]
  B --> D[device-control 设备控制]
  D --> S
  W[wake-tasks 项目唤醒任务] --> S
  R[presearch 独立预搜索] --> S
  C[client 浏览器界面] --> S
  P[preset 代理预设] --> O[官方能力组合]
```

桥接与任务组件没有互相导入。共有鉴权、回环地址约束和传输实现只维护一份；任务组件通过公开语音接口取得当前语音会话。浏览器只使用共享类型和设置契约，不导入宿主运行实现。组件依赖必须先声明，构建检查会拒绝未声明依赖、循环依赖和缺失入口。

一次安装只登记一个功能包。`host.patch.yml`（宿主组合补丁）保持四个独立加载行：`./device-control`（设备控制子入口）先提供根代理工具服务，根包入口随后加载桥接，`./wake-tasks`（任务子入口）加载任务组件，`./presearch`（研究子入口）默认关闭且可独立重载。构建再合入 `preset-shadow-agent`（预设加载行）。只有根包声明 `dsh.client`（浏览器模块元数据），避免子入口重复注册设置页。

项目的 `shadow-agent` 预设默认禁用 Bash，适用于 Linux 和 WSL2。Windows 上默认启用 PowerShell。维护 Linux 或 WSL2 的自定义角色时，可在角色配置中显式启用 `tool-bash`。启用后的执行审批按同一异步挂起契约处理。[预设配置](../../integrations/dsh/voice-terminal/preset/shadow-agent/agent.cordis.yml) · [DSH 审批适配](../architecture/approvals.md#dsh-适配)

## 必须保持的兼容契约

| 契约 | 保留值及维护要求 |
| --- | --- |
| 加载行 | `voice-terminal-device-control`（设备控制行）、`voice-terminal-shadow-bridge`（桥接行）、`voice-terminal-wake-tasks`（任务行）、`voice-terminal-presearch`（研究行）、`preset-shadow-agent`（预设行）；包名变化不能改变行标识 |
| 设置命名空间 | `voice-terminal-shadow-bridge`（桥接设置）；保存工作区选择、默认工作区和回退提示。模型及推理强度使用宿主的 `agent-default-model` 设置 |
| 消息来源 | `plugin:voice-terminal-shadow-bridge`（桥接消息来源）；语音端和客户端依赖此值 |
| 预设标识 | `shadow-agent`（影子代理预设）。工具选择、压缩、子代理及工作流以项目预设声明为准 |
| 包导出 | `./device-control`（设备控制）、`./wake-tasks`（任务）、`./presearch`（研究）由宿主加载。`./compaction`（项目节点压缩器）由根预设配置，研究模块在各自的会话作用域挂载同一能力。构建收据记录各入口的运行路径 |
| 网络接口 | `/api/voice-terminal-shadow/v1`（桥接接口）、`/api/voice-terminal-wake/v1`（任务接口）、`/api/internal/dsh-bridge/`（语音回调前缀，含 `screen.capture`（DSH 按需截屏）） |
| 任务存储 | `storages/voice-terminal-wake-tasks.json`（项目任务文件）；`schema_version: 1`（存储格式版本）、`tasks`（任务记录）、`deleted_task_ids`（删除确认标识） |
| 会话映射 | `所选数据目录/dsh/session-mappings.json`（语音与 DSH 会话映射）；`schema_version: 2`（映射格式版本） |
| 桥接信封 | `protocol_version`（协议版本）、`request_id`（幂等请求标识）、`voice_session_id`（语音会话标识）、`dsh_session_id`（DSH 会话标识）、`epoch`（会话世代） |
| 激活与上下文 | `activation_id`（激活标识）、`context_revision`（上下文版本）；过期调用必须保持拒绝，不能用新激活替代旧请求水位 |
| 实时运行轨迹 | `shadow.activity`（内部活动回调）的 `action_seq`（动作序号）在激活内递增，思考、工具和运行状态串行发送；`activity`（实时活动正文）只使用绑定根代理的公开实时流及工具事件，字段与拒收规则见 [桥接活动协议](../architecture/bridge-2.0-protocol.md) |

桥接组件向当前绑定根代理登记观察点管理、观察回顾、交互原文读取、权威上下文、进度及信息发布、悬浮图文展示及清除、提前静默、用户澄清和两项终态工具。`approval_job_result` 由审批服务登记，根代理及所属普通子代理都可用原作业编号领取审批或异步工具结果。[已注册工具的契约测试](../../integrations/dsh/voice-terminal/test/contracts.test.mjs) · [受管会话的工具作业](../architecture/approvals.md#受管会话的工具作业)

设备控制工具以正式注册入口为准，退役的 `device_terminal` 不再作为模型入口；文件、搜索、命令和文档使用 DSH 统一设备执行。根代理通过 `research_cards` 的设备来源阅读清单和快照。设备资料独立于预搜索模块，窗口短引用、坐标映射、审批与原任务查询沿用桌面执行合同。


`capture_screen`（按需截屏工具）使用当前绑定的 `voice_session_id`（语音会话标识）、`dsh_session_id`（DSH 会话标识）、`epoch`（会话世代）和 `activation_id`（激活标识），由服务端校验激活并复用屏幕捕获服务。插件校验图片长度、媒体类型和 `sha256`（内容摘要）后写入 DSH 附件库。截图只进入当前 DSH 工具结果，受“屏幕图像”设置控制。捕获事实字段的中文说明见[屏幕双图输入](screen-input.md)。悬浮图文共用正式展示槽与时长、排版规则，回调身份、幂等结果和模式边界见[后台悬浮图文协议](../architecture/bridge-2.0-protocol.md#后台悬浮图文)。

所有需要授权的新增工具必须使用[执行审批与异步挂起](../architecture/approvals.md#接入合同)，读取当前 DSH 会话的执行权限：完全权限直接执行，受限模式按需异步审批。设备动作在派发前复核原目标；需要审批时，在获批后进行该次复核，服务端固定原连接和执行器代次。元素动作由辅助进程重新定位指定元素，纯窗口动作核对窗口身份，坐标及按键动作继续比较同一观察范围内的窗口内容。执行结果以原任务回执为准，结果未知时返回原任务编号。只读查询校验当前激活及原任务设备归属，设备离线或未登记桌面能力时仍可读取台账。

Voice 激活中的用户澄清使用 `request_user_input`（请求语音澄清），根代理误用等待后台界面的 `ask_user_question` 时返回可纠正提示。独立控制台和定时普通消息沿用各自的问答路径。`recall_observation`（周期画面回顾）的路由限制见[观察合同](../architecture/screen-observation-principles.md#上下文和模型)，窗口及控件引用、即时读回与失败恢复见[桌面执行指南](device-window-control.md)。

8 个任务工具为 `schedule_wake`（简易创建）、`cancel_wake`（取消）、`read_wake_reference`（按需读取冻结参考）、`publish_voice_event`（发布语音事件）、`wake_task_create`（创建）、`wake_task_list`（查询）、`wake_task_update`（更新）、`wake_task_delete`（取消并保留任务及历史）。保留完整任务标识、历史、删除确认、写入失败恢复及重启恢复。

任务变更统一先原子保存候选快照，再替换生效状态。`delivery_pending`（投递结果待确认）是第 1 版任务存储的可选布尔字段，旧记录缺省为未投递；发送前持久化此标记，直到收到回执并保存结算前固定本次正文、目标和触发标识。回执不确定时拒绝修改，仍允许取消后续重试；已确认回执但结算写盘失败时先完成待保存结算，再接受用户变更。进程内只重试结算写盘，重启后沿用原触发标识取得重复确认，避免将新正文错误记入旧投递历史。旧语音任务文件仍由插件迁入，已退休的 Python（后端语言）调度器不再参与生产链路。

以下行为不得在结构整理中改变：

- 终结型桥接工具仅在回执 `accepted`（接受）或 `duplicate`（重复已接受）时调用 `exec.concludeTurn()`（结束当前回合）；拒绝、过期或失败回执继续按原规则处理。任务事件发布同样遵循确认后结算规则。
- 进度继续登记二等信箱，由语音端在 4 秒检查点或普通请求中评估；信息和终态通过普通事件路径处理。DSH 的普通助手文字不会自行转成播报。
- 运行软提醒默认关闭；仅显式提供正的 `runtime_reminder_interval_ms`（运行提醒间隔毫秒数）时按间隔在下一步安全边界注入，不唤醒空闲代理，不中断工具；终态或解绑后停止。
- 设置更改作用于下一次新建语音会话；恢复会话继续保留原会话选择。失效工作区或模型按原规则回退并展示提示。
- 项目任务只迁移旧语音任务，不读取官方会话调度存储。冻结参考由读取工具按需取得，不自动加入模型上下文。

## 依赖与官方规范

规范以锁定提交的官方源码为准，不照搬其他版本的例子。主要依据是 [官方开发约定](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/AGENTS.md)、[包维护约定](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/packages/AGENTS.md)、[插件发布文档](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/docs/user/develop/basic/publish.md)、[工具添加指南](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/docs/cookbook/adding-a-tool.md)、[防御模式](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/docs/defensive-patterns.md)、[浏览器维护约定](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/packages/client/AGENTS.md)和[界面插槽规范](https://github.com/deepseek-ai/deepseek-harness/blob/9c2670d3bce5275e0d1610272958121af87787bb/docs/subsystems/slots.md)。

| 依赖类别 | 当前配置 | 维护原则 |
| --- | --- | --- |
| `dependencies`（普通运行依赖） | `@deepseek-ai/schemastery`（配置模式库）`~3.19.0` | 纯配置构建依赖；不要夹带第二套宿主服务 |
| `peerDependencies`（同宿主运行依赖） | Cordis（插件框架）`~4.1.0`，DSH 工具、调度、模型、会话和工作区包 `0.2.2-rc.5` | 使用宿主提供的包实例与公开导出；开发版本必须与同宿主版本一致 |
| `devDependencies`（开发依赖） | 上述同宿主包、公开服务类型、浏览器包、React（界面库）、TypeScript（静态类型语言） | 类型专用导入使用 `import type`（仅类型导入）；不能靠开发依赖掩盖实际运行导入 |
| `dsh.client.inject`（浏览器注入依赖） | 8 个官方会话、工作区、语言、基础控件、渲染、设置、会话消息及聊天包 | 只声明实际使用服务，不用跨界面包的值导入获取其他组件 |

思考流按 RC5 的 reasoning text（思考显示文本）规则处理：仅过滤正文开头的 `<signature>`（签名块）及其闭标签，完整闭合后清理紧随的换行；流式分片由每条根代理或子代理思考流独立缓冲。普通正文和正文中间的标记保留，未闭合前置块在流结束时丢弃，输出仍经过敏感信息替换。本插件不使用 `conversation.chat.reasoning.body`（思考正文插槽），所以 RC5 的 `rawText`（原始模型输出）参数变化无需插槽迁移。

项目复用公开 `@deepseek-ai/dsh-schedule`（调度规则库）的解析与时间计算，不依赖官方调度工具已装配。官方 `schedule_*`（会话调度工具）与项目任务保持独立；宿主调度服务可用不代表当前代理目录已提供这些工具，应以实际预设和工具目录为准。安装迁移保留用户启用的官方功能包和其他自定义插件。

宿主插件遵守以下规则：

1. 导出命名的 `name`（插件名）、`inject`（服务依赖声明）、`Config`（配置模式）和 `apply`（装配函数）。必需服务声明在依赖中，可选服务通过 `ctx.get()`（上下文服务查询）取得。不要自行复制宿主对象。
2. 工具使用公开 `defineTool()`（工具定义函数），由模式推导参数与输出类型；使用公开标识构造函数，不把任意字符串强制转换成宿主会话、工作区或消息标识。
3. 锁定版本的工具模式语言不支持数值上下限、字符串长度和数组数量的额外关键字。范围放在中文描述并保留运行时边界校验；不要添加 `minimum`（数值下限）、`maxLength`（字符串长度上限）等不支持的模式字段。替换工具时保留已有边界语义。
4. 分开宿主与浏览器类型配置，保留严格类型检查、可选字段精确检查和索引越界检查。禁止 `any`（任意类型）和双重强制转换绕过服务契约。历史自由结构使用 `unknown`（待校验类型），先验证后使用。
5. 网络调用复用共享传输层，保留请求大小限制、身份校验、回环地址约束和超时。调用方 `AbortSignal`（取消信号）与组件取消信号共同生效。
6. 定时器、路由、事件监听、工具和代理都必须有生命周期所有者。解绑或卸载先停止新工作，取消并等待未完成回调。代理使用公开 `dispose()`（释放接口）；取消原因使用宿主规定的结构，不能以裸字符串冒充。
7. 不修改官方运行源码，不从宿主内部文件路径导入功能，不通过环境变量注入内部调度模块路径，也不解析私有会话文件代替公开接口。
8. 实时运行轨迹使用公开 `AssistantStreamFrame`（助手实时流帧）类型，按 `revision`（实时流修订号）与 `attemptId`（模型尝试标识）过滤旧流；思考刷新定时器、串行回调队列和网络请求均归属当前绑定，激活替换、解绑和卸载必须清理。该正文只供工作台固定单槽显示，不进入语音推理或长期历史。

浏览器组件使用 `inject.hooks`（可观测状态钩子注入），设置页从官方设置表单服务获得状态与变更入口，工作区使用官方状态钩子。页面、语言和渲染贡献随上下文释放；设置页通过 `whileServed()`（服务可用期间注册）跟随命名空间的存在。不自行使用 `useSyncExternalStore`（手动外部状态订阅）或额外状态镜像模拟官方钩子。

普通根代理的模型及 `reasoningEffort`（推理强度）共用宿主 `agent-default-model`（全局模型设置）表单，选项和默认值来自公开 `session.modelCatalog()`（模型目录接口），不向插件设置增加第二份模型覆盖或等级枚举。目录通过公开设置、适配器、凭据及连接重置事件更新；提交携带表单读取时的版本，过期目录或并发修改拒绝保存。新建语音会话使用宿主当前全局选择，恢复会话保留已有选择。

独立研究模块的监控代理沿用根代理模型选择，私有搜索工作请求固定使用官方研究模型及低强度思考，只路由插件获准的卡片会话，不反向修改普通代理配置。绑定、原地升级、合并事务与权限边界见[独立预搜索架构](../architecture/presearch-cards.md)。研究模块通过 `voiceSessionContexts`（公开语音会话生命周期服务）接入，不能导入桥接内部调度实现。

## RC 0.2.2 接口适配

工具执行采用公开批量接口，单次审批恢复仍以原作业和新调用标识关联结算，使用所属 Agent 作用域的原生执行器及本次就绪工具集合；等待授权期间继续独立工作。子代理归属通过公开子代理树读取，`subagent/start`（子代理归属发布）后安装审批工具；普通会话分支和私有研究代理不继承根代理专属工具。

上下文、任务投递和会话边界投影在插件初始化时注册并持有类型化句柄，日常读取不再依赖已弃用的按键查询接口。类型检查在原输入目录解析宿主与浏览器源码并直接调用同一 TypeScript 编译器诊断，输出实际源码数量；Zod 链接跟随锁定宿主版本更新，不放宽类型检查。

官方自动化改为宿主级任务；装配对应工具的预设提供 `schedule_create/list/view/edit`（创建、列出、查看、编辑）及 RRULE（重复时间规则），与项目 `wake_task_*`（语音唤醒任务）的存储和投递目标独立。项目预设保留官方具名／多层子代理、工作流、Office（办公文档）和插件管理入口；官方可选功能仍按官方方式启用，用户选择保留。

## 新功能与修改流程

1. 先确定所属组件以及用户可见行为。属于一个组件的功能留在该组件；确实跨组件共用的协议或无状态能力才进入共享目录。新增组件必须更新组件声明、依赖、运行入口和宿主组合补丁。
2. 明确输入、输出、拒绝条件、取消方式、幂等规则和数据所有者。每个新增英文专业名词及公开字段配中文说明；错误回执必须使调用者能区分拒绝、重试和已完成。
3. 检查包清单：实际运行导入必须属于普通或同宿主依赖，浏览器服务必须加入浏览器依赖声明，类型引用加入对应类型配置。不得为了消除类型错误放宽全局检查。
4. 按修改涉及的边界选择回归：工具或桥接改动核对根代理身份、旧激活拒绝及参数；异步流程核对终态和取消清理；设置服务变化核对重复出现。纯界面文案或样式变更只验证相应显示与交互，不自动扩大到全部桥接和任务测试。范围见[测试、启动与现场验收入口](../testing/operations-and-quality.md#dsh-插件专项回归)。
5. 数据格式变更先设计版本判断、幂等迁移、失败回滚和旧记录保留。不能删除旧字段后再试图推断迁移。项目任务、原生会话任务和语音映射不得混用。
6. 行为、接口或维护方式变化时更新对应主责文档；本手册只在其说明受到影响时同步，避免每次修改重复维护多份说明。按[专项回归入口](../testing/operations-and-quality.md#dsh-插件专项回归)完成验证；需要安装验收时再部署。调整上游版本时同时检查版本锁、许可证、公开接口、包依赖和真实组合测试，不追踪浮动版本。

## 构建与项目安装

以下构建命令在仓库根目录运行；使用已有锁定宿主源码及其依赖：

```powershell
node integrations/dsh/voice-terminal/build.mjs
```

插件自动化回归与隔离安装烟测见[测试、启动与现场验收入口](../testing/operations-and-quality.md#dsh-插件专项回归)。

涉及协议、上下文、生命周期或公共事件时，回归命令、覆盖范围和现场验收边界见[测试、启动与现场验收入口](../testing/operations-and-quality.md)。自动化通过不等同于真实模型、麦克风和播放设备的现场验收。

正式交付通过 `npm run desktop:publish`（本机更新）或 `npm run desktop:deliver`（本机与分发同包更新）将已编译插件随程序发布；宿主及配套 Node 的安装、导入、更新与修复统一从正式程序的 DSH 组件卡片执行。程序本体覆盖发布不代替组件升级，组件候选沿既有验证和联合事务启用。

`setup-dsh.ps1` 是开发机源码准备及内部维护工具，会直接操作生产宿主和配置，不能用来代替正式组件升级。只核对当前安装状态时可用：

```powershell
pwsh -NoProfile -File scripts/setup-dsh.ps1 -Offline -ValidateOnly
node scripts/dsh-diagnose/compare-build-state-hashes.mjs
```

脚本由 PowerShell 7 运行；`-ValidateOnly`（仅校验）不部署。源码维护需要写入时先停止业务，保留用户补丁和官方功能选择，不修改端口绕过占用。`upgrade-smoke` 包装完整插件回归入口，同轮已有完整结果时不重复运行；安装与恢复边界见[DSH 包安装与迁移](dsh-npm-distribution.md)。重要用户数据按既有一份滚动备份规则保护。

## 一体化助手提示词

语音交互链路与 DSH（后台执行宿主）共同呈现同一 Voice Terminal（语音终端）助手。主语音模型的身份和动作路由写在
`voice_terminal/agent/prompts.py`（语音系统提示词）；共享后台规则写在
`config/shadow_agent/instructions.md`（公共后台提示词），DSH 专属规则写在
`config/dsh/shadow-agent.rules.md`（后台任务提示词）。
`preset/shadow-agent/agent.cordis.yml`（后台代理预设）中的身份说明须保持一致；不得恢复“独立影子助手”或要求用户改向另一端下达任务。

语音端与公共后台提示词均需按完整表达、对话上下文和仍有效的任务目标理解 ASR（自动语音识别）转写，容许同音或近音替换、漏字、断句及标点误差；同一轮的 `asr_final`（识别最终稿）和 `refinement`（精修稿）是同次发言的不同证据，精修稿不天然优先。只在上下文依据充分且不改变关键条件时按候选含义理解；对否定、数量、金额、时间、专有名称、操作对象及执行条件，不凭语感自行修正。歧义会实质改变答案或操作且上下文无法消除时，只确认歧义部分；实际操作由后台核对，并在关键条件确认前暂停相关操作。

实际操作、外部查询和所有定时请求由语音动作 `request_shadow`（请求后台执行）进入后台，
只发送固定参数 `request`（请求标记）。语音会话创建、查询、修改和取消提醒时使用项目
`wake_task_*`（语音链路任务工具），仅当用户明确要求使用 DSH 官方自动化时使用官方
`schedule_create/list/view/edit`（宿主自动化任务工具），且须确认当前工具目录实际提供；缺失时说明尚未装配，不自动改投项目任务。使用现有回执确认任务状态；任务到期需要提醒用户时，
由 `publish_voice_event`（投递语音事件）发送回语音链路。不得重复创建任务或用等待、口头答应代替任务操作。

公共提示词与 DSH 专属规则由构建脚本按这个顺序生成唯一受管桥接指令：
`config/shadow_agent/instructions.md`（公共规则）后接 `config/dsh/shadow-agent.rules.md`（DSH 规则）。
这条桥接指令与根代理系统提示（system prompt，系统提示）是不同路径；根代理的人设由
`integrations/dsh/voice-terminal/preset/shadow-agent/agent.cordis.yml`（影子代理预设配置文件）维护。
当前 `persona`（人设）启用了 `complete: true`（完整人设模式），只有渲染后的 `prefix`（系统提示前缀）
作为该人设的系统提示；`suffix`（系统提示后缀）和其他提示词区块不会合并进去。项目 DSH 使用
`.local/data/dsh`（项目 DSH 数据目录）作为 `DSH_HOME`（DSH 数据目录）；用户目录中的
`AGENTS.md`（代理指令文件）不能代替这个预设的人设系统提示，稳定控制该预设语言时应直接维护 `persona.prefix`。

### 工作区指引与首请求

影子预设的指引加载器识别 `.git` 与 `.voice-terminal-workspace`。程序自带工作区在原目录准备入口
创建空的 `.voice-terminal-workspace/` 边界目录，保留工作区自身及嵌套指引，不向上继承承载程序的
源码仓库。用户选择的普通代码仓库仍按 `.git` 发现项目根，切换到其子目录后保留原指引继承。
用户全局指引保持宿主规则。边界目录不存业务数据，不作为工具权限或执行作用域的替代依据。
系统人设维护身份、显示通道、异步作业和语言；公共后台规则维护共享行为；附加规则仅维护 DSH 场景
差异，工具定义已完整覆盖的参数和示例不再全文重复。

语音激活消息携带已准备的执行环境快照，覆盖首次权威快照先于激活、尚未带执行环境的情况；不重发
历史，也不在激活阶段探测设备。绑定的语音根代理沿用官方时钟注入节奏和来源，仅在本步新消息中
将浏览器时区策略改为权威语音会话时区，缺失时采用系统时区，当前时刻以 UTC 明示。旧历史保持原样，
独立 DSH 控制台及其他代理仍使用官方时间上下文。

工作区边界复用官方指引发现，边界目录沿原有启动目录准备创建。激活复用已有执行视图，只增加
快照的消息编码；时钟适配只遍历本步待注入消息，不增加模型调用、设备往返或历史重放。实际语音
和双机现场的端到端时延仍需测量。提示词字符数不等于供应商 token（词元）或费用；核对首请求时
读取该次供应商用量，界面上的根会话累计缓存率不能替代单次请求或子代理的用量。

源码回归由[上下文合并](../../integrations/dsh/voice-terminal/test/bridge/context-merge.test.mjs)、
[请求生命周期](../../integrations/dsh/voice-terminal/test/bridge/request-lifecycle.test.mjs)和
[工作区设置](../../integrations/dsh/voice-terminal/test/bridge/session-settings.test.mjs)覆盖；
[真实加载器组合](../../integrations/dsh/voice-terminal/test/loader-composition.test.mjs)同时覆盖自带工作区
边界、代码仓库子目录继承、首请求执行环境及独立控制台时钟行为。

### 语言与提示词生效范围

要让后台推理（reasoning，推理）及思考流（thinking stream，思考输出）使用简体中文，应将规则写入该预设的
`persona.prefix`（人设系统提示前缀），要求直接用中文生成，不要先用英文展开再翻译，并保留代码、命令、路径、
配置项、标识符和错误原文。`shadow_prompt_sha256`（后台桥接指令摘要）覆盖受管桥接指令；预设修改由预设源码
新鲜度及运行产物摘要核验。受管规则或预设变化时，按影响验证生成内容；需要将修改应用到本机时，重建插件、核验 DSH（后台执行宿主）组合并安装，
再按项目维护流程重启 Voice Server（语音服务）和 DSH（后台执行宿主）。仅审阅源码或文档不要求安装和重启。完成部署后新会话使用新配置；
已经开始的语音会话继续使用它原有的冻结提示词。

运行时读取所选 DSH 组件的 `manifest.json` 和 `runtime.json`，按发行身份装配项目 profile。开发构建根据输入决定是否重建；本机安装诊断 `scripts/dsh-diagnose/compare-build-state-hashes.mjs` 调用正式的 `verify-install` 清单校验。

公共桥接指令仍由 `config/shadow_agent/instructions.md`（公共指令）与 `config/dsh/shadow-agent.rules.md`（DSH 专属规则）按原顺序生成，不要复制出第二份受管桥接指令。`persona.prefix`（人设系统提示前缀）是项目预设的系统提示配置，按预设源码及运行产物摘要跟踪。新增运行文件须纳入对应的构建输入及安装清单。

## 维护完成标准

- 一个安装包；加载行、运行入口和浏览器模块与 `components.json`（组件声明）及生成的宿主补丁一致，没有旧包重复登记或遗漏。
- 旧工具名、拒绝规则、回执语义、任务恢复、设置保存和完整预设能力的回归范围见[DSH 插件专项回归](../testing/operations-and-quality.md#dsh-插件专项回归)。
- 受影响代码的类型与依赖检查通过；构建已执行同一检查时复用其结果。新增或调整异步资源时验证卸载清理。
- 安装、迁移或组件组合变化时，验证安装、重复安装及失败恢复，并核对用户插件、原生自动化、任务、会话映射和设置得到保留。
- 新功能的中文字段说明、行为回归及维护说明齐全；真实模型和设备验收与隔离测试的边界明确。

排障先检查构建状态、完整摘要和展开配置，再检查公开接口回执与加载器状态。日志只记录必要标识和错误；不得输出访问令牌、模型密钥、鉴权头或带令牌的控制台地址。当前维护以本手册和统一源码目录为准。
