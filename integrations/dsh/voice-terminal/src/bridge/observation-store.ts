/** 临时附件调度器：周期目录、请求租约及官方图片投影，默认持久附件服务保持独立。 */
import { createHash } from 'node:crypto'
import { lstat, mkdir, mkdtemp, realpath, rm } from 'node:fs/promises'
import { isAbsolute, join, relative, resolve, sep } from 'node:path'
import { AttachmentStore, AttachmentId, ImageVariantId } from '@deepseek-ai/dsh-attachment'
import type { ImageAttachmentRef, ImageRequestTarget, RequestImageAttachment, SaveImageAttachment, StoredImageAttachment } from '@deepseek-ai/dsh-attachment'
import { prepareImageFile, commitPreparedImageFile, readImageFile, readRequestImageFile } from '@deepseek-ai/dsh-attachment-local'
import type { Context } from '../shared/services.js'
import { ObservationOwnership } from './observation-ownership.js'

interface TemporaryCycle {
  readonly id: string // id（服务端周期身份）。
  readonly directory: string // directory（仅本周期占用的临时目录）。
  active: boolean // active（是否允许新请求租约）。
  leases: number // leases（在途请求数）。
  bytes: number // bytes（原件和编码缓存的预算占用）。
  readonly assets: Map<string, ImageAttachmentRef> // assets（拼图身份到隔离引用）。
  readonly originals: Map<string, ImageAttachmentRef> // originals（隔离引用到官方原件引用）。
  readonly variants: Map<string, Promise<RequestImageAttachment>> // variants（请求编码缓存）。
  readonly variantBytes: Map<string, number> // variantBytes（磁盘缓存预算，内存不保留成品字节）。
  readonly operations: Map<string, Promise<ImageAttachmentRef>> // operations（同一原件的并发收纳）。
}

const digest = (value: string) => createHash('sha256').update(value).digest('hex')

export class VoiceObservationStore extends AttachmentStore {
  readonly imageLimits
  private readonly cycles = new Map<string, TemporaryCycle>()
  private readonly retired = new Set<string>()
  private readonly creating = new Map<string, Promise<TemporaryCycle>>()
  private readonly references = new Map<string, TemporaryCycle>()
  private readonly cleaning = new Set<Promise<void>>()
  private readonly root: string
  private readonly ownership: ObservationOwnership
  private closed = false
  private readonly budgets = new Map<string, number>() // budgets（服务端为本宿主原件/变体分配的共享预算）。

  constructor(ctx: Context, private readonly fallback: AttachmentStore, root: string,
    private readonly capacityBytes = 1024 ** 3) {
    super(ctx.isolate('attachments'))
    if (!isAbsolute(root)) throw new Error('观察临时附件根目录必须是受管绝对路径')
    this.root = resolve(root)
    this.ownership = new ObservationOwnership(this.root)
    this.imageLimits = fallback.imageLimits
  }

  override validateImage(input: SaveImageAttachment): Promise<void> { return this.fallback.validateImage(input) }
  setCycleBudget(cycleId: string, bytes: number): void {
    if (!Number.isSafeInteger(bytes) || bytes <= 0 || bytes > this.capacityBytes) throw new Error('DSH共享周期图预算无效')
    this.budgets.set(cycleId, Math.max(this.budgets.get(cycleId) ?? 0, bytes))
  }
  private cycleBudget(cycleId: string): number { return this.budgets.get(cycleId) ?? this.capacityBytes }
  cycleOf(ref: ImageAttachmentRef): string | undefined { return this.references.get(String(ref.attachmentId))?.id }
  findCycleImage(cycleId: string, assetId: string): ImageAttachmentRef | undefined {
    const cycle = this.cycles.get(cycleId)
    if (cycle === undefined) return undefined
    this.requireLease(cycle)
    return cycle.assets.get(assetId)
  }
  override saveImage(input: SaveImageAttachment): Promise<ImageAttachmentRef> { return this.fallback.saveImage(input) }
  override readImage(ref: ImageAttachmentRef, signal?: AbortSignal): Promise<StoredImageAttachment> {
    const cycle = this.references.get(String(ref.attachmentId))
    if (cycle === undefined) return this.fallback.readImage(ref, signal)
    this.requireLease(cycle)
    const original = cycle.originals.get(String(ref.attachmentId))
    if (original === undefined) throw new Error('周期原件引用缺失')
    return readImageFile(join(cycle.directory, 'originals'), original, signal).then(image => ({ ...image, ref }))
  }

