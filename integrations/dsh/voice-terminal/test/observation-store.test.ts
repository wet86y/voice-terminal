import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, readdir, rm, mkdir, writeFile, readFile, symlink } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { Context } from '@deepseek-ai/cordis'
import { AttachmentStore } from '@deepseek-ai/dsh-attachment'
import { VoiceObservationStore } from '../src/bridge/observation-store.ts'
import { encodePng } from '../../../../modules/screen-observation/index.mjs'
import { ObservationOwnership } from '../src/bridge/observation-ownership.ts'

class Fallback extends AttachmentStore {
  readonly imageLimits = { maxImageBytes: 2 * 1024 ** 2, maxImagesPerMessage: 600,
    maxMessageImageBytes: 200 * 1024 ** 2, maxImagePixels: 4096 ** 2,
    maxImageDimension: 4096, mediaTypes: ['image/png', 'image/jpeg'] }
  async validateImage() {}
  async saveImage() { throw new Error('周期图片不能写入默认持久附件库') }
  async readImage() { throw new Error('周期图片不能从默认附件库读取') }
}

test('带音量条的1050乘630成品保持完整尺寸', async () => {
  const base=process.env.VOICE_OBSERVATION_TEST_ROOT
  assert.ok(base)
  const root=await mkdtemp(join(base,'dsh-audio-strip-test-'))
  assert.ok(resolve(root).startsWith(resolve(base)))
  const ctx=new Context(), store=new VoiceObservationStore(ctx,new Fallback(ctx),root)
  try {
    const release=await store.acquire('strip')
    const pixels=encodePng(Buffer.alloc(1050*630*3,91),1050,630)
    const ref=await store.saveCycleImage('strip','asset',{data:pixels,mediaType:'image/png'})
    assert.equal(ref.width,1050);assert.equal(ref.height,630)
    store.retire('strip');await release()
  } finally { await store.close();await rm(root,{recursive:true,force:true}) }
})

test('周期存储复用官方编码，隔离默认库，失效后等待租约释放再回收', async () => {
  const base = process.env.VOICE_OBSERVATION_TEST_ROOT
  assert.ok(base)
  const root = await mkdtemp(join(base, 'dsh-observation-test-'))
  assert.ok(resolve(root).startsWith(resolve(base)))
  const ctx = new Context()
  const fallback = new Fallback(ctx)
  const store = new VoiceObservationStore(ctx, fallback, root)
  const pixels = encodePng(Buffer.alloc(1050 * 600 * 3, 120), 1050, 600)
  try {
    // Cordis（服务框架）公开读取返回作用域代理，因此核对真实服务类型及行为。
    assert.ok(ctx.attachments instanceof Fallback)
    await assert.rejects(ctx.attachments.saveImage({ data: pixels, mediaType: 'image/png' }), /默认持久附件库/)
    const first = await store.acquire('first')
    const ref = await store.saveCycleImage('first', 'asset', { data: pixels, mediaType: 'image/png' })
    assert.equal(ref.width, 1050)
    assert.equal(ref.height, 600)
    const version = await store.readImageRequest(ref, { width: 512, height: 512, maxBytes: 100000 })
    assert.ok(version.width <= 512 && version.height <= 512)
    assert.equal(version.bytes, version.data.byteLength)
    assert.equal(version.attachment, ref)
    const repeated = await store.readImageRequest(ref, { width: 512, height: 512, maxBytes: 100000 })
    assert.equal(repeated.variantId, version.variantId)
    const second = await store.acquire('second')
    const other = await store.saveCycleImage('second', 'asset', { data: pixels, mediaType: 'image/png' })
    assert.notEqual(other.attachmentId, ref.attachmentId)
    store.retire('first')
    await assert.rejects(store.acquire('first'), /结束/)
    assert.equal((await store.readImage(ref)).data.byteLength, ref.bytes)
    assert.equal((await readdir(root)).length, 2)
    await first()
    assert.equal((await readdir(root)).length, 1)
    assert.equal((await store.readImage(other)).data.byteLength, other.bytes)
    store.retire('second')
    await second()
    assert.deepEqual(await readdir(root), [])
  } finally {
    await store.close()
    await rm(root, { recursive: true })
  }
})

