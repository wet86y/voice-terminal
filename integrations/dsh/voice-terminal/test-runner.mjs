// Test runner（插件测试执行器）：复用受控源码依赖，成功后回收临时功能包。
import { spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { allTests } from './test-files.mjs'
const here = fileURLToPath(new URL('.', import.meta.url))
const bundles = fileURLToPath(new URL('../../../.local/build/dsh/bundles/', import.meta.url))
mkdirSync(bundles, { recursive: true })
const bundle = mkdtempSync(join(bundles, 'voice-terminal-test-'))
console.log('本次包验收目录：' + bundle)
const build = spawnSync(process.execPath, ['build.mjs', bundle, '--test'], { cwd: here, stdio: 'inherit', windowsHide: true })
if (build.status !== 0) process.exit(build.status ?? 1)
const result = spawnSync(process.execPath, ['--import', './test/source-register.mjs', '--test', ...allTests], {
  cwd: here, stdio: 'inherit', windowsHide: true,
  env: { ...process.env, VOICE_DSH_SOURCE_TEST: '0', VOICE_DSH_TEST_BUNDLE: bundle,
    VOICE_OBSERVATION_TEST_ROOT: fileURLToPath(new URL('../../../.local/tmp/', import.meta.url)) },
})
if (result.status === 0) rmSync(bundle, { recursive: true, force: true })
process.exit(result.status ?? 1)
