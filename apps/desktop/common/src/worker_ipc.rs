//! Private worker v2 framing. PCM stays binary; only metadata and replies use JSON.
use serde::{Deserialize, Serialize};
use std::{
    collections::VecDeque,
    sync::{Arc, Condvar, Mutex},
};

pub const VERSION: u32 = 2;
const CAPTURE_MAGIC: &[u8; 4] = b"PCM2";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProcessingEvidence {
    pub state: String,
    pub near_end_voice: Option<bool>,
    pub protected_interruption_available: bool,
    pub reverse_generation: u64,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorkerCaptureFrame {
    pub capture_generation: u64,
    pub sequence: u64,
    pub start_sample: u64,
    pub device_time_us: u64,
    pub discontinuity_before: bool,
    #[serde(skip)]
    pub pcm: Vec<u8>,
    #[serde(skip)]
    pub budget: Option<std::sync::Arc<tokio::sync::OwnedSemaphorePermit>>,
    pub audio_processing: ProcessingEvidence,
}

impl WorkerCaptureFrame {
    pub fn to_debug_value(&self) -> serde_json::Value {
        let mut value = serde_json::to_value(self).expect("capture metadata serializes");
        value["pcm_le_bytes"] = serde_json::json!(self.pcm);
        value
    }
}

#[derive(Debug, Clone)]
pub enum CaptureEvent {
    Frame(WorkerCaptureFrame),
    Stopped {
        capture_generation: u64,
    },
    Failed {
        capture_generation: u64,
        error: String,
    },
}

pub type PlaybackEvent = crate::wasapi_render::KeyPlaybackSnapshot;

pub fn encode_capture(frame: &WorkerCaptureFrame) -> Result<Vec<u8>, String> {
    let metadata = serde_json::to_vec(frame).map_err(|_| "采集元数据编码失败")?;
    let mut bytes = Vec::with_capacity(8 + metadata.len() + frame.pcm.len());
    bytes.extend_from_slice(CAPTURE_MAGIC);
    bytes.extend_from_slice(&(metadata.len() as u32).to_be_bytes());
    bytes.extend_from_slice(&metadata);
    bytes.extend_from_slice(&frame.pcm);
    Ok(bytes)
}

pub fn decode_capture(bytes: &[u8]) -> Result<Option<WorkerCaptureFrame>, String> {
    if !bytes.starts_with(CAPTURE_MAGIC) {
        return Ok(None);
    }
    if bytes.len() < 8 {
        return Err("采集事件头不完整".into());
    }
    let size = u32::from_be_bytes(bytes[4..8].try_into().expect("four bytes")) as usize;
    if size == 0 || size > 4096 || 8 + size + 640 != bytes.len() {
        return Err("采集事件长度无效".into());
    }
    let mut frame: WorkerCaptureFrame =
        serde_json::from_slice(&bytes[8..8 + size]).map_err(|_| "采集事件元数据无效")?;
    frame.pcm = bytes[8 + size..].to_vec();
    Ok(Some(frame))
}

#[derive(Default)]
struct OutboxState {
    controls: VecDeque<Vec<u8>>,
    playback: VecDeque<Vec<u8>>,
    capture: Option<Vec<u8>>,
    closed: bool,
}

/// One capture packet in flight; the existing 64-frame device queue remains the scheduling reserve.
#[derive(Clone, Default)]
pub(super) struct Outbox(Arc<(Mutex<OutboxState>, Condvar)>);

impl Outbox {
    pub fn control(&self, bytes: Vec<u8>) -> Result<(), String> {
        let (lock, changed) = &*self.0;
        let mut state = lock.lock().map_err(|_| "设备回执队列不可用")?;
        if state.closed {
            return Err("设备回执管道已关闭".into());
        }
        // Request admission is bounded by the client's pending-request limit.
        if state.controls.len() >= 128 {
            return Err("设备回执队列已满".into());
        }
        state.controls.push_back(bytes);
        changed.notify_one();
        Ok(())
    }

    /// Completed output no longer occupies a physical slot; observations use a recent window.
    pub fn playback(&self, bytes: Vec<u8>) -> bool {
        let (lock, changed) = &*self.0;
        let Ok(mut state) = lock.lock() else {
            return false;
        };
        if state.closed {
            return false;
        }
        if state.playback.len() == crate::wasapi_render::PLAYBACK_FACT_LIMIT {
            state.playback.pop_front();
        }
        state.playback.push_back(bytes);
        changed.notify_one();
        true
    }

    pub fn capture(&self, bytes: Vec<u8>, running: &std::sync::atomic::AtomicBool) -> bool {
        let (lock, changed) = &*self.0;
        let Ok(state) = lock.lock() else {
            return false;
        };
        let Ok(mut state) = changed.wait_while(state, |state| {
            state.capture.is_some()
                && !state.closed
                && running.load(std::sync::atomic::Ordering::Acquire)
        }) else {
            return false;
        };
        if state.closed || !running.load(std::sync::atomic::Ordering::Acquire) {
            return false;
        }
        state.capture = Some(bytes);
        changed.notify_one();
        true
    }

    pub fn receive(&self) -> Option<Vec<u8>> {
        let (lock, changed) = &*self.0;
        let mut state = lock.lock().ok()?;
        state = changed
            .wait_while(state, |state| {
                !state.closed
                    && state.controls.is_empty()
                    && state.playback.is_empty()
                    && state.capture.is_none()
            })
            .ok()?;
        let packet = state
            .controls
            .pop_front()
            .or_else(|| state.playback.pop_front())
            .or_else(|| state.capture.take());
        changed.notify_all();
        packet
    }

    pub fn wake(&self) {
        let (lock, changed) = &*self.0;
        let _state = lock.lock().ok();
        changed.notify_all();
    }

    pub fn close(&self) {
        let (lock, changed) = &*self.0;
        if let Ok(mut state) = lock.lock() {
            state.closed = true;
        }
        changed.notify_all();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn raw_capture_preserves_bytes_without_a_json_byte_array() {
        let frame = WorkerCaptureFrame {
            capture_generation: 7,
            sequence: 8,
            start_sample: 2560,
            device_time_us: 100_000,
            discontinuity_before: false,
            pcm: (0..640).map(|value| (value % 256) as u8).collect(),
            budget: None,
            audio_processing: ProcessingEvidence {
                state: "ready".into(),
                near_end_voice: Some(true),
                protected_interruption_available: true,
                reverse_generation: 3,
                error: None,
            },
        };
        let packet = encode_capture(&frame).unwrap();
        let decoded = decode_capture(&packet).unwrap().unwrap();
        assert_eq!(decoded.pcm, frame.pcm);
        assert_eq!(decoded.capture_generation, 7);
        assert_eq!(decoded.audio_processing.near_end_voice, Some(true));
        assert!(packet.len() < 1100);
        assert!(!packet
            .windows(b"pcm_le_bytes".len())
            .any(|part| part == b"pcm_le_bytes"));
    }

    #[test]
    fn queued_audio_never_delays_a_control_reply_and_stop_wakes_its_producer() {
        use std::sync::atomic::{AtomicBool, Ordering};
        let outbox = Outbox::default();
        let running = Arc::new(AtomicBool::new(true));
        assert!(outbox.capture(vec![1], &running));
        outbox.control(vec![2]).unwrap();
        assert_eq!(outbox.receive(), Some(vec![2]));
        let producer = outbox.clone();
        let active = running.clone();
        let waiting = std::thread::spawn(move || producer.capture(vec![3], &active));
        running.store(false, Ordering::Release);
        outbox.wake();
        assert!(!waiting.join().unwrap());
        assert_eq!(outbox.receive(), Some(vec![1]));
        outbox.close();
    }

    #[test]
    fn recent_terminal_window_never_consumes_control_receipt_capacity() {
        let outbox = Outbox::default();
        for index in 0..65 {
            assert!(outbox.playback(vec![index]));
        }
        for index in 0..128 {
            outbox.control(vec![index]).unwrap();
        }
        for index in 0..128 {
            assert_eq!(outbox.receive(), Some(vec![index]));
        }
        for index in 1..65 {
            assert_eq!(outbox.receive(), Some(vec![index]));
        }
        outbox.close();
        assert_eq!(outbox.receive(), None);
    }
}
