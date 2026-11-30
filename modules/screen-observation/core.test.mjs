import test from 'node:test';
import assert from 'node:assert/strict';
import { inflateSync } from 'node:zlib';
import { ObservationCore } from './index.mjs';
import { createDetector } from './vendor/detector.js';

function feed(core, count = 100) {
  for (let n = 0; n < count; n++) core.push({ t: n / 12, captured_at: 1700000000 + n / 12, device_time_us: Math.round(n * 1e6 / 12), buf: Buffer.alloc(64 * 36 * 3, Math.floor(n / 24) % 2 ? 220 : 30) });
}
test('消费节奏不改变代表帧与确认原因，重试不会认领后来帧', () => {
  const selectedA = [], selectedB = [];
  const a = new ObservationCore({ width: 64, height: 36, onReady: row => selectedA.push(row) });
  const b = new ObservationCore({ width: 64, height: 36, onReady: row => {
    selectedB.push(row);
    const frozen = b.freeze(`r${row.sequence}`);
    assert.strictEqual(b.freeze(`r${row.sequence}`), frozen);
    b.acknowledge(`r${row.sequence}`);
  } });
  feed(a); feed(b);
  assert.deepEqual(selectedA.map(({ sequence, captured_at, major }) => ({ sequence, captured_at, major })), selectedB.map(({ sequence, captured_at, major }) => ({ sequence, captured_at, major })));
  assert.ok(selectedA.some(row => row.major));
  const batch = a.freeze('request');
  assert.ok(batch.sheets.length >= 1);
  assert.ok(batch.sheets.every(sheet => sheet.frames.length <= 4 && sheet.data.subarray(1, 4).toString() === 'PNG'));
  assert.equal(batch.sheets.flatMap(sheet => sheet.frames).length, selectedA.length);
  const png = batch.sheets[0].data;
  const pixels = inflateSync(png.subarray(41, 41 + png.readUInt32BE(33)));
  // 第一张四格拼图应保留30/220/30/220的场景顺序，而非只验证文件头。
  const sample = (x, y) => pixels[y * (64 * 3 + 1) + 1 + x * 3];
  assert.deepEqual([sample(8, 4), sample(40, 4), sample(8, 22), sample(40, 22)], [30, 220, 30, 220]);
  assert.equal(a.status().pending, 0);
  a.restore('request');
  assert.equal(a.status().pending, selectedA.length);
});
test('周期失效阻止重试，暂停恢复保留原帧并隔离采集段', () => {
  const core = new ObservationCore({ width: 64, height: 36 });
  feed(core, 3);
  const original = core.segmentId;
  core.pause(); core.resume();
  assert.notEqual(core.segmentId, original);
  feed(core, 3);
  const batch = core.freeze('request');
  assert.equal(batch.sheets.length, 2);
  core.close();
  assert.throws(() => core.freeze('request'), /失效/);
  assert.equal(core.restore('request'), false);
});

test('离线排空保持上游末帧判定，正常消费不排空未来候选', () => {
  const selected = [];
  const detector = createDetector({ width: 64, height: 36, floorGapK: 2, floorMin: 2, floorMax: 20 }, row => selected.push({ t: row.t, via: row.via }));
  for (let n = 0; n <= 120; n++) detector.push({ t: n / 12, buf: Buffer.alloc(64 * 36 * 3, n === 120 ? 220 : 30) });
  assert.deepEqual(selected, [{ t: 0, via: 'start' }]);
  detector.finish();
  assert.deepEqual(selected, [{ t: 0, via: 'start' }, { t: 10, via: 'cut' }]);
});
