/** Worker（算法工作进程）：4字节头长度＋JSON（结构化控制头）＋二进制像素。 */
import { once } from 'node:events';
import { ObservationCore, OBSERVATION_WIDTH, OBSERVATION_HEIGHT } from './index.mjs';

if (Number(process.versions.node.split('.')[0]) < 20) throw Error('持续观察需要Node.js（脚本运行环境）20或更高版本');
let core;
let input = Buffer.alloc(0);
const notifications = [];
async function send(header, payload = Buffer.alloc(0)) {
  const json = Buffer.from(JSON.stringify({ ...header, payload_bytes: payload.length }));
  if (json.length > 16384) throw Error('观察控制头超限');
  const prefix = Buffer.alloc(4); prefix.writeUInt32LE(json.length);
  if (!process.stdout.write(Buffer.concat([prefix, json, payload]))) await once(process.stdout, 'drain');
}
async function handle(message, data) {
  if (message.operation === 'start') {
    if (core && !core.closed) throw Error('观察周期仍在运行');
    if (typeof message.cycle_id !== 'string' || !message.cycle_id || message.cycle_id.length > 128) throw Error('周期标识无效');
    core = new ObservationCore({ cycleId: message.cycle_id, onReady: row => notifications.push(row) });
  } else {
    if (!core || core.closed || message.cycle_id !== core.cycleId) throw Error('观察周期不匹配或已失效');
    switch (message.operation) {
      case 'frame':
        core.push({ t: message.t, captured_at: message.captured_at, device_time_us: message.device_time_us, monitor_bounds: message.monitor_bounds, buf: data });
        break;
      case 'freeze': {
        const batch = core.freeze(message.request_id, message.through_seq);
        for (const sheet of batch.sheets) {
          const { data: pixels, ...metadata } = sheet;
          await send({ event: 'asset', request_id: message.request_id, asset: metadata }, pixels);
        }
        break;
      }
      case 'acknowledge': core.acknowledge(message.request_id); break;
      case 'restore': core.restore(message.request_id); break;
      case 'pause': core.pause(); break;
      case 'resume': core.resume(); break;
      case 'segment': core.beginSegment(); break;
      case 'stop': core.close(); break;
      case 'status': break;
      default: throw Error('不支持的观察操作');
    }
  }
  for (const row of notifications.splice(0)) await send({ event: 'ready', ...row });
  await send({ event: 'completed', request_id: message.request_id, status: core.status() });
}
try {
  for await (const chunk of process.stdin) {
    input = Buffer.concat([input, chunk]);
    while (input.length >= 4) {
      const size = input.readUInt32LE();
      if (size < 2 || size > 16384) throw Error('控制头长度无效');
      if (input.length < 4 + size) break;
      const message = JSON.parse(input.subarray(4, 4 + size).toString('utf8'));
      const bytes = message.payload_bytes ?? 0;
      if (!Number.isSafeInteger(bytes) || bytes < 0 || bytes > OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 3 || (message.operation !== 'frame' && bytes !== 0)) throw Error('像素负载长度无效');
      if (input.length < 4 + size + bytes) break;
      const data = input.subarray(4 + size, 4 + size + bytes);
      input = input.subarray(4 + size + bytes);
      try { await handle(message, data); }
      catch (error) { await send({ event: 'error', request_id: message.request_id, error: error.message }); }
    }
  }
  if (input.length) throw Error('观察输入意外截断');
} catch (error) {
  await send({ event: 'error', error: error.message });
  process.exitCode = 1;
} finally { core?.close(); }
