//! 观察队列与批次事务：筛帧不受冻结、确认和消费频率影响。
use super::{detector::{Detector, Selected}, image, Frame, WorkerPacket};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
};
use uuid::Uuid;

struct Row {
    sequence: u64,   // sequence（已确认帧递增序号）。
    segment: String, // segment（采集段标识）。
    metadata: Value, // metadata（帧时间、采集范围和确认原因）。
    png: Arc<[u8]>,  // png（原始帧的压缩图片，共享所有权）。
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn image_identity_and_coverage_do_not_depend_on_audio_or_delivery_retry() {
        let mut core = ObservationCore::new("independent", 64, 36, 64 * 1024 * 1024).unwrap();
        for n in 0..2 {
            core.push(Frame {
                rgb: vec![91; 64 * 36 * 3],
                t: 1. + n as f64 * 0.1,
                captured_at: 100. + n as f64 * 0.1,
                device_time_us: 1_000_000 + n * 100_000,
                monitor_bounds: json!(null),
            })
            .unwrap();
        }
        let asset = &core.freeze("same", None).unwrap().assets[0];
        assert_eq!(asset.metadata["height"], 36);
        assert!(asset.metadata.get("audio_strip").is_none());
        assert!(asset.metadata["coverage_window"]["device_from_us"].is_u64());
        let original = asset.data.clone();
        let identity = asset.metadata.clone();
        assert!(image::decode(&original, 64, 36)
            .unwrap()
            .iter()
            .all(|byte| *byte == 91));
        let retry = &core.freeze("same", None).unwrap().assets[0];
        assert_eq!(retry.data, original);
        assert_eq!(retry.metadata, identity);
        assert!(core.acknowledge("same"));
        assert_eq!(core.status()["bytes"], 0);
    }
    #[test]
    fn idle_flush_confirms_single_candidate_once_with_original_time_and_coverage() {
        let mut core = ObservationCore::new("idle", 64, 36, 64 * 1024 * 1024).unwrap();
        core.push(Frame {
            rgb: vec![91; 64 * 36 * 3],
            t: 1.25,
            captured_at: 1_700_000_001.25,
            device_time_us: 1_250_000,
            monitor_bounds: json!([10, 20, 74, 56]),
        }).unwrap();
        assert!(core.drain_ready().is_empty());
        assert_eq!(core.status()["sequence"], 0);

        core.flush_pending().unwrap();
        let ready = core.drain_ready();
        assert_eq!(ready.len(), 1);
        assert_eq!(ready[0].header["captured_at"], 1_700_000_001.25);
        let asset = &core.freeze("first", None).unwrap().assets[0];
        assert_eq!(asset.metadata["frames"][0]["t"], 1.25);
        assert_eq!(asset.metadata["frames"][0]["device_time_us"], 1_250_000u64);
        assert_eq!(asset.metadata["frames"][0]["monitor_bounds"], json!([10, 20, 74, 56]));
        assert_eq!(asset.metadata["from"], 1_700_000_001.25);
        assert_eq!(asset.metadata["to"], 1_700_000_001.25);
        assert_eq!(asset.metadata["coverage_window"], json!({"device_from_us": 1_250_000u64,
            "device_to_us": 1_250_000u64}));
        assert!(core.acknowledge("first"));

        core.flush_pending().unwrap();
        core.flush_pending().unwrap();
        assert!(core.drain_ready().is_empty());
        assert_eq!(core.status()["sequence"], 1);
        assert!(core.freeze("again", None).unwrap().assets.is_empty());
        assert_eq!(core.status()["bytes"], 0);
    }
    #[test]
    fn failed_collage_leaves_all_originals_and_accounting_in_pending_queue() {
        let mut c = ObservationCore::new("fault", 64, 36, 64 * 1024 * 1024).unwrap();
        for segment in 0..2 {
            for n in 0..2 {
                c.push(Frame {
                    rgb: vec![30 + segment * 80; 64 * 36 * 3],
                    t: (segment * 2 + n) as f64,
                    captured_at: 1700000000. + (segment * 2 + n) as f64,
                    device_time_us: (segment * 2 + n) as u64 * 1_000_000,
                    monitor_bounds: Value::Null,
                })
                .unwrap();
            }
        }
        assert!(c.pending.len() >= 2);
        let before = c.status();
        let sequences = c.pending.iter().map(|f| f.sequence).collect::<Vec<_>>();
        c.pending[0].png = Arc::from(b"broken internal image".as_slice());
        assert!(c.freeze("encoding-failure", None).is_err());
        assert_eq!(c.status(), before);
        assert_eq!(
            c.pending.iter().map(|f| f.sequence).collect::<Vec<_>>(),
            sequences
        );
    }
}

pub struct Asset {
    pub metadata: Value, // metadata（交付图片说明）。
    pub data: Arc<[u8]>, // data（交付图片二进制数据）。
}

