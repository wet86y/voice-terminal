/** Build（构建）：一个安装包，独立宿主组件与官方浏览器闭包。 */
import { copyFile, mkdir, readFile, readdir, rm, writeFile, symlink } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath, pathToFileURL } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
import { projectRoot } from '../../../scripts/project-root.mjs'
const repo = projectRoot(import.meta.url)
const sourceRoot = resolve(repo, '.local/build/dsh/source')
const outputRoot = resolve(process.argv[2] ?? resolve(repo, '.local/build/dsh/bundles/voice-terminal'))
const runtimeBundles = resolve(repo, '.local/build/dsh/bundles')
const rel = relative(runtimeBundles, outputRoot)
if (!rel || rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel)) {
  throw new Error(`构建产物必须位于项目 bundles（功能包）目录：${outputRoot}`)
}
const ts = await import(pathToFileURL(resolve(sourceRoot, 'node_modules/typescript/lib/typescript.js')).href)
const manifest = JSON.parse(await readFile(resolve(here, 'package.json'), 'utf8'))

function run(args) {
  const result = spawnSync(process.execPath, args, { cwd: repo, stdio: 'inherit', windowsHide: true })
  if (result.error) throw result.error
  if (result.status !== 0) throw new Error(`插件构建检查失败：${args.join(' ')}`)
}

// 所有调用入口（包括 setup）先进行类型检查，避免仅转译掩盖错误。
run([resolve(here, 'typecheck.mjs')])
run([resolve(here, 'check.mjs')])

// 仅清理已验证的项目产物 lib（编译目录）；不触及宿主或用户存储。
await rm(resolve(outputRoot, 'lib'), { recursive: true, force: true })
async function compile(directory) {
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const source = resolve(directory, entry.name)
    if (entry.isDirectory()) { if (entry.name !== 'client') await compile(source); continue }
    if (!entry.name.endsWith('.ts') || entry.name.endsWith('.d.ts')) continue
    const sourceName = relative(resolve(here, 'src'), source)
    const target = resolve(outputRoot, 'lib', sourceName.replace(/\.ts$/u, '.js'))
    const result = ts.transpileModule(await readFile(source, 'utf8'), {
      fileName: source, reportDiagnostics: true,
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, sourceMap: true },
    })
    const errors = (result.diagnostics ?? []).filter(item => item.category === ts.DiagnosticCategory.Error)
    if (errors.length) throw new Error(errors.map(item => ts.flattenDiagnosticMessageText(item.messageText, '\n')).join('\n'))
    await mkdir(dirname(target), { recursive: true })
    await writeFile(target, result.outputText, 'utf8')
    await writeFile(`${target}.map`, result.sourceMapText ?? '{}', 'utf8')
  }
}
const hostLock = JSON.parse((await readFile(resolve(repo, 'config/dsh/runtime.lock.json'), 'utf8')).replace(/^\uFEFF/u, ''))
const sourcePackage = JSON.parse(await readFile(resolve(sourceRoot, 'package.json'), 'utf8'))
const hostRequire = createRequire(resolve(sourceRoot, 'packages/session/session-projection/package.json'))
const hostZod = JSON.parse(await readFile(hostRequire.resolve('zod/package.json'), 'utf8'))
const pluginPeers = Object.entries(manifest.peerDependencies)
if (sourcePackage.version !== hostLock.version
  || pluginPeers.some(([name, version]) => name.startsWith('@deepseek-ai/dsh-') && version !== hostLock.version)
  || manifest.engines?.dsh !== hostLock.version
  || manifest.peerDependencies['@deepseek-ai/cordis'] !== '~4.1.0'
  || manifest.dependencies['@deepseek-ai/schemastery'] !== '~3.19.0'
  || manifest.dependencies.zod !== hostZod.version
  || manifest.devDependencies['@deepseek-ai/cordis-plugin-loader'] !== '~1.1.0') {
  throw new Error('插件源码、兼容范围或 DSH（代理宿主）依赖尚未同步至目标版本')
}
await compile(resolve(here, 'src'))
// 宿主的公开源码子路径含 TypeScript；发布包在安装时直接加载 JS。
const { build: bundleRegion } = await import('esbuild')
await bundleRegion({ entryPoints: [resolve(sourceRoot, 'packages/compaction/compaction-basic/src/region.ts')],
  outfile: resolve(outputRoot, 'lib/shared/compaction-region.js'), bundle: true, platform: 'node',
  format: 'esm', external: ['@deepseek-ai/dsh-compaction', '@deepseek-ai/dsh-llm', '@deepseek-ai/dsh-session'],
  tsconfigRaw: {}, sourcemap: true,
  banner: { js: '/*!\n' + (await readFile(resolve(sourceRoot, 'LICENSE'), 'utf8')).trim() + '\n*/' } })
