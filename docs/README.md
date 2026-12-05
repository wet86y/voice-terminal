# 文档索引

此索引汇总随源码维护的架构、稳定操作入口、验收标准和版本说明。实际构建、安装与发行状态见[交付状态查询](releases/current-release.md)。历史测试、内部交付档案和开放问题的本机入口见[文档写入与保留](development/documentation.md#写入与保留)。

## 按任务查阅

| 任务 | 入口及用途 |
| --- | --- |
| 首次安装、组件配置 | [统一正式程序与安装器](guides/unified-product-installer.md)、[组件设置](guides/component-settings.md)、[模型运行环境](guides/模型运行环境配置指南.md) |
| 设备连接、配对及远程业务 | [设备操作指南](guides/device-connection.md)、[分布式设备架构](architecture/distributed-device-runtime.md)、[远程代理网页](architecture/remote-dsh-console.md)、[局域网版本同步](architecture/lan-version-sync.md) |
| 文档结构、代理指令及提示词维护 | [文档维护与代理指引](development/documentation.md) |
| 桌面资料、操控和持续观察 | [设备资料与被动采集](guides/device-window-control.md#设备资料与被动采集)、[截图与窗口操作](guides/device-window-control.md#截图和动作)、[屏幕双图输入](guides/screen-input.md)、[持续观察合同](architecture/screen-observation-principles.md) |
| 开发、界面资产及调试 | [代理调试入口](guides/agent-debug.md)、[UI（用户界面）规范](development/ui-standards.md)、[本机目录](guides/local-layout.md) |
| 新增或调整 Agent 工具、执行后端 | [工具接入与分布式适配规范](development/tool-integration.md)、[统一设备执行合同](architecture/device-execution.md)、[执行审批](architecture/approvals.md) |
| 主语音、后台及协议开发 | [实时链路开发手册](development/realtime-voice.md)串起各阶段的源码和生产者／消费者边界；按行为查[上下文缓存契约](architecture/llm-context-cache-contract.md)、[后台桥接](architecture/bridge-2.0-protocol.md)与[设备协议](architecture/distributed-device-runtime.md) |
| 构建、本机更新和公开发行 | [同包交付流程](development/desktop-pipeline.md)、[更新日志规范](development/release-notes.md)、[GitHub（代码托管平台）发行](development/github-release.md) |
| 故障、验证与未完成事项 | [测试入口](testing/operations-and-quality.md)、[现场验收清单](testing/desktop-acceptance.md)、[本机证据与问题维护](development/documentation.md#写入与保留) |

架构文档维护跨模块契约，操作指南说明如何使用当前实现。配置模板、组件锁和正式注册入口是对应字段、版本与操作的实现依据。专业名词首次出现时按读者需要说明，代码标识、字段和命令保留原文。

## 架构

- [系统架构与生命周期](architecture/architecture.md)
- [主麦克风连续识别与业务轮次](architecture/continuous-asr.md)
- [本地语音独立参考登记与默认选择](architecture/aniflive-reference-import.md)
- [Bridge 2.0（第二版桥接协议）](architecture/bridge-2.0-protocol.md)
- [DSH 统一设备执行与作用域确认](architecture/device-execution.md)
- [执行审批与异步挂起](architecture/approvals.md)
- [独立预搜索与调研卡片](architecture/presearch-cards.md)
- [能力就绪与能力级恢复](architecture/capability-readiness-and-recovery.md)
- [兼容性组件与更新交接](architecture/compatibility-component.md)
- [上下文与工具契约](architecture/context-and-tools.md)
- [三端会话压缩、清除与定时唤醒](architecture/continuity-foundation.md)
- [分布式设备运行架构与开发进度](architecture/distributed-device-runtime.md)
- [局域网正式版本同步](architecture/lan-version-sync.md)
- [LLM（大语言模型）上下文缓存契约](architecture/llm-context-cache-contract.md)
- [持续屏幕观察合同](architecture/screen-observation-principles.md)
- [项目进程管理与系统显示身份](architecture/process-management.md)
- [远程 DSH（代理执行宿主）原生网页转发](architecture/remote-dsh-console.md)
- [TTS（语音合成）能力驱动的语音调节](architecture/speech-controls.md)
- [WebSocket（实时双向通信）协议](architecture/websocket-protocol.md)
- [语音队列决策与后台问答策略](architecture/语音队列决策与后台问答策略.md)

## 操作与维护指南

- [设备连接、远程配对与断开移除](guides/device-connection.md)
- [组件设置与分类下载](guides/component-settings.md)
- [TTS（语音合成）运行说明](guides/tts-runtime.md)
- [统一正式程序与分发安装器](guides/unified-product-installer.md)
- [本地目录与覆盖发布](guides/local-layout.md)
- [代理调试模式与调用入口](guides/agent-debug.md)
- [应用生命周期](guides/application-lifecycle.md)
- [ASR（自动语音识别）热词](guides/asr-hotwords.md)
- [ASR 延迟与 CUDA（显卡计算平台）配置](guides/asr-latency-and-cuda.md)
- [音频增强：双路精修、情绪背景与声学信箱](guides/audio-enhancements.md)
- [CPU/GPU（中央处理器／图形处理器）设备热切换生命周期](guides/compute-device-hot-switch.md)
- [桌面应用开发、更新日志与分发](guides/desktop-application.md)
- [国内镜像与原站回退](guides/download-sources.md)
- [DSH（代理执行宿主）控制台](guides/dsh-console.md)
- [DSH npm（包管理器）分发与安装](guides/dsh-npm-distribution.md)
- [DSH（代理执行宿主）插件维护](guides/dsh-plugin-maintenance.md)
- [LLM JSON Schema（结构化数据约束）迁移](guides/llm-json-schema-migration.md)
- [本地模型运行设备](guides/local-model-compute.md)
- [模型资源更新](guides/model-resource-updates.md)
- [语音服务运行依赖卡片](guides/runtime-dependency-components.md)
- [运行资源管理](guides/runtime-resource-management.md)
- [在线切换、自动停听与状态提示](guides/runtime-switching.md)
- [屏幕双图输入](guides/screen-input.md)
- [桌面读取、操控与观察](guides/device-window-control.md)
- [可选声纹增强](guides/speaker-enhancement.md)
- [启动与退出图标动画](guides/startup-logo-animation.md)
- [流式标点补全](guides/streaming-punctuation.md)
- [模型运行环境配置指南](guides/模型运行环境配置指南.md)

## 开发流程

- [主语音实时链路开发手册](development/realtime-voice.md)
- [文档维护与代理指引](development/documentation.md)
- [AnifLive（本地语音）接入与运行维护](development/aniflive-integration.md)
- [开发资产治理与覆盖更新](development/asset-governance.md)
- [工具接入与分布式适配规范](development/tool-integration.md)
- [开发、构建与同包交付流程](development/desktop-pipeline.md)
- [GitHub（代码托管平台）源码与发行发布](development/github-release.md)
- [主语音双后端与共享凭据](development/inference-backends.md)
- [更新日志填写规范](development/release-notes.md)
- [UI（用户界面）资产与开发规范](development/ui-standards.md)

## 模块维护与来源说明

- [DSH（代理执行宿主）项目基线](../config/dsh/README.md)
- [DSH 统一插件与测试](../integrations/dsh/voice-terminal/README.md)
- [DSH 诊断工具](../scripts/dsh-diagnose/README.md)
- [保音高音频处理包](../packages/voice-audio-dsp/README.md)
- [WebRTC AEC（回声消除）适配层](../apps/desktop/common/native/webrtc_aec/README.md)
- [WebRTC VAD（语音活动检测）源码](../apps/desktop/common/native/webrtcvad/README.md)
- [原生音频第三方声明](../licenses/native-audio/README.md)
- [本地语音模型与参考录音来源](../config/resources/assets/aniflive/README.md)
- [离线分词词表](../config/resources/assets/tokenizers/README.md)
- [项目许可与第三方范围](../LICENSING.md)

## 测试

- [测试、启动与现场验收入口](testing/operations-and-quality.md)
- [固定夹具与场景复用](../tests/fixtures/README.md)
- [桌面现场验收](testing/desktop-acceptance.md)
- [验证报告、档案与已知问题的保存规则](development/documentation.md#写入与保留)

## 交付

- [交付状态查询](releases/current-release.md)
- [v1.1.1 发行说明](releases/v1.1.1.md)
- [v1.1.0 发行说明](releases/v1.1.0.md)
- [v1.0.0 发行说明](releases/v1.0.0.md)
- [v0.9.12 发行说明](releases/v0.9.12.md)
- [v0.9.11 发行说明](releases/v0.9.11.md)
- [v0.9.10 发行说明](releases/v0.9.10.md)
- [v0.9.9 定时任务间隔、声纹拦截与进程管理](releases/v0.9.9.md)
- [v0.9.8 持续倾听、声纹筛选与播报修订](releases/v0.9.8.md)
- [v0.9.7 发行说明](releases/v0.9.7.md)
- [v0.9.6 强制兼容处理与发布构建](releases/v0.9.6.md)
- [v0.9.5 CPU/GPU 设备热切换与进程回收](releases/v0.9.5.md)
- [v0.9.4 语音音色试听、对话与影子执行修复](releases/v0.9.4.md)
- [v0.9.3 关于页、工作区迁移与下载加速](releases/v0.9.3.md)
- [v0.9.2 日志导出、感知延迟与语音合成修复](releases/v0.9.2.md)
- [v0.9.1 下载改进与应用更新修订](releases/v0.9.1.md)
- [v0.9.0 发行说明](releases/v0.9.0.md)
