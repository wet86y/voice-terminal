// See Now（持续看屏）0.2.6，固定提交 59c4d1a1b4bab0f6efec896f8bed578c352aca23。
// 仅抽取评分、确认和选帧；封图由本项目管理。参见同目录 LICENSE/NOTICE。
import { BAR_WINDOW, SCAN_H, SCAN_W, bgBorderChanged, bgKeep, createScorer, scorePair } from './cuts.js';
import { createTiers, applyStrategy } from './tiers.js';
export const DEFAULTS = Object.freeze({
  // 798 而不是 800：宽度向下对齐 42（patch 格），面积只少 0.25%，每张省 11 token。
  // runner 总会显式传 SIZES 里的值，这三个只是单独用 pipeline（测试/离线）时的兜底。
  width: 798,
  height: 450,
  fps: 12,
  /**
   * 把"按帧的窗口"折算成"按秒"（保持秒数不随 fps 变）。
   *
   * 阈值（切点/积分/兜底/档位密度）本来就全是秒，帧率无关；但有三处内部窗口是
   * 按**帧数**写的 —— 因为本仓一直固定 12fps，帧数 = 时间，写死也没人发现：
   *
   * | 参数 | 默认 | 12fps 下 |
   * |---|---|---|
   * | `smoothFrames` | 6 帧 | 0.5 秒 |
   * | `BAR_WINDOW` | 24 帧 | 2 秒 |
   * | `cutBgWindow` | 6 帧 | 0.5 秒 |
   *
   * 一旦 `fps` 不是 12（手机端是 8/15/30 档位），照抄就是"窗口时长随帧率变"：
   * 15fps 下平滑只剩 0.4 秒、黑边窗 1.6 秒。打开这个开关按 `帧数/12×fps` 折算，
   * **秒数恒定**。默认 `true`，但 `fps: 12` 时折算系数正好 1，行为逐位不变。
   */
  timeNormalizeFrames: true,

  /**
   * 切点：绝对值门槛 + 尖峰比 + 不应期。
   *
   * **25 → 15 → 7。** 25 是 storyboard 的口径（影视剪辑的硬切），实时屏幕这边差了一个数量级。
   * 同一条 12fps 链路上量"每 2 秒硬切一张照片"，门槛与命中数的关系：
   *
   * | 素材 | 换图那一帧的分 | 该有几刀 | 25 | 15 | **7** | 5 |
   * |---|---|---|---|---|---|---|
   * | 差异明显的照片 | 46.6~63.4 | 6 | 5 | 5 | 5 | 5 |
   * | 色调接近的照片 | 16.0~17.9 | 6 | **0** | 5 | 5 | 5 |
   * | 极相似（裁切差 8px） | 7.3~8.2 | 6 | **0** | **0** | 5 | 5 |
   * | 只改亮度 | 5.3 | 6 | 0 | 0 | 0 | 2 |
   * | 连续运动（合成片） | 峰值 11.7 / 中位 3.7 | 0 | 0 | 0 | **0** | 0 |
   * | 缓慢缩放 | 峰值 13.6 | 0 | 0 | 2 | 2 | 2 |
   * | 滚动网页 | 30~42 | — | 5 | 5 | 5 | 5 |
   * | 光标在静止画面移动 | 峰值 **0.7** | 0 | 0 | 0 | 0 | 0 |
   *
   * ## 默认取 12，而不是 7
   *
   * 7 能清掉全部 7 分以上的漏判，但那是**为了最难的素材**（7.3 分的极相似照片）定出来的。
   * 对日常屏幕它太敏感：切窗口、滚网页、点菜单都能过线，于是"每 8 秒叫一次"——
   * 用户实报"回复太密集、太烧钱"。
   *
   * 所以 7 改成**可选项**（`pace:"dense"`，见 runner.js 的 PACES），默认回到 12：
   * 幻灯片的正常切换（16 分以上）照抓，日常操作不再碎。
   *
   * ## 为什么不能"只留尖峰判据"（`cutAbs` 直接归零）
   *
   * 尖峰是**相对**的：`s > 2.5 × max(1, 前后帧)`。在低分区它同样成立 ——
   * 实测缓慢缩放那段有两帧 `s=13.6`、前后邻居只有 1.1 / 1.3，门槛算出来是 3.3，
   * **尖峰判据完全放行**。也就是说没有绝对地板的话，缓慢的持续运动会被切成一块块。
   * 地板负责区分"这是很大的变化"和"这只是动了一下"，尖峰负责区分"这是一下子"
   * 和"这是一直在动"。两个都要。
   *
   * 顺带一个反直觉的数：**光标移动只有 0.7 分**。静止桌面上真的什么都没有时，
   * 分数就是 0.00（屏幕采集近似无损）。所以地板不防光标 —— 它防的是持续运动。
   *
   * ## 漏判为什么不只是"少一帧"
   *
   * 判不出切点就落到积分，而积分是给**连续运动**标定的
   * （中等运动 4 分/帧 × 12fps × 3 秒 = 144）。幻灯片是"1 帧有值 + 23 帧归零"，
   * 每 2 秒只进账十几分 —— 要换 8~9 张照片才攒够一帧，看着就像"根本没反应"。
   */
  cutAbs: 12,
  cutSpike: 2.5,
  /**
   * 尖峰判据的**绝对地板**：`s` 除了要比前后两帧高 2.5 倍，还得够到这个数。
   *
   * 默认 0 = 不额外要求（行为和以前完全一致）。给 action 档用：那一档把倍率降到 1.5
   * （动作游戏里"前后两帧"本身就很高，2.5 倍根本凑不出来），倍率一松就必须靠绝对地板
   * 兜住噪声，否则满屏都是切点。
   */
  cutSpikeAbs: 0,
  cutMinGap: 0.4,

  /**
   * 运动补偿切点（mc）：整屏平移能被邻域吸收，换镜头不能。这是"运镜中切机位"的
   * 直接证据，不靠绝对分台阶。
   *
   * - `cutMcRadius` 默认 4：实测随机纹理平移 8 格时，radius=2 的 mc 高达 194，
   *   radius=4 只有 5；快速运镜因此不会被当成切点。
   * - `cutMcAbs` 默认 60：B 站游戏片里真切点 30.33s（abs 23.2 / mc 121）、
   *   39s（abs 35.5 / mc 68）能过；UI 面板变化（abs 6~12 / mc 10~18）不过。
   * - `cutMcMinScore` 是绝对分地板，挡住纯 UI 小变化；0 关闭整条路径。
   */
  cutMcRadius: 4,
  cutMcAbs: 60,
  cutMcMinScore: 6,
  /** 尖峰切点也要有 mc 覆盖，避免在真切换前 0.4s 的过渡帧先切一刀；0=不查。 */
  cutSpikeMcAbs: 20,

  /**
   * 相似构图/相似主体的弱切点。
   *
   * 这类切点整屏平均分只有 7~8（低于 cutAbs=12），但前后邻居接近 0 ——
   * 不是“运动”，而是孤立的一下子。给一个更低、但要求**更尖**的绝对地板：
   * 6 分以上、高于前后邻居 3 倍，且 mc 覆盖率 ≥8、变化包围盒 ≥20、包围盒填充率 ≥0.2。
   * 只改亮度（约 5.3 分）不会被误判；B 站 UI 小面板 mc 只有 1~18，bbox 虽大但很稀
   * （填充率 0.01~0.11），会被填充率挡掉；真正的相似构图主体占 20×10，填充率约 0.4。
   * 0 = 关闭。
   */
  cutIsolatedAbs: 6,
  cutIsolatedSpike: 3.0,
  cutIsolatedMcAbs: 8,
  cutIsolatedMcBBox: 20,
  cutIsolatedFill: 0.2,

  /**
   * 背景模型 / 前景运动抑制。
   * 稳定背景格被改掉的比例（bgStats 的 score，0–255）低于 `cutBgAbs`，
   * 且变化区域没有盖满有效画面高度（`mcSpanY / activeY < cutBgMaxSpanY`，上下黑边不计）时，
   * 视为手/勺子/遮挡物这类前景运动，不切。只在分数低于 `cutBgMaxScore`
   * 且不是孤立弱切点时启用；真正切镜头会把稳定背景整片换掉（几百），
   * 前景运动只换一部分（几十）。`cutBgMinCells` 太少时不可信，直接不启用；
   * `cutBgMaxChanged` 是绝对变化格数上限：稳定背景格很多时，比例低也可能已经是
   * 真切镜头（实测开箱视频 18.67s 比例 89/255，但变了约 700 格），这类不挡。
   */
  cutBgAbs: 100,
  cutBgMaxScore: 60,
  cutBgMinCells: 128,
  cutBgMaxChanged: 600,
  cutBgMaxSpanY: 0.85,
  cutBgWindow: 6,

  /**
   * 未来帧确认（只用于高分候选）：
   * 高分镜头可能把大面积前景运动当切点；等 `cutFutureDelay` 秒后，
   * 再看候选帧改掉的格子有多少还没回到参考背景（最近 `cutFutureRefWindow` 帧）。
   * 低于 `cutFutureKeep` 的判为短暂前景运动，不切。真正换镜头在新场景里稳定下来，
   * keep 很高；候选帧前的前景离开（画面回到旧背景）也会被 `bgKeep` 抓到。
   * 高分前景停住时，外圈通常还是旧背景（`bgBorderChanged`），
   * 背景变化不算整片且外圈几乎不动时也判为前景。
   * 0 = 关闭未来帧确认。
   */
  cutFutureDelay: 0.5,
  cutFutureMinScore: 60,
  cutFutureKeep: 100,
  cutFutureMinChanged: 64,
  cutFutureRefWindow: 24,
  /** 外圈变化低于这个值（0–255）且背景仍稳定时，判为停住的大面积前景。 */
  cutFutureBorderMax: 10,
  /** 低/中分候选若背景仍有一块没变，也做未来帧确认。**0 = 整条关闭低分未来帧确认**。 */
  cutFutureLowBgMax: 160,
  /** 低/中分候选的外圈被改掉多少（大面积前景盖到边缘）才值得未来确认。 */
  cutFutureLowBorderMin: 60,
  /** 稳定背景格数太少时，优先怀疑大面积前景，而不是整屏新场景。 */
  cutFutureLowStableMax: 700,
  /** 低/中分候选的 keep 门槛更宽：只有一部分旧背景回来就可能是前景/移动。 */
  cutFutureLowKeep: 210,
  /** 稳定背景特别少的候选（大量前景占住画面）门槛再宽一点，避免 198/210 的薄余量。 */
  cutFutureLowStableTight: 300,
  cutFutureLowKeepTight: 220,
  /** bg 很高但稳定背景极少时，也可能是整屏前景；仍然给一次未来帧确认。 */
  cutFutureLowBgHigh: 220,
  /** 低分候选也要有参考背景模型才能做上面这次确认。 */
  cutFutureBuildMinScore: 12,

  /**
   * 运动中的切机位。
   *
   * 原 spike 要求 `s > 2.5 × max(前,后)`；机位切换前后都有人在动/镜头在摇时，
   * 前后分也很高，真切点反而被 2.5 倍卡掉（实测 117 分，前后 73/54，只到 1.6 倍）。
   * 这里额外允许“绝对分够高 + 比邻居高出一截”的台阶：
   *   0 = 关闭；默认 80 分、跳 12 分、至少 1.5 倍。
   */
  cutJumpAbs: 80,
  cutJumpMargin: 12,
  cutJumpRatio: 1.5,

  /**
   * 积分取帧（伪切点）：沿时间**累加画面变化量**，累够就录一帧、清零。
   *
   * 这就是 Storyboard 的算法，不是等间隔抽样。区别在于**阈值是固定的绝对值**：
   *
   *     need = REF_SCORE × fps × integralSeconds
   *
   * 画面动得快 → 每帧分高 → 很快累够 → 密集出帧；
   * 画面静止   → 每帧分趋近 0 → 永远累不够 → 一帧都不出。
   *
   * 早先这里是 `阈值 ∝ 平均变化量`（`motionExp` 那套），那样阈值永远跟着画面一起涨，
   * 结果**不管画面动得多快都是固定 N 秒一帧** —— 等于把积分退化成等间隔抽样，
   * 已经把 `motionExp` 删了。
   *
   * `integralSeconds` 的语义：**一段"中等强度"画面，攒够这么多秒才算一个采样点**。
   * 不是"每 N 秒取一帧"。
   */
  integralSeconds: 3,
  /** 两帧之间至少隔这么久 —— 这是"最快不超过半秒一帧"的**硬上限**，不是出帧节奏。 */
  markMinGap: 0.5,
  /** 画面完全静止时的兜底：这么久都没出帧就给一张，否则模型会一直拿到"没更新"。 */
  silentFloorSec: 20,
  /**
   * **按出帧节奏自适应**（比按活跃度更直接）：兜底 = clamp(k × 近期出帧间隔, floorMin, floorMax)。
   *
   * 为什么按间隔而不是按活跃度：分数高的地方本来就会连续出帧，低谷期才需要兜底；
   * 而"平时 2 秒一张、突然 8 秒没动静"正是该补一张的信号。
   * 静态画面下近期间隔会被拉长到 floorMax，等价于旧行为。
   *
   * 0 = 关闭（用固定 silentFloorSec）。
   */
  floorGapK: 0,
  /**
   * 自适应兜底的上下界（秒）。**必须给默认值**：`PACES` 里三档都显式传了，
   * 但直接 `createPipeline({floorGapK: 2})` 时它们是 undefined，
   * `Math.min(undefined, …)` 得到 NaN → `elapsed >= NaN` 永远 false →
   * **兜底帧一帧都不会出**（画面静止时就再也不给图了）。这种静默坏死最难查。
   */
  floorMin: 2,
  floorMax: 20,
  /** 和上一张留下的帧差小于这个分就不留（0–255 刻度，见 cuts.js）。 */
  dupMin: 8,

  /**
   * 打分口径：'abs' = 逐格 HSV 差均值（历史行为）；'mc' = 运动补偿后的"变了多少格"占比（×255）。
   *
   * mc 的用处是**把"整屏在动"和"换画面"分开**：游戏/高速画面里前者会把 abs 分数顶满，
   * 而 mc 只统计"邻域里找不到对应"的格子，运动被吸收掉。实测（storyboard 侧，同一判定）
   * 短视频 69.8→74.4、纪录片 86.1→89.4。
   *
   * 默认 'abs'：阈值（cutAbs / 积分 / 下限）都是按 abs 刻度标定的，切到 mc 需要重新标定。
   */
  scoreMode: 'abs',
  mcTau: 15,
  mcRadius: 2,
  /**
   * 亮度归一 + 黑边补偿（`cuts.js` 的 `normalizeScore`）：把绝对分换算到"参考亮度、
   * 无黑边"的刻度上，让 `cutAbs: 12` 在夜戏和亮画面里指的是同一件事。
   *
   * **默认开**，理由有证据：暗场真切点只有约 5 分（门槛 12 永远够不着），2.39:1 的片子
   * 加黑边后 9 个硬切从 9/9 掉到 7/9。亮场（V ≥ 160）gain 恒等于 1、无黑边时 barFrac = 0，
   * **逐位返回原分数** —— 也就是说这个开关对正常素材是 no-op。
   *
   * `false` = 完全回到 0.1.3 的行为（回滚通道，`~/.dsh/see-now.json` 的
   * `"scoreNormalize": false`）。只影响 `scoreMode: 'abs'`；`mc` 是另一套刻度，不动。
   */
  scoreNormalize: true,

  // 档位
  dtFrames: 12,
  smoothFrames: 6,
  /**
   * 档位阈值表：`docx`（默认，照抄 docx 的七道 × 30）或 `perceptual`
   * （按人眼瞬时记忆 / 主观现在的实测时长重排，见 `tiers.js` 的 `PERCEPTUAL_THRESHOLDS`）。
   * 只影响"密度 → 档位"这一段，切点和拼图不动。
   */
  tierCurve: 'docx',
  /**
   * 七道阈值自己填（帧/秒，严格递增）。**填了就以它为准**，`tierCurve` 只当名字用 ——
   * 设置页选「自定义」时走这条路。非法值在 `tuning.js` 那边就被挡掉了，这层不重复校验。
   */
  tierThresholds: null,
  /**
   * 档位怎么算：
   * - `density`（默认）：看过去 1 秒**平均每秒几帧**（邻域密度，走 EMA）；
   * - `weight`：出图时按这一帧的变化分切面积（见 `seqOf`）—— 才有"同一张图里大小对比"。
   *
   * 两者都是"尺寸 = 重要性"的近似：模型没有瞬时视觉，格子大小是唯一能说
   * "这一刻值得端详 / 只是扫过去"的通道。
   */
  tierMode: 'density',
  /**
   * 排布算法：`rows`（默认，按行流式 + DP）或 `skyline`（天幕，按最低可放位置塞）。
   *
   * 行式在**尺寸均匀**时最优；一旦尺寸混排（`tierMode:'weight'` 就是），一行凑不满
   * 就整块留空。天幕把小的叠在大的旁边，洞没了，代价是布局不再是整齐的行。
   */
  packMode: 'rows',
  strategy: 'native',
  /**
   * `strategy: 'custom'` 时的查表（档位 1..8 → 目标档位）。
   * 其它策略忽略它 —— 那份表只对"逐档自定义"有意义。
   */
  tierMap: null,
  /**
   * **积分假切点的档位加成**（照抄 storyboard 的 `MARK_BOOST`，但加了帧数门槛）。
   *
   * 真切点是"换镜头"，假切点是"这一段一直在变、攒够了才切"——后者没有硬边界，
   * 一帧代表不了多久，所以给**更小的格子**（档位数字越大格子越小，1/k²）。
   *
   * ## 为什么不能像 storyboard 那样无条件加
   *
   * storyboard 是批量出图，压小档位还有 `fillGaps` 补位；实时是逐帧追加，压小就散。
   * 实测同一段 30 秒素材：
   *
   * | 帧密度 | boost=2 | boost=0 |
   * |---|---|---|
   * | 稀（4.5 帧/张） | fill 63% | **fill 94%** |
   * | 密（5 帧/张）   | **1296 token/分 · 43/帧** | 1728 token/分 · 58/帧 |
   *
   * 帧稀的时候压档是白扔画布（格子小了一圈，帧数没多）；帧密的时候压档才真的
   * 多塞帧、省 token（每张 216 token 是固定的，塞 5 帧比塞 4 帧便宜 26%）。
   *
   * 所以加成只在"这张图有 `boostMinFrames` 帧以上"时才生效 —— 这个判断放在
   * `flush()` 里，因为那时才知道最终几张。
   */
  markBoost: 2,
  /** 兜底帧也压一档：它是"实在没东西可看，凑一张"，不该占大格子。 */
  floorBoost: 1,
  /** 满这么多帧才应用上面两项加成（帧太少时压档只会浪费画布）。 */
  boostMinFrames: 4,

  // 截断
  maxWaitSec: 15,
  flushGain: 0.015,
  maxFrames: 40,
  /**
   * 箱子代价。**实时场景必须远大于 1**：
   * storyboard 是批量出图，多开一张只是多花一张图（默认 222 token）；实时一次只发一张，
   * 「排成两张」等于把半张图扔掉。默认 1.02 会让「两个 1 档帧」直接判成两张各 100%
   * （实测：25 秒素材出 9 张，每张 1 帧）。给到 1000，DP 就只会往一个箱子里压。
   */
  binCost: 1000,
  /**
   * **为了凑行高，最多允许裁掉多少画面**（0 = 一格都不裁，0.1 = 最多裁 10%）。
   *
   * 排布器原来允许一格比画面宽/窄 30%，靠 cover 把溢出那一维裁掉 —— 那是拿真画面换张数：
   * 混合档位的一张图里，多数格子会少掉 10~23% 的画面（左右或上下）。裁掉的那部分
   * 模型**永远看不到**，不只是"糊一点"。
   *
   * **默认 0**：一格都不裁。实测（400 条随机档位序列、binCost 1000、单张装帧数）：
   *
   * | maxCrop | 平均每张装 | 相对不裁 |
   * |---|---|---|
   * | **0** | **8.28 帧** | —— |
   * | 0.10 | 8.35 帧 | +0.8% |
   * | 0.20 | 8.70 帧 | +5.1% |
   * | 0.30（老行为） | 9.02 帧 | +8.9% |
   *
   * 也就是说：**裁掉 10% 的画面只换来 0.8% 的装帧数**，20% 才换 5%。实时场景一张图
   * 才 200 出头 token，多 flush 一次的代价很小，而裁掉的那圈画面模型**永远看不到**。
   * 所以默认不裁；想要老行为的人在 `~/.dsh/see-now.json` 写 `"maxCrop": 0.3`。
   */
  maxCrop: 0,
  /** 出图队列深度。0 = 不丢（离线跑用），线上是 1：宁可丢老画面，不给模型看十几秒前的事。 */
  queueDepth: 1,
  /**
   * 变化日志：交付时在图下面附一段「这期间屏幕怎么动的」（时间/变化分/方位）。
   *
   * 默认关 —— 它给交付文本加约 100 token，属于"按需打开"的能力，不该改所有人的
   * 默认成本。`queueDepth: 1` 挤掉的画面恰恰是这条日志唯一能补回来的东西。
   */
  changeLog: false,
  /** 变化日志最多留多少条（超出丢最旧）。60 条 ≈ normal 档十几分钟。 */
  changeLogMax: 60,
  /** 只发一帧就截断。刚开/刚换清晰度时用：让模型马上拿到"现在是什么"，不用等攒满一张。 */
  oneShot: false,
  /**
   * 图底下那条音轨（响度柱 + 切点刻度）。
   *
   * `audio` 是取数回调 `{levels(wallFrom, wallTo) → {step, db[]}}`，由 runner 从
   * 听声音那条链接过来；没有它就只能画刻度、画不出柱子。`false` = 彻底不要。
   *
   * 代价：条高 = 画面占行后剩下的余量（450 余 12、600 余 30），**不跨行**所以 token 不涨。
   */
  audioStrip: true,
  audio: null,
});