await rm(resolve(outputRoot, 'dsh-compatibility.json'), { force: true })

const prompt = `${await readFile(resolve(repo, 'config/shadow_agent/instructions.md'), 'utf8')}\n\n${await readFile(resolve(repo, 'config/dsh/shadow-agent.rules.md'), 'utf8')}`
await writeFile(resolve(outputRoot, 'lib/shared/generated-prompt.js'), `export const GENERATED_SHADOW_PROMPT = ${JSON.stringify(prompt)}\n`)
await writeFile(resolve(outputRoot, 'lib/shared/version.js'), `export const BUNDLE_VERSION = ${JSON.stringify(manifest.version)}\n`)
const metadata = await readFile(resolve(here, 'preset/shadow-agent/preset.yml'), 'utf8')
const yamlField = field => {
  const value = metadata.match(new RegExp(`^${field}:\\s*(.+?)\\s*$`, 'mu'))?.[1]
  if (!value) throw new Error(`预设缺少 ${field}（元数据字段）`)
  return JSON.stringify(value)
}
const composition = (await readFile(resolve(here, 'preset/shadow-agent/agent.cordis.yml'), 'utf8')).trimEnd()
for (const id of ['tool-pwsh', 'tool-fs', 'tool-jobs', 'tool-skill', 'compaction-basic', 'tool-subagent', 'tool-web', 'workflow-ptc']) {
  if (!composition.includes(`id: ${id}`)) throw new Error(`代理预设缺少原有能力：${id}`)
}
if (/tools\.restrict|exact safe tool surface/u.test(composition)) throw new Error('影子代理预设不得缩减默认工具可见性')
const presetPatch = `- insert:\n    - id: preset-shadow-agent\n      name: '@deepseek-ai/dsh-agent-preset'\n      config:\n        id: shadow-agent\n        name: ${yamlField('name')}\n        description: ${yamlField('description')}\n        order: 5\n        plugins:\n${composition.split(/\r?\n/u).map(line => `          ${line}`).join('\n')}\n`
await writeFile(resolve(outputRoot, 'cordis.patch.yml'), `${(await readFile(resolve(here, 'host.patch.yml'), 'utf8')).trimEnd()}\n${presetPatch}`)
for (const file of ['package.json', 'README.md', 'components.json']) await copyFile(resolve(here, file), resolve(outputRoot, file))
// 上游观察代码为 MIT（宽松开源许可证）派生，功能包必须携带原始版权和许可。
await copyFile(resolve(repo, 'licenses/dsh-windows-remote-ssh-MIT.txt'), resolve(outputRoot, 'dsh-windows-remote-ssh-MIT.txt'))
const deviceNative = resolve(outputRoot, 'native/win32') // deviceNative（设备辅助进程打包目录）。
await mkdir(deviceNative, { recursive: true })
await copyFile(resolve(here, 'native/win32/device-helper.ps1'), resolve(deviceNative, 'device-helper.ps1'))
for (const language of ['en', 'zh-CN']) {
  const target = resolve(outputRoot, `lib/wake-tasks/locale/${language}.json`)
  await mkdir(dirname(target), { recursive: true })
  await copyFile(resolve(here, `src/wake-tasks/locale/${language}.json`), target)
}
run([resolve(repo, 'scripts/build-dsh-client.mjs'), here, outputRoot, sourceRoot,
  ...(process.argv.includes('--test') ? ['--test'] : [])])
// package exports（包导出）和组件声明均必须指向真实发布文件。
for (const entry of [...Object.values(manifest.exports), ...JSON.parse(await readFile(resolve(here, 'components.json'), 'utf8')).components.map(component => component.runtime_entry)]) {
  if (!existsSync(resolve(outputRoot, entry))) throw new Error(`运行入口缺失：${entry}`)
}

