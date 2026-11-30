import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { mkdtemp, readdir, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { Context } from '@deepseek-ai/cordis'
import { AttachmentStore, AttachmentId } from '@deepseek-ai/dsh-attachment'
import { requestImageVariantId } from '@deepseek-ai/dsh-attachment-local'
import { VoiceObservationStore } from '../src/bridge/observation-store.ts'
import { VoiceObservationFiles } from '../src/bridge/observation-files.ts'
import { encodePng } from '../../../../modules/screen-observation/index.mjs'

class Fallback extends AttachmentStore {
  readonly imageLimits = { maxImageBytes: 2 * 1024 ** 2, maxImagesPerMessage: 600,
    maxMessageImageBytes: 200 * 1024 ** 2, maxImagePixels: 4096 ** 2,
    maxImageDimension: 4096, mediaTypes: ['image/png', 'image/jpeg'] }
  async validateImage() {}
  async saveImage() { throw new Error('未使用持久图片写入') }
  async readImage() { throw new Error('未使用持久图片读取') }
}

test('周期官方上传复用并等待云端租约，删除不触及普通截图索引', async () => {
  const root = await mkdtemp(join(process.env.VOICE_OBSERVATION_TEST_ROOT!, 'dsh-observation-files-'))
  const previous = process.env.DSH_HOME
  process.env.DSH_HOME = join(root, 'normal-home')
  const ctx = new Context()
  const attachments = new VoiceObservationStore(ctx, new Fallback(ctx), join(root, 'pixels'))
  let uploads = 0
  const deleted: string[] = []
  const transport: typeof fetch = async (url, init) => {
    if (init?.method === 'POST') {
      const file = (init.body as FormData).get('file') as File
      uploads++
      assert.equal((init.body as FormData).get('expires_after[seconds]'), '604800')
      return Response.json({ id: `file-api-fixture${uploads}`, type: 'file',
        mime_type: file.type, size_bytes: file.size, created_at: new Date().toISOString(), filename: file.name })
    }
    assert.equal(init?.method, 'DELETE')
    const identity = String(url).split('/').at(-1)!
    deleted.push(identity)
    return Response.json({ id: identity, type: 'file_deleted' })
  }
  const files = new VoiceObservationFiles(join(root, 'recovery'), attachments, transport)
  const releaseArchive = await attachments.acquire('cycle')
  const releaseFiles = files.acquire('cycle')
  try {
    const png = encodePng(Buffer.alloc(798 * 450 * 3, 80), 798, 450)
    const ref = await attachments.saveCycleImage('cycle', 'asset', { data: png, mediaType: 'image/png' })
    const target = { width: 512, height: 512, maxBytes: 100000 }
    const version = await attachments.readImageRequest(ref, target)
    const connection = { baseURL: 'https://deepseek.invalid/anthropic', headers: { 'x-api-key': 'synthetic-secret' } }
    const policy = { expiresAfterSeconds: 604800, refreshMarginSeconds: 3600, quotaCleanupBatch: 100 }
    const first = await files.ensureUploaded(version, connection, policy)
    assert.equal((await files.ensureUploaded(version, connection, policy)).record.fileId, first.record.fileId)
    assert.equal(uploads, 1)
    const normalRef = { ...ref, attachmentId: AttachmentId(`sha256:${createHash('sha256').update(png).digest('hex')}`) }
    await files.ensureUploaded({ ...version, attachment: normalRef,
      variantId: requestImageVariantId(normalRef, target) }, connection, policy)
    assert.equal(uploads, 2)
    files.retire('cycle')
    attachments.retire('cycle')
    await files.close()
    assert.throws(() => files.acquire('cycle', true), /失效/)
    assert.deepEqual(deleted, [])
    await releaseFiles()
    assert.deepEqual(deleted, ['file-api-fixture1'])
    assert.deepEqual(await readdir(join(root, 'recovery')), [])
    await releaseArchive()
    assert.deepEqual(await readdir(join(root, 'pixels')), [])
  } finally {
    await releaseFiles()
    await releaseArchive()
    await attachments.close()
    await files.close()
    if (previous === undefined) delete process.env.DSH_HOME
    else process.env.DSH_HOME = previous
    await rm(root, { recursive: true })
  }
})
