/** 周期云端附件：独立索引、精确删除和只含文件身份的失败回收记录。 */
import { createHash } from 'node:crypto'
import { lstat, mkdir, readFile, readdir, realpath, unlink } from 'node:fs/promises'
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'
import { DeepSeekFileStore, DeepSeekFilesClient, DeepSeekUploadIndex, DeepSeekFileId, deepSeekFileScope } from '@deepseek-ai/dsh-llm-deepseek'
import type { DeepSeekFileConnection, DeepSeekFilePolicy, DeepSeekFileReference, DeepSeekUploadRecord } from '@deepseek-ai/dsh-llm-deepseek'
import type { RequestImageAttachment } from '@deepseek-ai/dsh-attachment'
import type { VoiceObservationStore } from './observation-store.js'
import { record } from '../shared/json-record.js'

const scopeOf = (connection: DeepSeekFileConnection) => {
  const base = connection.baseURL.replace(/\/+$/u, '')
  const root = new URL(base).pathname.endsWith('/v1') ? base : `${base}/v1`
  return deepSeekFileScope(root, JSON.stringify(Object.entries(connection.headers).sort(([a], [b]) => a.localeCompare(b))))
}
const keyOf = (cycle: string) => createHash('sha256').update(cycle).digest('hex')

class OwnedFileStore extends DeepSeekFileStore {
  // 不能沿用上游按文件名前缀回收其他会话云端文件的配额处理。
  override async reclaimOldestOwned(): Promise<number> { return 0 }
}
interface CycleFiles {
  readonly index: DeepSeekUploadIndex // index（只含当前周期的云端文件映射）。
  readonly store: DeepSeekFileStore // store（官方上传复用实现）。
  leases: number // leases（在途模型请求数）。
  retired: boolean // retired（不再允许新请求）。
}

export class VoiceObservationFiles extends DeepSeekFileStore {
  private readonly cycles = new Map<string, CycleFiles>()
  private readonly retired = new Set<string>()
  private readonly connections = new Map<string, DeepSeekFileConnection>()
  private readonly fallback: DeepSeekFileStore
  private readonly cleanup = new Set<Promise<void>>()
  private readonly cleaning = new Set<string>()
  private recoveryAt = 0
  private closed = false

  constructor(private readonly root: string, private readonly attachments: VoiceObservationStore,
    private readonly observationFetch?: typeof fetch) {
    super({ index: new DeepSeekUploadIndex(join(root, 'unused-index.json')) })
    if (!isAbsolute(root) || resolve(root) !== root) throw new Error('观察回收目录必须为规范化绝对路径')
    this.fallback = new DeepSeekFileStore(observationFetch === undefined ? {} : { fetch: observationFetch })
  }

  acquire(cycleId: string, frozen = false): () => Promise<void> {
    if (this.closed || (this.retired.has(cycleId) && !frozen)) throw new Error('观察云端附件周期已失效')
    let cycle = this.cycles.get(cycleId)
    if (cycle === undefined) {
      const index = new DeepSeekUploadIndex(join(this.root, `${keyOf(cycleId)}.json`))
      cycle = { index, store: new OwnedFileStore({ index,
        ...this.observationFetch === undefined ? {} : { fetch: this.observationFetch } }), leases: 0, retired: this.retired.has(cycleId) }
      this.cycles.set(cycleId, cycle)
    }
    cycle.leases++
    let released = false
    return async () => { if (!released) { released = true; cycle.leases--; await this.collect(cycleId, cycle) } }
  }

  remember(connection: DeepSeekFileConnection): void {
    this.connections.set(String(scopeOf(connection)), { baseURL: connection.baseURL, headers: { ...connection.headers } })
    if (Date.now() >= this.recoveryAt) {
      this.recoveryAt = Date.now() + 10000
      this.track(this.recover())
    }
  }

  override ensureUploaded(version: RequestImageAttachment, connection: DeepSeekFileConnection,
    policy: DeepSeekFilePolicy, signal?: AbortSignal): Promise<DeepSeekFileReference> {
    const identity = this.attachments.cycleOf(version.attachment)
    if (identity === undefined) return this.fallback.ensureUploaded(version, connection, policy, signal)
    const cycle = this.cycles.get(identity)
    if (cycle === undefined || !cycle.leases) throw new Error('观察上传缺少请求租约')
    this.remember(connection)
    return this.safeRoot().then(() => cycle.store.ensureUploaded(version, connection, { ...policy, expiresAfterSeconds: 604800 }, signal))
  }

