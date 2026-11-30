//! 与画面共用观察周期，独立采集和封存程序音，供核心主机按顺序提取。
use crate::{
    native_vad::WebRtcVad,
    playback_loopback::{PlaybackEndpoint, PlaybackLoopback},
    wasapi_capture::{monotonic_device_time_us, CaptureFrame, FRAME_SAMPLES, TARGET_RATE},
    window_observation::WindowTarget,
};
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Condvar, Mutex,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

const FRAME_US: u64 = 20_000; // FRAME_US（每个 PCM 采集帧的时长，微秒）。
const PREROLL_FRAMES: usize = 10; // PREROLL_FRAMES（起声前保留 200 毫秒）。
const QUIET_FRAMES: usize = 15; // QUIET_FRAMES（连续 300 毫秒静默封段）。
const MAX_FRAMES: usize = 150; // MAX_FRAMES（每个离线任务最多三秒）。
const MAX_PENDING: usize = 128; // MAX_PENDING（采集端最多暂存 128 个待确认片段）。

pub(crate) struct Clip {
    pub sequence: u64,
    endpoint: PlaybackEndpoint,
    device_from_us: u64,
    device_to_us: u64,
    discontinuity_before: bool,
    pub pcm: Vec<u8>,
}

#[derive(Default)]
struct Buffer {
    clips: VecDeque<Arc<Clip>>,
    sequence: u64,
    dropped: u64,
    endpoint: Option<PlaybackEndpoint>,
    error: Option<String>,
    pending_from_us: Option<u64>, // pending_from_us（尚未闭合语音段的起点）。
}

impl Buffer {
    fn push(&mut self, mut clip: Clip) {
        assert!(self.clips.len() < MAX_PENDING);
        self.sequence += 1;
        clip.sequence = self.sequence;
        self.clips.push_back(Arc::new(clip));
    }
}

struct Segmenter {
    endpoint: PlaybackEndpoint,
    preroll: VecDeque<CaptureFrame>,
    speech: Vec<CaptureFrame>,
    quiet: usize,
    last: Option<(u64, u64)>, // 最后一帧的设备采样位置和单调时间。
    gap: bool,
}

impl Segmenter {
    fn new(endpoint: PlaybackEndpoint, gap: bool) -> Self {
        Self {
            endpoint,
            preroll: VecDeque::new(),
            speech: Vec::new(),
            quiet: 0,
            last: None,
            gap,
        }
    }

    fn seal(&mut self) -> Option<Clip> {
        let from = self.speech.first()?.device_time_us;
        let to = self.speech.last()?.device_time_us.saturating_add(FRAME_US);
        let frames = std::mem::take(&mut self.speech);
        self.quiet = 0;
        let pcm = frames
            .into_iter()
            .flat_map(|frame| frame.pcm.into_iter().flat_map(i16::to_le_bytes))
            .collect();
        let gap = std::mem::take(&mut self.gap);
        Some(Clip {
            sequence: 0,
            endpoint: self.endpoint.clone(),
            device_from_us: from,
            device_to_us: to,
            discontinuity_before: gap,
            pcm,
        })
    }

    fn push(&mut self, frame: CaptureFrame, speaking: bool) -> Option<Clip> {
        let broken = frame.discontinuity_before
            || frame.device_time_us == 0
            || self.last.is_some_and(|(sample, time)| {
                frame.start_sample != sample + FRAME_SAMPLES as u64
                    || frame.device_time_us <= time
                    || frame.device_time_us - time > 5 * FRAME_US
            });
        let previous = if broken {
            let clip = self.seal();
            self.preroll.clear();
            self.gap = true;
            self.last = None;
            clip
        } else {
            None
        };
        if frame.device_time_us == 0 {
            return previous;
        }
        self.last = Some((frame.start_sample, frame.device_time_us));
        if !speaking && self.speech.is_empty() {
            if self.preroll.len() == PREROLL_FRAMES {
                self.preroll.pop_front();
            }
            self.preroll.push_back(frame);
            return previous;
        }
        if self.speech.is_empty() {
            self.speech.extend(self.preroll.drain(..));
        }
        self.speech.push(frame);
        self.quiet = if speaking { 0 } else { self.quiet + 1 };
        if self.quiet == QUIET_FRAMES || self.speech.len() == MAX_FRAMES {
            return self.seal();
        }
        previous
    }
}

