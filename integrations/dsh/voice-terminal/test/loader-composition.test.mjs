import test from 'node:test'
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'

test('真实 Loader（加载器）组合：单包、预设、工具、界面及组件释放', { timeout: 90_000 }, async () => {
  const script = fileURLToPath(new URL('./fixtures/loader-run.mjs', import.meta.url))
  const child = spawn(process.execPath, [script], { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })
  let output = ''
  for (const pipe of [child.stdout, child.stderr]) pipe.on('data', chunk => { output += chunk })
  const timer = setTimeout(() => child.kill(), 80_000)
  // close（管道关闭）后再核对完成标记，避免 exit（进程退出）早于末尾输出到达。
  const code = await new Promise((resolve, reject) => { child.once('error', reject); child.once('close', resolve) })
  clearTimeout(timer)
  assert.equal(code, 0, output)
  assert.match(output, /ROOT_FIRST_CONTEXT_PASSED/u)
  assert.match(output, /NATIVE_ASYNC_APPROVAL_PASSED/u)
  assert.match(output, /MANAGED_ROOT_JOBS_AND_COMPACTION_PASSED/u)
  assert.match(output, /REAL_CACHED_TELEMETRY_PASSED/u)
  assert.match(output, /LOADER_COMPOSITION_PASSED/u)
})

test('真实 Loader（加载器）启用研究：原生研究树、托管适配、卡片提交及根退役', { timeout: 90_000 }, async () => {
  const script = fileURLToPath(new URL('./fixtures/loader-run.mjs', import.meta.url))
  const child = spawn(process.execPath, [script], { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, TEST_PRESEARCH: '1' } })
  let output = ''
  for (const pipe of [child.stdout, child.stderr]) pipe.on('data', chunk => { output += chunk })
  const timer = setTimeout(() => child.kill(), 80_000)
  const code = await new Promise((resolve, reject) => { child.once('error', reject); child.once('close', resolve) })
  clearTimeout(timer)
  assert.equal(code, 0, output)
  assert.match(output, /ROOT_FIRST_CONTEXT_PASSED/u)
  assert.match(output, /RESEARCH_LIVE_SETTINGS_PASSED/u)
  assert.match(output, /RESEARCH_SESSION_COMPACTION_PASSED/u)
  assert.match(output, /REAL_CACHED_TELEMETRY_PASSED/u)
  assert.match(output, /LOADER_COMPOSITION_PASSED/u)
})