test('临时图片预算耗尽时拒绝新增并保留既有周期', async () => {
  const base = process.env.VOICE_OBSERVATION_TEST_ROOT
  assert.ok(base)
  const root = await mkdtemp(join(base, 'dsh-observation-budget-'))
  const ctx = new Context()
  const store = new VoiceObservationStore(ctx, new Fallback(ctx), root, 100)
  const release = await store.acquire('limited')
  try {
    await assert.rejects(store.saveCycleImage('limited', 'asset', {
      data: encodePng(Buffer.alloc(3), 1, 1), mediaType: 'image/png' }), /预算已满/)
  } finally {
    store.retire('limited')
    await release()
    await store.close()
    await rm(root, { recursive: true })
  }
})

test('服务端共享额度在写入前生效，迟到的较小额度不能回退已分配容量', async () => {
  const root = await mkdtemp(join(process.env.VOICE_OBSERVATION_TEST_ROOT!, 'dsh-server-budget-'))
  const ctx = new Context()
  const store = new VoiceObservationStore(ctx, new Fallback(ctx), root)
  store.setCycleBudget('cycle', 100)
  const release = await store.acquire('cycle')
  const input = { data: encodePng(Buffer.alloc(798 * 450 * 3, 80), 798, 450), mediaType: 'image/png' as const }
  try {
    await assert.rejects(store.saveCycleImage('cycle', 'asset', input), /预算已满/)
    assert.equal(store.findCycleImage('cycle', 'asset'), undefined)
    store.setCycleBudget('cycle', 4 * 1024 ** 2)
    store.setCycleBudget('cycle', 100)
    const ref = await store.saveCycleImage('cycle', 'asset', input)
    assert.ok((await store.readImageRequest(ref, { width: 512, height: 512, maxBytes: 100000 })).bytes > 0)
  } finally {
    store.retire('cycle'); await release(); await store.close(); await rm(root, { recursive: true })
  }
})

test('启动回收仅处理已确认失去进程所有者的图片，保留活跃目录及未知材料', async () => {
  const root = await mkdtemp(join(process.env.VOICE_OBSERVATION_TEST_ROOT!, 'dsh-pixels-recovery-'))
  try {
    const live = join(root, 'cycle-live'), stale = join(root, 'cycle-stale'), unknown = join(root, 'cycle-unknown')
    for (const path of [live, stale, unknown]) await mkdir(path)
    const first = new ObservationOwnership(root)
    const owner = await first.prepare()
    await first.mark(live)
    await writeFile(join(live, 'pixels.bin'), 'live synthetic pixels')
    await writeFile(join(stale, '.observation-owner.json'), JSON.stringify({ ...owner, startedAt: '1' }))
    await writeFile(join(stale, 'pixels.bin'), 'stale synthetic pixels')
    await writeFile(join(unknown, 'pixels.bin'), 'unknown material')
    await new ObservationOwnership(root).prepare()
    assert.deepEqual((await readdir(root)).sort(), ['cycle-live', 'cycle-unknown'])
    assert.equal(await readFile(join(live, 'pixels.bin'), 'utf8'), 'live synthetic pixels')
    assert.equal(await readFile(join(unknown, 'pixels.bin'), 'utf8'), 'unknown material')
  } finally { await rm(root, { recursive: true }) }
})

test('恢复根目录创建前拒绝父目录联接，不在链接目标生成目录', async () => {
  const root = await mkdtemp(join(process.env.VOICE_OBSERVATION_TEST_ROOT!, 'dsh-recovery-link-'))
  try {
    const target = join(root, 'target'), link = join(root, 'link')
    await mkdir(target)
    await symlink(target, link, process.platform === 'win32' ? 'junction' : 'dir')
    await assert.rejects(new ObservationOwnership(join(link, 'missing', 'pixels')).prepare(), /穿透链接/)
    assert.deepEqual(await readdir(target), [])
    await rm(link)
  } finally { await rm(root, { recursive: true }) }
})