// 隔离测试用依赖链接：正式安装由官方包管理器解析 peerDependencies（同宿主依赖）。
if (process.argv.includes('--test')) {
  const require = createRequire(resolve(sourceRoot, 'python/sdk-runtime/package.json'))
  const paths = ts.readConfigFile(resolve(sourceRoot, 'tsconfig.base.json'), ts.sys.readFile).config.compilerOptions.paths
  for (const name of Object.keys({ ...manifest.dependencies, ...manifest.peerDependencies })) {
    const alias = paths[name]?.[0]
    const packageRoot = alias ? dirname(alias.endsWith('/src') ? alias : dirname(alias)) : undefined
    const resolver = packageRoot ? createRequire(resolve(sourceRoot, packageRoot, 'package.json'))
      : manifest.dependencies[name] ? createRequire(resolve(here, 'package.json')) : require
    const entry = resolver.resolve(`${name}/package.json`)
    const target = resolve(outputRoot, 'node_modules', name)
    if (!existsSync(target)) {
      await mkdir(dirname(target), { recursive: true })
      await symlink(dirname(entry), target, process.platform === 'win32' ? 'junction' : 'dir')
    }
  }
  const entrypointCheck = spawnSync(process.execPath, ['--input-type=module', '-e', [
    "import { readFile } from 'node:fs/promises'",
    "for (const specifier of ['@voice-terminal/dsh-plugin', '@voice-terminal/dsh-plugin/device-control', '@voice-terminal/dsh-plugin/wake-tasks', '@voice-terminal/dsh-plugin/presearch']) {",
    '  const plugin = await import(specifier)',
    "  if (typeof plugin.apply !== 'function') throw new Error(`${specifier} has no plugin apply export`)",
    '}',
    "for (const language of ['en', 'zh-CN']) {",
    '  const url = new URL(import.meta.resolve(`@voice-terminal/dsh-plugin/wake-tasks/locale/${language}.json`))',
    "  const resource = JSON.parse(await readFile(url, 'utf8'))",
    "  if (!resource.meta?.title || !resource.meta?.description) throw new Error(`Wake task ${language} metadata is incomplete`)",
    '}',
    "console.log('桥接、设备控制、唤醒任务和独立研究入口均已加载。')",
    '',
  ].join('\n')], { cwd: outputRoot, stdio: 'inherit', windowsHide: true })
  if (entrypointCheck.error) throw entrypointCheck.error
  if (entrypointCheck.status !== 0) throw new Error('插件桥接、唤醒任务入口或元数据子路径加载失败')
}
await writeFile(resolve(outputRoot, 'dsh-compatibility.json'), JSON.stringify({
  schema: 2,
  dsh_version: hostLock.version,
  bridge_protocol: hostLock.distribution.bridge_protocol,
  adapter: hostLock.distribution.adapter,
  package_name: manifest.name,
  plugin_version: manifest.version,
  package_exports: {
    bridge: manifest.exports['.'],
    compaction: manifest.exports['./compaction'],
    device_control: manifest.exports['./device-control'],
    wake_tasks: manifest.exports['./wake-tasks'],
    presearch: manifest.exports['./presearch'],
    wake_tasks_locale_en: manifest.exports['./wake-tasks/locale/en.json'],
    wake_tasks_locale_zh_cn: manifest.exports['./wake-tasks/locale/zh-CN.json'],
  },
  peer_dependencies: manifest.peerDependencies,
  fields: {
    schema: '适配记录格式', dsh_version: '已适配宿主版本', bridge_protocol: '桥接协议', adapter: '运行适配器',
    package_name: '功能包名称', plugin_version: '项目插件版本', package_exports: '必须可解析的入口与子路径元数据',
    bridge: '桥接入口导出目标', compaction: '受管会话节点压缩入口', device_control: '设备控制入口导出目标', wake_tasks: '唤醒任务入口导出目标', wake_tasks_locale_en: '唤醒任务英文元数据导出目标',
    wake_tasks_locale_zh_cn: '唤醒任务简体中文元数据导出目标', peer_dependencies: '插件要求的宿主包版本',
  },
}, null, 2) + '\n')
console.log(`DSH 统一功能包已构建：${outputRoot}`)