  private async create(cycleId: string, frozen: boolean): Promise<TemporaryCycle> {
    if (this.closed || !cycleId || cycleId.length > 128 || (this.retired.has(cycleId) && !frozen)) throw new Error('观察周期已经退役')
    await this.ownership.prepare()
    await mkdir(this.root, { recursive: true })
    const canonical = await realpath(this.root)
    const normalize = (value: string) => process.platform === 'win32' ? value.toLowerCase() : value
    if (normalize(canonical) !== normalize(this.root)) throw new Error('观察临时根目录不能穿透链接')
    const directory = await mkdtemp(join(canonical, 'cycle-'))
    await this.ownership.mark(directory)
    const cycle: TemporaryCycle = { id: cycleId, directory, active: !this.retired.has(cycleId), leases: 1, bytes: 0,
      assets: new Map(), originals: new Map(), variants: new Map(), variantBytes: new Map(), operations: new Map() }
    this.cycles.set(cycleId, cycle)
    if (this.closed || (this.retired.has(cycleId) && !frozen)) { cycle.active = false; cycle.leases = 0; await this.collect(cycle); throw new Error('观察周期启动期间已经退役') }
    return cycle
  }

  async acquire(cycleId: string, frozen = false): Promise<() => Promise<void>> {
    if (this.closed || (this.retired.has(cycleId) && !frozen)) throw new Error('观察周期已结束')
    let cycle = this.cycles.get(cycleId)
    let reserved = false
    if (cycle === undefined) {
      let creation = this.creating.get(cycleId)
      if (creation === undefined) {
        creation = this.create(cycleId, frozen)
        this.creating.set(cycleId, creation)
        reserved = true
      }
      try { cycle = await creation } finally { this.creating.delete(cycleId) }
    }
    if (this.closed || ((!cycle.active || this.retired.has(cycleId)) && !frozen)) {
      if (reserved) { cycle.leases--; await this.collect(cycle) }
      throw new Error('观察周期已结束')
    }
    if (!reserved) cycle.leases++
    let released = false
    return async () => { if (!released) { released = true; cycle.leases--; await this.collect(cycle) } }
  }

  private requireLease(cycle: TemporaryCycle): void {
    if (!cycle.leases) throw new Error('周期图片必须持有请求租约')
  }

  async saveCycleImage(cycleId: string, assetId: string, input: SaveImageAttachment): Promise<ImageAttachmentRef> {
    const cycle = this.cycles.get(cycleId)
    if (cycle === undefined) throw new Error('观察周期尚未冻结')
    this.requireLease(cycle)
    const hit = cycle.assets.get(assetId)
    if (hit !== undefined) return hit
    let operation = cycle.operations.get(assetId)
    if (operation !== undefined) return operation
    // 原始编码加最坏四通道像素及元数据作为处理中预留，避免先写入再越过预算。
    const reserved = input.data.byteLength + 1050 * 630 * 4 + 4096
    if (cycle.bytes + reserved > this.cycleBudget(cycleId)) throw new Error('DSH周期临时图预算已满')
    cycle.bytes += reserved
    operation = (async () => {
      const prepared = await prepareImageFile(input, this.imageLimits,
        { maxPixels: 1050 * 630, maxDimension: 1050, maxBytes: 2 * 1024 ** 2 })
      const original = await commitPreparedImageFile(join(cycle.directory, 'originals'), prepared)
      const external = { ...original, attachmentId: AttachmentId(`sha256:${digest(cycleId + '\0' + assetId + '\0' + original.attachmentId)}`) }
      cycle.assets.set(assetId, external)
      cycle.originals.set(String(external.attachmentId), original)
      this.references.set(String(external.attachmentId), cycle)
      cycle.bytes -= reserved - original.bytes - 4096
      return external
    })().catch(error => { cycle.bytes -= reserved; throw error }).finally(() => { cycle.operations.delete(assetId) })
    cycle.operations.set(assetId, operation)
    return operation
  }

