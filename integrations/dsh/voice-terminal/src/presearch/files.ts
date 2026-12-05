/** Document preparation（文档预处理）：只预读指定工作区文件，缓存仅登记本模块上传的编号。 */
import { readFile, realpath, stat } from 'node:fs/promises'
import { basename, isAbsolute, relative, resolve, sep } from 'node:path'
import { createHash } from 'node:crypto'
import { attributionHeaders } from '@deepseek-ai/dsh-llm'
import { digest } from '../shared/protocol.js'
import { record } from '../shared/json-record.js'
import type { ResearchStore } from './store.js'
import type { AttachmentStore } from '@deepseek-ai/dsh-attachment'
import { researchFileProfile, type ResearchMaterial } from '../shared/research-materials.js'
export interface DocumentRef {
  device_id?: string
  workspace_id?: string
  version?: string
  path: string // path（已解析真实路径）。
  sha256: string // sha256（文件内容摘要）。
  file_id: string // file_id（官方解析文件编号）。
  purpose: string // purpose（图文解析或普通文档）。
  expires: number // expires（本模块缓存失效毫秒时间）。
}
export class ResearchFiles {
  private readonly pending = new Map<string, Promise<DocumentRef>>()
  constructor(private readonly store: ResearchStore, private readonly baseUrl: string,
    private readonly key: () => Promise<string>, private readonly signal: AbortSignal, private readonly attachments?: AttachmentStore) {}
  async prepare(paths: string[], cwd: string, signal: AbortSignal, materials?: ResearchMaterial[]): Promise<DocumentRef[]> {
    if (paths.length > 20) throw new Error('单次研究最多 20 份文档。')
    const captured = materials && materials.length > 0
    const root = captured ? '' : await realpath(cwd), refs: DocumentRef[] = []
    for (const [index, path] of paths.entries()) {
      signal.throwIfAborted()
      const material = captured ? materials[index] : undefined
      const origin = material ? {device_id:material.device_id,workspace_id:material.workspace_id,version:material.version} : {}
      if (captured && (!material || material.argument !== path)) throw new Error('研究材料与原授权文件列表不一致。')
      const full = material ? material.source_path : await realpath(resolve(root, path)), rel = relative(root, full)
      if (!material && (rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel))) throw new Error('指定文件必须位于当前工作区内。')
      const {maximumBytes, purpose} = researchFileProfile(full)
      let bytes: Buffer
      if (material) {
        if (!this.attachments || material.attachment.bytes > maximumBytes) throw new Error('服务端研究材料不可用或超过大小上限。')
        const chunks: Buffer[] = []; let size = 0
        for await (const chunk of this.attachments.readFileStream(material.attachment, signal)) {
          size += chunk.byteLength; if (size > maximumBytes) throw new Error('文件超出官方解析大小上限。')
          chunks.push(Buffer.from(chunk))
        }
        bytes = Buffer.concat(chunks)
      } else {
        const metadata = await stat(full)
        if (!metadata.isFile() || metadata.size > maximumBytes) throw new Error('指定文件不是普通文件或超过大小上限。')
        bytes = await readFile(full)
      }
      if (bytes.length > maximumBytes) throw new Error('文件超出官方解析大小上限。')
      const sha256 = createHash('sha256').update(bytes).digest('hex'), secret = await this.key()
      const cacheKey = `upload:${digest([sha256, purpose, this.baseUrl, digest(secret)])}`
      const cached = this.store.state<DocumentRef>(cacheKey)
      if (cached && cached.expires > Date.now() + 60_000) { refs.push({ ...cached, path: full, ...origin }); continue }
      let upload = this.pending.get(cacheKey)
      if (!upload) {
        upload = this.upload(full, sha256, purpose, bytes, secret).then(ref => { this.store.put(cacheKey, ref); return ref })
          .finally(() => this.pending.delete(cacheKey))
        this.pending.set(cacheKey, upload)
      }
      const ref = await new Promise<DocumentRef>((resolveUpload, rejectUpload) => {
        const abort = () => rejectUpload(signal.reason ?? new Error('文档准备已取消。'))
        signal.addEventListener('abort', abort, { once: true })
        upload!.then(resolveUpload, rejectUpload).finally(() => signal.removeEventListener('abort', abort))
        if (signal.aborted) abort()
      })
      refs.push({ ...ref, path: full, ...origin })
      signal.throwIfAborted()
    }
    return refs
  }
  private async upload(path: string, sha256: string, purpose: string, bytes: Uint8Array, key: string): Promise<DocumentRef> {
    const form = new FormData()
    form.append('purpose', purpose)
    form.append('expires_after[anchor]', 'created_at')
    form.append('expires_after[seconds]', String(7 * 86400))
    form.append('file', new Blob([new Uint8Array(bytes)]), basename(path))
    const response = await fetch(`${this.baseUrl}/files`, { method: 'POST', body: form,
      headers: { ...attributionHeaders(), authorization: `Bearer ${key}` },
      signal: AbortSignal.any([this.signal, AbortSignal.timeout(purpose === 'user_data' ? 600_000 : 240_000)]) })
    const data = record(await response.json())
    if (!response.ok || typeof data.id !== 'string') throw new Error(`官方文档解析失败（HTTP ${response.status}）。`)
    return { path, sha256, purpose, file_id: data.id, expires: (Number(data.created_at) || Date.now() / 1000) * 1000 + 7 * 86400_000 }
  }
  async settled(): Promise<void> { await Promise.allSettled(this.pending.values()) }
}
