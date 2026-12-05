/** Frontend layout check（真实弹窗布局回归）：固定数据、正式组件、无业务写入。 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { access, mkdir, readFile, readdir, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { join, relative } from 'node:path'
import { parseArgs } from 'node:util'
import { setTimeout as delay } from 'node:timers/promises'
import { createServer as createViteServer, normalizePath } from 'vite'
import vue from '@vitejs/plugin-vue'
import { projectRoot } from './project-root.mjs'
import { LayoutBrowserClient, closeLayoutResources } from './layout-browser-client.mjs'

const root = projectRoot(import.meta.url) // root（源码根目录）。
const sceneNames = { components: '组件设置', caption: '悬浮字幕', history: '版本日志', resource: '资源清单', hotword: '热词编辑器', workspace: '工作区清理', sync: '版本同步', image: '图片查看器', long: '长说明' }
const { values } = parseArgs({ options: {
  scene: { type: 'string', multiple: true }, viewport: { type: 'string', multiple: true },
  screenshots: { type: 'string', default: 'all' }, list: { type: 'boolean' }, help: { type: 'boolean' },
} })
if (values.help || values.list) {
  console.log(values.help
    ? '源码布局验收：--scene=history,resource --viewport=390x600 --screenshots=all|failures；可重复传入场景与视口。--list 列出场景。默认保留原完整范围及截图。'
    : JSON.stringify({ scenes: sceneNames, viewports: ['1200x900', '960x720（版本日志）', '390x600', '800x360'] }, null, 2))
  process.exit(0)
}
const selectedScenes = [...new Set(values.scene?.flatMap(value => value.split(',')) ?? Object.keys(sceneNames))]
for (const scene of selectedScenes) assert.ok(Object.hasOwn(sceneNames, scene), `未知布局场景：${scene}；使用 --list 查看。`)
assert.ok(['all', 'failures'].includes(values.screenshots), '--screenshots 使用 all 或 failures。')
const selectedViewports = values.viewport && [...new Set(values.viewport.flatMap(value => value.split(',')))].map(value => {
  assert.match(value, /^[1-9]\d*x[1-9]\d*$/u, '视口格式为宽x高，例如 390x600。')
  return value.split('x').map(Number)
})
const viewports = defaults => selectedViewports ?? defaults
const started = performance.now(), timings = {}, screenshots = []
const report = join(root, '.local/cache/reports/frontend-dialog-layout') // report（固定验收报告目录）。
const frontend = join(root, 'apps/frontend')
const fixture = join(root, 'tests/fixtures/ui-dialog-layout.mjs')
const profile = process.env.VOICE_TERMINAL_LAYOUT_PROFILE || join(root, '.local/cache/frontend-dialog-layout-browser') // profile（独立的浏览器渲染缓存；并行验收可指定独立目录）。
const candidates = [process.env.VOICE_TERMINAL_LAYOUT_BROWSER,
  join(process.env['PROGRAMFILES(X86)'] || 'C:/Program Files (x86)', 'Microsoft/Edge/Application/msedge.exe'),
  join(process.env.PROGRAMFILES || 'C:/Program Files', 'Microsoft/Edge/Application/msedge.exe'),
].filter(Boolean) // candidates（浏览器候选路径）；VOICE_TERMINAL_LAYOUT_BROWSER（自定义渲染引擎）。
let executable
for (const candidate of candidates) { try { await access(candidate); executable = candidate; break } catch {} }
assert.ok(executable, '未找到渲染浏览器，请设置 VOICE_TERMINAL_LAYOUT_BROWSER（渲染引擎路径）。')
await mkdir(report, { recursive: true }); await mkdir(profile, { recursive: true })
// 与桌面开发入口相同，按需转换正式组件源码；不生成夹具发布包。
const vite = await createViteServer({
  configFile: false, root: frontend, logLevel: 'error', plugins: [vue()], appType: 'custom',
  cacheDir: join(root, '.local/cache/vitest/layout'),
  optimizeDeps: { entries: [normalizePath(relative(frontend, fixture))] },
  server: { middlewareMode: true, hmr: false, watch: null, cors: false, fs: { allow: [root] } },
})
timings.source_ready_ms = performance.now() - started
const html = `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>.layout-fixture{height:100%;overflow:auto;padding:24px}</style><div id="app"></div><script type="module" src="/@fs/${normalizePath(fixture)}"></script></html>`
const expectedVersions = (await readdir(join(root, 'docs/releases'))).filter(name => /^v\d+\.\d+\.\d+\.md$/.test(name)).length // expectedVersions（随包版本日志数量）。
const server = createServer(async (request, response) => {
  try {
    response.setHeader('Cache-Control', 'no-store')
    const pathname = new URL(request.url, 'http://localhost').pathname
    if (pathname === '/' || pathname === '/index.html') {
      response.setHeader('Content-Type', 'text/html; charset=utf-8')
      response.end(await vite.transformIndexHtml(pathname, html))
    } else vite.middlewares(request, response, () => { response.writeHead(404); response.end() })
  } catch (error) { response.writeHead(500); response.end(String(error)) }
})
server.listen(0, '127.0.0.1'); await once(server, 'listening')
const origin = `http://127.0.0.1:${server.address().port}` // origin（隔离页面地址，仅监听本机）。
const browser = spawn(executable, ['--headless=new', '--no-first-run', '--disable-background-networking', '--disable-sync',
  '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'], { windowsHide: true, stdio: 'ignore' })
let socket, client, failure, cleanupError
const checks = [], errors = [] // checks（验收结果）、errors（页面异常）。
const call = (method, params = {}) => client.call(method, params)
async function evaluate(expression) {
  const result = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true })
  if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails))
  return result.result.value
}
async function click(selector) {
  // text=（按钮文字选择）：按真实操作名称定位，避免依赖按钮排列顺序。
  const point = await evaluate(`(()=>{const s=${JSON.stringify(selector)},e=s.startsWith('text=')?[...document.querySelectorAll('button')].find(e=>e.textContent.trim()===s.slice(5)):document.querySelector(s);if(!e)throw Error('未找到目标控件：'+s);e.scrollIntoView({block:'nearest'});const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()`)
  await call('Input.dispatchMouseEvent', { type: 'mouseMoved', ...point })
  for (const type of ['mousePressed', 'mouseReleased']) await call('Input.dispatchMouseEvent', { type, ...point, button: 'left', clickCount: 1 })
  await delay(180)
}
async function pressEscape() {
  for (const type of ['keyDown', 'keyUp']) await call('Input.dispatchKeyEvent', { type, key: 'Escape', windowsVirtualKeyCode: 27 })
  await delay(100)
}
async function screenshot(name) {
  if (values.screenshots === 'failures' && name !== 'failure.png') return
  const result = await call('Page.captureScreenshot', { format: 'png' })
  await writeFile(join(report, name), Buffer.from(result.data, 'base64'))
  screenshots.push(name)
}
async function viewport(width, height) { await call('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false }); await delay(180) }
async function show(scene) { await evaluate(`window.__UI_LAYOUT__.show(${JSON.stringify(scene)})`); await delay(180) }
async function dialogBounds() {
  const bounds = await evaluate(`(()=>{const d=document.querySelector('dialog:modal'),p=d.querySelector('.apply-dialog'),b=d.querySelector('.dialog-body'),f=d.querySelector('.dialog-actions');const r=p.getBoundingClientRect(),fr=f?.getBoundingClientRect();return {left:r.left,top:r.top,right:r.right,bottom:r.bottom,viewportWidth:innerWidth,viewportHeight:innerHeight,footerVisible:!fr||fr.top>=0&&fr.bottom<=innerHeight,contentHeight:b.clientHeight,contentScroll:b.scrollHeight,horizontalOverflow:b.scrollWidth>b.clientWidth+1}})()`)
  assert.ok(bounds.left >= 0 && bounds.top >= 0 && bounds.right <= bounds.viewportWidth + 1 && bounds.bottom <= bounds.viewportHeight + 1, JSON.stringify(bounds))
  assert.ok(bounds.footerVisible && bounds.contentHeight > 0 && !bounds.horizontalOverflow, JSON.stringify(bounds))
  return bounds
}
async function listGeometry(selector, count, scrollsWithDialog = true) { // scrollsWithDialog（列表随公共内容区滚动）。
  const data = await evaluate(`(()=>{const rows=[...document.querySelectorAll(${JSON.stringify(selector)})],list=rows[0]?.parentElement;return {count:rows.length,listClipped:list&&list.scrollHeight>list.clientHeight+1,clipped:rows.map((e,index)=>({index,height:e.clientHeight,content:e.scrollHeight})).filter(e=>!e.height||e.content>e.height+1)}})()`)
  assert.equal(data.count, count); assert.deepEqual(data.clipped, [], JSON.stringify(data))
  if (scrollsWithDialog) assert.equal(data.listClipped, false, '普通列表不能再建立限高裁切层。')
  return data
}
try {
  let targets
  for (let attempt = 0; attempt < 100; attempt++) {
    try {
      const port = Number((await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0])
      targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()
      if (targets.some(target => target.type === 'page')) break
    } catch {}
    await delay(100)
  }
  assert.ok(targets?.some(target => target.type === 'page'), '隔离渲染引擎未就绪。')
  socket = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl)
  client = new LayoutBrowserClient(socket, message => {
    if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails.text)
  })
  await once(socket, 'open'); await call('Runtime.enable'); await call('Page.enable')
  await call('Emulation.setFocusEmulationEnabled', { enabled: true }); await viewport(1200, 900)
  await call('Page.navigate', { url: origin })
  for (let count = 0; count < 100 && !await evaluate('window.__UI_LAYOUT__?.ready'); count++) await delay(100)
  assert.ok(await evaluate('window.__UI_LAYOUT__?.ready'))
  timings.browser_ready_ms = performance.now() - started - timings.source_ready_ms
  const checksStarted = performance.now()
  if (selectedScenes.includes('history')) await click('text=更新日志')
  for (const [width, height] of selectedScenes.includes('history') ? viewports([[1200, 900], [960, 720], [390, 600], [800, 360]]) : []) {
    await viewport(width, height)
    await evaluate('document.querySelector(".dialog-body").scrollTop=0')
    await listGeometry('.release-history-entry', expectedVersions)
    assert.ok((await dialogBounds()).contentScroll > (await dialogBounds()).contentHeight)
    await screenshot(`history-${width}x${height}.png`)
    await click('.release-history-toggle')
    await listGeometry('.release-history-entry', expectedVersions)
    assert.ok(await evaluate('document.querySelector(".release-history-body").clientHeight > 100'))
    await screenshot(`history-expanded-${width}x${height}.png`)
    await click('.release-history-toggle')
    await evaluate('document.querySelector(".dialog-body").scrollTop=1e7')
    assert.ok(await evaluate('(()=>{const r=document.querySelector(".release-history-entry:last-child").getBoundingClientRect(),b=document.querySelector(".dialog-body").getBoundingClientRect();return r.bottom<=b.bottom+1&&r.bottom>b.top})()'))
    await dialogBounds()
    checks.push(`版本日志 ${width}×${height}：${expectedVersions} 个版本折叠、展开、末项可达、文字完整`)
  }
  for (const [scene, open, selector, count] of [
    ['resource', null, '.install-bundle-list li', 30],
    ['hotword', 'text=导入词表', null, 0],
    ['workspace', '.workspace-cleanup-action', '.storage-entry', 40],
    ['sync', null, null, 0],
    ['image', '.capture-thumbnail', null, 0],
    ['long', null, '.dialog-body>p', 60],
  ]) {
    if (!selectedScenes.includes(scene)) continue
    await viewport(1200, 900); await show(scene)
    if (open) await click(open)
    for (const [width, height] of viewports([[1200, 900], [390, 600], [800, 360]])) {
      await viewport(width, height)
      if (scene === 'workspace') {
        assert.equal(await evaluate('Boolean(document.querySelector("dialog:modal"))'), false, '本机空间管理应在页内展开。')
        await listGeometry(selector, count, false)
        assert.ok(await evaluate('(()=>{const p=document.querySelector("#local-storage-panel");return p.clientWidth>0&&p.scrollWidth<=p.clientWidth+1})()'), '本机空间管理不能横向裁切。')
        await evaluate('document.querySelector("#local-storage-panel button.workspace-confirm-button").scrollIntoView({block:"end"})')
        await screenshot(`${scene}-${width}x${height}.png`)
        checks.push(`本机空间管理 ${width}×${height}：40项自然展开、无弹窗、操作可达`)
        continue
      }
      const bounds = await dialogBounds()
      if (selector) await listGeometry(selector, count, scene !== 'long')
      if (scene === 'hotword') assert.ok(await evaluate('document.querySelector("dialog textarea").clientHeight >= 220'))
      if (scene === 'image') assert.ok(await evaluate('document.querySelector(".image-stage").clientHeight > 0'))
      if (scene === 'resource' || scene === 'long') assert.ok(bounds.contentScroll > bounds.contentHeight)
      await screenshot(`${scene}-${width}x${height}.png`)
      checks.push(`${sceneNames[scene]} ${width}×${height}：内容、滚动及操作区完整`)
    }
  }
  if (selectedScenes.includes('components')) {
    await show('components')
    await evaluate(`document.querySelector('[data-category="speech"] .local-category-toggle').click()`)
    await delay(180)
    await evaluate(`document.querySelector('[data-component="paraformer"] .local-component-action').click()`)
    await delay(180)
    for (const [width, height] of viewports([[1200, 900], [390, 600]])) {
      await viewport(width, height)
      await evaluate(`document.querySelector('[aria-label="主流式识别快速模式开关"]').scrollIntoView({block:'center'})`)
      const geometry = await evaluate(`(()=>{const input=document.querySelector('[aria-label="主流式识别快速模式开关"]'),row=input.closest('label'),r=row.getBoundingClientRect();return {role:input.getAttribute('role'),checked:input.checked,left:r.left,right:r.right,width:innerWidth,overflow:row.scrollWidth>row.clientWidth+1,description:document.getElementById(input.getAttribute('aria-describedby')).textContent}})()`)
      assert.equal(geometry.role, 'switch')
      assert.ok(geometry.left >= 0 && geometry.right <= geometry.width + 1 && !geometry.overflow, JSON.stringify(geometry))
      assert.ok(geometry.description.includes('可能降低准确率'))
      await evaluate(`document.querySelector('[aria-label="主流式识别快速模式开关"]').click()`)
      await delay(180)
      assert.notEqual(await evaluate(`document.querySelector('[aria-label="主流式识别快速模式开关"]').checked`), geometry.checked)
      await screenshot(`components-${width}x${height}.png`)
      checks.push(`组件设置 ${width}×${height}：快速模式状态、切换及说明完整`)
    }
  }
  if (selectedScenes.includes('caption')) {
    for (const [width, height] of viewports([[390, 600], [800, 360]])) {
      await viewport(width, height)
      await show('caption')
      await evaluate('window.__UI_LAYOUT__.caption(5000,750)')
      await delay(80)
      const geometry = () => evaluate(`(()=>{const v=document.querySelector('.floating-caption-viewport'),f=document.querySelector('.floating-caption-focus'),a=v.getBoundingClientRect(),b=f.getBoundingClientRect();return {left:v.scrollLeft,text:f.textContent,visible:b.left>=a.left-1&&b.right<=a.right+1,width:a.width}})()`)
      const initial = await geometry()
      await delay(500)
      const advanced = await geometry()
      assert.ok(initial.visible && advanced.visible, JSON.stringify({ initial, advanced }))
      assert.ok(advanced.left > initial.left && advanced.text !== initial.text)
      await screenshot(`caption-${width}x${height}.png`)
      await evaluate('window.__UI_LAYOUT__.caption(5500,0)')
      await delay(200)
      const paused = await geometry()
      await delay(800)
      assert.equal((await geometry()).text, paused.text)
      checks.push(`悬浮字幕 ${width}×${height}：句内推进、阅读范围可见、暂停保持`)
    }
  }
  await pressEscape()
  assert.deepEqual(await evaluate('window.__UI_LAYOUT__.blocked'), [])
  assert.deepEqual(errors, [])
  timings.checks_ms = performance.now() - checksStarted
} catch (error) {
  failure = error
  try { await screenshot('failure.png') } catch {}
} finally {
  const cleanupStarted = performance.now()
  try {
    await closeLayoutResources({ call, socket, vite, server, browser })
  } catch (error) { cleanupError = error }
  timings.cleanup_ms = performance.now() - cleanupStarted
  timings.total_ms = performance.now() - started
  const error = failure ?? cleanupError
  await writeFile(join(report, 'result.json'), JSON.stringify({
    结果: error ? '失败' : '通过',
    范围: { scenes: selectedScenes, viewports: selectedViewports ?? '默认视口', screenshots: values.screenshots },
    ...(error ? { 原因: error.stack, 已完成检查: checks } : { 检查数量: checks.length, 检查: checks }),
    ...(failure && cleanupError ? { 收尾异常: cleanupError.stack } : {}),
    页面异常: errors, 本轮截图: screenshots, 耗时: timings,
  }, null, 2))
}
if (failure) throw failure
if (cleanupError) throw cleanupError
console.log(`真实弹窗布局回归通过：${checks.length} 项；报告：${report}`)
