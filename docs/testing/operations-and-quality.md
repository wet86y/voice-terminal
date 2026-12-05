# 测试、启动与现场验收入口

本文集中维护自动化测试入口、人工验收步骤和验证边界。架构与协议约束见[架构目录](../architecture/architecture.md)，安装及交付身份见[交付状态查询](../releases/current-release.md)。结果及问题记录按[文档写入与保留](../development/documentation.md#写入与保留)维护。
新验证的现场、报告与保留规则遵循[开发资产治理](../development/asset-governance.md)。后端、更新交接和音色设计验证已接入受管任务；成功回收现场，正常失败有限保留，未知中断不自动删除。涉及资产收录或提交资产时使用 `npm run assets:check`（暂存资产检查），容量维护时使用 `npm run assets:audit`（只读预算审计）；普通文档或界面修订不以资产审计为前置步骤。

## 按改动选择验证范围

先根据差异识别受影响的行为、直接调用方及共享契约，再选择能证明这些边界的最小充分检查。下表给出起点；后续区域与专项列表是候选入口，不要求整行、整节或全仓执行。纯文档及低风险、可逆的文案和样式调整，不为形式完整新增测试或测试夹具。

| 改动范围 | 默认验证 | 扩大范围的条件 |
| --- | --- | --- |
| 仅文档、注释与链接 | 文档内链、标题锚点及 `git diff --check`；核对修改的命令与实现 | 改到可执行配置、生成输入或运行时提示词时，按对应行为验证 |
| 单页文案、局部样式与布局 | 在受影响页面检查实际渲染、长内容及窄窗口；行为有变化时运行对应组件测试 | 改到共享样式、弹窗或设计变量时覆盖其代表性使用处；不因此执行后端全量 |
| 前端组件、状态与交互 | 对应组件和直接调用方测试；修改 Vue 或 TypeScript 逻辑时做前端类型检查 | 改到入口、导入、静态资源或打包配置时做 `frontend:build`；修改服务契约时补对应服务测试 |
| 后端业务 | 对应测试文件或用例，必要时覆盖直接调用方和异常边界 | 共享调度、会话或跨模块契约变化时扩大到相关集成测试；依赖与公共基础设施变化再评估全量 |
| 原生宿主、设备与音频 | 复用本机工具链，以 `desktop:test:native` 的 `-Filter` 选择相关测试 | 特性组合、公共原生依赖或多个入口受影响时扩大到相应原生范围与成品验收 |
| DSH（代理执行宿主）插件 | 对应插件行为与消费该契约的后端测试 | 安装、预设、加载器、依赖或宿主组合变化时执行插件组合测试及对应隔离安装检查 |
| 构建、安装、迁移与发行 | 相关流水线测试和本次交付路径；数据保护、事务恢复及包一致性按对应规范核对 | 正式发行、依赖整体升级或广泛共享契约变化时，执行覆盖受影响模块的集成或全量回归 |

相关检查通过且没有新的改动、失败或未解决风险时停止验证。不要为了增加测试数量反复执行同一范围。遇到无关的既有失败，记录证据与影响；只有出现共享原因或受影响边界不明时才继续扩大。报告说明已执行、未执行或受环境阻断的范围，不能把定向通过写成全量通过。

主语音的等待与性能修订还遵循[实时链路开发手册](../development/realtime-voice.md)：按实际影响选择输入启动、KWS切换、慢生产者、快照归属及本机／局域网用例，避免新增验证步骤占住实时业务。测量分别记录检查点等待、装配、实际供应商调用和后台结算；普通模式与代理调试模式的数据分开，停止监听及组件启动区间注明。少量满足目标的样本不作为全负载时限保证，源码回归也不代替相应成品验收。无法绕开的主链阻塞需在实施前确认，不能用事后通过测试代替用户确认。

## 命令范围与定向示例

在仓库根目录执行。日常后端、前端与 DSH 业务测试直接加载当前工作区源码，不要求先构建桌面、发布前端或插件安装包。TypeScript / Vue 使用已有执行器按需转换；锁定宿主与第三方依赖复用现有环境。后端参数透传给 pytest（测试执行器），成功后自动回收临时夹具。以下示例分别对应不同改动，按需选择：

```powershell
# 后端：选择相关文件，还可用 -k 或用例节点进一步筛选。
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_product_api.py
# 前端：-- 后的路径相对 apps/frontend，只运行指定 Vitest 测试。
npm run test --workspace @voice-terminal/frontend -- src/interface/UiDialog.test.ts
# DSH：默认执行插件源码，-- 后可传文件和 Node 用例筛选参数。
npm --prefix integrations/dsh/voice-terminal test -- test/bridge/session-settings.test.mjs
# 原生：选择包、库及名称；复用正式特性与现有增量缓存。
npm run desktop:test:native -- -Package voice-desktop-common -Lib -Filter device_config
```

真实弹窗布局检查 `npm run frontend:check-layout` 同样从正式组件源码按需加载，不生成夹具发布包。Rust 源码测试仍需按变更增量编译测试目标；原生行为、真实插件安装包、加载器组合及发布内容的验收按实际影响单独选择，不能用源码用例通过替代。`npm run dev` 使用源码前端和 Python，但真实 DSH 宿主仍消费已有插件包；修改 DSH TypeScript 后，不能仅凭启动开发模式就认定新插件代码已生效。

局部布局可使用 `npm run frontend:check-layout -- --scene=history --viewport=390x600 --screenshots=failures`；`--list` 列出现有场景，场景与视口均可重复选择。默认保留全部布局及截图；定向结果明确记录范围，不能当作全部页面通过。原有动画等待与布局断言保留，报告分别记录检查、收尾及包含收尾的总耗时。

主流式快速模式的组件页布局使用 `npm run frontend:check-layout -- --scene=components --viewport=1200x900 --viewport=390x600`，复用正式控件及内存中的样例设置，检查开关状态、说明和窄屏折行，不连接真实模型或修改产品设置。并行验收已有浏览器占用时，可通过 `VOICE_TERMINAL_LAYOUT_PROFILE`（本轮独立渲染缓存目录）指定另一任务目录；只回收本轮已结束的隔离缓存，保留截图及报告。

仅修改观察核心的代表帧选择、拼图内容或冻结租约时，可先运行 `node --test modules/screen-observation/core.test.mjs`。它直接加载 JavaScript 源码，不启动浏览器或原生宿主；采集、宿主适配及真实像素变化再选择相应专项。

窗口持续观察的无新帧、单帧封定和错误恢复，按 `observation_client::tests`、`screen_observation::core::tests` 与 `window_graphics_capture::tests` 筛选原生回归；状态接收侧使用 `tests/test_observation_coordinator.py`。覆盖静止期间保留会话、不重复材料、候选按原采集时间封定、恢复后清除错误及保留真实缺口。模拟采样时间跳跃不代表已执行同等时长的真实浏览器观察。

截图与观察四角动效使用 `capture_indicator`（动画、亚像素运动、非等待投递和撤销生命周期）及 `observation_client::tests`（观察回归）筛选。需要实屏验收时，在 Windows 交互桌面分别执行下列入口。实屏用例临时创建夹具窗口并读取像素，验收角线的鼠标穿透、遮挡、缩放、截屏排除和回收行为。

```powershell
npm run desktop:test:native -- -Filter capture_corners_real_backends -Ignored
npm run desktop:test:native -- -Filter capture_indicator_product_routes -Ignored
```

`capture_corners_real_backends` 对照 GDI、DXGI 和 WGC 成图。`capture_indicator_product_routes` 覆盖本机短截图进程返回后继续播放、观察中截图复用四角、静态窗口超过两秒仍运行且无取帧超时错误、窗口及选区跟随、暂停恢复、停止和连接代次结束。真实浏览器长时间静止及切换标签页需在原场景复测；局域网成品验收还需在实际客户端触发采集，确认角线显示在目标设备，并检查网络延迟期间命令与动效各自推进。

| 命令 | 实际范围 |
| --- | --- |
| `npm test` | 全部前端 Vitest 与开发入口、代理调用及测试反馈 Node 用例；不自动启动 Edge 或构建发布包。单页仍使用文件参数。 |
| `npm run test:node` | 上述 Node 范围，默认简要输出，完整日志保存在 `.local/cache/reports/node-tests-latest.json`。 |
| `npm run test:dsh-entry` | 源码加载器、独立报告与观察专项入口的实际回归，需要现有锁定 DSH 开发环境；单独选择，不作为普通前端或 Node 回归的前置。 |
| `npm run test:all` | 保留原前端组合：`npm test` 加完整真实浏览器布局；不代表后端、DSH 或原生全仓通过。 |
| `npm run typecheck` | 前端类型检查。`frontend:build` 已包含同一检查，无需紧接着重复运行。 |
| `npm run frontend:build` | 前端类型检查及 Vite（前端打包器）构建，不构建原生宿主。 |
| `npm run build` / `npm run desktop:build` | 桌面产品构建，包含按输入状态复用或构建前端与原生产物；不作为普通 UI 修订的默认验证。 |
| `scripts/test-backend.py -q` | 未指定文件或用例时执行后端全量；优先指定文件/节点，单独 `-k` 仍需要全仓收集。默认终端摘要，完整输出、失败及耗时一起保存。 |
| `npm run desktop:test:native` | 缺省保留工作区及正式音频、SSH 特性；`-Package` 选包，`-Lib` 或 `-Example` 选目标，`-Filter` 选名称，`-NoRun` 只编译。不跳过 Cargo 的当前源码判定。 |
| `npm --prefix integrations/dsh/voice-terminal test` / `run test:source` | 直接加载插件 `src` 的行为与观察测试，复用现有依赖，不构建插件、浏览器或桌面；可传具体文件及 `--test-name-pattern=...`。默认摘要，`--full-output` 显示过程。不包含读取/安装功能包的加载器及唤醒任务共存验收。 |
| `npm --prefix integrations/dsh/voice-terminal run test:package` | 原完整入口：插件测试包构建、类型与依赖检查及全部插件组合测试。用于安装包、预设、加载器或宿主组合受影响的修订。 |

更新或验收正式程序包时，固定文件校验使用 `.local/Verify-Package.ps1`（正式包逐文件校验）。自动化检查不替代麦克风、真实供应商或干净设备验收；仅在相应行为或交付范围受影响时安排这些现场检查。

屏幕抓取与多模态用例需要 Pillow（Python 图片处理库）。项目运行依赖见 `apps/server/requirements.txt`（服务依赖清单），具体版本以运行锁为准；优先使用项目私有解释器及已有测试工具，避免为验证复制环境或无关安装依赖。

### 结果反馈与复查

后端默认结果为 `.local/cache/reports/backend-suite-latest.json`，DSH 源码结果为 `.local/cache/reports/dsh-source-latest.json`。每份结果包含本轮标识、选择范围、计数、失败、耗时及完整输出；结果与日志合在一个文件原子发布，避免并行写入时摘要与日志错配。固定摘要覆盖更新，不积累成功现场。报告写入失败提示并保留已有证据，不把已通过的业务断言改判失败。

后端 `--full-output` 同时显示原始输出，`--report-file <工作区内JSON路径>` 为并行任务选择独立报告，缺少路径会在启动测试前退出。终端显示最多三条有界失败原因，结果保留阶段、文件及行号；慢节点拆分 setup（准备）、call（执行）、teardown（收尾）耗时，避免将夹具关闭误归为业务计算。`--rerun-failed` 只复查该报告的失败节点；若上一轮收集失败，先显示对应文件和原因，再由调用者显式选择文件复跑。无失败时不启动、不回落全量；失败复查不能当作原范围完整通过。pytest 缓存、数据库和事件循环仍每轮隔离。

DSH 并行任务可用 `VOICE_TEST_REPORT` 指定各自结果文件，建议使用绝对路径；显式 `--test-reporter=...` 可使用 Node 原生报告方式，此时不生成默认摘要。`node scripts/test-dsh-observation.mjs` 复用同一源码执行器，默认仅选择四个观察测试文件，宿主依赖与普通源码测试都使用锁定的已安装包；该专项不构建插件或宿主。

`scripts/test-native-observation.ps1` 默认仅执行常规原生及运行时契约；`-Reference`、`-Stress`、`-LegacyCapture` 和 `-RealCapture` 分别选择 JavaScript 对照、压力、旧采集和实屏。`-Ffmpeg` 也会显式选择旧采集；压力不再随普通契约默认执行。测试沿现有正式 Cargo 源配置和唯一目标缓存运行，所选范围写入本轮报告。

`npm --prefix integrations/dsh/voice-terminal run test:computer:local -- --scenario table` 可选择真实本机夹具场景，`--list` 列出稳定编号；`--benchmark` 显式执行七轮取帧采样。默认完整功能范围仍保留全部工具覆盖断言，定向范围只报告实际执行项。插件直接加载源码，原生夹具仍由 Cargo 按变更构建；准备、模块加载、夹具启动与业务耗时分别记录，不将构建时间算成业务延迟。

### 模拟恢复与固定夹具

付费模拟先用少量能区分候选的反例，再按实际问题扩大场景与重复次数。能从已保存输出重新判断的格式或语义问题先离线重判；新输入或新模型仍需相应实测。格式、业务状态、模型语义和实际设备结果分别记录，不能用格式通过替代语义通过。

`scripts/simulation_results.py` 提供测试驱动可复用的请求身份、完成结果恢复和离线重判，不调用模型。身份包含准备发送的无凭据正文、Schema、模型选项及驱动版本；端点默认识别明确的 API 版本键及凭据键，其他查询参数由测试驱动显式声明为非秘密行为参数或凭据。未分类参数在本地计划装配阶段报错，避免不同路由误复用；不记录凭据或未知查询值，也不为分类增加模型请求。同一用例名不足以复用，失败与部分输出不计为完成。请求结果先保存，再关闭连接；关闭失败另记清理诊断并仍报告异常，已完成响应不会因此变为待请求。

重判保留原始响应与原预期，另存当前预期、预期版本及判定版本；缺少源记录时报告未能执行。历史无身份结果只能显式离线评估，不自动升级为可恢复请求。本机日志场景仍需要人工语义判断，当前 `--reassess` 明确输出格式检查结果及 `semantic.status=not_evaluated`（语义未评估），不将 Schema 通过计为业务语义通过。

既有本机 `observation-prompt-systematic/run.py` 已接入上述工具，新记录写入 `identified-v1`，旧报告原位保留。它支持 `--list`、`--case`、`--arm`、`--format`、`--repeats`、`--dry-run` 与 `--reassess`；CLI 初筛默认每组合一次，先查看计划的待请求数量，少量通过不能证明稳定成功率。该脚本与历史材料留在 Git 外；跨检出所需的小型输入、场景辅助及来源说明随实际消费方维护，参见[夹具说明](../../tests/fixtures/README.md)。

## 手动隔离验收

手动验收脚本使用源码仓库同级的 `测试` 目录作为隔离根目录。DSH 手动测试仍通过 `VOICE_DSH_TEST_ROOT` 选取其中的工作区。直接构造带验收配置的原生工作区定位器时，通过 `VOICE_QUALIFICATION_ROOT` 指定隔离根目录的绝对路径。

产品 SSH 验收辅助程序在编译时读取 `VOICE_ACCEPTANCE_HOST`、`VOICE_ACCEPTANCE_USER`、`VOICE_ACCEPTANCE_FINGERPRINT` 和 `VOICE_ACCEPTANCE_CLEANUP_ROOT`。在本机 Git 忽略的配置（如 `.local/config/device-ssh-acceptance.ps1`）中登记这四项，构建 `device-product-ssh-check` 示例前加载。固定目标相关命令在缺少配置时退出；配置过的验收辅助程序含本机目标信息，仅用于获准的验收环境。

## 文档检查

仅修改 Markdown（文档标记语言）时，执行文档内链与标题锚点检查及差异格式检查：

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/check-doc-links.py
git diff --check
```

检查器读取已跟踪的 Markdown / MDX（文档标记语言）及 `docs` 下未忽略的新文档，不遍历本机资源和依赖目录。它检查行内链接、图片、HTML（网页标记）导航与 Markdown 标题，忽略代码示例和注释；引用式链接、缩进代码块和扩展语法不在当前解析范围。外部网站可用性与产品行为需按实际任务另行核实，不能从本地引用检查通过推断。

## 区域与测试入口

| 区域及中文说明 | 测试入口及中文说明 |
| --- | --- |
| 独立应用宿主、启动预算、进程树、状态接口与退出 | `tests/test_application_host.py`、`tests/test_startup_optimizations.py`、`tests/test_dsh_runtime.py`、`apps/frontend/src/product/application-host.test.ts` |
| 启动首屏、错误兜底、维护进度及窗口交接 | `apps/frontend/src/runtime/startup-fallback.test.ts`（超时、迟到挂载及错误重试）。现场按[应用生命周期](../guides/application-lifecycle.md)检查 |
| 能力就绪分档、探测去抖与能力级恢复 | `tests/test_state.py`、`tests/test_application_host.py`、`tests/test_capability_recovery.py`、`tests/test_listening_capability_gate.py`、`apps/frontend/src/product/application-host.test.ts`、`apps/frontend/src/product/ProductApp.test.ts` |
| 便携路径、旧数据导入、组件校验与安全归档 | `tests/test_portable_paths.py`、`tests/test_desktop_packaging.py` |
| 设备设置、名称、入站连接与缺组件本机管理 | `apps/frontend/src/management/DeviceSettings.test.ts`、`apps/frontend/src/product/device-display-name.test.ts`、`apps/frontend/src/product/remote-client-runtime.test.ts`；原生 `device_config`（设备配置）、`device_trust`（设备信任）、`device_management_contract`（管理契约）、`connection_control`（连接通知）测试；后端 `tests/test_product_api.py`（入站控制）及 `tests/test_startup_resource_readiness.py`（广播准入）。操作与状态定义见[设备连接指南](../guides/device-connection.md)。 |
| 设备资料与桌面执行 | [快照刷新、分页与语音心跳](../../tests/test_device_materials.py)、[配对设备资料通道](../../tests/test_device_business_channels.py)、[DSH 正式工具注册与窗口引用](../../integrations/dsh/voice-terminal/test/bridge/computer-tools.test.mjs)。真实取屏和无窗口合成图的验收入口见[桌面验证指南](../guides/device-window-control.md#验证)。 |
| 构建内容复用、同包交付、安装失败与进度 | `tests/test_desktop_pipeline.py`、`scripts/test-start-desktop-build-arguments.ps1`；执行规范见[同包交付流程](../development/desktop-pipeline.md) |
| 桌面原生路径与启用组合 | `scripts/test-native.ps1`（原生测试入口），按测试名称使用 `-Filter` 筛选，复用受管工具链、特性与缓存 |
| 资源下载、复制、摘要与首次安装启动 | `apps/frontend/src/management/ManagementApp.test.ts`（管理页状态回归）；原生资源与宿主测试按实际修改选择。隔离下载验收的 `qualification`（隔离验收特性）及构建组合见[同包交付流程](../development/desktop-pipeline.md) |
| ASR（自动语音识别）分块、连续来源与最终刷新 | `tests/test_asr_worker.py`、`tests/test_asr_worker_protocol.py`、`tests/test_asr_continuous_worker.py`、`tests/test_continuous_input.py` |
| 独立采集、远端媒体与输入连续性 | `tests/test_audio_input_process.py`、`tests/test_remote_media_process.py`、`tests/test_realtime_input_concurrency.py`；按影响补原设备媒体、声纹、程序音及 KWS 用例 |
| 屏幕抓取、图片预处理与多模态上下文 | `tests/test_screen_capture.py`、`tests/test_multimodal_context.py`；需要 Pillow（Python 图片处理库），已列入 `apps/server/requirements.txt`（服务依赖清单）并固定在运行锁中 |
| Bridge 2.0（第二版桥接协议）、二等信箱与 DSH（代理执行宿主）事件 | `tests/test_dsh_bridge.py`、`tests/test_bridge_v2_information.py`、`tests/test_secondary_mailbox.py`、`tests/test_scheduler_staircase.py`、`tests/test_durable_shadow_mailbox.py` |
| 后台代理、上下文与台账 | `tests/test_shadow_agent.py`、`tests/test_session_ledger.py`、`tests/test_conversation_runtime.py`。真实 DSH 加载器使用 `integrations/dsh/voice-terminal/test/loader-composition.test.mjs` 验证根会话工具作业，以及根、监控和卡片按各自预算压缩。辅助模型传输使用 `tests/test_auxiliary_responses.py` |
| TTS（语音合成）、语音准入与分段发送 | `tests/test_minimax_tts.py`、`tests/test_speech_admission.py`、`tests/test_sentence_scheduling.py` |
| 声纹身份识别 | `tests/test_speaker.py`、`tests/test_speaker_backend_selection.py`、`tests/test_campplus_engine.py` |
| KWS（关键词唤醒）、输入所有权与静默窗口 | `tests/test_kws_always_on.py`、`tests/test_scheduler_staircase.py`、`tests/test_kws_wake_window.py` |
| Product UI（产品界面）与空输入展示 | `apps/frontend/src/product/useProductAdapter.test.ts`、`apps/frontend/src/conversation-log.test.ts`，按受影响组件选择；界面检查见[UI 验收与维护](../development/ui-standards.md#验收与后续维护) |
| 组件内存、进程显存与设备环境 | `tests/test_gpu_environment.py`、`tests/test_runtime_resources.py`、`tests/test_application_host.py`、`tests/test_product_api.py`、`apps/frontend/src/product/ProductApp.test.ts` |
| 唤醒任务归档删除与旧任务迁移 | `tests/test_wake_task_api.py`、`integrations/dsh/voice-terminal/test/wake-tasks/task-service.test.mjs`、`apps/frontend/src/product/ProductApp.test.ts` |
| DSH 统一插件、组件依赖与加载生命周期 | `npm --prefix integrations/dsh/voice-terminal run test:package`、`tests/test_dsh_profile.py`、`tests/test_dsh_setup_backup.py`；维护要求见[DSH 插件维护手册](../guides/dsh-plugin-maintenance.md) |
| 快速／深度模式与策略归档 | `tests/test_reasoning_modes.py`、`tests/test_reasoning_policy.py`、`apps/frontend/src/composables/useVoiceTerminal.test.ts`、`apps/frontend/src/ui-demo/UiDemoApp.test.ts` |

## DSH 插件专项回归

修改插件时，按受影响的桥接、预设、调研卡片或唤醒任务选择相关源码测试。默认入口沿用既有断言，将原测试包的模块导入解析到当前 `src`，提示与版本直接读取当前配置及包清单，不读取旧插件编译模块或执行构建；正式构建入口保持原有检查。下列命令是各子域的候选入口，不因同属插件而全部执行；涉及宿主加载或插件组合时使用完整包测试：

```powershell
npm --prefix integrations/dsh/voice-terminal test -- test/bridge/session-settings.test.mjs
npm --prefix integrations/dsh/voice-terminal run test:package
.local/runtimes/python/python.exe -B -X utf8 scripts/test-backend.py -q tests/test_dsh_profile.py tests/test_dsh_preset.py tests/test_dsh_runtime.py tests/test_dsh_setup_backup.py
.local/runtimes/python/python.exe -B -X utf8 scripts/test-backend.py -q tests/test_presearch.py tests/test_dsh_bridge.py tests/test_wake_task_api.py
```

完整包测试覆盖宿主和浏览器类型检查、组件与依赖检查、官方浏览器构建、桥接及任务回归，以及真实官方加载器的隔离组合测试。组合测试使用独占临时数据目录、随机回环端口和本地模型替身，不访问真实模型供应方，也不读写生产任务；测试产物位于 `.local/build/dsh/bundles/voice-terminal-test`（隔离测试包），正式构建不包含测试专用依赖链接。回归需验证行为边界，不能只用字符串匹配代替执行测试，也不能用手工上下文组合替代真实加载器测试。加载器测试应覆盖唯一安装包、完整预设、浏览器模块唯一注册和组件卸载清理。

修改执行审批时，覆盖[执行审批验收](#执行审批验收)中受改动影响的路径。

修改独立预搜索时，按改动覆盖固定低强度、同卡继续／升级／重试、回收后会话恢复、已有卡片操作权限、合并提交与来源归档或搜索到期后断网收尾。修改后端契约时验证权威快照、语音读取入口和业务拒绝状态码传递。真实官方检索与语音现场按实际影响分别验收，记录使用的供应方及环境。

修改安装、配置迁移或摘要规则时，另运行隔离安装检查：

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/dsh-diagnose/plugin-install-smoke.py
```

该检查使用当前解释器加载隔离测试夹具，验证受管补丁保留、生产宿主闭包及覆盖更新恢复；成功后自动回收夹具，不创建项目或环境副本。

`tests/test_dsh_profile.py` 的本地功能包安装回归复用已安装的锁定宿主，在独占 profile 中经官方插件入口离线添加一个本地测试包，覆盖旧版本依赖迁移、正常与冻结重装、丢失链接后的强制重建、安装失败及搬迁后的重新接入。用户配置和其他插件选择必须保留，不允许回到注册表下载项目私有包；宿主尚未安装时跳过该项实际安装回归，不把跳过记为通过。

需要单独验证已安装 DSH 与项目插件的组合时，可为 `test:package`（完整包测试）设置 `VOICE_DSH_TEST_RUNTIME`，指向本仓库 `.local/runtimes/dsh`；同一测试仍创建独立数据目录、使用本地模型替身并检查锁定版本，不启动语音服务，也不需要完整桌面构建。启动就绪耗时、本机接口响应耗时和模型耗时应分开记录；该隔离结果不代表正式程序已经更新。运行记录与耗时留在 Git 外，按[写入与保留](../development/documentation.md#写入与保留)管理。

## 统一设备执行验收

按[统一设备执行合同](../architecture/device-execution.md)选择执行上下文、原生后端、分类授权和文档路由的定向测试。插件源码入口覆盖 `execution-context.test.mjs`、`category-authorization.test.mjs` 和受影响工具测试；后端覆盖 `test_device_remote_session.py`、`test_device_router.py`、`test_product_api.py`、`test_dsh_approvals.py`；原生使用 `scripts/test-native.ps1 -Package voice-desktop-common -Lib -Filter execution_`。共享布局变化同时编译受影响的桌面与安装器验收目标，复用原增量目录。

真实双机使用 `device-execution-check` 无界面辅助程序及 `device-execution-probe.mjs`，复用正式认证、任务、文件通道、原生分发器和 DSH Loader。现场主机、临时凭据及路径留在 Git 外；可通过 `VOICE_EXECUTION_ACCEPTANCE` 指定隔离现场配置，`VOICE_EXECUTION_DOCUMENTS` 指定由 `execution-documents.py` 生成的测试材料。远程正在使用时，不启动桌面交互、通知、真实输入或音频，不替换正式程序。辅助程序采用普通交互账户令牌与有界专用线程栈，结束后回收自建任务、隧道、临时凭据和材料。

覆盖可信初始设备、持续拦截、单次覆盖不改变默认、同作用域重连、实际目录替换、子代理独立继承、读写与搜索、参数自动传输、普通命令与取消真实终态、Office 缓存授权及临时产物交付。断线结果未知按原请求查询，不重放。分类授权分别核对跨工具、跨设备、窗口失效、撤销、排队作业及核心重启。界面验收包含共享按钮、类别和设备、租约投影与逐项撤销。

现场测量单列文件传输及文档往返耗时、搜索的客户端进程 CPU／I/O、包体和增量编译。进程测量包含同进程后台业务，不能解释为工具独占开销；未测项标为未验证。报告、截图、性能数据及中间材料遵循 Git 外保留规则，不能把单元测试代替真实双机闭环或实体语音验收。

## 执行审批验收

按[执行审批与异步挂起](../architecture/approvals.md)核对双渠道共用结算、跨轮与部分审批、相反决定竞争、重复提交、拒绝、取消、到期和容量上限。真实加载器组合覆盖多笔待批、独立步骤继续、获批后恢复原操作，以及沙箱与审计。

涉及 DSH 执行权限或调用身份时，覆盖完全权限加禁止询问策略仍直接执行、受限权限按次审批、派发前撤回完全权限不执行、原调用重试不重复执行，以及同参数新调用重新执行。原生工具适配覆盖 `plugin_manager` 的一次性权限恢复；根代理和所属子代理的完全权限不能改变独立会话的审批结果。Voice 澄清不得挂在后台问答界面，定时普通消息和独立控制台不受 Voice 澄清守卫影响。

按改动覆盖 Windows 与 WSL2 下实际启用的工具路径。验证获批前目标保持原状、获批后恢复对应动作并留下审计、被拒绝时保持原内容。语音路径覆盖被打断的审批播报、提前答复与完整重播后的逐项结算。分别记录语音模拟和实体麦克风、扬声器现场。

用例入口见[后端审批测试](../../tests/test_dsh_approvals.py)、[桥接请求生命周期测试](../../integrations/dsh/voice-terminal/test/bridge/request-lifecycle.test.mjs)、[原生工具审批测试](../../integrations/dsh/voice-terminal/test/bridge/native-approval-tools.test.mjs)、[根与子代理权限边界测试](../../integrations/dsh/voice-terminal/test/bridge/runtime-details.test.mjs)和[真实加载器夹具](../../integrations/dsh/voice-terminal/test/fixtures/loader-run.mjs)。

## Bridge 2.0 协议回归

修改事件顺序、字段、错误码或 session（会话）生命周期时，核对受影响的 Web（网页端）类型、Product adapter（产品数据适配器）及对应回归。候选入口包括 `tests/test_dsh_bridge.py`、`tests/test_bridge_v2_information.py`、`tests/test_secondary_mailbox.py`、`tests/test_scheduler_staircase.py` 和 `tests/test_durable_shadow_mailbox.py`，按实际影响选取。协议契约见[Bridge 2.0 可替换信息协议](../architecture/bridge-2.0-protocol.md)。

## 流式语音活动检测的边界回归

从仓库根目录运行下列命令，可用仓库内的 16 kHz 单声道录音核对不同分块大小和结束方式。将 `--backend funasr` 改为 `--backend onnx` 可检查另一后端，另选输出文件即可保留两份结果。使用自己的录音时传入 `--audio`。

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/validate_vad_streaming.py --backend funasr --model-dir .local/models/funasr/fsmn-vad --output .local/cache/reports/vad-streaming-funasr.json
```

FunASR 收到显式结束标记时，若整段录音不足一个特征帧（当前模型为 25 毫秒），应清除余样并返回空的端点结果。长录音最后一包不足 25 毫秒时仍需刷新此前累计的音频。在线连续采集和播放打断的确认条件见[播放期间的用户打断](../guides/tts-runtime.md#播放期间的用户打断)。

## 专项性能基准

`scripts/benchmark_asr_streaming.py`（真实流式识别回放工具）使用本地录音，通过本机网络连接按实际时钟发送音频，收包与模型执行相互独立；最终包会排在先前音频之后。工具输出逐轮结果、首字时间、最终等待及模型窗口统计，不启用麦克风，也不访问在线模型。比较不同构建时固定录音摘要、模型、分块、发送节奏和测量环境，核对实际设备；设备回退时该基准应判失败。

`scripts/benchmark_smart_turn.py`（语音结束判断回放工具）使用同一录音中的短片段、完整语音、语音加静音和纯静音，记录完整请求、线程等待、预处理、模型计算及判断概率。比较 CPU（中央处理器）量化模型和 GPU（图形处理器）单精度模型时，检查阈值两侧案例及实际设备；有限样本一致不能证明所有输入具有相同概率或结果。识别与设备行为说明见[流式识别延迟与图形处理器支持](../guides/asr-latency-and-cuda.md)。

单模型回放不替代整套应用并发、麦克风采集、实时打断及真实设备验收。

在 Windows 上复测磁盘压力时，可用 WPR（Windows 性能记录器）同时采集 `File I/O activity` 和 `Disk I/O activity`。固定审计设置，在桌面空闲、持续监听或模型转换的同一场景中，对比优化前后各进程的读写次数、字节数及同期磁盘传输量。Windows 文件缓存可以直接满足读取请求并延后部分写入，因此应用读写量和实际磁盘传输量应分别报告。参见[微软文件缓存说明](https://learn.microsoft.com/en-us/windows/win32/fileio/file-caching)和 [WPR 内置录制配置](https://learn.microsoft.com/en-us/windows-hardware/test/wpt/built-in-recording-profiles)。

## 本机测试入口

| 入口 | 中文说明 |
| --- | --- |
| `.local/VoiceTerminal.exe` | 当前工作区正式程序入口 |
| `npm run desktop:start` | 与双击相同的正式启动流程 |
| `npm run dev` | 使用业务源码与界面热更新的开发入口 |
| `.local/VoiceTerminalUIDemo.exe` | 隔离缓存的界面演示入口，不启动业务服务 |
| `npm run dev:ui` | 构建并启动界面演示入口 |
| `.local/releases/installer/VoiceTerminalSetup.exe` | 普通分发安装器，内嵌正式程序包 |
| `.local/build/program-package/program.zip` | 本地发布、安装器及后续正式更新共用的程序包 |

同一工作区只允许一个业务实例。切换普通启动与源码调试前，先从应用内退出当前业务实例。另一工作区的正式程序、界面演示和安装器可以同时运行。

## 重建与核对

仅在需要本机覆盖与分发交付时执行。通过应用内退出目标业务实例并关闭相关演示窗口，再运行：

```powershell
npm run desktop:deliver
./.local/Verify-Package.ps1
```

行为回归按[影响范围](#按改动选择验证范围)选择，可在交付前完成；已经通过且输入未变化的检查不在覆盖后重复执行。普通源码或文档修订不要求覆盖本机程序。

`npm run desktop:dist`（分发构建）按内容复用或构建正式包和安装器，不更新本机。需要同时更新本机并核对交付资产时使用 `npm run desktop:deliver`（同包交付），避免串行执行两个默认完整入口。安装器的 `delivery.json`（交付记录）与 `build-stamp.json`（构建戳）中的 `program_package_sha256`（内嵌程序包摘要）应与当前统一程序包一致；正常交付的 `qualification`（隔离验收开关）为 `false`（关闭）。完整入口及复用参数见[开发、构建与同包交付流程](../development/desktop-pipeline.md)。

## 用户测试顺序

以下用于安装、覆盖更新和工作区迁移的完整验收。只改局部界面或业务时，选择对应场景，不执行无关安装、重装或迁移。

1. 在本机正式程序检查现有设置、历史、组件管理、服务状态与正常退出；退出后使用 `npm run dev`（业务源码调试入口）检查相同工作区及组件路径。
2. 在界面演示入口核对交互。演示使用隔离缓存，不操作正式用户数据。
3. 在普通安装器选择空目录，检查安装进度与按钮；确认安装器退出后，正式程序的组件管理页能独立使用并可再次启动。
4. 退出目标正式实例，再选择原工作区覆盖重装；核对用户内容、模型、运行环境及组件登记保留。目标仍在运行时应提示退出后重试。
5. 在正式程序中验证已有工作区切换、空工作区初始化、整体迁移与失败恢复；搬迁完成后直接启动目标根目录正式入口。

## 完整启动验收

用于启动、输入所有权或语音事务发生变化后的完整链路检查。按改动选择下列项目；局部 UI 调整不以完整语音链路验收为前置步骤。入口：

```powershell
npm run desktop:start
```

桌面入口使用当前静态界面；成品入口与托盘规则见[独立应用启动与系统管理](../guides/application-lifecycle.md)。启动完成保持待机，以下输入所有权和语音事务检查须由用户显式开始语音监听后执行。

至少确认：

1. 桌面窗口完成会话握手并在限定时间内加载真实界面，普通浏览器访问该地址只显示说明；正式界面和源码开发界面的地址以当前宿主及开发入口实际输出为准；
2. 当前语音服务端点的 `/health`（健康检查）返回服务快照；端口由系统分配，从宿主端点表读取，不以独立后端调试的 8765 示例判断正式服务状态；
3. ASR worker（自动语音识别工作进程）和 analysis worker（音频分析工作进程）使用本轮分配并登记的实际回环端口启动；8766、8767 仅是独立后端调试配置示例；
4. WebSocket `subscribe` 可以获取 `runtime.snapshot`；
5. 点击“开始语音会话”时，即使开启 KWS 也直接进入 ASR（自动语音识别）；静默最终检查完成后再交回 KWS（关键词唤醒）待机；
6. 唤醒确认播完后麦克风仍归 ASR：窗口内接话不需要再喊唤醒词，静默窗口到期后由 `final_silence`
   检查交回 `input_owner=kws`（日志依次出现 `SCHEDULER_FINAL_PENDING window_index=225`、
   `prompt_kind=final_silence`（最终静默检查请求类型），且交接完成后调度器不再派发检查请求）；
7. `session.stop` 停止输入但不误取消已经进入 TTS 的输出；
8. `session.compact` 在已绑定的三端分别压缩，手动操作完成后解除启动互斥。静默压缩验证各端独立的 35% 门槛，以及准备期间对话继续、检查点发布后新输入保留。`session.clear` 单独验证归档与身份轮换。

提前静默的现场验收：在 ASR（自动语音识别）活跃期明确要求影子代理调用
`request_early_silence({})`（请求提前进入静默），确认工具先返回受理状态，随后日志出现
`SCHEDULER_FINAL_PENDING`（最终检查待执行事件），其中 `reason=early_silence_request`（原因是提前静默请求），
讲话或播报仍在进行时也应立即登记请求，且当前内容不得被取消；输入、模型处理和实际输出空闲后再执行
`prompt_kind=final_silence`（静默前最终检查），检查及必要播报结束后才出现
`input_owner=kws`（输入交给关键词唤醒）。新输入重置静默窗口时，请求应保留、在新窗口重新标记，最终检查只执行一次；
已取消但残留在待播队列中的项目不得阻塞检查派发或 KWS（关键词唤醒）切换。停止或重置会话后旧请求不得恢复。
该场景须使用重建后的插件和新语音会话。

`scripts/start.ps1`（无界面后端调试）不能作为桌面界面验收结果。

## KWS（关键词唤醒）即时反馈验收

唤醒命中后本地播放约 180 毫秒的下降双音，同时启动 LLM（大语言模型）唤醒确认请求、
ASR（语音识别）后台连接检查及 TTS（语音合成）预热。准备期间最多缓存 8 秒连续音频，
就绪后由原采集循环顺序回放；确认语播放等待提示音完成及缓存回放完成。
用户抢先讲话时，过时的确认语沿用现有暂停和有效性检查。失败、停止、重置和设置切换清理准备任务。

唤醒确认沿用 `kws_wake` 提示词（唤醒确认提示词）、协议校验及 `reasoning_effort=none`
（不额外增加推理强度），不执行动作。调度候选立即唤醒现有串行调度循环，无需等下一次心跳；
已有请求运行时保留候选，并在请求结束后重新检查派发许可和激活代次。用户开始讲话或唤醒准备
失效后，旧候选及晚到结果会被丢弃。

ASR 连接、健康检查和输入边界重置在后台进行。准备期间采集循环继续运行并缓存音频，暂停向
KWS 和尚未就绪的 ASR 提交新帧；服务就绪后按采样位置顺序回放缓存，再处理实时输入。检测到
采样缺口、缓存超过 8 秒或 ASR 准备失败时，本次唤醒准备失败并恢复 KWS 待机，不拼接缺失音频。
提示音播放失败只报告可恢复错误，LLM、ASR 和 TTS 任务仍继续。

唤醒命中时按同一个 `source_id`（唤醒编号）启动 TTS 预热和确认语输出。预热只准备连接，不提交
虚构文字或生成预热音频；支持预热的后端由确认语输出领取连接，未命中或失败时走正常合成回退。
用户首句仍在 ASR 首次返回非空文字时启动用户回合的预热；若用户先开口，会清理尚未领取的唤醒
预热，再准备用户回合。

定向回归（唤醒并行准备与播放）：

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_kws_acceleration.py tests/test_kws_always_on.py tests/test_scheduler_staircase.py tests/test_player.py tests/test_tts_features.py
```

现场需覆盖正常唤醒、唤醒后立即说指令、重复命中、识别服务暂时不可用和准备期间停止。

播放器已启动时，提示音首帧目标为命中处理后 100 毫秒内。按 `source_id`（唤醒编号）关联
`controller.wake_detected`（检测边界）、`controller.wake_cue_started`（提示音首帧）和
`controller.wake_input_ready`（识别就绪及缓存回放完成），以及既有模型派发、预热与正式音频日志。
`turn.latency`（回合延迟）中的新增字段均以毫秒表示：

| 字段 | 中文说明 |
| --- | --- |
| `wake_to_cue_first_pcm_ms` | 命中处理到提示音首帧提交 |
| `wake_to_llm_request_ms` | 命中处理到模型请求派发 |
| `wake_to_asr_ready_ms` | 命中处理到识别服务及输入边界就绪 |
| `wake_to_buffer_drained_ms` | 命中处理到准备音频回放完成 |
| `wake_to_tts_prewarm_ms` | 命中处理到语音合成预热请求 |
| `wake_to_confirmation_first_pcm_ms` | 命中处理到确认语首帧提交 |

这些时间使用单调时钟；首帧提交表示播放器回调开始消费音频，实际听到提示音还受设备输出延迟影响。
网络准备耗时和设备输出耗时分别核对，替身测试不作为真实设备延迟达标的证据。

## 独立应用生命周期验收

修改宿主启动、能力恢复或退出时，按受影响职责从[区域与测试入口](#区域与测试入口)选择后端、前端或原生回归。例如仅改启动状态展示时：

```powershell
npm run test --workspace @voice-terminal/frontend -- src/product/application-host.test.ts
npm run typecheck
```

需要成品生命周期验收时，通过 `npm run desktop:publish`（覆盖发布）换入当前正式程序，直接双击 `.local/VoiceTerminal.exe`（桌面启动程序），脱离 harness（运行支架）检查受影响场景；独立交付包使用解压根目录同名入口。构建命令见[桌面应用说明](../guides/desktop-application.md)。使用真实业务运行环境和启用组件，故障注入只针对本次实例拥有的进程。

| 场景 | 验收条件 |
| --- | --- |
| 启动反馈 | 原生窗口与可访问管理入口先于业务组件就绪，加载期间持续显示真实阶段；所有启用组件成功或明确失败后结束等待。 |
| 缺环境、缺网页和端口冲突 | 有可见诊断，核心失败保留宿主入口；网页端口冲突使用空闲端口，业务端口冲突拒绝接管未知进程。 |
| 单实例 | 重复启动打开既有入口，不创建第二套业务组件；退出后可以再次启动。 |
| 系统运行页 | 状态和指标来自受管进程，创建时间与进程对应；共享进程不重复计入总量，进程退出后清除指标。能力失败而进程仍存活时仍展示实际占用。 |
| 手动恢复 | 分别注入语音识别、分析、声纹、语音服务故障；重试去重、恢复业务连接与能力，保持待机，不重播语音或重复执行模型动作。语音进程仍在运行时，恢复只重建出问题的能力，ASR、声纹与代理会话保持不断；只有进程退出才重建整个语音服务。 |
| 加载中与故障区分 | 切换本地合成模型等加载窗口内，组件显示“启动中”、主页按钮显示“组件启动中”并拦截开始会话，不出现全屏启动失败页；加载中点击开始会话会在加载完成后自动开始，用户主动停止则撤销该意图。单次健康检查抖动不判故障。 |
| DSH（代理执行宿主）恢复 | 有限自动重启和手动恢复按既有上限工作，桥接与关联会话重新绑定；手动恢复重置自动重启计数。 |
| 统一退出 | 正常运行、模型加载、恢复操作和自动重启等待期间均可退出；总退出预算 15 秒内回收组件并释放端口，强制结束宿主后也无受管子进程残留。 |
| 窗口与页面生命周期 | 关闭主窗口进入悬浮模式，托盘恢复和重复启动唤回已有窗口；托盘创建失败时保留窗口。页面重载先读快照再接收实时更新；源码调试沿用产品窗口规则，样例关闭则回收其开发服务。 |
| 便携环境与数据 | 最终压缩包在中文、空格目录及不同工作目录启动；停机搬迁后仍使用随包运行环境和独立用户数据，运行和退出后逐文件校验只读发布文件。无预装开发环境的干净设备、无显卡设备与目标系统需另外验收。 |
| 开发兼容 | `-Dev`（开发模式）的热更新、宿主管理接口代理及 SSE（服务器推送事件）可用，开发服务归属被核对，样例不启动业务子进程。 |

成品生命周期验收完成一次启动、运行页使用、退出和再次启动。该检查证明应用生命周期边界；麦克风、真实供应商请求、语音播报及长会话质量按本次影响另选场景。测量、截图与日志留在本机诊断产物中，提交说明记录验证范围和结果。完整现场清单见[桌面现场验收](desktop-acceptance.md)，不能将开发机精简系统搜索路径验证表述为干净设备验收。

## 悬浮字幕与打断对齐

按本次影响从以下入口选择回归，业务契约见[语音运行说明](../guides/tts-runtime.md#悬浮字幕的句内跟随)与[本地内部单元](../development/aniflive-integration.md#内部单元与字幕)。

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_caption_alignment.py tests/test_tts_caption.py tests/test_interruption_delivery.py tests/test_client_tts_v2.py tests/test_hotwords.py
npm run test --workspace @voice-terminal/frontend -- src/product/useFloatingWindowProjection.test.ts src/product/floating-window.test.ts
npm run typecheck
npm run frontend:check-layout -- --scene=caption --screenshots=all
```

ASR 检查已修订前缀、尾部保留、合法回退及准入边界。TTS 检查在线时间原点、累计事件游标、内部单元与变速映射，以及进度先到、长句推进、停滞、替换和 Unicode 下标。打断分别覆盖开口与停播位置、完整前文、混合采样及信息不足的保守分类，显示预测保持独立。

内部源码补丁或组件兼容变化时补对应源码准备、升级恢复与原生组件用例。真实合成对照使用固定种子核对采样长度和内容摘要，并分别记录首音、后继单元与缓存消费代价。浏览器渲染、静音音频消费、真实设备听音及主语音并发分别记录验证范围，结果按文档保留规则存放在 Git 外。

## 流式识别与空输入验收

自动化回归应覆盖：完整分块后发送空结束包仍输出缓存尾字、待处理音频只消费一次、带余量的结束包正常刷新、纯空轮次不调用模型、重复结束包不重复推理、轮次缓存在结束后释放。产品展示验证同时覆盖实时连接与离线快照：隐藏 `empty_input`（空输入状态）且 `text`（文本）为空或仅含空白字符的用户气泡，保留非空短回答、助手和系统消息、其他状态记录以及原始诊断记录和顺序号。

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_asr_worker.py tests/test_asr_worker_protocol.py
npm run test --workspace @voice-terminal/frontend -- src/product/useProductAdapter.test.ts src/conversation-log.test.ts
```

真实模型验证使用同一段 16kHz（16 千赫兹）单声道录音，分别取一个完整分块、多个完整分块、完整分块边界截断及含剩余音频的长度。以“最后一个含音频块设置 `is_final=True`（最终刷新）”为参考，与“音频块先传入、最后单独传空结束包”的工作进程结果比较；检查末尾文字、重复输出和跨轮缓存清理。记录实际 FunASR（语音识别工具包）版本与模型来源，结果保存在本地诊断产物中。该检查只验证识别工作进程，不等同于麦克风到播报的端到端验收；模型参数调优应另外使用固定录音对照评估。

主麦克风连续识别的契约见[连续识别与业务轮次](../architecture/continuous-asr.md)。定向回归从以下现有入口选择，不因文档更新机械重跑：

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_asr_continuous_worker.py tests/test_continuous_input.py
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_audio_input_process.py tests/test_remote_media_process.py
```

验收重点是旧输入已经退休、旧 TTS 仍在播放时，插话候选期间已有源收包和识别窗口推进，确认瞬间没有从控制器补送历史 PCM。按来源和代次记录准入到首字、首个可派发正文、收尾到真实 final、首个 LLM 调度点；保留原分段规则，不能只比较第一份 partial 或将单次窗口相位差归为业务等待。

独立接收能力分别覆盖本机与认证远端媒体：由外部监护者暂停整个测试核心约 900 毫秒，使用独立发送端和 ASR 接收端的采样序列、时钟与摘要证明暂停期间实际收包，恢复后无重复、无跨代拼接。占用核心 GIL 的用例单独标注，不能替代整进程暂停。WS 传输夹具只证明送音，真实模型回放、本机物理采集与播放、真人声纹插话及真实双机设备各自记录范围。

结果出口还需覆盖未准入正文不进入 LLM、已放行增量在 final 前进入原分段器、冻结后普通 partial 不再发布、真实空 final、超时不把草稿标为 `asr_final`、迟到结果不唤起后继轮次，以及旧播放回执不阻塞新用户分段。既有失败保留原断言并记录基准对照，详细运行报告按文档保留规则放在 Git 外。

界面中有空输入记录不代表已请求 LLM（大语言模型）。按 `turn_id`（轮次编号）关联识别结果、`LLM_DISPATCHED`（模型请求派发事件）和完整请求上下文，再核对触发来源与实际文本；同轮编号的非空分句、旁路事件或系统检查不能直接归因为空转写。

## Bridge 2.0 信息观察

`progress`（影子进度）更新产品活动视图，实质变化按有效激活及来源登记到二等信箱。普通请求会携带更新，否则每 4 秒在单一心跳中检查非空信箱。用户讲话、模型忙碌或退避时保留状态。`information`（影子信息）由绑定的 DSH 根代理通过 `publish_voice_information` 发布。最后到达的信息覆盖内存槽的旧值，并在普通调度安全点合并为一次 Voice（语音主模型）请求。请求审计快照完成后，两类快照均按本地版本确认消费。重试使用原逻辑请求的冻结快照，新版本留给后续请求。是否播报由语音主模型结合当前用户上下文、实际传达语音和当前队列判断。

现场检查 `SECONDARY_MAILBOX_ENQUEUED`（二等状态登记）、`SECONDARY_MAILBOX_CONSUMED`（二等版本消费）、`SECONDARY_MAILBOX_DISPATCHED`（二等评估派发）、`SHADOW_INFORMATION`（影子信息事件）、`SHADOW_INFORMATION_CONSUMED`（影子信息认领）与 `LLM_DISPATCHED`（模型请求派发）的数量和版本；确认进度不立即唤醒模型，重复正文不重新登记，普通请求消费后不会随后再触发二等请求。检查讲话和退避跳过后状态保留、暂停不补发、同一内容不从两个入口重复触发、最终检查优先且二等评估不重置静默期限。终态和激活失效应清理进度，每次激活仍只接受一个终态。

声学信箱另外验证无转写场景：激活会话并启动静默窗口后，不提供任何 ASR（语音识别）文本，只输入可识别环境声音，确认每秒入箱，在有效四秒检查点发起一次二等推理；关闭影子代理仍须成立。再验证普通请求提前消费、讲话或忙碌跳过、最终静默优先以及声音入箱不重置期限。声学观察应出现在 `runtime.secondary_items`（通用二等条目）的声学类型数据中，不伪装为影子进度；情绪单标签持续更新不增加请求次数。回归入口为 `tests/test_audio_enhancements.py`（音频增强契约测试）。

协议结构与会话迁移要求见 [Bridge 2.0 可替换信息协议](../architecture/bridge-2.0-protocol.md)。现场端到端验收从 `SessionRuntime.start_listening()`（启动 Voice 输入会话）进入；若要验证真实模型推理，必须在启动服务后观察实际模型请求和语音端决策，不能将请求消息构造测试视为模型实测。

## Shadow 验收

修改 Shadow（后台代理）的调度、会话或上下文边界时，选择受影响的行为确认：

- 每个语音会话绑定一个持久的 DSH 根会话。相同修订号幂等，运行中的唤醒合并到最新修订号。
- 当前 dispatch 的原始用户输入进入 Shadow snapshot；后续 delta 无损且按 revision 连续；
- 活跃期重复 `request_shadow` 不创建第二个 activation；下一个安全点前 inbox 只有一条合并上下文输入，
  且保留窗口内所有 frames；消息被 claim 后才开启下一合并窗口；
- `shadow_agent.runtime_reminder_interval_ms` 默认 `0`（关闭）；收敛要求由首条受管系统提示词一次性承载，
  不按固定间隔重复注入。启用（设为正数毫秒值）后，长推理在对应阈值注入软性收敛提醒，提醒只走 `inject`
  的 next-step 安全边界，不唤醒 idle、不打断工具，终态后不再注入；
- 活跃期 context/wake 响应丢失时通过 `session.state` 和原 request ID 幂等恢复，不因已生效的请求发布
  假 `failed`；只有首次启动、明确拒绝或状态核对失败才记一次基础设施失败；
- stale 工具不执行，stale final 不发布；
- `progress`（影子进度）只登记二等信箱，`information`（影子信息）和终态走普通事件入口；工具 lifecycle（生命周期）不触发主推理，所有调度复用唯一 heartbeat（心跳）；
- 停止监听后仍保留根会话。重置时在同一持久会话切换上下文代次，关闭语音服务时结算当前执行并保留恢复映射。
- 挂起一个慢工具，同批独立调用可以先完成。同一调用编号重试只执行一次。分别从模型和会话请求取消，核对原作业的最终状态和激活归属。
- 用量低于阈值时保留原上下文，达到阈值并有闭合历史时启动后台摘要。摘要生成期间送入新消息，确认换入摘要后仍保留原文尾段和新消息，原始历史可导出。模拟摘要失败后继续处理下一轮。[真实 DSH 宿主夹具](../../integrations/dsh/voice-terminal/test/fixtures/managed-root.mjs)
- 监控和冷恢复后的卡片分别达到研究预算的 80% 时，各自发布检查点。核对卡片摘要请求关闭工具，当前研究输入和托管签名可继续回放，失败回滚能区分本轮和既有历史。[研究会话夹具](../../integrations/dsh/voice-terminal/test/fixtures/research-compaction.mjs) · [研究合同用例](../../integrations/dsh/voice-terminal/test/presearch.test.mjs)
- 卡片首次研究和同卡续研时，本轮研究问题位于必需运行提醒之后，已提交前缀及工具调用／回执配对保持不变。来源检查失败时区分未报告检索与有调用记录但无有效来源；请求失败保留供应商错误，格式不合法单独说明。核对正式任务和工作代理撤下草稿后的通知携带同一失败回执，旧卡片保留、失败新卡不发布占位，失败交接不追加模型调用。[研究合同用例](../../integrations/dsh/voice-terminal/test/presearch.test.mjs) · [发布与失败合同](../architecture/presearch-cards.md#固定低强度研究)

真实 provider（模型供应商）验收应从 `SessionRuntime.start_listening()` 进入，可以替换 ASR/TTS 的边界输入，但不得直接调用私有方法冒充端到端结果。按改动选择查询中改口、补充筛选、clarification（澄清）、长期多步工具循环、stop（停止）后事件缓存和 reset（重置）隔离。

## Product UI 验收

UI 验证范围及状态检查以[UI 验收与维护](../development/ui-standards.md#验收与后续维护)为准。隔离浏览器渲染可验证组件布局；涉及桌面窗口、导航或宿主集成时使用桌面窗口确认。`npm run dev:ui`（桌面样例）提供固定场景及语音事件回放。修改导航、页面保留或滚动边界时，在受影响的正式或样例入口往返执行：

```text
工作台 → 设置 → 工作台 → 设置
```

确认设置表单状态保留、长 Shadow 时间线只在面板内滚动、页面整体高度不持续增长、隐藏页面没有无限动画或继续发送请求。导航只更新页面 ref，不应在 click handler 中重新连接 WebSocket、请求 snapshot 或等待后端。

Product UI 的会话排序只信任服务端 `conversation.append` / `conversation.snapshot`；不要用客户端到达顺序推断用户话语、assistant speech 和 system speech 的关系。

## LLM 与缓存验收

新增模型字段前先填写[缓存契约字段准入表](../architecture/llm-context-cache-contract.md#字段准入)。至少确认：

- static instructions、schema、action catalog 在 episode 内 digest 不变；
- 普通交流追加保留此前完整混合 HISTORY 前缀；迟到观察、图片变化及摘要换代沿各自合同处理，不能因交流／观察分块拼接而移动整段旧观察；
- 动态时间、revision、run ID 和播放状态留在 REQUEST_TAIL；
- `voice_delivery` 只在结算后写入；
- 相邻 Responses 请求的 `cached_tokens` 随稳定前缀增长；没有 usage 时标记不可观测；
- thinking+tools 暂停/恢复不会产生孤立 `function_call_output`。

修改监控上下文时，复用[研究合同用例](../../integrations/dsh/voice-terminal/test/presearch.test.mjs)、[根代理上下文合并用例](../../integrations/dsh/voice-terminal/test/bridge/context-merge.test.mjs)及受影响的 Loader（加载器）组合验收。核对每个监控会话和语音代次首次建立水位时提供完整事实，已有水位后的步骤只追加增量；压缩和冷恢复仍沿持久身份投影去重，拒绝的钩子不提前消费，新代次不借用旧水位。卡片目录与任务状态继续提供最新完整值，根代理和监控共用事实身份及修订规则。

修改主语音历史排列时，复用 `tests/test_context_generation.py` 和 `tests/test_context_cache_contract.py`，按影响补充压缩、存储及图片用例。检查交流、播报、回执与观察交替新增时的完整前缀，以及正式装配后的供应商请求正文；保留迟到事实的真实时间、观察排序、图片副本隔离和最终输出约束。已有就绪观察不因普通交流追加重新排序，不为验证增加运行时检查或请求等待。

用量合计、根会话与研究子会话的统计范围，以及本地重放、实际命中和费用估算的边界，统一按[缓存用量与验收口径](../architecture/llm-context-cache-contract.md#缓存用量与验收口径)记录；通过本地前缀验证不等于已经测得供应商命中率或费用降幅。

真实 provider 的非法 JSON、恢复耗尽、terminal event 缺失和 capability 变化，统一按 [LLM Runbook](../guides/llm-json-schema-migration.md) 记录，不再创建日期化调查文档。

## TTS 与音频生命周期

修改 MiniMax Bidi（双向语音接口）、播放、flush（刷新）、cancel（取消）、replacement（替换）或 reset（重置）时，从下列入口选取相关用例；仅修改其展示文案或样式不触发音频生命周期测试：

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_minimax_tts.py tests/test_tts_features.py
```

确认 flush/close、cancel/close 并发时不会出现 `NoneType` 内部异常；关闭后不存在继续运行的 provider receiver、后台任务或旧 playback key。

修改播放打断、文本对齐或系统回环参考时，按影响选用 `tests/test_interruption_delivery.py`（采样段界、变速尾部、字幕包装、开口时钟和参考缺帧）、`tests/test_tts_features.py`（500 毫秒候选清零及 MiniMax 最终字幕）、`tests/test_aniflive_audio_session.py`、`tests/test_aniflive_tts.py` 和 `tests/test_device_audio_processing_metadata.py`。原生参考窗口使用 `desktop:test:native` 的 `-Filter system_reference`，前处理及原生音效归属使用 `-Filter native_audio_processing`；沿用现有入口，不另建验证链。自动化不代替[系统外放与打断现场验收](desktop-acceptance.md#现场检查清单)，真实供应商、麦克风／扬声器和多设备结果分别记录。

修改短句窗口的锁定边界时，执行 `tests/test_sentence_scheduling.py`（短句调度测试）、`tests/test_speech_admission.py`（文本提交测试）、`tests/test_speak_revision.py`（播报改写测试）和 `tests/test_speech_inference.py`（推理冻结组合测试）。最少有效字符规则应覆盖：恰好达到下限、多个短句合并、标点与空白不计数、生成中不足下限继续等待、原始文本分段入队完成后未提交部分仍可修订、生成结束释放短回答与短尾块。核对 LLM（大语言模型）可见的当前块、预取块与可改尾巴使用实际提交边界，并确认预取仍最多一块。

声纹注册/测试与实时音频必须互斥，尤其要验证 KWS standby 下设备和 `AudioPreprocessor` 的占用；具体门槛见[声纹增强](../guides/speaker-enhancement.md)。

## 运行排障

应用尚未就绪或语音服务失败时，先打开托盘“系统运行”，查看宿主快照中的组件错误和阶段；需要导出诊断材料时，在设置页左下角点击“日志”，程序会刷新日志并打开文件夹选择器，选定目录后生成 ZIP（压缩包）。语音服务不可用时仍会尝试打包磁盘上已有的日志。管理入口独立于语音服务，不必等待 `/health`（语音健康检查）可访问。

语音服务已开始监听后优先查：

1. `/health` 中的 `startup_errors`、`services`、`input_owner`、KWS 和 speaker 状态；
2. `audio.capture_progress`、`audio.player_first_pcm_submitted`、`audio.player_drained`；
3. `speech_id`、`turn_id`、`owner_scope`、`continuation_mode` 和 speech 结算事件；
4. 重复播报类问题按这些锚点定位：`SPEAK_BUSY_IGNORED`（忙碌新播报被拒绝）、`SPEECH_REVISED`（尾巴修订成功，`path=rewrite` 仅表示改写）、`SPEECH_REVISION_REJECTED`（确认边界失效）、`SPEECH_REVISION_NOOP`（新尾巴已经锁定）、`SPEAK_CANCELLED_WITH_REPLACEMENT`（停止并替换）、`SPEECH_IDENTICAL_IGNORED`（重复文本被忽略），以及 `LLM_SPEAK_CONTEXT`（模型语音上下文日志）的 `heard_chars`（已听字符数）；同时核对 `speech.inference_frozen`（提交边界已冻结）与 `speech.inference_released`（本次请求已释放）是否配对；
5. LLM context audit 中的 `conversation_id + request_id + turn_id + wire_sha256`；
6. `.local/cache/logs/`（运行日志）及 `.local/cache/reports/`（本地诊断产物）。

不要把本地日志路径或一次性 probe 结果写进当前规范文档。日志可能包含真实会话内容，不能提交到仓库；API key 和 Authorization header 永远不得出现在日志中。

## 变更质量要求

跨模块删除或替换前，核对以下实际受影响的边界，不要求为每次改动新增文档或独立审查清单：

1. 被删除能力的新 owner 是谁？
2. 哪个行为测试证明新 owner 已覆盖原边界？
3. 旧配置或旧协议是明确失败，还是有兼容迁移？
4. 哪些现行文档或开放问题因这次改动失实，需要同步更新？

### 语音控制入口回归

修改 speak（新播报）、revision（尾巴修订）或 cancel（取消）的业务行为时，按受影响职责选取回归：
tests/test_speak_revision.py（决策职责）、tests/test_speech_admission.py（提交确认）、
tests/test_speech_continuation.py（真实播放器边界）、tests/test_speech_inference.py（推理冻结组合）、
tests/test_speech_continuation_window.py（续写窗口、截图与后台回传）、
tests/test_v06_contracts.py（完整与流式契约）、tests/test_context_cache_contract.py（缓存分区），
tests/test_json_schema_shadow.py（模型提示与结构契约），
以及 apps/frontend/src/composables/useVoiceTerminal.test.ts（展示文本同步）。

以下是语音控制的行为边界，按修改涉及的准入、修订、替换或推理准备选取用例；共享事务边界变化时再组合验证，单纯 UI 展示修改不执行整组后端回归。有效事务排队、播放期间拒绝新 speak（新播报）；已撤销旧事务的设备尾音及后台结算不阻止后继模型请求或新播报受理；忙碌请求在推理期间等到空闲也不能补执行；
revision（尾巴修订）只能修改快照仍匹配的未提交尾巴，用户换轮不构成拒绝理由；发送中、会话或输出代次失效、版本过期及窗口关闭全部拒绝且不追加；
cancel（取消）带文本会立即撤销旧输出代次并拒绝迟到 PCM（脉冲编码调制音频）。已起播的旧音按 300 毫秒从全振幅降至 30%、500 毫秒归零，600 毫秒设软件出口硬上限；后继音提前就绪时，旧音最多再用 30 毫秒淡出并在其后淡入新音 30 毫秒。明确停止或权限撤销立即清除过渡；降音量覆盖的文字记为传达不确定，旧结算不得覆盖后继状态。修订事件以权威全文替换展示，拒绝迟到版本。

异步终态回归由 `tests/test_player_replacement.py`、`tests/test_media_playback_control.py`、`tests/test_device_remote_playback.py`、`tests/test_session_ledger.py` 和 `tests/test_v06_contracts.py` 覆盖：慢设备及慢磁盘不阻止同步停止/替换受理，普通插话保留 120 毫秒设备淡出；pending（待结算）与 unknown（未知）的传达证据只进请求尾部，后继前缀固定，迟到终态按原发生时间只追加一次且不改写同代次历史；输入成功与输出失败分别呈现。媒体终态还覆盖原身份、重复回执、五秒观察超时后迟到结算、重连恢复、单后台写入器及归档失败重试，真实落盘前不确认清理。主机合成下行完成使用精确采样事实，欠一采样或缺少输出 EOF（结束事实）时即使毫秒缓冲为零也不能结算完整。

续写窗口回归还必须覆盖：用户换轮后的截图识别和普通后续发言，以及后台 `information`（影子信息）、`result`（后台结果）、
`input_required`（需要用户输入）、`failed`（后台失败）、`durable`（持久语音事件）和 `system_check`（系统检查）
返回，均能在同会话当前事务仍可写时修订尾巴；旧播报轮次归属保持不变，最近修订来源轮次与请求单独记录。
实际播放结束后的窗口只允许带有效请求票据的推理完成修订，截止后到达的新请求不能借用旧票据。
`system_check`（系统检查）若在处理前已过期，不得恢复旧修订资格或创建后继播放段。

推理准备必须覆盖：剩余已返回音频恰好 3 秒时不补块、不足时最多补一块、当前块与预取块最多两块、等待期间已有音频足够时撤销补块、2 秒准备超时、正在发送的块与字符计数一起结算。推理中播放耗尽不能推进提交；revision（尾巴修订）后丢弃已取出的旧块，wait（等待）后恢复旧文本调度，speak（新播报）不能改尾巴或追加。失败和取消释放各自票据，旧请求释放不能解锁新请求；空二等信箱及过期恢复不冻结，有效重试仍使用匹配的信箱快照。

测试替身和真实播放器队列通过后，真实供应商与设备仍需要现场试听验收。

### 通用二等信箱与持续倾听验收

自动化入口为 `tests/test_continue_listening.py`（通用来源及倾听状态测试）。覆盖来源开放、作用域隔离、版本竞争、普通消费、余额封顶4、单条已投递标记、重复决策与重试、审计失败、输入停止恢复及最终静默结算。
真实语音还需检查话题停顿、明确等待、明确结束、连续反馈和后台混合更新：模型可选择等待或自然回应，不要求固定调用或固定发问。确认不重复回答、不修改活动播报、不延长静默期限。自动化使用模型替身回放，不代表已完成现场语音验收。
