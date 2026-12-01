/** 复用正式源码入口的四文件观察回归；宿主依赖统一使用锁定的已安装产物。 */
import { spawnSync } from 'node:child_process'
import { resolve } from 'node:path'
import { projectRoot } from './project-root.mjs'
const repo = projectRoot(import.meta.url)
const plugin = resolve(repo, 'integrations/dsh/voice-terminal')
const result = spawnSync(process.execPath, [resolve(plugin, 'test-source.mjs'),
  ...process.argv.slice(2),
  'test/observation-adapter.test.ts', 'test/observation-runtime.test.ts',
  'test/observation-store.test.ts', 'test/observation-files.test.ts'],
  { cwd: plugin, stdio: 'inherit', windowsHide: true,
    env: { ...process.env, VOICE_TEST_REPORT: process.env.VOICE_TEST_REPORT ?? resolve(repo, '.local/cache/reports/dsh-observation-latest.json') } })
if (result.error) throw result.error
process.exit(result.status ?? 1)
