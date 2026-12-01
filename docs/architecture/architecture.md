# Voice Terminal 架构与生命周期

本文是当前组件边界和生命周期的唯一说明。Windows（操作系统）进程映像、解释器宿主与音频会话身份见[项目进程管理](process-management.md)；模型可见字段见[上下文与工具规范](context-and-tools.md)；WebSocket 消息见[协议文档](websocket-protocol.md)；质量门槛见[运行与质量门槛](../testing/operations-and-quality.md)。

Tauri 2（桌面框架）拥有窗口、托盘、单实例和桌面进程。Python（后端运行环境）应用宿主仍是独立受管进程，但由 `VoiceTerminalDesktop.exe`（产品可执行文件）映像承载，并在该进程中加载所选解释器运行库；模型和语音服务等受管解释器进程也沿用同一入口，同时保留独立进程边界。应用宿主直接管理语音识别、分析和语音服务，委托语音服务管理 DSH（代理执行宿主）与声纹工作进程；每个进程只有一个直接生命周期所有者。关闭正式主窗口进入悬浮模式，明确退出应用回收整棵受管进程树。主产品与源码界面调试只支持桌面入口，独立样例由原生宿主管理其开发服务。启动反馈和进程状态契约见[独立应用启动与系统管理](../guides/application-lifecycle.md)，便携路径与数据边界见[桌面应用说明](../guides/desktop-application.md)。

语音当前会话始终持久化到用户历史目录的 `archives/.journals/active-session.sqlite3`（当前会话数据库）；正式和源码布局共用
`.local/data/history/`（唯一历史数据目录）。启动先恢复会话身份、日期基准、
模型语义历史、已播出回复、转写精修、聊天顺序和后台上下文代次，再创建业务组件。仅保存旧身份文件不足以恢复聊天。
聊天列表继续保留最近 200 条，完整模型历史及交付归档按原顺序保存在数据库，有界读取缓存不会截断正文。
当前会话持久化不依赖 `disk_history`（其他历史落盘候选开关）。检查点与待写正文在同一数据库事务提交，损坏或缺失时报告恢复失败，
不以空历史覆盖已有记录。重启只恢复已提交材料，不重新播放语音或执行旧模型动作；手动重置和一小时共同静默交接才开始新会话。

## 总体结构

应用进程的所有权关系：

```mermaid
flowchart TD
    R[根启动入口：读取唯一便携配置，启动后退出] --> T[Tauri 桌面：窗口、托盘、单实例]
    T --> A[VoiceTerminalDesktop.exe：独立 Python 应用宿主]
    T --> W[网页渲染进程：正式页面]
    A --> B[VoiceTerminalDesktop.exe：语音识别工作进程]
    A --> C[VoiceTerminalDesktop.exe：分析工作进程]
    A --> D[VoiceTerminalDesktop.exe：语音服务]
    D --> E[声纹工作进程]
    D --> F[DSH：代理执行宿主]
    W -.业务接口.-> A
    W -.业务接口.-> D
```

应用宿主先提供管理入口，通过私有标准输入／输出管道报告就绪，桌面确认接管后才启动业务组件；受管模式停用旧浏览器、托盘和应用单实例职责。启动过程不在宿主中导入音频或模型推理模块。网页服务与宿主共享进程，网页状态和退出入口因此不依赖语音服务就绪。桌面的 Windows Job Object（作业对象）覆盖受管进程树，组件组可独立回收；外部调试进程只标记为外部，不加入回收范围。该进程所有权层不增加语音事务或代理调度循环。

启动依据随包规则轻量检查必要入口、所选模型、已启用功能及组件登记。必要资源未就绪时保留组件管理和诊断入口；可选组件缺失或待更新时相应能力按既有规则降级。主动完整性维修和组件候选启用按各自事务校验完整内容，候选启用成功后才释放恢复备份。分发器负责本体和交接，组件任务由正式程序执行。[兼容性组件与维护交接](compatibility-component.md) · [能力就绪与能力级恢复](capability-readiness-and-recovery.md)

资源管理页采用即时事件与定时补查：组件提交和任务终态要求重读最新清单，活动任务每两秒、空闲每十秒及焦点恢复时补查。`resource_jobs`（轻量任务快照接口）只读取宿主内存，`created_at`（任务创建时间）和 `revision`（状态修订号）统一事件与快照顺序；在途清单遇到新刷新要求会重新读取，慢磁盘期间不叠加定时请求。手动启动先进入统一加载页，再在后台快速盘点语音环境、累计复核其他组件，并重新解析首次安装后的代理路径。

组件下载、暂存、校验、启用与失败恢复由组件列表及现有事务负责，具体操作见[必需组件更新](../guides/model-resource-updates.md)。