pub struct Frozen {
    frames: Vec<Row>,       // frames（仍可归还的确认原帧）。
    pub assets: Vec<Asset>, // assets（稳定标识的成品图片）。
    extra_bytes: usize,     // extra_bytes（拼图新分配的压缩字节）。
}

pub struct ObservationCore {
    cycle: String,                      // cycle（本次观察周期）。
    segment: String,                    // segment（当前连续采集段）。
    width: usize,                       // width（画布宽度）。
    height: usize,                      // height（画布高度）。
    image_budget: usize,                // image_budget（压缩原图及冻结图片总预算）。
    detector: Option<Detector>,         // detector（与交付独立的检测状态）。
    sequence: u64,                      // sequence（最后确认帧序号）。
    last_t: f64,                        // last_t（严格递增的相对采集时间）。
    pending: Vec<Row>,                  // pending（尚未认领的确认原帧）。
    frozen: HashMap<String, Frozen>,    // frozen（等待交付确认的批次）。
    settled: HashSet<String>,           // settled（已结算请求，禁止迟到重试认领新帧）。
    bytes: usize,                       // bytes（当前计费的图片字节）。
    closed: bool,                       // closed（周期已关闭）。
    pause_reason: Option<&'static str>, // pause_reason（手动或容量暂停原因）。
    ready: Vec<Value>,                  // ready（本次推帧产生的确认事件）。
    coverage_through: Option<u64>,      // coverage_through（上一代表帧的画面覆盖终点）。
}

impl ObservationCore {
    pub fn new(cycle: &str, width: usize, height: usize, budget: usize) -> Result<Self, String> {
        if cycle.is_empty() || cycle.len() > 128 {
            return Err("观察周期标识无效".into());
        }
        if !(64..=4096).contains(&width) || !(36..=4096).contains(&height) {
            return Err("观察画面尺寸无效".into());
        }
        let reserve = (20 * 1024 * 1024).max(width * height * 3 * 12);
        if budget < reserve + width * height * 3 * 4 {
            return Err("观察帧缓冲预算不足".into());
        }
        let mut core = Self {
            cycle: cycle.into(),
            segment: String::new(),
            width,
            height,
            image_budget: (budget - reserve) / 2,
            detector: None,
            sequence: 0,
            last_t: f64::NEG_INFINITY,
            pending: Vec::new(),
            frozen: HashMap::new(),
            settled: HashSet::new(),
            bytes: 0,
            closed: false,
            pause_reason: None,
            ready: Vec::new(),
            coverage_through: None,
        };
        core.begin_segment()?;
        Ok(core)
    }

    pub fn begin_segment(&mut self) -> Result<(), String> {
        self.ensure_open()?;
        self.segment = Uuid::new_v4().to_string();
        self.last_t = f64::NEG_INFINITY;
        self.detector = Some(Detector::new(self.width, self.height));
        self.coverage_through = None;
        Ok(())
    }

    pub fn push(&mut self, frame: Frame) -> Result<(), String> {
        if self.closed || self.pause_reason.is_some() {
            return Ok(());
        }
        if !frame.t.is_finite()
            || frame.t <= self.last_t
            || !frame.captured_at.is_finite()
            || frame.device_time_us > 9_007_199_254_740_991
            || frame.rgb.len() != self.width * self.height * 3
        {
            return Err("采集时间或RGB（红绿蓝）帧无效".into());
        }
        self.last_t = frame.t;
        let selected = self
            .detector
            .as_mut()
            .ok_or("观察检测器已关闭")?
            .push(frame);
        self.accept_selected(selected)
    }

    /// 空闲时仅确认已经采集的候选，不生成新帧或延长原采集覆盖。
    pub fn flush_pending(&mut self) -> Result<(), String> {
        if self.closed || self.pause_reason.is_some() {
            return Ok(());
        }
        let selected = self.detector.as_mut().ok_or("观察检测器已关闭")?.finish();
        self.accept_selected(selected)
    }

    fn accept_selected(&mut self, selected: Vec<Selected>) -> Result<(), String> {
        for selected in selected {
            let frame = selected.frame;
            let png = image::encode(&frame.rgb, self.width, self.height)?;
            self.sequence = self.sequence.checked_add(1).ok_or("观察帧序号耗尽")?;
            let mut metadata = json!({"sequence":self.sequence,"segment_id":self.segment,"t":frame.t,
                "captured_at":frame.captured_at,"device_time_us":frame.device_time_us,
                "monitor_bounds":frame.monitor_bounds,"via":selected.via});
            // 覆盖时间由画面自身推进，不依赖程序音启动、封段或识别。
            metadata["coverage_from_us"] =
                json!(self.coverage_through.unwrap_or(frame.device_time_us));
            self.coverage_through = Some(frame.device_time_us);
            self.bytes += png.len();
            self.pending.push(Row {
                sequence: self.sequence,
                segment: self.segment.clone(),
                metadata,
                png,
            });
            self.check_capacity();
            self.ready.push(json!({"event":"ready","cycle_id":self.cycle,"segment_id":self.segment,
                "sequence":self.sequence,"major":selected.via == "cut","captured_at":frame.captured_at,"payload_bytes":0}));
        }
        Ok(())
    }