  override async invalidate(generations: readonly Pick<DeepSeekUploadRecord, 'variantId' | 'fileId'>[],
    connection: DeepSeekFileConnection): Promise<void> {
    await Promise.all([this.fallback.invalidate(generations, connection),
      ...[...this.cycles.values()].map(cycle => cycle.store.invalidate(generations, connection))])
  }
  override async reclaimOldestOwned(): Promise<number> { return 0 }

  retire(cycleId: string): void {
    this.retired.add(cycleId)
    const cycle = this.cycles.get(cycleId)
    if (cycle !== undefined) { cycle.retired = true; this.track(this.collect(cycleId, cycle)) }
  }

  private track(operation: Promise<void>): void {
    this.cleanup.add(operation)
    void operation.finally(() => { this.cleanup.delete(operation) }).catch(() => {})
  }

  private async collect(identity: string, cycle: CycleFiles): Promise<void> {
    if (!cycle.retired || cycle.leases) return
    this.cycles.delete(identity)
    await this.cleanIndex(cycle.index.path)
  }

  private async recover(): Promise<void> {
    await this.safeRoot()
    const active = new Set([...this.cycles.values()].map(cycle => cycle.index.path))
    for (const name of await readdir(this.root)) {
      if (!/^[a-f0-9]{64}\.json$/u.test(name)) continue
      const path = join(this.root, name)
      if (!active.has(path)) await this.cleanIndex(path)
    }
  }

  private async cleanIndex(path: string): Promise<void> {
    if (this.cleaning.has(path)) return
    this.cleaning.add(path)
    try {
      await this.safeRoot()
      if (dirname(path) !== this.root || !/^[a-f0-9]{64}\.json$/u.test(basename(path))) throw new Error('观察回收记录路径越界')
      try {
        const stat = await lstat(path)
        if (stat.isSymbolicLink() || !stat.isFile()) throw new Error('观察回收记录不能是链接或非普通文件')
      } catch (error) { if ((error as NodeJS.ErrnoException).code === 'ENOENT') return; throw error }
      let parsed: unknown
      try { parsed = JSON.parse(await readFile(path, 'utf8')) } catch { return }
      const value = record(parsed)
      if (value.formatVersion !== 3 || !Array.isArray(value.records)) return
      const index = new DeepSeekUploadIndex(path)
      for (const raw of value.records) {
        const row = record(raw)
        if (typeof row.scope !== 'string' || typeof row.fileId !== 'string' || !/^file-api-[A-Za-z0-9._:-]+$/u.test(row.fileId)
          || typeof row.variantId !== 'string' || !/^sha256:[a-f0-9]{64}$/u.test(row.variantId)
          || typeof row.expiresAt !== 'number' || !Number.isFinite(row.expiresAt)) continue
        const connection = this.connections.get(row.scope)
        if (connection === undefined) continue // 没有原凭据时只保留身份，等待后续恢复或云端有效期。
        let removed = row.expiresAt <= Date.now()
        for (let attempt = 0; !removed && attempt < 3; attempt++) {
          try {
            const client = new DeepSeekFilesClient({ ...connection,
              ...this.observationFetch === undefined ? {} : { fetch: this.observationFetch } })
            await client.delete(DeepSeekFileId(row.fileId), AbortSignal.timeout(5000))
            removed = true
          } catch { if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 800 * 2 ** attempt)) }
        }
        if (removed) await index.remove(scopeOf(connection), [{
          variantId: row.variantId as DeepSeekUploadRecord['variantId'], fileId: DeepSeekFileId(row.fileId) }])
      }
      const remaining = record(JSON.parse(await readFile(path, 'utf8')))
      if (Array.isArray(remaining.records) && (remaining.records.length === 0 || remaining.records.every(raw => {
        const row = record(raw)
        return typeof row.expiresAt === 'number' && Number.isFinite(row.expiresAt) && row.expiresAt <= Date.now()
      }))) await unlink(path)
    } finally { this.cleaning.delete(path) }
  }

  private async safeRoot(): Promise<void> {
    await mkdir(this.root, { recursive: true })
    const normalize = (value: string) => process.platform === 'win32' ? value.toLowerCase() : value
    const stat = await lstat(this.root)
    if (stat.isSymbolicLink() || !stat.isDirectory() || normalize(await realpath(this.root)) !== normalize(this.root)) {
      throw new Error('观察回收目录不能穿透链接')
    }
  }

  async close(): Promise<void> {
    this.closed = true
    for (const identity of this.cycles.keys()) this.retire(identity)
    await Promise.allSettled([...this.cleanup])
    // 最后一个在途请求仍需使用内存中的原认证快照回收其独占文件。
  }
}
