# 主麦克风连续识别与业务轮次

主麦克风在 ASR 持有输入权期间连续送音，包含静音、播放期间和打断确认期间的所有有效采样。业务轮次按现有 VAD、回声保护、打断确认和声纹规则认领识别结果。音频接收、模型窗口、结果发布和唯一 400 毫秒主模型调度分别推进。

## 输入与采样时钟

本机 `ProcessAudioCapture` 在独立输入进程中打开一次麦克风，复用原 AEC、降噪和系统播放参考。处理后的每帧直接送入 ASR，同时向核心的 `CapturePort` 提供同源副本。帧携带原采样坐标、ADC 时间、近端人声和前处理状态，核心在消费时读取该帧快照。物理驱动溢出和副本队列缺口沿现有连续性恢复入口处理。

设备回环网关由受管子进程持有实际监听端口。`/v1/media` 复用原签名、设备租约和协议校验，在核心确认本次媒体会话后，由网关持续解码远端音频、更新设备时钟、向 ASR 送音并提供核心副本。其他网关连接按原请求交给核心。播放命令、客户端 TTS 以及设备终态继续由核心的原业务所有者结算。

输入进程只在获得 ASR 来源身份后发送。KWS 唤醒使用检测结束的采样位置交接，保留授权后缀。停听、退回 KWS、设备切换和来源故障撤销原身份。每次重新授予生成新的来源编号和凭据，旧连接的迟到结果不能恢复新输入。

采集副本使用现有 64 帧调度余量。ASR 发送使用独立有界队列，队满时暴露采样缺口。核心暂停不阻止输入进程向 ASR 发送。新旧所有权交接时允许在源侧读取已有的有界唤醒后缀。

## 来源与轮次协议

新增消息在现有 ASR 连接中登记。源音频连接与核心控制连接通过随机的 `stream_id` 和 `token` 关联。同一来源固定两个连接的职责。健康响应的 `continuous_stream` 表示连续协议能力，缺少该能力的外部 worker 继续使用原逐轮接口。

| 消息 | 生产者 | 内容与作用 |
|---|---|---|
| `stream.start` | 输入进程 | 来源身份与 `origin_sample`，建立本次连续采样起点 |
| `stream.audio` | 输入进程 | 来源身份、`start_sample`、PCM 和发送时间，持续顺序送音 |
| `stream.stop` 或源连接结束 | 输入进程或已绑定核心 | 结束并回收该来源；核心撤权不等待源连接关闭 |
| `stream.prime` | 核心 | 从已观察到的声学起点提前准备私有识别 |
| `stream.claim` | 核心 | 原 ASR 子会话编号、输入代次和起点，认领本轮结果 |
| `stream.finalize` | 核心 | 该子会话、代次和结束采样位置，执行真实尾稿刷新 |
| `stream.release` | 核心 | 释放该轮关联，来源继续接收音频 |

旧 `audio.chunk`、`audio.segment`、`turn.finish` 以及参考音频和程序音入口继续使用原契约。普通连续控制消息单向投递，健康检查沿既有开始与恢复入口执行。

## 识别和文字发布

流式 Paraformer 沿用 480 毫秒窗口。每个模型窗口的新增文字经过现有实时标点，认领后的累计正文通过原 `asr.partial`、`asr.final` 回调进入声纹、热词和分段器。`segments` 坐标相对于该轮认领起点，结果另携带来源编号、输入代次和绝对 `end_sample`。

界面和悬浮字幕共用 `input.updated.text` 的累计显示正文及运行快照。显示正文复用已就绪、能与当前准入原文连续匹配的热词修订前缀，并保留已标点、尚未封口的尾部；后续草稿继续沿用匹配的前缀，合法识别回退时撤销失配部分。正式分段仍通过原句编号、修订号和 `USER_SEGMENT_UPDATED` 进入调度，字幕投影复用本轮已有处理结果。

