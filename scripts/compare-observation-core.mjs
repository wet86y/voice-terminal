/** 迁移对照专用：旧 JavaScript（脚本语言）作为固定参考，不被产品启动或加载。 */
import { createScorer } from '../modules/screen-observation/vendor/cuts.js';
import { createDetector } from '../modules/screen-observation/vendor/detector.js';
import { ObservationCore } from '../modules/screen-observation/index.mjs';
import { inflateSync } from 'node:zlib';
import { createHash } from 'node:crypto';

// kind（素材类别）与 n（帧序号）也由原生测试生成；不读取屏幕、用户资料或网络。
function pixels(kind, n, width=64, height=36) {
  const rgb = Buffer.alloc(width * height * 3);
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    const scene = Math.floor(n / 31) % 3;
    let color;
    switch (kind) {
      case 0: color = Array(3).fill(Math.floor(n / 24) % 2 ? 220 : 30); break;
      case 1: color = [(x*17+y*31+scene*71)%256,(x*43+y*7+scene*41)%256,(x*3+y*53+scene*29)%256]; break;
      case 2: color = y<4 || y>=32 ? [0,0,0] : [(x*3+scene*11)%64,(y*2+scene*17)%64,(x+y+scene*23)%64]; break;
      case 3: color = n%70>=24 && n%70<28 && x>=5 && x<59 && y>=4 && y<32 ? [240,170,80] : [(x*13+y*7)%256,(x*3+y*11)%256,(x*5+y*3)%256]; break;
      case 4: color = (Math.floor(((x+n*2)%64)/4)+Math.floor(y/4))%2===0 ? [30,90,180] : [180,90,30]; break;
      case 5: { const v = (x*73+y*97+n*31+(x*y*n)%257)%256; color = [v,(v*11+n)%256,(v*7+y)%256]; break; }
      default: color = n>=250 ? [190,20,70] : [42,42,42];
    }
    rgb.set(color,(y*width+x)*3);
  }
  return rgb;
}

// 用原始双精度字节比较时间，避免十进制文本解析引入一个末位误差。
const timeBits = t => { const b=Buffer.alloc(8); b.writeDoubleLE(t); return b.toString('hex'); };
const cases = [];
for (let kind=0; kind<7; kind++) {
  const scorer = createScorer({width:64,height:36,gateMcRadius:4,bgWindow:6,bgModel:true,bgRefWindow:24,futureMinScore:12,scoreNormalize:true});
  const selected = [], scores = [];
  const detector = createDetector({width:64,height:36,floorGapK:2,floorMin:2,floorMax:20}, s => selected.push([timeBits(s.t),s.via]));
  for (let n=0; n<=250; n++) {
    const buf = pixels(kind,n), r = scorer(buf);
    scores.push([r.score,r.mcScore??0,r.mcBox??0,r.mcFill??0,r.mcSpanY,r.guardY,r.bgScore,r.bgStable,r.bgChanged]);
    detector.push({t:n/12+Math.floor(n/41)*0.23,buf});
  }
  const online = selected.slice(); detector.finish();
  cases.push({scores,selected:online,finished:selected});
}
const core = new ObservationCore({cycleId:'fixture',width:64,height:36});
const gridCases=[];
for (const [width,height] of [[1050,600],[1279,719]]) {
  const scorer=createScorer({width,height,gateMcRadius:4,bgWindow:6,bgModel:true,bgRefWindow:24,futureMinScore:12,scoreNormalize:true});
  const scores=[];
  for(let n=0;n<24;n++) {
    const r=scorer(pixels(5,n,width,height));
    scores.push([r.score,r.mcScore??0,r.mcBox??0,r.mcFill??0,r.mcSpanY,r.guardY,r.bgScore,r.bgStable,r.bgChanged]);
  }
  gridCases.push({width,height,scores});
}
const transactions = [];
const feed = (start,count) => { for(let n=start;n<start+count;n++) core.push({t:n/12,captured_at:1700000000+n/12,device_time_us:Math.round(n*1e6/12),monitor_bounds:[-1920,0,0,1080],buf:pixels(0,n)}); };
const snapshot = () => { const {sequence,pending,frozen,state,pause_reason}=core.status(); return {sequence,pending,frozen,state,pause_reason}; };
const freeze = (id,through) => {
  const batch=core.freeze(id,through);
  const sheets=batch.sheets.map(sheet=>{
    const rows=inflateSync(sheet.data.subarray(41,41+sheet.data.readUInt32BE(33)));
    const rgb=Buffer.alloc(64*36*3);
    for(let y=0;y<36;y++) rows.copy(rgb,y*64*3,y*(64*3+1)+1,(y+1)*(64*3+1));
    return {from:sheet.from,to:sheet.to,frames:sheet.frames.map(({segment_id,...f})=>f),rgb_sha256:createHash('sha256').update(rgb).digest('hex')};
  });
  transactions.push({sheets,status:snapshot()});
};
feed(0,36); freeze('first',1); feed(36,74); freeze('first',4); freeze('second',3);
core.restore('first'); core.pause(); core.resume(); feed(0,36); freeze('third',5);
core.restore('second'); core.acknowledge('third'); freeze('fourth'); core.acknowledge('fourth');
transactions.push({status:snapshot()});
function canonicalTimes(value) {
  if (Array.isArray(value)) value.forEach(canonicalTimes);
  else if (value && typeof value==='object') for (const [key,v] of Object.entries(value)) {
    if (['t','captured_at','from','to'].includes(key) && typeof v==='number') value[key]=timeBits(v);
    else canonicalTimes(v);
  }
}
canonicalTimes(transactions);
process.stdout.write(JSON.stringify({cases,gridCases,transactions}));
