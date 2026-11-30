/** ObservationCore（观察核心）：检测状态独立于交付批次；不访问屏幕或网络。 */
import { deflateSync, inflateSync } from 'node:zlib';
import { randomUUID, createHash } from 'node:crypto';
import { createDetector } from './vendor/detector.js';

export const OBSERVATION_WIDTH = 1050; // OBSERVATION_WIDTH（标准档画布宽度）。
export const OBSERVATION_HEIGHT = 600; // OBSERVATION_HEIGHT（标准档画布高度）。

const table = Uint32Array.from({ length: 256 }, (_, n) => {
  for (let k = 0; k < 8; k++) n = n & 1 ? 0xedb88320 ^ (n >>> 1) : n >>> 1;
  return n >>> 0;
});
function chunk(type, data) {
  const body = Buffer.concat([Buffer.from(type), data]);
  let crc = 0xffffffff;
  for (const byte of body) crc = table[(crc ^ byte) & 255] ^ (crc >>> 8);
  const result = Buffer.alloc(data.length + 12);
  result.writeUInt32BE(data.length); body.copy(result, 4);
  result.writeUInt32BE((crc ^ 0xffffffff) >>> 0, result.length - 4);
  return result;
}
export function encodePng(rgb, width, height) {
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width); header.writeUInt32BE(height, 4); header[8] = 8; header[9] = 2;
  const rows = Buffer.alloc((width * 3 + 1) * height);
  for (let y = 0; y < height; y++) rgb.copy(rows, y * (width * 3 + 1) + 1, y * width * 3, (y + 1) * width * 3);
  return Buffer.concat([Buffer.from([137,80,78,71,13,10,26,10]), chunk('IHDR', header), chunk('IDAT', deflateSync(rows, { level: 1 })), chunk('IEND', Buffer.alloc(0))]);
}
function decodeOwnPng(png, width, height) {
  // 仅解码本模块生成的无滤波RGB（红绿蓝）PNG，不接收外部文件。
  const length = png.readUInt32BE(33);
  const rows = inflateSync(png.subarray(41, 41 + length), { maxOutputLength: (width * 3 + 1) * height });
  const rgb = Buffer.alloc(width * height * 3);
  for (let y = 0; y < height; y++) rows.copy(rgb, y * width * 3, y * (width * 3 + 1) + 1, (y + 1) * (width * 3 + 1));
  return rgb;
}
function compose(frames, width, height) {
  if (frames.length === 1) return frames[0].png;
  const rgb = Buffer.alloc(width * height * 3);
  const columns = 2, rows = frames.length > 2 ? 2 : 1;
  frames.forEach((frame, index) => {
    const source = decodeOwnPng(frame.png, width, height);
    const cellW = Math.floor(width / columns), cellH = Math.floor(height / rows);
    const scale = Math.min(cellW / width, cellH / height);
    const w = Math.floor(width * scale), h = Math.floor(height * scale);
    const left = (index % columns) * cellW + Math.floor((cellW - w) / 2);
    const top = Math.floor(index / columns) * cellH + Math.floor((cellH - h) / 2);
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const s = (Math.floor(y / scale) * width + Math.floor(x / scale)) * 3;
      const d = ((top + y) * width + left + x) * 3;
      source.copy(rgb, d, s, s + 3);
    }
  });
  return encodePng(rgb, width, height);
}

