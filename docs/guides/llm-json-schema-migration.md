# LLM JSON Schema 迁移与回滚 Runbook

本文维护 LLM transport（模型传输方式）、输出校验、恢复和回滚；下面的配置与模式示例针对 DeepSeek（深度求索）主语音链。MiniMax（在线模型供应方）的固定思考强度及双后端切换规则见[主语音双后端与共享凭据](../development/inference-backends.md)，不由本页的模式示例覆盖。仍需复验的问题在本机台账维护，入口见[文档写入与保留](../development/documentation.md#写入与保留)。

## 当前生产配置

默认配置位于 `config/default.yaml`：

```yaml
llm:
  provider: deepseek
  base_url: https://api.deepseek.com
  model: deepseek-flash
  transport: responses
```

当前生产请求使用 Responses + strict `json_schema`。兼容 schema 名称 `voice_decision_v06` 只用于本地决策 envelope 和冻结测试，不表示版本号。

### DeepSeek 请求模型名

DeepSeek 默认 profile（供应商配置档案）的 `llm.model`（LLM 请求模型名字段）使用 `deepseek-flash`。官方 2026-10-17 更新说明，该名称当前调用 DeepSeek-V4.1-Flash-1017，调用方式与价格保持不变。已过期的 `deepseek-chat`（旧模型别名）和 `deepseek-reasoner`（旧推理模型别名）不应再用于新配置；旧名 `deepseek-v4-flash`（旧 Flash 模型别名）虽暂时兼容转发，新的配置仍应统一使用 `deepseek-flash`。

参考：[DeepSeek API 更新日志（官方）](https://api-docs.deepseek.com/zh-cn/updates/)；[DeepSeek API 调用指南（官方）](https://api-docs.deepseek.com/api/responses)。

可选的 OpenCode Go 调试 profile：

```powershell
.\scripts\start.ps1 -LlmProvider opencode_go
```

需要 `OPENCODE_GO_API_KEY`。调试 profile 的 upstream session 绑定当前 `conversation_id`；`session.clear` 开启新会话时生成新的 upstream session identity，压缩保留原身份。provider 元数据不得进入公共 WebSocket 事件。

`VOICE_LLM_PROVIDER` 可以覆盖进程级 provider。切换必须显式完成，不能让同一个用户轮次自动同时发送到两个 provider。

## 思考模式

| 模式 | 基础请求 | 额外行为 |
| --- | --- | --- |
| `fast`（快速，默认） | `reasoning.effort=none`（关闭思考） | 不追加思考请求 |
| `deep`（深度） | `reasoning.effort=low`（低强度思考） | 基础请求直接使用低强度思考 |

当前配置、会话命令与主代理仅支持快速和深度；旧本机配置若显式设置 `llm.reasoning_mode: balanced`（均衡），应改为 `fast`（快速）或 `deep`（深度）。旧 `thinking_action_enabled`（追加思考开关）不再读取。

前端初值、缺省配置与运行快照均使用快速。每次请求派发时，根据当前模式冻结该请求的 `reasoning.effort`（推理强度）；切换只影响后续新请求，已经派发的请求继续使用原参数。暂停会话后切换模式，再恢复会话，新请求立即使用所选模式，无需重置会话；现有代理实例、对话历史与尚未完成的回复继续保留。关键词唤醒确认请求继续使用 `reasoning.effort=none`（关闭思考）。主代理不再注入或执行均衡的追加思考动作；注册已归档动作会被拒绝。`continue_listening`（继续倾听）是独立的可选对话评估工具，只向通用二等信箱登记后续机会，不切换推理强度或恢复旧追加思考模式。

深度模式提示使用本次冻结的推理强度构建，放入 `REQUEST_TAIL`（请求尾部），不进入 `STATIC_INSTRUCTIONS`（固定指令）。模式切换保持固定缓存前缀不变，提示词与接口参数始终对应同一次派发；唤醒确认请求不携带深度提示。

`session.reasoning_mode`（设置运行模式命令）的 `mode`（运行模式）若为均衡或其他非法值，返回 `INVALID_REASONING_MODE`（运行模式无效），保持现有选择和连接。客户端收到旧快照中的均衡值时不会覆盖本地快速或深度选择。

## 输出校验与恢复

每次 provider 响应都必须经过：

1. 流式边界和 terminal event 校验；
2. JSON envelope 解析；
3. `speak` 状态、情绪和 action 参数校验；
4. 本地 action registry 和权限校验；
5. 只有完整合法结果才允许进入 Agent/TTS。

运行时保留一次有界协议恢复，用于空输出、非法 envelope/action 或因 `max_output_tokens` 导致的 `response.incomplete`。恢复请求必须保留原始 request kind（请求类型：普通事件、`SHADOW_INFORMATION`（影子信息事件）、`final_silence`（最终静默检查）、`kws_wake`（唤醒确认）），不能把系统检查改写成普通用户输入重处理；影子信息恢复只重用当前逻辑请求已认领的本地快照。

以下情况不消耗协议修复预算，也不请求模型“自我修复”：

- `response.failed`；
- `response.incomplete` / content filter；
- provider HTTP/网络错误；
- 缺少 terminal event；
- 明确的 transport failure。

流式响应在允许的空白、BOM 或单层 JSON code fence 后出现 10 个非空白字符，且正文仍未以 `{` 开始时，可以提前关闭流并进入同一条有界恢复路径。不得把普通 prose 当作语音内容提交，也不得把失败正文写入 assistant 历史。

## Schema 兼容规则

- provider schema 使用 strict `json_schema`；本地 parser/validator 始终是最终权威。
- 每个 object property 必须满足 provider 的 `required` 约束。
- 不使用 provider native tools；主 Agent 的业务动作经本地 `actions` 和受控的上下文来源块进入下一请求。
- `wait`、`cancel` 等异构 speech 状态使用 provider 可接受的中性字段，provider adapter 返回后再由本地 validator 解释；`cancel` 的替换文本与 `revision` 的新尾巴同样只由本地 validator 赋予语义，provider schema 只保证字段存在。
- action catalog、schema 和 action 可见性在一个 episode 内冻结。
- 新增或调整输出字段时，必须同步完整决策示例、固定协议和请求尾部说明，按同一冻结 Schema 选择字段；包含 `display` 时，即使展示当前不可用也在对象内部填写 `"display":[]`，禁止先闭合对象再追加字段。固定示例提前准备并随静态上下文复用，末尾 JSON 约束继续位于最后一条输入。开发及针对性验证要求见[上下文与输出协议变更](../architecture/llm-context-cache-contract.md#上下文与输出协议变更)。

## 回滚

回滚只通过显式配置切换：

```yaml
llm:
  transport: chat_completions
```

2026-09-10 的历史回滚基线使用 Chat Completions + `json_object`，原 JSON 存于本机 `.local/reports/archive/docs/testing/llm-protocol-baseline.json`。回滚前确认相应测试和供应方能力仍可用，保持同一用户轮次只走一种传输方式。

回滚后仍必须保留本地 envelope 校验、action registry、错误处理和安全边界。

## 发布门槛

本节只用于首次启用、替换传输协议或重新评估协议稳定性的专项验收，不是所有发布、界面或文档修订的前置条件。按供应方、模型和改动风险选择代表性样例，覆盖普通响应、动作、空白、截断和恢复。以下是早期 Responses（响应接口）迁移的观察目标，样本量、使用日和人工复核数量可按实际风险调整；记录调整依据、样本分布、观测指标及未覆盖边界，不因数量不足就把无关改动阻塞数日，也不把少量成功请求写成长期稳定性结论：

- 300 次真实或等价的 Responses 决策，跨至少 3 个使用日；
- 本地 envelope 有效率 ≥ 99.5%；
- 最近 100 次无 schema/local disagreement；
- 无空白 completed response；
- 无超过一次的协议恢复链；
- `fast`（快速）、`deep`（深度）和标注 action case（动作用例）全部符合预期；
- p95 首段安全语音文本延迟不劣化超过 200ms；
- 至少 50 条代表性决策通过人工语义复核。

指标未达到或样本不足以支持结论时，保留失败、待验范围及供应方限制。自动化先运行受影响的协议、结构校验或思考模式测试，例如：

```powershell
.\.local\runtimes\python\python.exe -B -X utf8 scripts/test-backend.py -q tests/test_session_protocol.py tests/test_json_schema_shadow.py tests/test_reasoning_modes.py
```

若改动涉及调度、会话或其他调用方，再补对应回归；涉及前端协议消费者才补前端测试和类型检查，需要检验产物闭包时再构建。完整套件与发行验证的选择统一见[测试、启动与现场验收入口](../testing/operations-and-quality.md)，不因本页曾列过完整命令而重复执行全部后端测试和桌面构建。

真实 provider 验收必须从 `SessionRuntime.start_listening()` 的生产装配进入；可以用 fake ASR/TTS 控制输入输出边界，但不能只调用 runtime 私有方法冒充端到端结果。

## 排障记录要求

LLM context audit（大语言模型上下文审计）默认写入 `.local/cache/logs/voice-server-llm-context.jsonl`（本机上下文日志），通过 `conversation_id`（会话标识）、`request_id`（请求标识）、`turn_id`（轮次标识）和 `wire_sha256`（请求正文摘要）关联请求和终态。日志可以包含真实会话文本，不能提交到仓库；API key（接口密钥）和 Authorization header（鉴权请求头）永远不得写入。

资料冻结并确认消费后，正文审计和普通控制日志沿已有后台队列留档，模型派发不等序列化、哈希或写盘。请求与终态通过 `request_attempt_id`（本次派发编号）关联；`llm.context` 中的 `context_digest`（正文摘要）允许为空，`audit_status=queued` 仅表示已入队。审计失败不撤销消费或触发模型重试，导出和退出沿原后台排空入口收拢；主责边界见[主语音实时链路手册](../development/realtime-voice.md#各阶段的交接)。

非法 JSON、恢复耗尽、缺少 terminal event 或供应方能力变化，先更新 `.local/reports/current/known-issues.md` 中对应事项。恢复或回滚契约发生变化时同步更新本手册。