    pub fn freeze(&mut self, request: &str, through: Option<u64>) -> Result<&Frozen, String> {
        self.ensure_open()?;
        let through = through.unwrap_or(self.sequence);
        if request.is_empty() || request.len() > 128 || through > self.sequence {
            return Err("冻结标识或序号上界无效".into());
        }
        if self.frozen.contains_key(request) {
            return Ok(&self.frozen[request]);
        }
        if self.settled.contains(request) {
            return Err("该请求已确认交付，不能认领新的画面".into());
        }
        let frames = self
            .pending
            .iter()
            .take_while(|r| r.sequence <= through)
            .collect::<Vec<_>>();
        let (mut assets, mut index, mut extra_bytes) = (Vec::new(), 0, 0);
        while index < frames.len() {
            let start = index;
            index += 1;
            while index < frames.len()
                && index - start < 4
                && frames[index].segment == frames[start].segment
            {
                index += 1;
            }
            let group = &frames[start..index];
            let images = group.iter().map(|f| f.png.clone()).collect::<Vec<_>>();
            let audio_from = group[0].metadata["coverage_from_us"]
                .as_u64()
                .unwrap_or(group[0].metadata["device_time_us"].as_u64().unwrap());
            let audio_to = group[group.len() - 1].metadata["device_time_us"]
                .as_u64()
                .unwrap();
            let data = image::compose(&images, self.width, self.height)?;
            if group.len() > 1 {
                extra_bytes += data.len();
            }
            let from = group
                .iter()
                .map(|f| f.metadata["captured_at"].as_f64().unwrap())
                .fold(f64::INFINITY, f64::min);
            let to = group
                .iter()
                .map(|f| f.metadata["captured_at"].as_f64().unwrap())
                .fold(f64::NEG_INFINITY, f64::max);
            let mut metadata = json!({"asset_id":Uuid::new_v4().to_string(),"cycle_id":self.cycle,
                "segment_id":group[0].segment,"from":from,"to":to,
                "frames":group.iter().map(|f| &f.metadata).collect::<Vec<_>>(),
                "width":self.width,"height":self.height,
                "mime_type":"image/png","bytes":data.len(),
                "sha256":format!("{:x}",Sha256::digest(&data))});
            metadata["coverage_window"] =
                json!({"device_from_us":audio_from,"device_to_us":audio_to});
            assets.push(Asset { metadata, data });
        }
        // 所有图片都形成后才转移队列；编码、解码失败不能提前丢失原帧。
        let count = frames.len();
        let frames = self.pending.drain(..count).collect();
        self.bytes += extra_bytes;
        self.check_capacity();
        self.frozen.insert(
            request.into(),
            Frozen {
                frames,
                assets,
                extra_bytes,
            },
        );
        Ok(&self.frozen[request])
    }

    pub fn acknowledge(&mut self, request: &str) -> bool {
        let Some(batch) = self.frozen.remove(request) else {
            return false;
        };
        self.bytes -= batch.frames.iter().map(|f| f.png.len()).sum::<usize>() + batch.extra_bytes;
        self.settled.insert(request.into());
        true
    }

    pub fn restore(&mut self, request: &str) -> bool {
        if self.closed {
            return false;
        }
        let Some(batch) = self.frozen.remove(request) else {
            return false;
        };
        self.pending.extend(batch.frames);
        self.pending.sort_unstable_by_key(|f| f.sequence);
        self.bytes -= batch.extra_bytes;
        true
    }

    pub fn pause(&mut self) {
        self.pause_reason = Some("manual");
    }

    pub fn resume(&mut self) -> Result<(), String> {
        self.ensure_open()?;
        if self.bytes >= self.image_budget {
            return Err("观察缓冲已满".into());
        }
        self.pause_reason = None;
        self.begin_segment()
    }

    pub fn close(&mut self) {
        self.closed = true;
        self.pending.clear();
        self.frozen.clear();
        self.settled.clear();
        self.ready.clear();
        self.bytes = 0;
        self.detector = None;
    }

    pub fn status(&self) -> Value {
        json!({"cycle_id":self.cycle,"segment_id":self.segment,"sequence":self.sequence,
            "pending":self.pending.len(),"frozen":self.frozen.len(),"bytes":self.bytes,
            "pause_reason":self.pause_reason,"state":if self.closed { "closed" } else if self.pause_reason.is_some() { "paused" } else { "running" }})
    }

    pub fn drain_ready(&mut self) -> Vec<WorkerPacket> {
        self.ready
            .drain(..)
            .map(|header| WorkerPacket {
                header,
                data: Arc::from([]),
            })
            .collect()
    }

    fn ensure_open(&self) -> Result<(), String> {
        if self.closed {
            Err("观察周期已失效".into())
        } else {
            Ok(())
        }
    }
    fn check_capacity(&mut self) {
        if self.bytes >= self.image_budget {
            self.pause_reason = Some("capacity");
        }
    }
}
