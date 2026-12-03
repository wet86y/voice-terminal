/** Typecheck（类型检查）：复用已锁定 DSH 的校验库及编译器，不安装第二份依赖。 */
import { lstat, mkdir, symlink, unlink, readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
const here = dirname(fileURLToPath(import.meta.url))
const source = resolve(here, '../../../.local/build/dsh/source')
const compiler = await import(pathToFileURL(resolve(source, 'node_modules/typescript/lib/typescript.js')).href)
const target = resolve(here, 'node_modules/zod')
const hostRequire = createRequire(resolve(source, 'packages/session/session-projection/package.json'))
const dependency = dirname(hostRequire.resolve('zod/package.json'))
const hostVersion = JSON.parse(await readFile(resolve(dependency, 'package.json'), 'utf8')).version
const localVersion = await readFile(resolve(target, 'package.json'), 'utf8').then(JSON.parse).then(value => value.version).catch(() => undefined)
if (localVersion !== hostVersion) {
  const stale = await lstat(target).catch(() => undefined)
  if (stale) {
    if (!stale.isSymbolicLink()) throw new Error('校验库版本不符且不是受管依赖链接，保留原内容')
    await unlink(target)
  }
  await mkdir(dirname(target), { recursive: true })
  await symlink(dependency, target, 'junction')
}
for (const file of ['tsconfig.host.json', 'tsconfig.client.json']) {
  // 在原输入目录解析并直接诊断源码，避免临时配置位置改变隐式排除范围而形成空检查。
  const config = JSON.parse(await readFile(resolve(here, file), 'utf8'))
  const rewrite = value => resolve(here, value).replace(resolve(here, '../../../.local/build/dsh/source'), source)
  config.extends = rewrite(config.extends)
  for (const key of ['include', 'exclude']) if (config[key]) config[key] = config[key].map(rewrite)
  config.references = config.references.map(ref => ({ ...ref, path: rewrite(ref.path) }))
  if (config.compilerOptions.typeRoots) config.compilerOptions.typeRoots = config.compilerOptions.typeRoots.map(rewrite)
  const inputs = compiler.parseJsonConfigFileContent(config, compiler.sys, here)
  if (!inputs.fileNames.length || inputs.errors.length) throw new Error(`类型检查输入无效：${file}，源码文件数${inputs.fileNames.length}`)
  // 公开的范围提交源码与插件使用同一个锁定宿主。
  inputs.options.paths['@deepseek-ai/dsh-compaction-basic/src/*'] = inputs.options.paths['@deepseek-ai/dsh-compaction-basic'].map(path => path + '/*')
  const program = compiler.createProgram({ rootNames: inputs.fileNames, options: inputs.options,
    projectReferences: inputs.projectReferences })
  const errors = compiler.getPreEmitDiagnostics(program).filter(item => item.category === compiler.DiagnosticCategory.Error)
  if (errors.length) {
    console.error(compiler.formatDiagnosticsWithColorAndContext(errors, {
      getCanonicalFileName: path => path, getCurrentDirectory: () => here, getNewLine: () => '\n',
    }))
    process.exit(1)
  }
  console.log(`Typecheck ${file}: ${inputs.fileNames.length} source files`)
}