/**
 * 参考强度（0–255 刻度）：一段"中等强度"画面每帧的变化分。
 *
 * 标定自本机素材（`scripts/sim.mjs` 打印的"运动强度"就是它）：
 *   真屏幕静止      0（完全不动，分数就是 0）
 *   合成动画素材    4.4 / 5.5
 *   网页滚动、视频  8–20（估计，下同）
 *   快速切窗口      40+
 *
 * 所以取 4：轻微运动能出帧，完全静止仍然出不了 —— 这才是积分该有的样子。
 * （取 8 时那两支素材要 4.4 秒才够一个采样点，实测 30 秒只出 3 帧，太稀。）
 */
export const REF_SCORE = 4;

export function createDetector(opts = {}, onSelected = () => {}) {
  const o = { ...DEFAULTS, ...opts };
  const { width, height, fps } = o;
  /** 排布的裁切预算（0..0.9）。`maxCrop` 是"最多裁掉多少"，两个方向同一个数。 */
  const cropBudget = Object.freeze({
    cropX: Math.max(0, Math.min(0.9, Number(o.maxCrop) || 0)),
    cropY: Math.max(0, Math.min(0.9, Number(o.maxCrop) || 0)),
  });

  /**
   * region 模式（只抓一块竖屏窗口）：`o.region` 存在时走一套独立的几何。
   *
   * 此时 `width/height` 的语义变成**单格尺寸**（runner 用 layout.cellSize 按
   * 「长边 = 档位长边」算好后传进来），不是整张画布的尺寸 —— 画布尺寸要等
   * 出图时按实际帧数（2 帧 2×1 / 4 帧 2×2）才算得出来。
   * 为 null 时整条老路径（pack 的 DP + coverInto + 16:9 常量）一行不变。
   */
  const regionAspect = o.region ? o.region.w / o.region.h : null;

  /**
   * 按帧数定的窗口 → 当前 fps 下的等效帧数（保持秒数不变）。
   * `timeNormalizeFrames: false` 时原样返回（= 0.1.x 的老口径）。
   */
  const BASE_FPS = 12;
  const normFrames = (frames) => {
    if (!o.timeNormalizeFrames || !(frames > 0)) return frames;
    return Math.max(1, Math.round((frames / BASE_FPS) * fps));
  };

  const scorer = createScorer({
    width, height, scoreMode: o.scoreMode, mcTau: o.mcTau, mcRadius: o.mcRadius,
    gateMcRadius: o.cutMcRadius, bgWindow: normFrames(o.cutBgWindow), bgModel: o.cutFutureDelay > 0,
    bgRefWindow: o.cutFutureDelay > 0 ? normFrames(o.cutFutureRefWindow) : 0,
    scoreNormalize: o.scoreNormalize,
    futureMinScore: o.cutFutureDelay > 0
      ? Math.min(o.cutFutureMinScore, o.cutFutureBuildMinScore)
      : o.cutFutureMinScore,
    barWindow: normFrames(BAR_WINDOW),
  });
  const tiers = createTiers({
    fps,
    // 卷积窗也是**帧数**：12 帧在 8fps 下是 1.5 秒、30fps 下是 0.4 秒，同样要折算
    dtFrames: normFrames(o.dtFrames),
    smoothFrames: normFrames(o.smoothFrames),
    curve: o.tierCurve,
    thresholds: Array.isArray(o.tierThresholds) && o.tierThresholds.length === 7
      ? o.tierThresholds.map(Number)
      : undefined,
  });

  let q = [];                  // 待判的帧（未来帧确认时最多 ~delay*fps 帧）
  let lastScore = null;
  let acc = 0;                 // 积分累加
  let lastCut = -Infinity;
  let lastBound = -Infinity;
  /** 近期"出帧间隔"的滑动平均（按节奏自适应兜底用） */
  let gapEwma = 0;
  let lastKeepT = null;
  let lastSeen = null;         // 最近解出来的一帧（插话时如果本张是空的，拿它兜底）
  let sheetStart = 0;          // 本张第一帧的时刻（maxWaitSec 从这儿算）

  let lastKeptHsv = null;      // 上一张留下来的帧（去重基准）
  let frames = [];             // 本张待发
  let sheets = [];
  /**
   * 切点时刻（相对秒）。只在图上画刻度用 —— `log` 里也有，但那个是离线标定用的全量记录，
   * 长期跑会一直涨；这里只留切点，几百个顶天了。
   */
  const cutTimes = [];
  const log = [];              // 每一帧为什么留下（离线标定用）

  const stats = {
    frames: 0, kept: 0, cuts: 0, marks: 0, floors: 0, dupSkipped: 0,
    sheets: 0,
    /**
     * 留下的帧落在哪些档位：`{1: 3, 3: 12}`。
     *
     * 加它是因为"格子在变"有两级原因（节奏档位 → 密度 → 档位，再由 strategy 偏移），
     * 用户看到图变了却不知道为什么。`status` 报一行分布，能直接看出是"帧太少所以格子大"
     * 还是"映射被改了"。
     */
    tierHist: {},
    scoreSum: 0, scoreN: 0, scoreMax: 0,
    /** 多箱兜底触发次数（>0 说明调用方没切干净，画面会被丢帧而不是糊掉） */
    overflow: 0,
  };

  /**
   * 变化日志：每出一张图记一条**摘要**（不是图）。
   *
   * 为什么要有它：`queueDepth: 1` 在模型没跟上时会把旧图挤掉 —— 模型回来只看到
   * "现在"，不知道刚过去那十几秒屏幕怎么动的。摘要每条几十字节，交付时压在
   * 图下面，模型就能判断"这期间是弹了窗、滚了页，还是根本没动"。
   *
   * 开关是 `opts.changeLog`（`~/.dsh/see-now.json` 的 `changeLog`），默认关：
   * 不改变现有交付体积。键名和 `log` 区分开 —— `log` 是离线标定用的全量记录。
   */
  const changes = [];

  function integralNeed() {
    /**
     * **用基准帧率，不用实际 fps**（2026-11-10 修）。
     *
     * 这个阈值的意思是"这几秒里画面一共变了多少"—— `acc` 累的是每帧的
     * `scorePair`，而那是**绝对差**：帧间隔越短差越小，所以 Σscore 只与**时间**
     * 有关。实测同一段 40 秒素材，8/12/15/24/30fps 的 scoreSum 分别是
     * 5093 / 5092 / 5090 / 5090 / 5090 —— 差 0.06%。
     *
     * 旧写法 `REF_SCORE * fps * 3` 却随 fps 线性涨（96 → 144 → 180 → 288 → 360），
     * 于是高帧率永远攒不够：实测 marks 在 8fps 有 8 个、24/30fps 是 **0 个**。
     *
     * 改成常数后五档都是 144（= 12fps 标定值），marks 变成 3/3/5/5/5。
     * **12fps 下逐位不变**（144 = 144）。
     */
    return REF_SCORE * BASE_FPS * o.integralSeconds;
  }

  function keep(entry, via) {
    // 去重：和**上一张留下来的帧**太像就不留。一镜到底的素材没有切点，积分会被
    // 雨点/树叶/传感器噪声推着一直触发，25 秒能留 9 张几乎一样的画面。
    // cut / floor 不过这道闸：切点本来就是新画面，floor 是兜底不能吞。
    let dup = null;
    if (lastKeptHsv && entry.hsv) dup = scorePair(lastKeptHsv, entry.hsv);
    if (dup !== null && dup < o.dupMin && via !== 'cut' && via !== 'floor') {
      stats.dupSkipped += 1;
      return false;
    }
    tiers.mark(entry.t);
    /**
     * `tierMode: 'density'` —— 档位只由**邻域密度**决定，`keep` 这一层不再看别的信号。
     *
     * （这里删掉过 `dwell`：按"这一段在屏幕上停了多久"给尺寸。五段素材零次胜出，
     * 因为采样间隔是我们自己定的、不携带内容信息。详见 `tiers.js` 里那段注释。）
     */
    const lv = tiers.levelAt();
    // 这里**只按密度给档位**，不加假切点加成 —— 加成要等出图时按最终帧数决定
    // （见 DEFAULTS.markBoost 的实测表）。keep 阶段用它判断"装不装得下"，
    // 用不带加成（更大）的档位是保守的：判装不下而实际装得下，顶多多开一张，不会丢帧。
    const tier = applyStrategy([lv], o.strategy, o.tierMap)[0];
    // `score` / `mcRect` 一起带下去：出图时要拿它们写变化日志（见 `noteChange`）。
    // 以前只留在 `log` 里，而 `log` 是离线标定用的全量记录、不会交付。
    frames.push({
      t: entry.t, buf: entry.buf, tier, via, level: lv, wall: entry.wall, capture: entry.capture,
      score: entry.score, mcRect: entry.mcRect,
    });
    if (entry.hsv) {
      lastKeptHsv ??= new Float32Array(entry.hsv.length);
      lastKeptHsv.set(entry.hsv);

    }
    log.push({
      t: +entry.t.toFixed(2), via, level: lv, tier, score: +(entry.score ?? 0).toFixed(1),
      dup: dup === null ? null : +dup.toFixed(1),
      /**
       * 补偿的中间量。**标定必须看得见它**：只看到 `score` 就分不清"切点多是因为门槛低"
       * 还是"因为 gain 把分数顶上去了"，而这两个的修法完全不同。
       */
      raw: entry.raw === null || entry.raw === undefined ? null : +entry.raw.toFixed(1),
      gain: entry.gain === undefined ? null : +entry.gain.toFixed(2),
      bar: entry.bar === undefined ? null : entry.bar,
    });
    lastBound = entry.t;
    if (via === 'cut') cutTimes.push(+entry.t.toFixed(2));
    if (lastKeepT !== null) {
      const g = entry.t - lastKeepT;
      gapEwma = gapEwma === 0 ? g : gapEwma + (g - gapEwma) * 0.3;
    }
    lastKeepT = entry.t;
    stats.kept += 1;
    stats.tierHist[tier] = (stats.tierHist[tier] ?? 0) + 1;
    if (via === 'cut') stats.cuts += 1;
    else if (via === 'mark') stats.marks += 1;
    else if (via === 'floor') stats.floors += 1;
    onSelected(frames.pop());
    if (log.length > 256) log.shift();
    if (cutTimes.length > 256) cutTimes.shift();
    return true;
  }
  function stillForeground(entry) {
    const guardY = entry.guardY ?? entry.activeY ?? 0;
    if (!entry.futureModel
      || !(guardY >= 0.25)
      || entry.bg === null
      || entry.bg <= 0
      || entry.bg >= 220) return false;
    const border = bgBorderChanged(entry.futureModel, entry.hsv, guardY);
    return border !== null && border.score < o.cutFutureBorderMax;
  }

  /**
   * 低/中分但背景还有一块没被换掉、外圈也没动：可能是大手/产品挡住，也可能是真切。
   *
   * `cutFutureLowBgMax <= 0` 整条关闭低分未来帧确认。
   * 之前它只关低 bg 分支 —— 下面 `highBg`（bg 很高但稳定背景极少）是个独立出口，
   * 排在 `bg >= cutFutureLowBgMax` 之外，所以设 0 关不掉它。
   * 参数名叫 `...Max`、文档写"0 = 关闭"，实际留着一条路进来，是语义漏洞（issue #21 第 3 条）。
   * 高分路径（`score >= cutFutureMinScore`）不受影响，仍由 `cutFutureDelay` 管。
   */
  function lowAmbiguousFuture(entry) {
    if (o.cutFutureDelay <= 0
      || o.cutBgAbs <= 0
      || o.cutFutureLowBgMax <= 0
      || entry.score === null
      || entry.score >= o.cutFutureMinScore
      || !entry.futureModel
      || entry.bg === null
      || entry.bg <= 0
      || (entry.bgStable ?? 0) > o.cutFutureLowStableMax) return false;
    const stable = entry.bgStable ?? 0;
    const highBg = entry.bg >= o.cutFutureLowBgHigh && stable <= o.cutFutureLowStableTight;
    if (entry.bg >= o.cutFutureLowBgMax && !highBg) return false;
    const guardY = entry.guardY ?? entry.activeY ?? 0;
    if (!(guardY >= 0.25)) return false;
    // 外圈也被改变：可能是整屏前景，也可能是真切；只对这种情况做未来确认。
    const border = bgBorderChanged(entry.futureModel, entry.hsv, guardY);
    return border !== null && border.score >= o.cutFutureLowBorderMin;
  }

  function decide(entry, nextScore, nextMc = null, future = null) {
    const s = entry.score;
    if (s === null) { keep(entry, 'start'); return; }

    const px = entry.prev ?? 0;
    const nx = nextScore ?? 0;
    const base = Math.max(1, px, nx);
    const mcOkForSpike = o.cutMcAbs <= 0 || o.cutSpikeMcAbs <= 0
      || (entry.mc ?? 0) >= o.cutSpikeMcAbs;
    const spike = nextScore === null
      || (s > o.cutSpike * base && s >= o.cutSpikeAbs && mcOkForSpike);
    // 运动中的切机位：前后都在动时 spike 的 2.5 倍凑不出来，改用“台阶”
    const jump = s - base;
    const step = o.cutJumpAbs > 0
      && s >= o.cutAbs
      && s >= o.cutJumpAbs
      && jump >= o.cutJumpMargin
      && s >= o.cutJumpRatio * base;
    // 运动补偿：整屏在动但邻域里找得到对应 → 运镜；找不到对应 → 换镜头。
    // 半径 4 的 mc 比“绝对台阶”更直接：真实运动切机位 abs 只有 23 也能过。
    const mc = entry.mc ?? 0;
    const mcBox = entry.mcBox ?? 0;
    const mcFill = entry.mcFill ?? 0;
    const mcCut = o.cutMcAbs > 0
      && s >= o.cutMcMinScore
      && mc >= o.cutMcAbs;
    // 相似构图/相似主体的弱切点：低于 cutAbs，但几乎孤立
    const isolated = o.cutIsolatedAbs > 0
      && nextScore !== null
      && (o.cutMcAbs <= 0 || nextMc === null || nextMc < o.cutMcAbs)
      && (o.cutIsolatedMcAbs <= 0 || mc >= o.cutIsolatedMcAbs)
      && (o.cutIsolatedMcBBox <= 0 || mcBox >= o.cutIsolatedMcBBox)
      && (o.cutIsolatedFill <= 0 || mcFill >= o.cutIsolatedFill)
      && s >= o.cutIsolatedAbs
      && s < o.cutAbs
      && s > o.cutIsolatedSpike * base;
    // 前景运动不是切镜头：稳定背景大部分还在，且变化区域没盖满高度。
    // 只看低/中分事件；孤立弱切点另有区域门槛，不在这里误伤。
    const bg = entry.bg;
    const guardY = entry.guardY ?? entry.activeY ?? 0;
    const fgMotion = o.cutBgAbs > 0
      && s < o.cutBgMaxScore
      && !isolated
      && (o.cutBgMinCells <= 0 || (entry.bgStable ?? 0) >= o.cutBgMinCells)
      && bg !== null
      && bg > 0
      && bg < o.cutBgAbs
      && (o.cutBgMaxChanged <= 0 || (entry.bgChanged ?? 0) <= o.cutBgMaxChanged)
      && guardY >= 0.25
      && (o.cutBgMaxSpanY <= 0
        || (guardY > 0
          ? (entry.mcSpanY ?? 1) / guardY
          : (entry.mcSpanY ?? 1)) < o.cutBgMaxSpanY);
    // 高分候选不能只靠当前帧：等 0.5 秒，看候选帧改掉的稳定背景有没有回来。
    // 大面积前景运动离开/移开 -> keep 低；真正换镜头 -> 新场景还在，keep 高。
    let futureFg = false;
    const lowFuture = lowAmbiguousFuture(entry);
    if (o.cutFutureDelay > 0
      && entry.futureModel
      && (s >= o.cutFutureMinScore || lowFuture)) {
      const fk = future && future.hsv
        ? bgKeep(entry.futureModel, entry.hsv, future.hsv)
        : null;
      const rk = entry.prevHsv
        ? bgKeep(entry.futureModel, entry.prevHsv, entry.hsv)
        : null;
      const keepLimit = lowFuture
        ? ((entry.bgStable ?? 0) <= o.cutFutureLowStableTight
          ? o.cutFutureLowKeepTight : o.cutFutureLowKeep)
        : o.cutFutureKeep;
      const gone = (r) => r && r.score !== null
        && r.changed >= o.cutFutureMinChanged
        && r.score < keepLimit;
      // 前景停住时外圈通常还是旧背景：背景变化不算整片，外圈几乎没动，
      // 就不要等未来帧回来。真正换镜头 bg 很高，不会被这条挡住。
      futureFg = gone(fk)
        || (!lowFuture && gone(rk))
        || (s >= o.cutFutureMinScore && stillForeground(entry));
    }
    if (entry.t - lastCut >= o.cutMinGap
      && !fgMotion
      && !futureFg
      && (mcCut || (s >= o.cutAbs && (spike || step)) || isolated)) {
      lastCut = entry.t;
      acc = 0;                      // 切点之后重新攒（那一帧的分属于跨刀，不算运动）
      keep(entry, 'cut');
      return;
    }

    acc += s;
    if (acc >= integralNeed() && entry.t - lastBound >= o.markMinGap) {
      // 只有**真的录进去**才清零。被去重挡掉时保留累积值 —— 否则这一段的运动量
      // 白攒了，下一个采样点要重新等一整轮（实测会让出帧间隔凭空翻倍）。
      if (keep(entry, 'mark')) { acc = 0; return; }
      /**
       * ⚠️ 被去重挡掉时**不能 return**。
       *
       * `acc` 一旦攒够就永远 ≥ `integralNeed()`，而画面没变时每一帧都会被下面的
       * `dupMin` 挡掉 —— 直接 return 等于把**兜底（`silentFloorSec`）永远屏蔽掉**：
       * 一帧都留不下来，这条管线在静止画面下彻底静止（手机端对着墙角实测：
       * 一箱停在 1 格两分钟，自动看一张也发不出去）。让代码继续往下走，兜底才有机会。
       */
    }
    let floorSec = o.silentFloorSec;
    if (o.floorGapK > 0 && gapEwma > 0) {
      floorSec = Math.min(o.floorMax, Math.max(o.floorMin, o.floorGapK * gapEwma));
    }
    if (entry.t - lastBound >= floorSec) keep(entry, 'floor');
  }

  return {
    push({ t, buf, ...capture }) {
      stats.frames += 1;
      tiers.tick(t);
      const r = scorer(buf);
      const s = r.score;
      if (s !== null) { stats.scoreSum += s; stats.scoreN += 1; if (s > stats.scoreMax) stats.scoreMax = s; }
      // `wall` 是这一帧被处理时的墙上时间（epoch ms）。台词（ASR）只有时间码没有帧号，
      // 对齐只能靠同一个时钟 —— `t` 是"第几秒"，掉帧就漂，不能拿来对字幕。
      const entry = {
        t, buf, capture, score: s, raw: r.rawScore, gain: r.gain, bar: r.barFrac, mc: r.mcScore, mcBox: r.mcBox, mcRect: r.mcRect, mcFill: r.mcFill, mcSpanY: r.mcSpanY, activeY: r.activeY, guardY: r.guardY, bg: r.bgScore, bgStable: r.bgStable, bgChanged: r.bgChanged, bgModel: r.bgModel, futureModel: r.futureModel, prevHsv: r.prevHsv, prev: lastScore, hsv: Float32Array.from(r.hsv), wall: Date.now(),
      };
      lastSeen = entry;
      lastScore = s;
      q.push(entry);
      while (q.length >= 2) {
        const front = q[0];
        if (front.score === null) {
          decide(front, q[1].score, q[1].mc, null);
          q.shift();
          continue;
        }
        const needFuture = o.cutFutureDelay > 0
          && ((front.score >= o.cutFutureMinScore && !stillForeground(front))
            || lowAmbiguousFuture(front));
        const future = o.cutFutureDelay > 0
          ? q.find((e) => e !== front && e.t - front.t >= o.cutFutureDelay) ?? null
          : null;
        if (needFuture && !future) break;
        decide(front, q[1].score, q[1].mc, future);
        q.shift();
      }
    },

    finish() {
      while (q.length) {
        const front = q[0];
        const future = o.cutFutureDelay > 0
          ? q.find((e) => e !== front && e.t - front.t >= o.cutFutureDelay) ?? null
          : null;
        decide(front, q.length > 1 ? q[1].score : null, q.length > 1 ? q[1].mc : null, future);
        q.shift();
      }
      return { ...stats };
    },
    stats,
  };
}