  override async readImageRequest(ref: ImageAttachmentRef, target: ImageRequestTarget,
    signal?: AbortSignal): Promise<RequestImageAttachment> {
    const cycle = this.references.get(String(ref.attachmentId))
    if (cycle === undefined) return this.fallback.readImageRequest(ref, target, signal)
    this.requireLease(cycle)
    signal?.throwIfAborted()
    const original = cycle.originals.get(String(ref.attachmentId))
    if (original === undefined) throw new Error('周期原件引用缺失')
    const key = digest(JSON.stringify([ref.attachmentId, target]))
    let operation = cycle.variants.get(key)
    if (operation === undefined) {
      const reserved = cycle.variantBytes.has(key) ? 0 : 1050 * 630 * 4 + 4096
      if (cycle.bytes + reserved > this.cycleBudget(cycle.id)) throw new Error('DSH周期编码预算已满')
      cycle.bytes += reserved
      operation = (async () => {
        const stored = await readImageFile(join(cycle.directory, 'originals'), original)
        const version = await readRequestImageFile(join(cycle.directory, 'requests'), stored, target)
        if (reserved) {
          cycle.bytes -= reserved - version.bytes - 4096
          cycle.variantBytes.set(key, version.bytes)
        }
        return { ...version, attachment: ref,
          variantId: ImageVariantId(`sha256:${digest(cycle.id + '\0' + key + '\0' + version.variantId)}`) }
      })().catch(error => { cycle.bytes -= reserved; throw error }).finally(() => { cycle.variants.delete(key) })
      cycle.variants.set(key, operation)
    }
    const version = await operation
    signal?.throwIfAborted()
    return version
  }

  retire(cycleId: string): void {
    this.retired.add(cycleId)
    const cycle = this.cycles.get(cycleId)
    if (cycle === undefined) return
    cycle.active = false
    const cleaning = this.collect(cycle)
    this.cleaning.add(cleaning)
    void cleaning.finally(() => { this.cleaning.delete(cleaning) }).catch(() => {})
  }

  private async collect(cycle: TemporaryCycle): Promise<void> {
    if (cycle.active || cycle.leases) return
    if (this.cycles.get(cycle.id) !== cycle) return
    this.cycles.delete(cycle.id)
    for (const ref of cycle.originals.keys()) this.references.delete(ref)
    this.pendingCleanup.add(cycle)
    await this.collectDirectory(cycle)
  }

  private readonly pendingCleanup = new Set<TemporaryCycle>() // pendingCleanup（删除失败仍保留的独占目录）。
  private retryCleanup: ReturnType<typeof setTimeout> | undefined

  private async collectDirectory(cycle: TemporaryCycle): Promise<void> {
    try {
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          const actual = await realpath(cycle.directory)
          const rel = relative(this.root, actual)
          if (!rel || rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel)
            || (await lstat(cycle.directory)).isSymbolicLink()) throw new Error('拒绝回收越界观察临时目录')
          await rm(cycle.directory, { recursive: true })
          break
        } catch (error) {
          const code = (error as NodeJS.ErrnoException).code
          if (code === 'ENOENT') break
          if (!['EBUSY', 'EPERM', 'EACCES', 'ENOTEMPTY'].includes(code ?? '') || attempt === 2) throw error
          await new Promise(resolve => setTimeout(resolve, 200 * 2 ** attempt))
        }
      }
      this.pendingCleanup.delete(cycle)
    } finally {
      // 操作系统短暂占用不得令目录失去跟踪；宿主退出时不延长进程寿命。
      if (this.pendingCleanup.size && this.retryCleanup === undefined) {
        this.retryCleanup = setTimeout(() => {
          this.retryCleanup = undefined
          const operation = Promise.allSettled([...this.pendingCleanup].map(row => this.collectDirectory(row))).then(() => {})
          this.cleaning.add(operation)
          void operation.finally(() => this.cleaning.delete(operation))
        }, 10000)
        this.retryCleanup.unref()
      }
    }
  }

  async close(): Promise<void> {
    this.closed = true
    for (const identity of this.creating.keys()) this.retired.add(identity)
    for (const cycle of this.cycles.values()) this.retire(cycle.id)
    await Promise.allSettled([...this.creating.values(), ...this.cleaning])
    await Promise.allSettled([...this.pendingCleanup].map(row => this.collectDirectory(row)))
  }
}
