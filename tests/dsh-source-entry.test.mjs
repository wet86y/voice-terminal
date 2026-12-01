/** 锁定 DSH 环境的源码入口组合回归；通过显式 test:dsh-entry 选择。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdir, mkdtemp, readFile, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))
const temporaryRoot = join(root, '.local/tmp')
await mkdir(temporaryRoot, { recursive: true })

test('DSH 源码 loader 保留当前虚拟模块及锁定宿主的 lib 解析语义', () => {
  const cwd = join(root, 'integrations/dsh/voice-terminal')
  const code = `
    import assert from 'node:assert/strict'
    import { readFile } from 'node:fs/promises'
    const repo = new URL(${JSON.stringify(new URL('../', import.meta.url).href)})
    const shared = new URL('.local/build/dsh/bundles/voice-terminal-test/lib/shared/', repo)
    const [{ GENERATED_SHADOW_PROMPT }, { BUNDLE_VERSION }] = await Promise.all([
      import(new URL('generated-prompt.js', shared)), import(new URL('version.js', shared))])
    const prompt = await readFile(new URL('config/shadow_agent/instructions.md', repo), 'utf8')
    const rules = await readFile(new URL('config/dsh/shadow-agent.rules.md', repo), 'utf8')
    const manifest = JSON.parse(await readFile(new URL('integrations/dsh/voice-terminal/package.json', repo), 'utf8'))
    assert.equal(GENERATED_SHADOW_PROMPT, prompt + '\\n\\n' + rules)
    assert.equal(BUNDLE_VERSION, manifest.version)
    assert.ok(import.meta.resolve('@deepseek-ai/dsh-attachment').endsWith('/packages/attachment/attachment/lib/index.js'))
    assert.ok(import.meta.resolve('@deepseek-ai/dsh-llm-deepseek').endsWith('/packages/llm/llm-deepseek/lib/index.js'))
  `
  const env = { ...process.env }
  delete env.NODE_TEST_CONTEXT
  const result = spawnSync(process.execPath, ['--import', './test/source-register.mjs', '--input-type=module', '-e', code],
    { cwd, env, encoding: 'utf8', windowsHide: true, timeout: 10000 })
  assert.equal(result.status, 0, result.stdout + result.stderr)
})

test('DSH 源码入口尊重调用者独立报告路径并保持具体文件范围', async () => {
  const directory = await mkdtemp(join(root, '.local/tmp/test-feedback-source-'))
  const report = join(directory, 'source.json')
  const env = { ...process.env, VOICE_TEST_REPORT: report }
  delete env.NODE_TEST_CONTEXT
  try {
    const result = spawnSync(process.execPath, ['test-source.mjs', 'test/signature-filter.test.mjs'],
      { cwd: join(root, 'integrations/dsh/voice-terminal'), env, encoding: 'utf8', windowsHide: true, timeout: 15000 })
    assert.equal(result.status, 0, result.stdout + result.stderr)
    const value = JSON.parse(await readFile(report, 'utf8'))
    assert.equal(value.success, true)
    assert.ok(value.counts.passed > 0)
    assert.deepEqual(value.selection, ['test/signature-filter.test.mjs'])
    assert.deepEqual(value.files, [join(root, 'integrations/dsh/voice-terminal/test/signature-filter.test.mjs')])
  } finally { await rm(directory, { recursive: true, force: true }) }
})

test('旧观察专项复用正式源码入口，仅执行四个观察文件并使用独立报告', async () => {
  const directory = await mkdtemp(join(root, '.local/tmp/test-feedback-observation-'))
  const report = join(directory, 'observation.json')
  const env = { ...process.env, VOICE_TEST_REPORT: report }
  delete env.NODE_TEST_CONTEXT
  const expected = ['test/observation-adapter.test.ts', 'test/observation-runtime.test.ts',
    'test/observation-store.test.ts', 'test/observation-files.test.ts']
  try {
    const result = spawnSync(process.execPath, ['scripts/test-dsh-observation.mjs'],
      { cwd: root, env, encoding: 'utf8', windowsHide: true, timeout: 20000 })
    assert.equal(result.status, 0, result.stdout + result.stderr)
    const value = JSON.parse(await readFile(report, 'utf8'))
    assert.equal(value.success, true)
    assert.ok(value.counts.passed > 0)
    assert.deepEqual(value.selection, expected)
    assert.deepEqual(value.files.sort(), expected.map(file => join(root, 'integrations/dsh/voice-terminal', file)).sort())
  } finally { await rm(directory, { recursive: true, force: true }) }
})
