/** 验证摘要不吞掉失败、完整证据不串轮，定向参数不会扩大执行范围。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))

test('简要结果保留跳过、失败退出码和完整输出，同一结果文件原子覆盖不混轮', async () => {
  const temporaryRoot = join(root, '.local/tmp')
  await mkdir(temporaryRoot, { recursive: true })
  const directory = await mkdtemp(join(temporaryRoot, 'test-feedback-'))
  const fixture = join(directory, 'feedback.test.mjs'), report = join(directory, 'result.json')
  const env = { ...process.env, VOICE_TEST_REPORT: report, VOICE_TEST_KIND: 'feedback-fixture',
    VOICE_TEST_SELECTION: JSON.stringify(['isolated-fixture']), VOICE_TEST_FULL_OUTPUT: '0' }
  delete env.NODE_TEST_CONTEXT
  const run = () => spawnSync(process.execPath, ['--test',
    `--test-reporter=${new URL('../scripts/test-summary-reporter.mjs', import.meta.url).href}`, fixture],
    { cwd: root, env, encoding: 'utf8', windowsHide: true, timeout: 15000 })
  try {
    await writeFile(fixture, `import test from 'node:test'; test('pass',()=>{console.log('FULL_LOG_MARKER 测试😀');console.log('x'.repeat(100000))}); test.skip('skip',()=>{});`)
    const passed = run()
    assert.equal(passed.status, 0, passed.stderr)
    const first = JSON.parse(await readFile(report, 'utf8'))
    assert.deepEqual(first.counts, { tests: 2, passed: 1, failed: 0, skipped: 1, cancelled: 0, todo: 0 })
    assert.equal(first.success, true)
    assert.ok(first.files.includes(fixture))
    assert.ok(first.output.includes('FULL_LOG_MARKER'))
    assert.ok(first.output.includes('测试😀'))
    assert.ok(first.output.includes('x'.repeat(100000)))
    assert.ok(!passed.stdout.includes('FULL_LOG_MARKER'))
    await writeFile(fixture, `import test from 'node:test'; test('fail',()=>{console.error('SECOND_RUN_LOG'); throw Error('FAILURE_EVIDENCE')});`)
    const failed = run()
    assert.equal(failed.status, 1, failed.stderr)
    const second = JSON.parse(await readFile(report, 'utf8'))
    assert.equal(second.success, false)
    assert.equal(second.counts.failed, 1)
    assert.notEqual(second.run_id, first.run_id)
    assert.match(failed.stdout, /FAILURE_EVIDENCE/u)
    assert.match(second.output, /SECOND_RUN_LOG/u)
    assert.ok(!second.output.includes('FULL_LOG_MARKER'))
    assert.deepEqual(second.selection, ['isolated-fixture'])
    // 报告目录不可写时保留原始证据，不能把通过改成失败或声称旧报告已更新。
    await writeFile(fixture, `import test from 'node:test'; test('pass',()=>console.log('UNSAVED_EVIDENCE'));`)
    await writeFile(join(directory, 'blocked'), 'not a directory')
    env.VOICE_TEST_REPORT = join(directory, 'blocked/result.json')
    const unsaved = run()
    assert.equal(unsaved.status, 0, unsaved.stderr)
    assert.match(unsaved.stdout, /报告未更新/u)
    assert.match(unsaved.stdout, /UNSAVED_EVIDENCE/u)
    assert.ok(!unsaved.stdout.includes('完整输出、失败与耗时：'))
  } finally { await rm(directory, { recursive: true, force: true }) }
})

test('DSH 源码入口拒绝目录、通配符及绝对包测试路径，不误跑全量或加载器', () => {
  const cwd = join(root, 'integrations/dsh/voice-terminal')
  for (const selection of ['test/bridge', 'test/*.test.mjs', join(cwd, 'test/loader-composition.test.mjs')]) {
    const result = spawnSync(process.execPath, ['test-source.mjs', selection],
      { cwd, encoding: 'utf8', windowsHide: true, timeout: 5000 })
    assert.equal(result.status, 1, result.stdout + result.stderr)
    assert.match(result.stderr, /具体源码测试文件|test:package/u)
    assert.ok(!result.stdout.includes('dsh-source：'))
  }
})
