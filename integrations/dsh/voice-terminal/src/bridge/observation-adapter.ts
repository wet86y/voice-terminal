/** 语音绑定适配器：仅在请求副本中投影周期图片，保留原生工具与推理回放字段。 */
import { DeepSeekAdapter } from '@deepseek-ai/dsh-llm-deepseek'
import type { DeepSeekAdapterOptions } from '@deepseek-ai/dsh-llm-deepseek'
import type { GenerateOptions, PreparedAdapterCall, StreamChunk } from '@deepseek-ai/dsh-llm'

/** ObservationProjection（观察请求租约）：停止/取消流时统一释放本地与云端引用。 */
export interface ObservationProjection {
  readonly options: GenerateOptions // options（复制并完成临时图片投影的请求参数）。
  release(): void | Promise<void> // release（释放本次请求持有的周期材料）。
}
export type ObservationProjector = (options: GenerateOptions) => Promise<ObservationProjection>

/** 两个公开请求入口都经过同一投影；不能依赖修改已冻结的llm/stream事件参数。 */
export class VoiceObservationAdapter extends DeepSeekAdapter {
  constructor(dependencies: DeepSeekAdapterOptions, private readonly project: ObservationProjector) {
    super(dependencies)
  }

  override async prepareCall(provider: string, model: string, signal?: AbortSignal): Promise<PreparedAdapterCall> {
    const prepared = await super.prepareCall(provider, model, signal)
    return { ...prepared, stream: options => this.projectedStream(options, prepared.stream) }
  }

  override stream(options: GenerateOptions): AsyncIterable<StreamChunk> {
    return this.projectedStream(options, projected => super.stream(projected))
  }

  private async * projectedStream(options: GenerateOptions,
    invoke: (projected: GenerateOptions) => AsyncIterable<StreamChunk>): AsyncGenerator<StreamChunk> {
    options.signal?.throwIfAborted()
    const lease = await this.project(options)
    try {
      options.signal?.throwIfAborted()
      yield* invoke(lease.options)
    } finally {
      await lease.release()
    }
  }
}