来源清楚且句前为数字静音时可以复用连续缓存。前序已有其他声音时从相应起点提前准备独立缓存。业务开轮仅传边界，已识别的本轮结果立即可用，后续文字按窗口持续发布。VAD 段尾保留原停顿分段能力，SmartTurn 和原静默、最长输入条件关闭普通文字出口。

核心可能晚于独立 ASR 消费音频。适配器按来源、代次和采样游标暂存超前回调，业务帧处理完后唤起一个顺序结果任务。热词、声纹准入和结果发布在该任务中执行。已经关闭的轮次丢弃普通草稿，只接收本轮真实尾稿回执。

声学缓存的最近八个窗口检查点留在实际模型子进程中。检查点与流式标点状态配对，真实尾稿复制相应状态并刷新尾部。源 PCM 按最长 62 秒轮次及 3 秒交接余量有界保留，独立缓存和已消费结果随轮次释放。长静音或达到缓存周期时更新主识别缓存，绝对采样位置持续前进。

模型仍使用 FunASR 的 `cache`、`is_final` 和既有分窗参数。缓存分叉是本项目在模型子进程内实现的适配，依据固定版本的 [Paraformer 流式实现](https://github.com/modelscope/FunASR/blob/v1.4.14/funasr/models/paraformer_streaming/model.py)，不依赖模型提供词级强制对齐。

主麦克风窗口和实际用户工作优先。程序音沿既有空闲许可使用相同模型，在声学候选或用户工作出现时让渡。持续来源缓存本身不占据业务准入。

## 上层交付和故障

正式正文沿原 `USER_SEGMENT_UPDATED` 和 `USER_INPUT_FINALIZED` 进入 400 毫秒检查点，保留分段身份、修订号、`runtime.input_status` 和定稿触发字段。私有连续累计稿留在识别侧，被拒绝轮次的历史详情只保存可公开的正文。打断结算仍使用原播放键与真实设备输出事实。

等待真实 final 超过 1.6 秒预算时结束本轮，保留已派发的合法分段和超时通知，不把草稿标为 `asr_final`。该预算为四个 400 毫秒心跳周期，计时独立于心跳，不等待下一检查点才回收。迟到结果只清理旧关联，来源继续收音。真实空 final 仍作为收尾回执处理。来源故障沿已有 ASR 断开与一次恢复流程处理，物理采集失败沿原音频故障处理。

相关入口见 [主语音实时链路](../development/realtime-voice.md)、[实时标点](../guides/streaming-punctuation.md)和[设备媒体架构](distributed-device-runtime.md)。回放复用 [真实流式识别工具](../../scripts/benchmark_asr_streaming.py)，验收按[受影响范围](../testing/operations-and-quality.md#按改动选择验证范围)选择。

## 实现入口

| 职责 | 入口 |
|---|---|
| 本机采集、前处理及核心副本 | [独立输入进程](../../voice_terminal/audio/input_process.py)、[本机设备工厂](../../voice_terminal/devices/local.py) |
| 远端媒体接收、时钟及核心桥接 | [网关进程](../../voice_terminal/server/gateway_process.py)、[媒体来源](../../voice_terminal/server/media_source.py)、[原鉴权与业务路由](../../voice_terminal/server/http_api.py) |
| 两类输入共用的连续 ASR 发送 | [来源发送器](../../voice_terminal/asr/source_stream.py) |
| 连续识别、区间认领及模型检查点 | [连续来源与识别缓存](../../voice_terminal/asr/continuous.py)、[流式模型](../../voice_terminal/asr/streaming_model.py)、[模型子进程](../../voice_terminal/model_process.py) |
| 所有权与原 ASR 回调适配 | [输入所有权](../../voice_terminal/controller/input_ownership.py)、[连续输入适配](../../voice_terminal/controller/continuous_input.py)、[原实时控制器](../../voice_terminal/controller/realtime_controller.py) |

旧逐轮协议用于既有调用方和配对回放；新主链同一轮只由连续适配发布正文。设备路由继续从原采集工厂切换本机与远端，不要求上层维护第二套输入轮次。
