import { resolve, sep } from 'node:path'
import { pathToFileURL } from 'node:url'

// 老测试的模块路径也是源码测试使用的虚拟入口。包测试把它绑定到本轮构建。
export const defaultBundle = new URL('../../../../.local/build/dsh/bundles/voice-terminal-test/', import.meta.url)
export const testBundle = process.env.VOICE_DSH_TEST_BUNDLE
  ? pathToFileURL(resolve(process.env.VOICE_DSH_TEST_BUNDLE) + sep) : defaultBundle
export const dependencyManifest = process.env.VOICE_DSH_SOURCE_TEST === '1'
  ? new URL('../../../../.local/build/dsh/source/apps/cli/package.json', import.meta.url)
  : new URL('package.json', testBundle)
