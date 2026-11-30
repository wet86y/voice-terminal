/** Typecheck（类型检查）：复用已锁定 DSH 的校验库及编译器，不安装第二份依赖。 */
import { access, lstat, mkdir, symlink, unlink, readFile, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { spawnSync } from 'node:child_process'
const here = dirname(fileURLToPath(import.meta.url))
const source = resolve(here, '../../../.local/build/dsh/source')
const compiler = await import(pathToFileURL(resolve(source, 'node_modules/typescript/lib/typescript.js')).href)
const target = resolve(here, 'node_modules/zod')
try { await access(resolve(target, 'package.json')) } catch {
  const require = createRequire(resolve(source, 'packages/session/session-projection/package.json'))
  const dependency = dirname(require.resolve('zod/package.json'))
  const stale = await lstat(target).catch(() => undefined)
  if (stale) {
    if (!stale.isSymbolicLink()) throw new Error('校验库路径存在但不可读，保留现有目录')
    await unlink(target)
  }
  await mkdir(dirname(target), { recursive: true })
  await symlink(dependency, target, 'junction')
}
for (const file of ['tsconfig.host.json', 'tsconfig.client.json']) {
  // 临时配置使用绝对路径，源码不复制、不覆盖旧缓存；所有输出留在.local目录。
  const config = JSON.parse(await readFile(resolve(here, file), 'utf8'))
  const rewrite = value => resolve(here, value).replace(resolve(here, '../../../.local/build/dsh/source'), source)
  config.extends = rewrite(config.extends)
  for (const key of ['include', 'exclude']) if (config[key]) config[key] = config[key].map(rewrite)
  config.references = config.references.map(ref => ({ ...ref, path: rewrite(ref.path) }))
  if (config.compilerOptions.typeRoots) config.compilerOptions.typeRoots = config.compilerOptions.typeRoots.map(rewrite)
  const inputs = compiler.parseJsonConfigFileContent(config, compiler.sys, here)
  if (!inputs.fileNames.length || inputs.errors.length) throw new Error(`类型检查输入无效：${file}，源码文件数${inputs.fileNames.length}`)
  const temporary = resolve(here, '../../../.local/build/dsh', `plugin-${process.pid}-${file}`)
  await writeFile(temporary, JSON.stringify(config), 'utf8')
  const result = spawnSync(process.execPath, [resolve(source, 'node_modules/typescript/bin/tsc'), '-p', temporary], { stdio: 'inherit', windowsHide: true })
  await unlink(temporary)
  if (result.error) throw result.error
  if (result.status !== 0) process.exit(result.status ?? 1)
}
