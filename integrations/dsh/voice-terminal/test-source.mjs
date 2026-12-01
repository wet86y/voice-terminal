/** Source tests（源码测试）：按需执行工作区 TypeScript，不构建安装包。 */
import { spawnSync } from 'node:child_process'
import { readdirSync } from 'node:fs'
import { relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = fileURLToPath(new URL('.', import.meta.url))
// 这两项读取/安装真实功能包，继续由原完整测试入口负责。
const packageTests = new Set(['test/loader-composition.test.mjs', 'test/wake-tasks/coexistence.test.mjs'])
const allFiles = ['test', 'test/bridge', 'test/wake-tasks'].flatMap(directory =>
  readdirSync(resolve(here, directory)).filter(name => /\.test\.(mjs|ts)$/u.test(name))
    .map(name => `${directory}/${name}`))
const files = allFiles.filter(path => !packageTests.has(path))
const args = process.argv.slice(2).filter(value => value !== '--full-output')
const fullOutput = process.argv.includes('--full-output')
if (args.includes('--help')) {
  console.log('源码测试：npm run test:source -- [--test-name-pattern=名称] [test/bridge/文件.test.mjs]\n默认只输出摘要，--full-output 显示完整过程。Node 参数值使用 =；选择具体文件，不使用目录或通配符。不传文件时运行源码用例；真实安装包与加载器验收使用 npm run test:package。')
  process.exit(0)
}
// 只接受已发现的具体文件，防止目录/glob 把定向运行扩大为包验收或全量。
const requestedFiles = args.filter(value => !value.startsWith('-'))
for (const value of requestedFiles) {
  const path = relative(here, resolve(here, value)).replaceAll('\\', '/')
  if (packageTests.has(path)) throw new Error('该测试验收真实安装包，请使用 npm run test:package。')
  if (!files.includes(path)) throw new Error(`请选择具体源码测试文件，不使用目录或通配符：${value}；Node 参数值使用 =。`)
}
console.log(`DSH 源码测试：直接加载 src，复用已有依赖；不构建插件、浏览器或桌面。安装包/加载器组合另用 test:package。`)
const nativeReporter = args.some(value => value.startsWith('--test-reporter'))
const result = spawnSync(process.execPath, [
  '--import', new URL('test/source-register.mjs', import.meta.url).href,
  '--test', ...(nativeReporter ? [] : ['--test-reporter', new URL('../../../scripts/test-summary-reporter.mjs', import.meta.url).href]),
  ...args, ...(requestedFiles.length ? [] : files),
], { cwd: here, stdio: 'inherit', windowsHide: true,
  env: { ...process.env, VOICE_DSH_SOURCE_TEST: '1',
    VOICE_TEST_FULL_OUTPUT: fullOutput ? '1' : '0', VOICE_TEST_KIND: 'dsh-source',
    VOICE_TEST_SELECTION: JSON.stringify(requestedFiles.length ? args : [...args, ...files]),
    VOICE_TEST_REPORT: process.env.VOICE_TEST_REPORT ?? resolve(here, '../../../.local/cache/reports/dsh-source-latest.json'),
    VOICE_OBSERVATION_TEST_ROOT: resolve(here, '../../../.local/tmp') } })
if (result.error) throw result.error
process.exit(result.status ?? 1)