```text
输入设备
  ├─ KWS standby ──唤醒──> ASR / VAD
  └─ ASR / VAD ──> EpisodeController ──> 主 LLM
                                      └─> Speech transaction ──> TTS / Player

SessionLedger ──> LLMContextProjector ──> 主 LLM 请求
             └─> ShadowContextProjector ──> 单一 ShadowRuntime ──> 当前后端已授予的工具
                                                                     ├─ Product UI
                                                                     └─ 主 LLM 400ms mailbox
```

主要入口：

- `ApplicationHost`（应用宿主）：管理整套系统的启动、恢复、健康检查、指标采样和退出，保留失败时的独立诊断入口。
- `SessionRuntime`（会话运行时）：创建和关闭服务资源，管理 session（会话）、设置、KWS（关键词唤醒）、Shadow（后台代理）和 provider（模型供应方）。
- `EpisodeController`（语音轮次控制器）：拥有一次语音 episode（交互轮次）的输入、调度、TTS（语音合成）和 reset（重置）语义。
- `AgentEpisodeRuntime`（代理轮次运行时）：拥有唯一活动 LLM（大语言模型）请求和调度循环；确定性时钟、提示文本和流式语音准入由内部协作模块实现。
- `EpisodeSpeechOutput`（语音输出管理器）：维护 speak transaction（播报事务）、发送前沿、TTS（语音合成）分段、播放和 delivery（实际交付）结算。
- `SessionLedger`（会话账本）：记录用户输入、已传达 assistant（助手）文本、有效 refinement（转写精修）、工具结果和有语义影响的打断。
- `ShadowRuntime`（后台运行实例）：每个 session（会话）一个，与语音交互共同构成同一助手；异步执行当前后端已授予的工具和状态观察。原生业务工具保持只读，DSH（后台执行宿主）使用实际执行环境权限；后台不拥有语音控制权，DSH 根执行环节仅有提前静默请求这一受限例外。

## 任务状态与资源释放边界

`TurnWorkspace`（轮次工作区）的 `history_committed`（输入已入账）与 `settled`（终态已结算）随工作区持有，结算前同步置位，避免跨异步发布重复结算；不维护永久累计的轮次编号集合。会话重置在输出关闭后清理已提交工作区引用，用户会话历史仍由台账持久化管理。

`EpisodeSpeechOutput`（语音输出管理器）在物理播放、历史结算和续写窗口都退出后释放播放对齐器、音色与模型租约。请求来源关联在活动推理、输出事务或恢复队列仍需要时保留；释放资源不能使有效续写或故障恢复失去原请求身份。

前端 `tts-operation.ts`（页面私有语音任务作用域）统一管理试听、参考音频转写的启动回执、轮询和卸载取消。启动或上传回执迟到时先核对页面与连接归属，再启动后续操作；目标切换后不把旧任务编号发送给新服务。根层持有的音色草稿允许跨设置页保留，组件转换等正式后台任务继续由宿主管理，不随页面私有作用域取消。

`TtsVoiceOperationManager`（音色任务管理器）通过 `TtsPreviewPlayback`（试听播放流）将在线与本地试音的音频分块交给正式播放器，沿用已有固定远端路由、发送背压和结束确认。同率单声道直接入队；异率转换跨块保留相位与滤波尾部，不等待完整文件生成。候选素材保存与参考恢复继续沿原音色库路径进行。正式任务的 `phase`（当前阶段中文说明）通过既有查询入口返回，前端只在页面及连接身份仍有效时应用阶段回调。

音色流失败时先收拢读取任务并确认停止已有输出，再清理合成会话与正式参考。远端停止得到确认后，`terminate_remote_playback`（停止后终结音频流）将原队列标为失败并丢弃未发片段，包含已生成完但尚未播完的流；不调用会冲刷编码尾音的正常结束路径。固定设备绑定继续保护迟到音频，在途片段未确认前不回收，确认排空后按既有容量策略释放。正常输出完成后的释放不登记失败，停止未知不视为已确认。

`call_tts_hook`（语音后端钩子调用入口）按声明签名适配旧钩子的可选参数，每次只调用一次；钩子内部的 `TypeError`（类型错误）直接报告。播放身份、音色快照和控制参数不得因兼容而静默丢弃。签名缓存不持有绑定实例或闭包，避免延长模型和音频事务寿命。

本地语音状态快照只读最近正式盘点的模型视图和已原子提交的音色索引，不重新遍历模型文件、不检查素材路径，也不等待后台登记写盘锁。初始化和能力恢复在既有后台线程入口盘点一次；模型导入的原参考登记后台节点发布新视图，正式重命名更新同一模型行。组件卸载、重置与维修沿原宿主流程先停止语音子进程，恢复时由新进程重新盘点。加载状态、进程错误、操作阶段及待切换目标仍取当前运行对象；展示中的可用模型和已登记音色不是本次重新校验结果。实际加载、参考准备、解析和租约仍在原业务边界核验文件，显式完整性检查保持原职责；显示快照不替代这些结果。

