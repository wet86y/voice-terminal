import { readdirSync } from 'node:fs'

export const allTests = readdirSync(new URL('./test/', import.meta.url), { recursive: true })
  .filter(name => /\.test\.(mjs|ts)$/u.test(name))
  .map(name => 'test/' + name.replaceAll('\\', '/')).sort()

// 这些验收需要安装包，源码入口只执行其余用例。
export const packageTests = new Set(['test/loader-composition.test.mjs', 'test/wake-tasks/coexistence.test.mjs'])