export class ObservationCore {
  constructor({ cycleId = randomUUID(), width = OBSERVATION_WIDTH, height = OBSERVATION_HEIGHT, bufferBytes = 64 * 1024 ** 2, onReady = () => {} } = {}) {
    if (!Number.isInteger(width) || width < 64 || width > 4096 || !Number.isInteger(height) || height < 36 || height > 4096) throw Error('观察画面尺寸无效');
    Object.assign(this, { cycleId, width, height, bufferBytes, onReady });
    // 未来帧确认、编解码及管道预留20 MiB（兆二进制字节）；原件和待确认拼图各占剩余预算的一半。
    // 冻结仍保留可归还的原帧，不能把这两份同时存在的材料只计一次。
    const reserve = Math.max(20 * 1024 ** 2, width * height * 3 * 12);
    if (!Number.isSafeInteger(bufferBytes) || bufferBytes < reserve + width * height * 3 * 4) throw Error('观察帧缓冲预算不足');
    this.imageBudget = Math.floor((bufferBytes - reserve) / 2);
    this.sequence = 0; this.pending = []; this.frozen = new Map(); this.settled = new Set(); this.bytes = 0; this.closed = false; this.paused = false;
    this.beginSegment();
  }
  beginSegment() {
    this.segmentId = randomUUID(); this.lastT = -Infinity;
    this.detector = createDetector({ width: this.width, height: this.height, fps: 12, floorGapK: 2, floorMin: 2, floorMax: 20 }, frame => {
      const png = encodePng(frame.buf, this.width, this.height);
      const row = { sequence: ++this.sequence, segment_id: this.segmentId, t: frame.t, captured_at: frame.capture.captured_at, device_time_us: frame.capture.device_time_us, monitor_bounds: frame.capture.monitor_bounds ?? null, via: frame.via, png };
      this.pending.push(row); this.bytes += png.length;
      if (this.bytes >= this.imageBudget) { this.paused = true; this.pauseReason = 'capacity'; }
      this.onReady({ cycle_id: this.cycleId, segment_id: this.segmentId, sequence: row.sequence, major: frame.via === 'cut', captured_at: row.captured_at });
    });
  }
  push({ t, buf, captured_at, device_time_us, monitor_bounds }) {
    if (this.closed || this.paused) return false;
    if (!Number.isFinite(t) || t <= this.lastT || !Number.isFinite(captured_at) || !Number.isSafeInteger(device_time_us) || device_time_us < 0 || !Buffer.isBuffer(buf) || buf.length !== this.width * this.height * 3) throw Error('采集时间或RGB（红绿蓝）帧无效');
    this.lastT = t;
    this.detector.push({ t, buf: Buffer.from(buf), captured_at, device_time_us, monitor_bounds });
    return true;
  }
  freeze(requestId, throughSeq = this.sequence) {
    if (this.closed) throw Error('观察周期已失效');
    if (typeof requestId !== 'string' || !requestId || !Number.isSafeInteger(throughSeq) || throughSeq < 0 || throughSeq > this.sequence) throw Error('冻结标识或序号上界无效');
    if (this.frozen.has(requestId)) return this.frozen.get(requestId).result;
    if (this.settled.has(requestId)) throw Error('该请求已确认交付，不能认领新的画面');
    const frames = this.pending.filter(f => f.sequence <= throughSeq);
    const sheets = [];
    // 采集段之间不拼为一张，防止将切屏或暂停间隙误报为连续覆盖。
    for (let i = 0; i < frames.length;) {
      const group = [frames[i++]];
      while (i < frames.length && group.length < 4 && frames[i].segment_id === group[0].segment_id) group.push(frames[i++]);
      const data = compose(group, this.width, this.height);
      sheets.push({ asset_id: randomUUID(), cycle_id: this.cycleId, segment_id: group[0].segment_id, from: Math.min(...group.map(f => f.captured_at)), to: Math.max(...group.map(f => f.captured_at)), frames: group.map(({ png, ...meta }) => meta), width: this.width, height: this.height, mime_type: 'image/png', bytes: data.length, sha256: createHash('sha256').update(data).digest('hex'), data });
    }
    const result = { cycle_id: this.cycleId, request_id: requestId, through_seq: throughSeq, sheets };
    const originals = new Set(frames.map(frame => frame.png));
    const extraBytes = sheets.reduce((n, sheet) => n + (originals.has(sheet.data) ? 0 : sheet.data.length), 0);
    // 只有成品全部成功形成后才转移队列所有权；编码失败不能先移走确认帧。
    this.pending = this.pending.filter(f => f.sequence > throughSeq);
    this.bytes += extraBytes;
    if (this.bytes >= this.imageBudget) { this.paused = true; this.pauseReason = 'capacity'; }
    this.frozen.set(requestId, { frames, result, extraBytes });
    return result;
  }
  acknowledge(requestId) {
    const batch = this.frozen.get(requestId);
    if (!batch) return false;
    this.bytes -= batch.frames.reduce((n, f) => n + f.png.length, 0) + batch.extraBytes;
    this.frozen.delete(requestId);
    this.settled.add(requestId);
    return true;
  }
  restore(requestId) {
    if (this.closed) return false;
    const batch = this.frozen.get(requestId);
    if (!batch) return false;
    this.pending = [...batch.frames, ...this.pending].sort((a, b) => a.sequence - b.sequence);
    this.bytes -= batch.extraBytes;
    this.frozen.delete(requestId);
    return true;
  }
  pause() { this.paused = true; this.pauseReason = 'manual'; }
  resume() { if (this.closed) throw Error('观察周期已失效'); if (this.bytes >= this.imageBudget) throw Error('观察缓冲已满'); this.paused = false; this.pauseReason = null; this.beginSegment(); }
  close() { this.closed = true; this.pending = []; this.frozen.clear(); this.settled.clear(); this.bytes = 0; this.detector = null; }
  status() { return { cycle_id: this.cycleId, segment_id: this.segmentId, sequence: this.sequence, pending: this.pending.length, frozen: this.frozen.size, bytes: this.bytes, pause_reason: this.pauseReason ?? null, state: this.closed ? 'closed' : this.paused ? 'paused' : 'running' }; }
}
