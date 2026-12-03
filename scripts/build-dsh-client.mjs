import { cp, mkdir, mkdtemp, readFile, rm, writeFile, copyFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

import { projectRoot } from './project-root.mjs'
const repoRoot = projectRoot(import.meta.url)
const bridgeDir = resolve(process.argv[2] ?? resolve(repoRoot, 'integrations/dsh/voice-terminal'))
const artifactDir = resolve(process.argv[3] ?? resolve(repoRoot, '.local/build/dsh/bundles/voice-terminal'))
const sourceDir = resolve(process.argv[4] ?? resolve(repoRoot, '.local/build/dsh/source'))
const clientRoot = resolve(sourceDir, 'packages/client')

function assertContained(parent, target) {
  const rel = relative(parent, target)
  if (!rel || rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel)) {
    throw new Error(`temporary DSH client build directory escaped its root: ${target}`)
  }
}

const manifest = JSON.parse(await readFile(resolve(bridgeDir, 'package.json'), 'utf8'))
if (manifest.name !== '@voice-terminal/dsh-plugin') {
  throw new Error(`unexpected DSH Bridge package name: ${manifest.name}`)
}

// 正式包沿用稳定路径生成源码映射和 CSS 名称；仅并行测试包使用独占的现场。
const isolated = process.argv.includes('--test')
const stageRoot = isolated ? await mkdtemp(resolve(clientRoot, 'voice-terminal-build-')) : resolve(clientRoot, 'voice-terminal-build')
assertContained(clientRoot, stageRoot)
if (!isolated) await mkdir(stageRoot)
try {
  await cp(resolve(bridgeDir, 'src'), resolve(stageRoot, 'src'), { recursive: true })
  await copyFile(resolve(bridgeDir, 'package.json'), resolve(stageRoot, 'package.json'))
  // 官方 hostPhase（宿主构建阶段）也读取宿主入口；生成值须在临时源码内可用。
  for (const name of ['version', 'generated-prompt']) {
    await copyFile(resolve(artifactDir, `lib/shared/${name}.js`), resolve(stageRoot, `src/shared/${name}.ts`))
  }
  await writeFile(resolve(stageRoot, 'tsdown.config.ts'), [
    "import { clientBundle } from '../tsdown.client.ts'",
    "export default clientBundle(import.meta.dirname, ['src/bridge/plugin.ts'], { hostPhase: true })",
    '',
  ].join('\n'), 'utf8')

  const tsdown = resolve(sourceDir, 'node_modules/tsdown/dist/run.mjs')
  if (!existsSync(tsdown)) throw new Error(`DSH tsdown build tool is missing: ${tsdown}`)
  const env = { ...process.env }
  delete env.DSH_BUILD_FACE
  const built = spawnSync(process.execPath, [tsdown, '--config', 'tsdown.config.ts'], {
    cwd: stageRoot,
    env,
    stdio: 'inherit',
    windowsHide: true,
  })
  if (built.error) throw built.error
  if (built.status !== 0) throw new Error(`DSH browser plugin build failed with exit ${built.status}`)

  const outputLib = resolve(stageRoot, 'lib')
  const artifactLib = resolve(artifactDir, 'lib')
  await mkdir(artifactLib, { recursive: true })
  for (const file of ['client.js', 'client.js.map']) {
    const source = resolve(outputLib, file)
    if (!existsSync(source)) throw new Error(`DSH browser plugin artifact is missing: ${source}`)
    await copyFile(source, resolve(artifactLib, file))
  }
  console.log(`Built DSH browser plugin into ${artifactLib}`)
} finally {
  await rm(stageRoot, { recursive: true, force: true })
}