上下文完整诊断关闭时仍计算原有请求摘要，但不构造逐消息清单、脱敏副本或终态诊断正文。界面不维护无人消费的全局时钟；开发热更新恢复进入失败终态后停止原生状态轮询，服务恢复后沿原页面重连路径继续。

桥接只读快照、写请求去重及退役清理遵循[桥接原子性与恢复](bridge-2.0-protocol.md#原子性与恢复)，诊断文件写入遵循[子进程诊断日志](process-management.md#子进程诊断日志)。这些资源边界不改变历史保存、组件安装或普通启动规则。

## 不可破坏的不变量

### 主语音链

- 一个 episode 只有一个 Agent 调度循环和一个活动 provider 请求。就绪资料的生产、检查点读取、派发及后台收尾遵循[主语音实时链路开发手册](../development/realtime-voice.md)。
- 输入处理、模型调度与实际输出结算各自推进。打断或取消在原输出适配器同步受理后，下一次模型请求不等待旧设备回执、供应商清理或落盘；原输出仍按固定播放键独立取得终态。`SpeechInferenceBoundary` 继续维护当前可写事务的提交边界，不承担旧设备结算等待。
- `request_shadow` 只能是 `{"request": true}`；主模型不能向 Shadow 传任务文本或意图摘要。
- 自定义指令显式保存后更新当前会话的后续投影；已派发请求保留冻结副本。人格和用户资料由新会话载入。[上下文与工具规范](context-and-tools.md#两种上下文投影)
- `wait` 表示不改变语音队列；`speak` 只表达仍相关且尚未传达的新内容；`revision` 只改尚未发送的尾巴且只写新尾巴；`cancel` 空文本用于必须立即停止、`cancel` 带文本用于停止并替换。
- 未播放的 assistant 草稿不进入 HISTORY；实际传达内容在结算时通过冻结的 `voice_delivery` 追加。
- ASR refinement 更新当前输入和诊断，不回写已经提交的用户 HISTORY。
- 新输入创建不撤销有效输出事务的播放许可，播放前暂停必须保留队列；恢复失败按取消结算，不得报告可播放。声纹拦截模式下未准入声音继续识别，但不能暂停有效待播回复。

#### 语音端点与分析模型

- `audio.input_device`（麦克风选择）与 `audio.output_device`（扬声器选择）在业务配置中始终归一化为系统默认。Windows（操作系统）的播放路径使用 MME（多媒体扩展接口）中的 WAVE_MAPPER（系统声音映射器），由系统自动路由默认扬声器的变更；不能直接把 `device=None`（未指定设备）传给 PortAudio（底层音频库），因为它会使用初始化时缓存的实体默认输出编号。映射器按接口和固定输出后缀查找，不绑定编号或本地化显示名称，也不重建播放器或清空待播队列。参见 [Windows 流路由说明](https://learn.microsoft.com/en-us/windows/win32/coreaudio/stream-routing)。
- Voice Server 的 FSMN‑VAD（语音活动检测模型）以 `vad.end_silence_ms`（VAD 结束静音时长）200ms 判断停顿。每次 `speech_ended`（语音结束事件）只启动一次 SmartTurn（语句结束判断）；`candidate_ms`（候选等待时长）和 `recheck_ms`（重试间隔）只为旧配置兼容读取，不再影响端点判断。
- VAD 在 SmartTurn 推理时持续接收音频。若检测到再次开口，控制器立即使该次判断失效，并通过分析 WebSocket 的 `cancel`（取消消息）通知工作进程；SmartTurn 每次推理使用独立的 ONNX Runtime `RunOptions`（推理选项）请求终止。分析通道只有在原生推理实际结束后才释放，因此取消不成功时不会排队重叠推理。
- SmartTurn 使用当前停顿前的最近 8 秒音频窗口；窗口不会因一次分析而从输入缓冲中删除。分析繁忙、失败、超时或未判定结束时继续收音，`hard_silence_ms`（硬静音封口时长）默认 1000ms 执行语音封口兜底。待播 TTS 由 SmartTurn 的结束判定或确认处于静默的识别封口放行；VAD 静默事件启动 `tts_hold_fallback_ms`（待播 TTS 硬释放时限，毫秒，默认 2000）作为独立兜底。兜底前用户恢复说话会取消本轮计时，下一次静默重新计时；`TTS_RELEASED`（待播语音放行事件）的 `reason`（原因）沿用 `smart_turn`（SmartTurn 判定结束）、`hard_silence`（硬静音封口）、`vad_end`（VAD 直接封口）或 `vad_silence_timeout`（VAD 静默计时到期）。待播队列的独立兜底时限不改变识别封口和 ASR（自动语音识别）流程。
- Paraformer（语音识别）离线精修由现有 VAD（语音活动检测）闭段触发，与业务最终确认分开；流式和离线各复用一个常驻实例，并使用同一实际设备。精修按原轮次、音频片段顺序回填，通过 `USER_INPUT_REFINED`（用户输入精修更新）支持同轮多次修订。emotion2vec+ base（基础版情绪模型）每 400 毫秒尝试更新单个情绪背景标签；YAMNet（声学事件模型）每秒更新独立待消费信箱。两类背景均通过请求尾部提供，不再由旧模型精修事件捆绑。完整规则见[音频增强说明](../guides/audio-enhancements.md)。
- Paraformer（流式语音识别模型）按 `chunk_size`（流式分块尺寸）聚合音频，默认中心块为 600ms。结束消息必须让已开始推理的轮次执行 `is_final=True`（最终刷新）：即使完整分块已消费、剩余 PCM（脉冲编码音频）为空，也要刷新缓存尾字后再释放轮次资源；不重送已处理音频。纯空轮次和已清理轮次的重复结束包不启动模型推理。
- 空的最终转写以 `empty_input`（空输入状态）结算并保留诊断记录，不提交 `USER_INPUT_FINALIZED`（用户输入定稿事件）；智能体入口再次拦截空定稿和空精修。迟到精修要求该轮已有定稿输入。排查 LLM（大语言模型）调用时按事件来源关联，不能把同轮编号下的非空分句或旁路事件请求归因为空转写。

#### 组件就绪与恢复

- 能力状态分三档：就绪（`READY`、`RUNNING`、`STREAMING`、`CONNECTED`）、加载中（`STARTING`、`LOADING`、`WAITING`、`CONNECTING`、`RETRYING`）与失败（`ERROR`、`OFFLINE`）。加载中是瞬态，任何入口都不得把它写成故障。
- `core_available`（核心能力可用）是布尔结果，`core_phase`（核心能力阶段）另行表达 `ready`／`starting`／`failed`；运行期出现的加载中不把整体 `state` 写成 `failed`，全屏启动画面只属于尚未完成启动和正在退出两种情形。
- 一次健康检查异常不构成故障：宿主按连续次数（默认 3）与持续时间（默认 6 秒）判定，成功即清零；次要状态查询失败不得升级为核心能力失败。
- 恢复的最小单位是能力（`audio`、`asr`、`llm`、`tts`、`kws`、`speaker`），不是进程。语音服务进程存活时只重建该能力；只有进程退出或能力级恢复失败才重建整个语音服务。
- 能力级恢复不替换播放器实例，也不中断其他能力；服务级与能力级重试共用宿主 `operation_lock`，同一目标恢复期间拒绝重复请求。
- 门禁能力（`audio`、`asr`、`llm`、`tts`，以及启用中的 `kws`）未就绪时拦截主监听；其中加载中只呈现“启动中”并记住用户意图，就绪后自动开始，用户主动停止会撤销该意图。

字段契约与恢复行为见[能力就绪与能力级恢复](capability-readiness-and-recovery.md)。

### 语音事务

语音文本有两个边界：

- `received`（已接收文本）：模型返回的完整文本；
- `sent`（已提交文本）：已经交给 TTS provider（语音合成供应商）的前缀。

`sent`（语音合成已接受）前缀不可撤回，其后的内容仍可修改。默认 `tts.scheduling=sentence_window`（短句窗口调度）：本地按朗读标点分段，提交前依次合并至 `tts.sentence_min_effective_chars`（锁定文本块最少有效字符，默认 10），中文、字母和数字计数，标点、空白与符号不计；生成结束时不足下限的尾块也正常提交。首段没有标点时约 400 毫秒释放分段缓冲，但提交仍遵守有效字符下限。播放器距离当前块边界约 3000 毫秒时最多预取一个下一块。LLM（大语言模型）可见的不可修改前缀以实际提交的合并块为边界，其后文本留在本地，允许同轮改写 `revisable_tail`（可改尾巴）。

有效模型请求先通过 `SpeechInferenceBoundary`（推理语音边界）结算正在发送的文本。剩余已返回音频不足 3 秒且窗口允许时，可以补交旧事务的一个本地文本块；随后冻结提交边界，再生成请求上下文。冻结持续到结果应用完成，音频接收和播放继续，未提交文本等待释放后恢复调度。补交只推进已有文本的提交，不赋予模型追加或替换权限。准备上限、两块窗口、取消与重试的完整规则见 [TTS 运行模式](../guides/tts-runtime.md#模型推理期间的提交边界)。

模型只看到 `committed_prefix`（已提交前缀）、`current_clause`（当前锁定块）、`prefetched_clause`（预取锁定块）和 `revisable_tail`（可改尾巴）四段，不直接看到 PCM（原始音频）、provider session（供应商会话）、播放时间或内部 ID（标识）：

```text
committed_prefix + current_clause + prefetched_clause + revisable_tail
```

`continuation_mode`（尾巴修订权限）为：

- `rewrite_tail`（允许尾巴修订）：允许改写尚未发送的完整尾巴，全部文本锁定、尾巴为空时也可续写；模型用 `state=revision`（尾巴修订状态）只输出新尾巴，本地把锁定前缀与新尾巴拼成完整文本；
- `none`（禁止尾巴修订）：禁止修订当前尾巴；上一轮内容也不能作为本轮修订目标。

`speak.state`（语音决策状态）为 `speak`（新播报）、`revision`（尾巴修订）、`cancel`（取消）、`wait`（等待）：

- `speak`（新播报）：`text`（播报文本）是新的完整播报，仅没有有效语音所有者时可新建事务；有效事务排队或播放时拒绝其他新播报请求，不追加、不替换、不延迟重放。已撤销事务的设备尾音和结算只保留资源所有权，不阻止后继事务受理；
- `revision`（尾巴修订）：`text`（新尾巴文本）承载完整的新尾巴，仅在 `rewrite_tail`（允许尾巴修订）可用；本地负责拼接，请求快照的事务、文本版本和提交边界必须仍匹配，失效则拒绝；
- `cancel`（取消）：`text`（替换文本）为空表示立即停止；非空表示停止并替换，替换文本直接播给用户；
- `wait`（等待）：不改变语音队列。

完整响应与流式响应共用唯一的新播报入口；已受理的同一请求可继续向自己的事务写入文本，输出层在异步准备后再次确认空闲。尾巴修订要求原播报的模型文本生成结束且本地原始文本全部分段入队，发送中关闭修订窗口；应用时再次确认 `speech_id`（事务标识）、`output_generation`（输出代数）、`sent_chars`（已提交字符数）、`text`（原计划文本）和 `text_revision`（修订版本）仍匹配请求快照。成功修订通过 `speech.tail_rewritten`（尾巴修订事件）同步该事务的完整权威文本与版本，前端直接替换展示文本。

尾巴修订覆盖全部文本锁定后的续写时刻，且在设备实际播放完成后的 1 秒内继续开放，状态为 `continuation`（续写窗口）。窗口内有效推理的权限保留到本次请求退出，不能被截止后的新请求借用。旧发送管线关闭后，已受理的新尾巴由 `SpeechContinuationMixin`（回应续写窗口）暂存，旧播放与结算完成后立即交给后继播放段；该段只合成新尾巴，独立记录实际送达并沿用原后端与音色。窗口不延迟接播，用户换轮不撤销当前事务的修订资格；明确取消、会话失效和输出代次变化仍撤销资格。截图、后台回传与后续讲话共用同一事务边界，不以输入轮次决定可写权限。具体生命周期见 [TTS 运行模式](../guides/tts-runtime.md#模型推理期间的提交边界)。

队列为空时，`runtime.speak.delivery.heard_text` 是最近一次确认听到的前沿；被打断的投递会标记为不可续写（`delivered_resumable=false`），只允许作为"已听过前缀"的重复基线。

停止与替换分为同步受理和异步终态：`PcmPlayer.request_stop_and_snapshot`、`request_replacement` 同步撤销原播放键的后续输入并返回终态 Task（异步结果），业务入口不先等待票据或设备回复。普通插话沿用设备端 120 毫秒淡出；替换沿用原包络和 600 毫秒上限，并在后继 TTS（语音合成）准备之前登记预分配的新播放键。供应商关闭、诊断及台账归档独立收尾；观察超时或未知只保留未知，不自动重发物理停止。明确重置、撤权或硬停请求仍按固定原键执行，不操作后继所有者。

确认插话打断时，输出所有者立即冻结当时的完整交付事实，经既有 `speech.completed`（播报结算事件）和台账入口提交一次。120 毫秒淡出只是已撤销旧源的装饰收尾，不改变中断位置、不产生第二次业务结算，也不阻塞后继输入、模型或 TTS（语音合成）。供应商会话由原句柄独立清理；MiniMax 在撤销时解除旧连接的复用引用，后继可直接使用新的预热连接。上下文沿用既有交付事实和历史，不再提供 `speech.pending_deliveries` 列表。后继事务受理时固定自己的已交付前缀，旧物理回执不能回写历史或恢复续写。模型字段范围见[上下文缓存契约](llm-context-cache-contract.md)。

设备停止观察超时后，原媒体 Future（回执结果）仍可接纳原命令真实事实。对已经按打断边界结算的语音，迟到回执只退休原设备操作，不更新业务交付、HISTORY（语义历史）或界面业务终态。其他仍需设备确认的输出，继续复用 `speech.completed` 的 `late_delivery`（原事务迟到结算）标记，按原身份和发生时间追加一次；不再次结算用户输入，不触发静默锚点、调研或模型派发。关联退休、会话关闭或崩溃后的无事实状态保持未知。

上述非打断的迟到结算同时刷新同身份的近期 `runtime.outputs`（界面输出缓存），保留原发生时间与身份。明确重置、撤权或退出仍可对有界近期表中未确认的旧播放键硬停，并复用原回执观察者；远端键只进入原媒体所有者，原连接已退休或不可用时保持未知，不按当前设备、流或本机播放器伪造成功。

### Shadow 平面

- 每个 session 只有一个 `ShadowRuntime`、一个活动 runner 和一份私有 committed trace。
- Shadow（后台执行环节）读取 `ShadowContextProjector`（后台上下文投影器）的权威语义帧；原生文件与网络工具为 `READ_ONLY`（只读），DSH（后台执行宿主）按执行环境实际权限处理用户操作、查询和定时请求，根执行环节另可在明确授权时请求提前静默。
- `progress`（影子进度）更新产品投影，并把实质变化按当前 `activation_id`（激活标识）和
  `source`（来源：`agent` 根代理、`observer` 活动观察）合并进入二等信箱；各有效来源只保留最新状态。
  相同正文及仅格式空白变化不反复登记。DSH 的思考、工具与输出复用已校验活动回调，与计划／进度合计保留最多五槽当前快照，按生产者预算作本地裁剪，不再经独立总结模型。每次请求从内存读取 `shadow.activity_observation`（当前后台观察），不进入主语音历史或历史摘要；信箱只通知变化，消费不删除快照，无新变化不反复触发模型。
  原生后端的状态观察器与根 Agent 信息共用 `latest_shadow_information`（最新影子信息）单槽，严格按到达顺序覆盖。请求冻结时将最新快照
  放入 `shadow.information`（请求尾部影子信息），然后按 `version`（本地版本）比较清除；新版本保留给下一次请求。
  `information`（影子信息）保持普通事件优先级，不登记为二等进度；同一激活中相同正文只从一个入口评估。
  `input_required`（需要用户输入）、`result`（最终结果）、`failed`（失败）进入语义历史，
  `no_action`（无需动作）只结束激活。终态和激活替换清理旧进度。
- 新上下文到达时，运行中的 provider 和已开始的只读工具不被强行打断；尚未开始的旧工具必须标记为 `not_executed`，旧 final 不得发布。
- `session.stop` 保留 Shadow；`session.reset` 清理 Shadow trace、状态、临时请求和 context epoch；runtime close 关闭 provider、工具和共享 HTTP client。

### 输入所有权

KWS 和 ASR 不能同时消费同一条活动 PCM：

```text
none → kws standby → asr active → kws standby → none
```

- KWS 命中不创建用户 turn，只触发唤醒确认。
- ASR active 时 KWS worker 保留但不接收 PCM。
- ASR→KWS 的交接只由静默窗口（`final_silence_ms`（最终静默时长），以当前会话产品设置为准）到期或受限工具提前请求后的
  `final_silence` 系统检查触发；语音结算、播放结束和 LLM 输出都不改变输入所有权。
  模型主动发声触发的 KWS→ASR 轮换同样要挂这套窗口（`AgentEpisodeRuntime.arm_silence_window`）。
- 静默窗口内，来源开放的通用二等信箱接收后台进度、声学观察和倾听标记；会话账本持有唯一存储，普通事件请求会带出其冻结条目，
  否则系统从静默窗口起点每 4 秒检查一次，只有信箱非空且用户未讲话、模型空闲时才请求模型。
  检查复用唯一的 400 毫秒心跳和单请求执行路径；忙碌、讲话、重试退避时保留信箱，等下一个有效检查点。
  普通事件优先；同一检查点同时满足二等和最终静默条件时，最终检查优先。暂停后只评估当前状态，不补发历史检查。
  普通请求和二等请求均在上下文冻结及审计成功后确认对应版本；构建失败保留状态，旧版本确认不能清除新版本。
  二等评估及其恢复、重试都明确没有新用户输入，可选择 `wait`（保持等待），
  可为值得传达的新内容或在输出空闲时自然衔接话题选择 `speak`（发声）；用户重新讲话或本次涉及的条目作用域失效后，旧评估未播语音失效。
  二等检查不重置静默起点、最终期限或输入所有权。最终检查结算后清理期间到达的待评估进度，并沿用原交接规则。
  TTS（语音合成）、语音活动和交付结算继续更新本地状态与会话历史，本身不触发二等请求。
- 声学事件适配层保留连续观察合并，接入账本通用信箱及上述同一四秒检查与版本消费路径，不要求 ASR（语音识别）产生文本，也不依赖影子代理启用。已激活监听且静默窗口已启动时，单独的未消费声音观察就可以在有效检查点发起二等评估；事件入箱不重置计时或静默期限。情绪标签仅供同步读取，不登记为二等事件，不单独触发推理。
- 主模型可选调用 `continue_listening`（继续倾听），参数 `count`（新增注入次数）为整数1/2/3。尚未注入余额最多4，另有最多一条待消费标记；首次立即投递，后续成功消费清空信箱后补投并扣数。模型从 `runtime.listening_request`（冻结的倾听状态）读取 `remaining`（余额）及 `pending`（是否已投递）；普通请求可提前消费，最终静默与停止输入清理计划，不延长监听期限。
- KWS 初始化或重新接管失败时 fail-closed，不得在没有受保护状态的情况下放开输入。
- 声纹注册/测试必须与实时采集互斥，不能重置正在工作的共享音频处理器。

## Session 生命周期

| 操作 | 作用 |
| --- | --- |
| `session.start` | 用户手动开始语音会话时直接启动 ASR（自动语音识别）。从停止状态恢复时，先沿用调度器的延后代次使旧静默检查失效，ASR 启动成功后建立新的静默窗口；失败或取消后旧期限不复活，重复开始不延长期限。静默最终检查完成后仍可交回 KWS（关键词唤醒）待机。 |
| `session.stop`（停止输入会话） | 停止新的语音输入，释放输入作用域并清理影子二等进度；停止期间影子进度只更新界面。声学分析暂停、打断持续观察但保留未消费声学信箱，恢复后沿用原检查规则。已派发的 LLM（大语言模型）、TTS（语音合成）和 Shadow（影子代理）工作按既有规则结算。 |
| `session.reset` | 取消当前输入和 Shadow 工作，清空临时状态，轮换 conversation/context epoch，关闭当前 TTS 事务并建立可复用的下一轮状态。 |
| runtime close | 关闭采集、ASR、KWS、LLM、Shadow、TTS、播放器、后台任务和共享网络资源。 |

初始化和关闭必须幂等。初始化中任一资源创建失败时，已经创建的资源也必须立即释放，不能依赖 controller 是否成功创建。

## 上下文边界

主模型和 Shadow 共享同一个 `SessionLedger`，但使用不同投影：

- 主模型：稳定 instructions、追加 HISTORY、请求末尾 REQUEST_TAIL。
- Shadow：用户输入/refinement、实际传达的 assistant 文本、有效外部事件和有语义打断；排除播放器机械状态、未播放草稿和自己的进度文本。

具体字段准入和缓存前缀要求以[LLM 上下文缓存契约](llm-context-cache-contract.md)为准，不在本文复制字段表。`audio_cues`（情绪与声学事件线索）属于精修更新的临时 `REQUEST_TAIL`（请求尾部），其准入和筛选规则见[上下文与工具规范](context-and-tools.md)。

## Product UI 边界

- `/` 是真实 Product UI，使用 Product API 和 Voice Server WebSocket。
- 语音事件回放位于桌面样例工具，仅投影固定事件数据；产品入口不再用查询参数绕过宿主管理。
- `/ui-demo.html` 是 legacy 视觉原型，不属于真实运行时。
- 页面只渲染服务端 conversation `seq` 和 `conversation_id + turn_id/speech_id`，不自行推断服务端顺序。
- 会话气泡使用稳定 `key`（组件复用标识）：用户 `turn_id`（用户轮次标识）与助手 `conversation_id + speech_id`（会话及播报事务标识）在流式、播放、结算和正式记录阶段保持一致。用户 `partial`（识别中的临时文本）进入同一用户气泡，最终正文接管原气泡，避免完成时重复挂载或刷新；`progressive-text.ts`（渐进文本呈现逻辑）在原位平滑追加或修订识别结果。
- 会话自动滚动只观察消息 `key`（组件复用标识）和 `text`（显示正文）的变化，并用 `requestAnimationFrame`（浏览器动画帧）合并同帧更新；`ResizeObserver`（尺寸变化观察器）观察消息内容尺寸。用户离开底部后暂停跟随，状态结算或播放状态变化不触发额外会话滚动。以上仅是前端呈现规则，不改变服务端协议或业务状态。
- 产品展示层仅隐藏 `kind=user_turn`（用户消息类型）、`status=empty_input`（空输入状态）且 `text`（文本）为空或仅含空白字符的气泡。实时消息和离线快照使用相同规则；权威记录、`seq`（服务端顺序号）及诊断保持完整。非空短回答、助手消息、系统消息和其他状态记录不受此规则影响。
- Shadow 摘要和运行轨迹只消费服务端的 `shadow.product` 权威快照与 `shadow.activity` 增量；
  增量按 `run_seq + item_id` 合并，重连先应用快照再应用 WebSocket `seq` 有序增量。前端不得
  从 status 文本推断任务终态，也不得把 status observer 摘要伪装成 `result`。
- 工作台“运行轨迹”以可展开列表展示根代理及所属子代理思考、工具参数和结果、后台作业进度与输出，以及待决权限请求；同一活动标识合并增量，权限结果回到原始请求。界面最多保留 96 项、单项正文最多 12,000 字符，并始终保留待决权限请求。绑定、迟到事件拒收、授权和重连规则见[桥接实时活动协议](bridge-2.0-protocol.md)与[WebSocket（双向通信）协议](websocket-protocol.md#shadow-产品事件)。

## 主要代码归属

| 能力 | 主要位置 |
| --- | --- |
| session、HTTP、WebSocket、产品设置 | `voice_terminal/server/websocket.py`、`voice_terminal/server/http_api.py`、`voice_terminal/server/speaker_runtime.py`、`voice_terminal/server/product.py` |
| 主 Agent 与调度 | `voice_terminal/agent/episode.py`、`voice_terminal/agent/scheduler.py`、`voice_terminal/agent/context_builder.py`、`voice_terminal/agent/decision_application.py`、`voice_terminal/agent/streamed_speech.py`、`voice_terminal/controller/episode_controller.py` |
| TTS（语音合成）、播放和 delivery（交付结算） | `voice_terminal/controller/episode_output.py`、`voice_terminal/controller/speech_frontier.py`、`voice_terminal/controller/speech_pipeline.py`、`voice_terminal/controller/speech_admission.py`、`voice_terminal/controller/speech_inference.py`、`voice_terminal/providers/` |
| 会话账本和上下文 | `voice_terminal/session/ledger.py`、`voice_terminal/session/context.py` |
| Shadow 合约、上下文、工具和 provider | `voice_terminal/shadow_agent/` |
| Product UI 与适配器 | `apps/frontend/src/product/` |
| 只读回放 fixture | `apps/frontend/src/ui-demo/`（桌面样例与固定回放夹具） |

## 变更要求

修改跨模块能力时，先明确唯一 owner，再补行为测试和协议文档。不得通过复制旧实现、增加第二个调度循环或让前端猜测后端状态来修复边界问题。

文件超过约 800 行或方法超过约 150 行时，审查是否混合了可独立描述的职责；行数是审查提醒，不是强制拆分条件。迁移代码时保留既有导入入口，逐批对照事件、模型上下文和语音交付行为。

`_step`（单次决策执行方法）与 `_play_stream`（流式播放方法）仍较长，但剩余流程分别属于一次模型请求和一次语音事务，且共享严格排序的可变状态。只有具体改动证明职责混合、逻辑重复或边界难以验证时，才针对该职责迁移；迁移时须保留事件顺序、取消结果及已发送／已听到边界。

当前职责与重复实现核对：

| 区域 | 状态归属与复用边界 |
| --- | --- |
| 主决策 | `AgentEpisodeRuntime` 仍是唯一调度和请求 owner；`scheduler.py` 保存确定性计时状态，`context_builder.py` 构造并校验模型上下文，`decision_application.py` 应用已校验的最终决策，`streamed_speech.py` 只处理一次请求内的语音准入。`prompts.py` 和 `runtime_events.py` 分别保存提示文本与时钟／恢复信号。 |
| 会话与接口 | `SessionRuntime` 负责资源生命周期；`speaker_runtime.py` 实现声纹工作进程、注册与评分操作，仍使用会话运行时的唯一状态；`http_api.py` 注册 HTTP 和 WebSocket 路由，并通过旧导入入口公开 `create_app`。 |
| 输入与语音 | `RealtimeController` 管输入设备与识别，`input_ownership.py` 实现 KWS／ASR 所有权和恢复路径；`EpisodeController` 的同名方法是特定 episode 的覆盖钩子，不按名称合并。`EpisodeSpeechOutput` 管事务，`speech_frontier.py` 投影已传达与可改写前沿，`SpeechPipeline` 管在线语音流和播放器边界；`speech_admission.py` 管尚未提交的可撤回文本，`stream_buffer.py` 管模型文本的本地刷新时限。 |
| Shadow | `ShadowRuntime` 是单一运行实例；`projection.py` 共享只读上下文与状态观察投影，`tool_loop.py` 实现工具调用、结果入账与事件发布，供原生 Shadow 和 DSH 桥接使用。 |
| 前端 | `voiceTerminalProjection.ts` 负责服务端消息解析和快照投影，`normalization.ts` 负责产品设置与模型列表归一化；两处重复的 `isRecord`（对象类型收窄函数）已统一到 `record.ts`。语音与 Shadow 的上下文投影语义不同，不能合并。 |
| DSH | `protocol.ts` 负责桥接协议校验、鉴权和响应；`index.ts` 继续负责会话绑定、观察者和工具注册。 |
| 本地 TTS（语音合成） | MiniMax 在线客户端与 AnifLive 本地客户端并存；`tts.backend`（语音后端）标识在线或本地路径，`local_model`（本地模型）和精确修订标识当前已登记模型。`tts/router.py`（语音路由）在本地后端下绑定 AnifLive 客户端，并在租约清零后释放；`tts/voices.py`（音色库）按模型维护音色和情绪参考。AnifLive 推理运行于隔离受管进程；旧 VoxCPM/audio.cpp 路径仅用于兼容迁移，不作为当前运行后端。 |
