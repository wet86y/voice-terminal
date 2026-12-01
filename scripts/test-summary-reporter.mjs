/** Node 测试摘要：完整输出与结果原子写入同一报告，终端只展示必要反馈。 */
import { spec } from 'node:test/reporters'
import { Readable } from 'node:stream'
import { StringDecoder } from 'node:string_decoder'
import { mkdir, open, rename } from 'node:fs/promises'
import { dirname } from 'node:path'
import { randomUUID } from 'node:crypto'
import { inspect } from 'node:util'
import { fileURLToPath } from 'node:url'

export default async function* summaryReporter(events) {
  const failures = [], slowest = []
  const files = new Set()
  const diagnostics = {}
  let summary
  const runId = randomUUID()
  const path = process.env.VOICE_TEST_REPORT ?? fileURLToPath(new URL('../.local/cache/reports/node-tests-latest.json', import.meta.url))
  const temporary = `${path}.${runId}.tmp`
  let file, opened = false, complete = false, saved = false
  let fullOutput = process.env.VOICE_TEST_FULL_OUTPUT === '1'
  try {
    await mkdir(dirname(path), { recursive: true })
    file = await open(temporary, 'wx')
    opened = true
    await file.writeFile('{"output":"')
  } catch (error) {
    await file?.close().catch(() => {})
    file = undefined
    fullOutput = true
    yield `测试报告写入提示（不改变测试结果）：${error.message}\n`
  }
  async function* captureEvents() {
    for await (const event of events) {
      const data = event.data
      if (data.file) files.add(data.file)
      if (event.type === 'test:summary' && !data.file) summary = data
      if (event.type === 'test:diagnostic' && data.nesting === 0) {
        const match = /^(tests|pass|fail|cancelled|skipped|todo|duration_ms)\s+([\d.]+)$/u.exec(data.message)
        if (match) diagnostics[match[1]] = Number(match[2])
      }
      if (event.type === 'test:fail') {
        failures.push({ name: data.name, file: data.file, line: data.line,
          error: inspect(data.details.error, { depth: 5, colors: false }) })
      }
      if (event.type === 'test:pass' || event.type === 'test:fail') {
        slowest.push({ name: data.name, file: data.file, duration_ms: data.details.duration_ms })
        slowest.sort((a, b) => b.duration_ms - a.duration_ms)
        slowest.length = Math.min(slowest.length, 5)
      }
      yield event
    }
  }
  const input = Readable.from(captureEvents()), formatter = new spec(), decoder = new StringDecoder('utf8')
  input.on('error', error => formatter.destroy(error))
  try {
    // 流背压约束输出缓冲；不把整轮日志及其 JSON 副本堆进内存。
    for await (const chunk of input.pipe(formatter)) {
      const text = decoder.write(chunk)
      if (file) {
        try { await file.writeFile(JSON.stringify(text).slice(1, -1)) }
        catch (error) {
          await file.close().catch(() => {})
          file = undefined
          fullOutput = true
          yield `测试报告写入提示（不改变测试结果）：${error.message}\n`
        }
      }
      if (fullOutput) yield text
    }
    const tail = decoder.end()
    if (file && tail) {
      try { await file.writeFile(JSON.stringify(tail).slice(1, -1)) }
      catch (error) {
        await file.close().catch(() => {})
        file = undefined
        fullOutput = true
        yield `测试报告写入提示（不改变测试结果）：${error.message}\n`
      }
    }
    if (fullOutput && tail) yield tail
  } catch (error) {
    await file?.close().catch(() => {})
    input.destroy()
    throw error
  }
  const counts = { tests: diagnostics.tests ?? summary?.counts.tests ?? 0,
    passed: diagnostics.pass ?? summary?.counts.passed ?? 0,
    failed: diagnostics.fail ?? failures.length,
    skipped: diagnostics.skipped ?? summary?.counts.skipped ?? 0,
    cancelled: diagnostics.cancelled ?? summary?.counts.cancelled ?? 0,
    todo: diagnostics.todo ?? summary?.counts.todo ?? 0 }
  const result = { schema: 1, run_id: runId, kind: process.env.VOICE_TEST_KIND ?? 'node',
    selection: JSON.parse(process.env.VOICE_TEST_SELECTION ?? JSON.stringify([...files])), files: [...files], counts,
    success: summary?.success ?? (counts.failed === 0 && counts.cancelled === 0),
    duration_ms: diagnostics.duration_ms ?? summary?.duration_ms,
    failures, slowest }
  if (file) {
    try {
      await file.writeFile('",' + JSON.stringify(result).slice(1) + '\n')
      await file.close()
      file = undefined
      complete = true
      await rename(temporary, path)
      saved = true
    } catch (error) {
      await file?.close().catch(() => {})
      yield `测试报告写入提示（不改变测试结果）：${error.message}\n`
    }
  }
  yield `${result.kind} ${result.run_id.slice(0, 8)}：${counts.tests} 项，通过 ${counts.passed}，失败 ${counts.failed}，跳过 ${counts.skipped}，取消 ${counts.cancelled}；${(result.duration_ms / 1000).toFixed(3)} 秒\n`
  for (const failure of failures.slice(0, 3)) {
    yield `失败：${failure.file ?? ''}:${failure.line ?? ''} ${failure.name}\n${failure.error.slice(0, 1600)}\n`
  }
  if (saved) yield `完整输出、失败与耗时：${path}\n`
  else yield `报告未更新；${opened ? `${complete ? '完整结果' : '部分输出'}保留在 ${temporary}；` : ''}未保存的过程已回传终端。\n`
}
