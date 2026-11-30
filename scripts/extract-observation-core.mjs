/** Extract（固定抽取）：只从已核验的本仓库上游快照生成筛帧核心。 */
import { readFile, writeFile, mkdir, copyFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { createHash } from 'node:crypto';
const commit = '59c4d1a1b4bab0f6efec896f8bed578c352aca23';
const root = resolve(import.meta.dirname, '..');
const source = resolve(root, '.local/cache/research/see-now', `dsh-see-now-${commit}`);
const target = resolve(root, 'modules/screen-observation/vendor');
const original = await readFile(resolve(source, 'src/pipeline.js'), 'utf8');
if (createHash('sha256').update(original).digest('hex') !== 'db9d2dc2b61d2ebca116fcc03e02dc66c3a1802f4ee2c42cc9345ae5c0b7146a') throw Error('上游管线摘要不匹配');
const between = (a, b) => original.slice(original.indexOf(a), original.indexOf(b));
let core = between('export const DEFAULTS', '  function plan()');
core = core.replace('export function createPipeline(opts = {})', 'export function createDetector(opts = {}, onSelected = () => {})');
core = core.replace(/    if \(frames.length === 0\) sheetStart = entry.t;\n/, '');
core = core.replace('t: entry.t, buf: entry.buf, tier, via, level: lv, wall: entry.wall,', 't: entry.t, buf: entry.buf, tier, via, level: lv, wall: entry.wall, capture: entry.capture,');
core = core.slice(0, core.indexOf('    // 一次性：留下第一帧')) + '    onSelected(frames.pop());\n    if (log.length > 256) log.shift();\n    if (cutTimes.length > 256) cutTimes.shift();\n    return true;\n  }\n';
// noteChange（原拼图变化日志）只服务于上游封图，不参与评分或选帧。
core = core.slice(0, core.indexOf('  function noteChange')) + core.slice(core.indexOf('  function integralNeed'));
core += between('  function stillForeground', '  return {\n    /** 喂一帧。');
let push = between('    push({ t, buf }) {', '    /** 流结束：');
push = push.replace('push({ t, buf })', 'push({ t, buf, ...capture })').replace('t, buf, score: s,', 't, buf, capture, score: s,');
const header = `// See Now（持续看屏）0.2.6，固定提交 ${commit}。\n// 仅抽取评分、确认和选帧；封图由本项目管理。参见同目录 LICENSE/NOTICE。\nimport { BAR_WINDOW, SCAN_H, SCAN_W, bgBorderChanged, bgKeep, createScorer, scorePair } from './cuts.js';\nimport { createTiers, applyStrategy } from './tiers.js';\n`;
const finish = between('    finish() {', '      // 收尾这批也要') + '      return { ...stats };\n    },\n';
await mkdir(target, { recursive: true });
await writeFile(resolve(target, 'detector.js'), header + core + '  return {\n' + push + finish + '    stats,\n  };\n}\n');
for (const name of ['cuts.js', 'tiers.js']) await copyFile(resolve(source, 'src', name), resolve(target, name));
for (const name of ['LICENSE', 'NOTICE']) await copyFile(resolve(source, name), resolve(target, name));
await writeFile(resolve(target, 'source.json'), JSON.stringify({ commit, version: '0.2.6', repository: 'https://github.com/SAOS-3624/dsh-see-now', pipeline_sha256: createHash('sha256').update(original).digest('hex'), fields: { commit: '固定提交', version: '上游版本', repository: '官方来源', pipeline_sha256: '原始管线内容摘要' } }, null, 2) + '\n');