/// AudioQueue（独立的有界程序音队列）：只在服务端累计接收确认后释放。
#[derive(Clone)]
pub(crate) struct AudioQueue(Arc<AudioShared>);
struct AudioShared {
    buffer: Mutex<Buffer>,
    live: AtomicU64,
    stop: AtomicBool,
    capacity: Condvar,
    notify: Arc<tokio::sync::Notify>,
}
impl Clip {
    pub(crate) fn metadata(&self, cycle: &str) -> Value {
        json!({"cycle_id":cycle,"sequence":self.sequence,"endpoint":self.endpoint,
            "device_from_us":self.device_from_us,"device_to_us":self.device_to_us,
            "discontinuity_before":self.discontinuity_before})
    }
}
impl AudioQueue {
    #[cfg(test)]
    pub(crate) fn fixture(notify: Arc<tokio::sync::Notify>, pcm: Vec<u8>) -> Self {
        let mut buffer = Buffer::default();
        buffer.push(Clip {
            sequence: 0,
            endpoint: PlaybackEndpoint {
                kind: "device_mix",
                id: "fixture".into(),
            },
            device_from_us: 1_000_000,
            device_to_us: 4_000_000,
            discontinuity_before: false,
            pcm,
        });
        Self(Arc::new(AudioShared {
            buffer: Mutex::new(buffer),
            live: AtomicU64::new(0),
            stop: AtomicBool::new(false),
            capacity: Condvar::new(),
            notify,
        }))
    }
    pub(crate) fn next(&self, after: u64) -> Option<Arc<Clip>> {
        self.0
            .buffer
            .lock()
            .ok()?
            .clips
            .iter()
            .find(|c| c.sequence > after)
            .cloned()
    }
    pub(crate) fn acknowledge(&self, through: u64) -> Result<(), String> {
        let mut buffer = self.0.buffer.lock().map_err(|_| "程序音暂存不可用")?;
        if through > buffer.sequence {
            return Err("程序音确认超过采集水位".into());
        }
        while buffer.clips.front().is_some_and(|c| c.sequence <= through) {
            buffer.clips.pop_front();
        }
        self.0.capacity.notify_all();
        self.0.notify.notify_waiters();
        Ok(())
    }
    pub(crate) fn set_enabled(&self, enabled: bool) {
        let now = self.0.live.load(Ordering::Acquire);
        if (now % 2 == 0) != enabled {
            self.0.live.fetch_add(1, Ordering::AcqRel);
        }
        self.0.capacity.notify_all();
        self.0.notify.notify_waiters();
    }
    pub(crate) fn status(&self) -> Value {
        match self.0.buffer.lock() {
            Ok(b) => json!({"sequence":b.sequence,"pending":b.clips.len(),"dropped":b.dropped,
                "endpoint":b.endpoint,"error":b.error,"pending_from_us":b.pending_from_us,
                "state":if self.0.live.load(Ordering::Acquire)%2 != 0 {"paused"}
                    else if b.clips.len() >= MAX_PENDING {"capacity"}
                    else if b.error.is_some() {"unavailable"}
                    else if b.endpoint.is_some() {"running"} else {"starting"}}),
            Err(_) => json!({"state":"unavailable"}),
        }
    }
}
pub(crate) struct ObservationAudio {
    pub(crate) queue: AudioQueue,
    thread: Option<JoinHandle<()>>,
}
impl ObservationAudio {
    pub(crate) fn start(
        window: Option<WindowTarget>,
        notify: Arc<tokio::sync::Notify>,
    ) -> Result<Self, String> {
        let queue = AudioQueue(Arc::new(AudioShared {
            buffer: Mutex::new(Buffer::default()),
            live: AtomicU64::new(0),
            stop: AtomicBool::new(false),
            capacity: Condvar::new(),
            notify,
        }));
        let source = queue.clone();
        let thread = thread::Builder::new()
            .name("observation-audio".into())
            .spawn(move || run(window, &source.0))
            .map_err(|e| e.to_string())?;
        Ok(Self {
            queue,
            thread: Some(thread),
        })
    }
}
impl Drop for ObservationAudio {
    fn drop(&mut self) {
        {
            let _buffer = self
                .queue
                .0
                .buffer
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            self.queue.0.stop.store(true, Ordering::Release);
            self.queue.0.capacity.notify_all();
        }
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

fn run(window: Option<WindowTarget>, shared: &AudioShared) {
    let (buffer, live, stop) = (&shared.buffer, &shared.live, &shared.stop);
    let mut gap = false;
    while !stop.load(Ordering::Acquire) {
        let generation = live.load(Ordering::Acquire);
        if generation % 2 != 0 {
            thread::sleep(Duration::from_millis(40));
            continue;
        }
        let capture = || -> Result<(), String> {
            if let Some(window) = &window {
                window.validate_audio_target()?;
            }
            let mut stream = PlaybackLoopback::open(window.as_ref().map(WindowTarget::process_id))?;
            let mut vad = WebRtcVad::new(2)?;
            let mut segmenter = Segmenter::new(stream.endpoint.clone(), gap);
            {
                let mut buffer = buffer.lock().map_err(|_| "程序音暂存不可用")?;
                buffer.endpoint = Some(stream.endpoint.clone());
                buffer.error = None;
            }
            let mut check_at = Instant::now();
            let store = |clip| -> Result<(), String> {
                if let Some(clip) = clip {
                    let mut b = buffer.lock().map_err(|_| "程序音暂存不可用")?;
                    while b.clips.len() >= MAX_PENDING && !stop.load(Ordering::Acquire) {
                        b = shared.capacity.wait(b).map_err(|_| "程序音容量等待失败")?;
                    }
                    if !stop.load(Ordering::Acquire) {
                        b.push(clip);
                        shared.notify.notify_waiters();
                    }
                }
                Ok(())
            };
            let active =
                || !stop.load(Ordering::Acquire) && live.load(Ordering::Acquire) == generation;
            let result = loop {
                if !active() {
                    break Ok(());
                }
                if Instant::now() >= check_at {
                    check_at = Instant::now() + Duration::from_millis(250);
                    if let Some(window) = &window {
                        if let Err(error) = window.validate_audio_target() {
                            break Err(error);
                        }
                    }
                    match stream.default_endpoint_changed() {
                        Ok(false) => (),
                        Ok(true) => break Ok(()),
                        Err(error) => break Err(error),
                    }
                }
                if let Err(error) = stream.poll(|frame| {
                    if active() {
                        let speaking = vad.is_speech(TARGET_RATE, &frame.pcm)?;
                        store(segmenter.push(frame, speaking))?;
                        buffer
                            .lock()
                            .map_err(|_| "程序音状态不可用")?
                            .pending_from_us =
                            segmenter.speech.first().map(|frame| frame.device_time_us);
                    }
                    Ok(())
                }) {
                    break Err(error);
                }
                // 播放器暂停时可能完全没有采集包，仍须封存已录完的语音。
                if segmenter.last.is_some_and(|(_, at)| {
                    monotonic_device_time_us()
                        .is_ok_and(|now| now.saturating_sub(at) >= QUIET_FRAMES as u64 * FRAME_US)
                }) {
                    store(segmenter.seal())?;
                    buffer
                        .lock()
                        .map_err(|_| "程序音状态不可用")?
                        .pending_from_us = None;
                }
            };
            store(segmenter.seal())?;
            buffer
                .lock()
                .map_err(|_| "程序音状态不可用")?
                .pending_from_us = None;
            result
        };
        let result = capture();
        gap = true;
        if let Err(error) = result {
            if let Ok(mut buffer) = buffer.lock() {
                buffer.endpoint = None;
                buffer.error = Some(error);
            }
            let until = Instant::now() + Duration::from_secs(1);
            while !stop.load(Ordering::Acquire)
                && live.load(Ordering::Acquire) == generation
                && Instant::now() < until
            {
                thread::sleep(Duration::from_millis(40));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(sequence: u64, gap: bool) -> CaptureFrame {
        CaptureFrame {
            sequence,
            start_sample: sequence * FRAME_SAMPLES as u64,
            device_time_us: (sequence + 1) * FRAME_US,
            discontinuity_before: gap,
            pcm: vec![sequence as i16; FRAME_SAMPLES],
        }
    }

    #[test]
    fn splits_speech_at_capture_gap_and_bounds_a_long_segment() {
        let endpoint = PlaybackEndpoint {
            kind: "process_tree",
            id: "123".into(),
        };
        let mut segmenter = Segmenter::new(endpoint.clone(), false);
        assert!(segmenter.push(frame(0, true), true).is_none());
        let first = segmenter.push(frame(4, true), true).unwrap();
        assert_eq!(first.device_from_us, FRAME_US);
        assert_eq!(first.device_to_us, 2 * FRAME_US);
        assert_eq!(first.endpoint, endpoint);
        for sequence in 5..(4 + MAX_FRAMES as u64 - 1) {
            assert!(segmenter.push(frame(sequence, false), true).is_none());
        }
        let capped = segmenter
            .push(frame(4 + MAX_FRAMES as u64 - 1, false), true)
            .unwrap();
        assert!(capped.discontinuity_before);
        assert_eq!(capped.device_from_us, 5 * FRAME_US);
        assert_eq!(capped.pcm.len(), MAX_FRAMES * FRAME_SAMPLES * 2);
    }

    #[test]
    #[ignore = "需要交互式 Windows 播放端点与显式提供的合成 PCM 夹具"]
    fn records_speech_from_a_controlled_playback_process() {
        use crate::wasapi_render::WasapiRenderStream;

        let fixture = std::env::var_os("VOICE_OBSERVATION_AUDIO_TEST_PCM")
            .expect("提供 16 千赫兹单声道合成 PCM 夹具路径");
        let pcm = std::fs::read(fixture).unwrap();
        assert!(pcm.len() >= 2 * TARGET_RATE as usize && pcm.len() % 2 == 0);
        let samples: Vec<i16> = pcm
            .chunks_exact(2)
            .map(|chunk| i16::from_le_bytes([chunk[0], chunk[1]]))
            .collect();
        let process = std::process::id();
        let mut loopback = PlaybackLoopback::open(Some(process)).unwrap();
        assert_eq!(
            loopback.endpoint,
            PlaybackEndpoint {
                kind: "process_tree",
                id: process.to_string()
            }
        );
        let mut vad = WebRtcVad::new(2).unwrap();
        let mut segmenter = Segmenter::new(loopback.endpoint.clone(), false);
        let mut player = WasapiRenderStream::start_default().unwrap();
        let mut offset = 0;
        let deadline = Instant::now() + Duration::from_secs(12);
        let mut result = None;
        let mut frames = 0;
        let mut valid_timestamps = 0;
        let mut voice_frames = 0;
        while result.is_none() && Instant::now() < deadline {
            if player.snapshot().unwrap().buffered_ms < 500 {
                let end = (offset + 10 * FRAME_SAMPLES).min(samples.len());
                player
                    .enqueue_pcm16(TARGET_RATE, &samples[offset..end])
                    .unwrap();
                offset = if end == samples.len() { 0 } else { end };
            }
            loopback
                .poll(|frame| {
                    let speaking = vad.is_speech(TARGET_RATE, &frame.pcm)?;
                    frames += 1;
                    valid_timestamps += usize::from(frame.device_time_us > 0);
                    voice_frames += usize::from(speaking);
                    if let Some(clip) = segmenter.push(frame, speaking) {
                        result = Some(clip);
                    }
                    Ok(())
                })
                .unwrap();
        }
        let played_ms = player.snapshot().unwrap().played_ms;
        player.stop().unwrap();
        let clip = result.unwrap_or_else(|| panic!(
            "播放进程没有形成闭段，已播放 {played_ms} 毫秒，采集帧 {frames}，有效时刻 {valid_timestamps}，语音帧 {voice_frames}"
        ));
        assert!(clip.device_from_us > 0 && clip.device_to_us > clip.device_from_us);
        assert!(
            clip.pcm.len() >= FRAME_SAMPLES * 2 && clip.pcm.len() <= MAX_FRAMES * FRAME_SAMPLES * 2
        );
        assert!(clip.pcm.iter().any(|sample| *sample != 0));
    }
}
