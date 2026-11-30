/** 使用锁定源码的真实公共适配器执行观察投影测试，不调用真实模型。 */
import { spawnSync } from 'node:child_process'
import { resolve } from 'node:path'
import { projectRoot } from './project-root.mjs'
const repo = projectRoot(import.meta.url)
const source = resolve(repo, '.local/build/dsh/source')
const result = spawnSync(process.execPath, [resolve(source, 'node_modules/tsx/dist/cli.mjs'),
  '--tsconfig', resolve(source, 'tsconfig.base.json'), '--test',
  resolve(repo, 'integrations/dsh/voice-terminal/test/observation-adapter.test.ts'),
  resolve(repo, 'integrations/dsh/voice-terminal/test/observation-runtime.test.ts'),
  resolve(repo, 'integrations/dsh/voice-terminal/test/observation-store.test.ts'),
  resolve(repo, 'integrations/dsh/voice-terminal/test/observation-files.test.ts')],
  { cwd: source, stdio: 'inherit', windowsHide: true,
    env: { ...process.env, VOICE_OBSERVATION_TEST_ROOT: resolve(repo, '.local/tmp') } })
if (result.error) throw result.error
process.exit(result.status ?? 1)
