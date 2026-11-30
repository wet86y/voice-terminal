//! WASAPI render（WASAPI 播放）：有界的默认输出端点共享模式 PCM 播放流。
use std::{
    collections::{BTreeMap, HashSet, VecDeque},
    time::Instant,
};

use crate::wasapi_capture::{CaptureFormat, SampleEncoding};

#[cfg(any(windows, test))]
mod reference;

pub const MAX_PLAYBACK_QUEUE_MS: u64 = 2_000; // MAX_PLAYBACK_QUEUE_MS（本地播放储备上限，毫秒）。
pub const MAX_PACKET_MS: u64 = 2_000; // MAX_PACKET_MS（单次播放数据包时长上限，毫秒）。

pub const PLAYBACK_FACT_LIMIT: usize = 64;

/// Per-key source positions; display milliseconds are never converted back into samples.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct KeyPlaybackSnapshot {
    pub playback_key: String,
    pub source_sample_rate: u32,
    pub accepted_samples: u64,
    pub played_samples: u64,
    pub rendered_frames: u64,
    pub output_frames: u64,
    pub output_sample_rate: u32,
    pub output_generation: u64,
    pub input_finished: bool,
    pub output_complete: bool,
    pub device_time_us: u64,
    pub terminal_reason: Option<String>,
}

struct KeyOutputSpan {
    key: String,
    content_start: u64,
    frames: u64,
    consumed: u64,
}

/// PlaybackSnapshot（播放快照）：只报告音频端点设备时钟及有界本地队列事实。
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
pub struct PlaybackSnapshot {
    #[serde(skip)]
    enqueued_frames: u64, // enqueued_frames（采样快照对应的累计受理帧数）。
    pub enqueued_ms: u64,         // enqueued_ms（已受理播放时长，毫秒）。
    pub played_ms: u64,           // played_ms（已提交给 WASAPI 端点的内容时长，毫秒）。
    pub buffered_ms: u64,         // buffered_ms（端点与本地排队时长，毫秒）。
    pub output_estimated_ms: u64, // output_estimated_ms（端点时钟输出估计，毫秒）。
    pub started: bool,            // started（是否已有音频内容通过设备端点）。
    pub device_time_us: u64,      // device_time_us（设备时钟对应的 QPC 时刻，微秒）。
}

/// EndpointContent（端点内容进度）：用设备实际消费位置计算音频帧，排除补入的静音。
#[cfg(any(windows, test))]
struct EndpointContent {
    written_frames: u64,
    submitted_frames: u64,
    output_frames: u64,
    pending: VecDeque<(u64, u64)>,
}

#[cfg(any(windows, test))]
impl EndpointContent {
    fn rebase_drained_endpoint(&mut self, initial_silence: u64) -> Result<(), String> {
        if self.output_frames != self.submitted_frames || !self.pending.is_empty() {
            return Err("旧输出端点仍有未结算内容".into());
        }
        self.written_frames = initial_silence;
        Ok(())
    }
    fn with_initial_silence(frames: u64) -> Self {
        Self {
            written_frames: frames,
            submitted_frames: 0,
            output_frames: 0,
            pending: VecDeque::new(),
        }
    }

    fn advance(&mut self, padding_frames: u64) {
        let consumed = self.written_frames.saturating_sub(padding_frames);
        while let Some((start, end)) = self.pending.front_mut() {
            let through = consumed.min(*end);
            if through <= *start {
                break;
            }
            self.output_frames += through - *start;
            *start = through;
            if through == *end {
                self.pending.pop_front();
            }
        }
    }

    fn submit(&mut self, buffer_frames: u64, content_frames: u64) {
        if content_frames > 0 {
            let end = self.written_frames + content_frames;
            match self.pending.back_mut() {
                Some((_, previous_end)) if *previous_end == self.written_frames => {
                    *previous_end = end
                }
                _ => self.pending.push_back((self.written_frames, end)),
            }
            self.submitted_frames += content_frames;
        }
        self.written_frames += buffer_frames;
    }
}

#[cfg(any(windows, test))]
fn confirm_render_transition(
    previous_paused: bool,
    requested_paused: bool,
    transition: Result<(), String>,
    observe_frozen_position: impl FnOnce() -> Result<(), String>,
) -> (bool, Result<(), String>) {
    match transition {
        Err(error) => (previous_paused, Err(error)),
        Ok(()) => (
            requested_paused,
            if requested_paused {
                observe_frozen_position()
            } else {
                Ok(())
            },
        ),
    }
}

/// PlaybackReplacementProgress（替换状态）：只跨 IPC 传编号、时钟与结算字段。
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct PlaybackReplacementProgress {
    pub replacement_id: String,   // replacement_id（替换事务编号）。
    pub old_playback_key: String, // old_playback_key（固定旧播放键）。
    pub successor_playback_key: Option<String>, // successor_playback_key（已绑定的后继播放键）。
    pub reason: Option<String>,   // reason（替换结束原因）。
    pub started_device_time_us: u64, // started_device_time_us（受理替换的设备时钟，微秒）。
    pub finished_device_time_us: Option<u64>, // finished_device_time_us（旧音出口结清时钟，微秒）。
    pub finished_output_estimated_ms: Option<u64>, // finished_output_estimated_ms（旧音结清时设备输出估计位置，毫秒）。
    pub events_device_time_us: BTreeMap<String, u64>, // events_device_time_us（替换阶段事件设备时钟，微秒）。
    pub attenuated_range_ms: [u32; 2], // attenuated_range_ms（旧音衰减不确定区间，毫秒）。
    pub done: bool,                    // done（旧音设备输出是否已结清）。
}

struct RenderPacket {
    playback_key: String,     // playback_key（固定播放事务编号）。
    bytes: Vec<u8>,           // bytes（按默认混音格式编码的音频帧）。
    head_offset_bytes: usize, // head_offset_bytes（首个尚未提交字节位置）。
}

struct RenderReplacement {
    progress: PlaybackReplacementProgress, // progress（跨进程可序列化的替换事实）。
    sample_rate: u32,                      // sample_rate（输出端点采样率）。
    block_align: usize,                    // block_align（输出端点每帧字节数）。
    max_ms: u32,                           // max_ms（替换硬时限，毫秒）。
    duration_frames: u64,                  // duration_frames（旧音普通衰减包络采样数）。
    early_frames: u64,                     // early_frames（后继就绪后的 30 毫秒淡出/淡入采样数）。
    initial_endpoint_frames: u64, // initial_endpoint_frames（受理时已提交给端点的旧音储备）。
    rendered_old_frames: u64,     // rendered_old_frames（过渡后提交的旧音采样数）。
    rendered_new_frames: u64,     // rendered_new_frames（后继淡入已提交采样数）。
    early_position: Option<u64>,  // early_position（后继准备时旧音包络的位置）。
    early_gain: f64,              // early_gain（后继提前接入时旧音当前增益）。
    initial_played_ms: u64,       // initial_played_ms（受理时的累计端点提交时长）。
    completion_output_frames: u64, // completion_output_frames（旧音最后一帧的累计内容边界；不经毫秒取整回推）。
    started_at: Instant,           // started_at（本机单调时钟受理时刻）。
}

impl RenderReplacement {
    fn elapsed_frames(&self) -> u64 {
        let wall_frames = (self
            .started_at
            .elapsed()
            .as_nanos()
            .saturating_mul(u128::from(self.sample_rate))
            / 1_000_000_000)
            .min(u128::from(u64::MAX)) as u64;
        wall_frames.max(
            self.initial_endpoint_frames
                .saturating_add(self.rendered_old_frames),
        )
    }

    fn base_gain(&self, position: u64) -> f64 {
        let fraction = position as f64 / self.duration_frames.max(1) as f64;
        let gain = if fraction < 0.6 {
            1.0 - 0.7 * fraction / 0.6
        } else {
            0.3 * (1.0 - fraction) / 0.4
        };
        gain.clamp(0.0, 1.0)
    }
}

/// Pcm16RenderQueue（PCM 播放队列）：按事务键有界接收，并在设备端处理旧音收尾。
#[derive(Default)]
pub struct Pcm16RenderQueue {
    #[cfg(any(windows, test))]
    submitted_reference: Option<reference::SubmittedReference>,
    packets: VecDeque<RenderPacket>,
    queued_frames: u64,
    accepted_frames: u64,
    submitted_frames: u64, // submitted_frames（同一队列锁内交给端点的累计内容帧，不含补静音）。
    output_frames: u64,    // output_frames（设备实际消费的累计内容帧，不含补静音）。
    device_time_us: u64,   // device_time_us（上述已消费帧对应的最近设备 QPC 时刻）。
    closed_keys: HashSet<String>, // closed_keys（已停止或开始替换的播放键）。
    closed_key_order: VecDeque<String>, // closed_key_order（有界闭键回收顺序）。
    replacement: Option<RenderReplacement>, // replacement（当前 WASAPI 设备端旧音过渡）。
    key_facts: BTreeMap<String, KeyPlaybackSnapshot>,
    key_spans: VecDeque<KeyOutputSpan>,
    fact_order: VecDeque<String>,
    pending_facts: VecDeque<KeyPlaybackSnapshot>,
    fact_signal: Option<std::sync::mpsc::SyncSender<()>>,
    output_generation: u64,
    reference_epoch: u64,
}

impl Pcm16RenderQueue {
    #[cfg(any(windows, test))]
    fn handoff_output_generation(&mut self, generation: u64) {
        debug_assert_eq!(self.output_frames, self.submitted_frames);
        self.output_generation = generation;
        for fact in self
            .key_facts
            .values_mut()
            .filter(|fact| fact.terminal_reason.is_none())
        {
            fact.output_generation = generation;
        }
        self.reference_epoch = self.reference_epoch.saturating_add(1);
        if let Some(history) = self.submitted_reference.as_mut() {
            history.clear();
        }
    }
    pub fn drain_playback_facts(&mut self) -> Vec<KeyPlaybackSnapshot> {
        self.pending_facts.drain(..).collect()
    }
    fn check_source_input(&self, key: &str, rate: u32) -> Result<(), String> {
        if let Some(fact) = self.key_facts.get(key) {
            if fact.source_sample_rate != rate
                || fact.input_finished
                || fact.terminal_reason.is_some()
            {
                return Err("播放源格式或播放键生命周期不匹配".into());
            }
        } else if self.key_facts.len() >= PLAYBACK_FACT_LIMIT {
            let reusable = self
                .fact_order
                .front()
                .and_then(|key| self.key_facts.get(key))
                .is_some_and(|fact| fact.terminal_reason.is_some());
            if !reusable {
                return Err("尚未结算的播放事实容量已满".into());
            }
        }
        Ok(())
    }
    fn record_source_input(
        &mut self,
        key: &str,
        rate: u32,
        samples: u64,
        frames: u64,
        output_rate: u32,
    ) -> Result<(), String> {
        if !self.key_facts.contains_key(key) {
            while self.key_facts.len() >= PLAYBACK_FACT_LIMIT {
                let Some(old) = self.fact_order.front().cloned() else {
                    return Err("播放事实容量已满".into());
                };
                if self
                    .key_facts
                    .get(&old)
                    .is_some_and(|fact| fact.terminal_reason.is_none())
                {
                    return Err("尚未结算的播放事实容量已满".into());
                }
                self.fact_order.pop_front();
                self.key_facts.remove(&old);
            }
            self.fact_order.push_back(key.to_owned());
            self.key_facts.insert(
                key.to_owned(),
                KeyPlaybackSnapshot {
                    playback_key: key.to_owned(),
                    source_sample_rate: rate,
                    accepted_samples: 0,
                    played_samples: 0,
                    rendered_frames: 0,
                    output_frames: 0,
                    output_sample_rate: output_rate,
                    output_generation: self.output_generation,
                    input_finished: false,
                    output_complete: false,
                    device_time_us: self.device_time_us,
                    terminal_reason: None,
                },
            );
        }
        let fact = self.key_facts.get_mut(key).expect("inserted key");
        if fact.source_sample_rate != rate || fact.input_finished || fact.terminal_reason.is_some()
        {
            return Err("播放源格式或播放键生命周期不匹配".into());
        }
        fact.accepted_samples = fact.accepted_samples.saturating_add(samples);
        fact.rendered_frames = fact.rendered_frames.saturating_add(frames);
        Ok(())
    }

    fn finish_source(&mut self, key: &str, tail_frames: u64) {
        if let Some(fact) = self.key_facts.get_mut(key) {
            fact.rendered_frames = fact.rendered_frames.saturating_add(tail_frames);
            fact.input_finished = true;
        }
        self.update_key_progress();
    }

    fn publish_fact(&mut self, fact: KeyPlaybackSnapshot) {
        if self.pending_facts.len() == PLAYBACK_FACT_LIMIT {
            self.pending_facts.pop_front();
        }
        self.pending_facts.push_back(fact);
        if let Some(signal) = &self.fact_signal {
            let _ = signal.try_send(());
        }
    }

    fn update_key_progress(&mut self) {
        while let Some(span) = self.key_spans.front_mut() {
            let consumed = self
                .output_frames
                .saturating_sub(span.content_start)
                .min(span.frames);
            if consumed > span.consumed {
                if let Some(fact) = self.key_facts.get_mut(&span.key) {
                    fact.output_frames += consumed - span.consumed;
                }
                span.consumed = consumed;
            }
            if consumed < span.frames {
                break;
            }
            self.key_spans.pop_front();
        }
        let mut completed = Vec::new();
        for fact in self.key_facts.values_mut() {
            fact.device_time_us = self.device_time_us;
            fact.played_samples = ((u128::from(fact.output_frames)
                * u128::from(fact.source_sample_rate))
                / u128::from(fact.output_sample_rate.max(1)))
            .min(u128::from(fact.accepted_samples)) as u64;
            if fact.terminal_reason.is_none()
                && fact.input_finished
                && fact.output_frames >= fact.rendered_frames
            {
                fact.played_samples = fact.accepted_samples;
                fact.output_complete = true;
                fact.terminal_reason = Some("completed".into());
                completed.push(fact.clone());
            }
        }
        for fact in completed {
            self.publish_fact(fact);
        }
    }

    fn settle_keys(&mut self, reason: &str) {
        self.update_key_progress();
        let mut stopped = Vec::new();
        for fact in self
            .key_facts
            .values_mut()
            .filter(|fact| fact.terminal_reason.is_none())
        {
            fact.terminal_reason = Some(reason.to_owned());
            stopped.push(fact.clone());
        }
        for fact in stopped {
            self.publish_fact(fact);
        }
    }

    /// enqueue（加入队列）：拒绝错误长度、非整帧或超过播放储备上限的数据。
    pub fn enqueue(
        &mut self,
        bytes: Vec<u8>,
        frames: usize,
        block_align: usize,
        max_frames: u64,
    ) -> Result<(), String> {
        self.enqueue_for_key("local-playback", bytes, frames, block_align, max_frames)
    }

    /// enqueue_for_key（按播放事务入队）：开始替换后拒绝旧键迟到音频。
    pub fn enqueue_for_key(
        &mut self,
        playback_key: &str,
        bytes: Vec<u8>,
        frames: usize,
        block_align: usize,
        max_frames: u64,
    ) -> Result<(), String> {
        let expected = frames.checked_mul(block_align).ok_or("播放数据长度溢出")?;
        if playback_key.is_empty()
            || playback_key.len() > 128
            || playback_key.trim() != playback_key
            || frames == 0
            || block_align == 0
            || bytes.len() != expected
        {
            return Err("播放数据必须包含完整音频帧".into());
        }
        if self.closed_keys.contains(playback_key) {
            return Err("该播放键已关闭，迟到音频不能入队".into());
        }
        if self.queued_frames.saturating_add(frames as u64) > max_frames {
            return Err("本地播放储备已达上限".into());
        }
        let mut early_handoff = None;
        if let Some(replacement) = self.replacement.as_mut().filter(|item| !item.progress.done) {
            if playback_key == replacement.progress.old_playback_key {
                return Err("旧播放键已进入替换收尾，不能继续追加音频".into());
            }
            let Some(successor) = replacement.progress.successor_playback_key.as_deref() else {
                return Err("替换事务尚未绑定后继播放键".into());
            };
            if playback_key != successor {
                return Err("播放键与当前替换事务后继目标不匹配".into());
            }
            if replacement.early_position.is_none() {
                let position = replacement.elapsed_frames();
                replacement.early_position = Some(position);
                replacement.early_gain = replacement.base_gain(position);
                replacement
                    .progress
                    .events_device_time_us
                    .entry("new_audio_ready".into())
                    .or_insert(self.device_time_us);
                let old_key = replacement.progress.old_playback_key.clone();
                early_handoff = Some((old_key, replacement.early_frames));
            }
        }
        if let Some((old_key, early_frames)) = early_handoff {
            self.trim_key_frames(&old_key, early_frames, block_align);
            let retained = self.queued_frames_for_key(&old_key, block_align);
            if let Some(replacement) = self.replacement.as_mut() {
                replacement.completion_output_frames =
                    self.submitted_frames.saturating_add(retained);
            }
        }
        self.queued_frames += frames as u64;
        self.accepted_frames = self.accepted_frames.saturating_add(frames as u64);
        self.packets.push_back(RenderPacket {
            playback_key: playback_key.to_owned(),
            bytes,
            head_offset_bytes: 0,
        });
        Ok(())
    }

    /// prepare_replacement（准备设备端替换）：固定旧播放键、保留有界淡出尾音。
    pub fn prepare_replacement(
        &mut self,
        replacement_id: &str,
        old_playback_key: &str,
        max_ms: u32,
        sample_rate: u32,
        block_align: usize,
    ) -> Result<PlaybackReplacementProgress, String> {
        if replacement_id.is_empty()
            || replacement_id.len() > 128
            || replacement_id.trim() != replacement_id
            || old_playback_key.is_empty()
            || old_playback_key.len() > 128
            || old_playback_key.trim() != old_playback_key
            || !(1..=600).contains(&max_ms)
            || sample_rate == 0
            || block_align == 0
        {
            return Err("替换编号、播放键、时长或输出格式无效".into());
        }
        if let Some(existing) = self.replacement.as_ref() {
            if existing.progress.replacement_id == replacement_id
                && existing.progress.old_playback_key == old_playback_key
            {
                return Ok(existing.progress.clone());
            }
            if !existing.progress.done {
                return Err("当前设备已有未结算的替换事务".into());
            }
        }
        if self.closed_keys.contains(old_playback_key) {
            return Err("替换旧播放键已经关闭".into());
        }
        let duration_ms = u64::from(max_ms.min(500));
        let duration_frames = (duration_ms * u64::from(sample_rate) / 1_000).max(1);
        let endpoint_pending_frames = self.submitted_frames.saturating_sub(self.output_frames);
        let retained_limit = duration_frames.saturating_sub(endpoint_pending_frames);
        self.trim_key_frames(old_playback_key, retained_limit, block_align);
        self.remember_closed_key(old_playback_key);
        let retained_frames = self.queued_frames_for_key(old_playback_key, block_align);
        let played_ms = self.submitted_frames.saturating_mul(1_000) / u64::from(sample_rate);
        let output_estimated_ms = self.output_frames.saturating_mul(1_000) / u64::from(sample_rate);
        let device_time_us = self.device_time_us;
        let retained_ms = retained_frames.saturating_mul(1_000) / u64::from(sample_rate);
        let mut events = BTreeMap::new();
        events.insert("cancel_accepted".into(), device_time_us);
        let done = endpoint_pending_frames == 0 && retained_frames == 0;
        let reason = done.then(|| "no_remaining_audio".to_owned());
        if done {
            events.insert("old_audio_silenced".into(), device_time_us);
        }
        let progress = PlaybackReplacementProgress {
            replacement_id: replacement_id.to_owned(),
            old_playback_key: old_playback_key.to_owned(),
            successor_playback_key: None,
            reason,
            started_device_time_us: device_time_us,
            finished_device_time_us: done.then_some(device_time_us),
            finished_output_estimated_ms: done.then_some(output_estimated_ms),
            events_device_time_us: events,
            attenuated_range_ms: [
                played_ms.min(u64::from(u32::MAX)) as u32,
                played_ms
                    .saturating_add(retained_ms)
                    .min(u64::from(u32::MAX)) as u32,
            ],
            done,
        };
        self.replacement = Some(RenderReplacement {
            progress: progress.clone(),
            sample_rate,
            block_align,
            max_ms,
            duration_frames,
            early_frames: (u64::from(sample_rate) * 30 / 1_000).max(1),
            initial_endpoint_frames: endpoint_pending_frames,
            rendered_old_frames: 0,
            rendered_new_frames: 0,
            early_position: None,
            early_gain: 0.0,
            initial_played_ms: played_ms,
            completion_output_frames: self.submitted_frames.saturating_add(retained_frames),
            started_at: Instant::now(),
        });
        if done {
            if let Some(fact) = self
                .key_facts
                .get_mut(old_playback_key)
                .filter(|fact| fact.terminal_reason.is_none())
            {
                fact.terminal_reason = Some("replaced".into());
                let fact = fact.clone();
                self.publish_fact(fact);
            }
        }
        Ok(progress)
    }

    /// bind_replacement（绑定后继）：普通播放许可不会继承替换票据。
    pub fn bind_replacement(
        &mut self,
        replacement_id: &str,
        successor_playback_key: &str,
    ) -> Result<bool, String> {
        if successor_playback_key.is_empty()
            || successor_playback_key.len() > 128
            || successor_playback_key.trim() != successor_playback_key
        {
            return Err("替换后继播放键无效".into());
        }
        let Some(replacement) = self.replacement.as_mut() else {
            return Ok(false);
        };
        if replacement.progress.replacement_id != replacement_id {
            return Ok(false);
        }
        if successor_playback_key == replacement.progress.old_playback_key {
            return Err("替换后继必须使用新的播放键".into());
        }
        if let Some(bound) = replacement.progress.successor_playback_key.as_deref() {
            return Ok(bound == successor_playback_key);
        }
        replacement.progress.successor_playback_key = Some(successor_playback_key.to_owned());
        Ok(true)
    }

    /// abort_replacement（撤销设备端替换）：丢弃旧键淡出尾音并返回可核对状态。
    pub fn abort_replacement(
        &mut self,
        replacement_id: &str,
        reason: &str,
        block_align: usize,
    ) -> Result<Option<PlaybackReplacementProgress>, String> {
        let Some(replacement) = self.replacement.as_ref() else {
            return Ok(None);
        };
        if replacement.progress.replacement_id != replacement_id {
            return Ok(None);
        }
        let old_key = replacement.progress.old_playback_key.clone();
        let was_done = replacement.progress.done;
        let device_time_us = self.device_time_us;
        let output_estimated_ms =
            self.output_frames.saturating_mul(1_000) / u64::from(replacement.sample_rate);
        if !was_done {
            self.remove_key_packets(&old_key, block_align);
            let replacement = self.replacement.as_mut().expect("匹配的替换状态仍存在");
            replacement.progress.reason = Some(reason.to_owned());
            replacement.progress.finished_device_time_us = Some(device_time_us);
            replacement.progress.finished_output_estimated_ms = Some(output_estimated_ms);
            replacement.progress.done = true;
            replacement
                .progress
                .events_device_time_us
                .insert("old_audio_silenced".into(), device_time_us);
        }
        Ok(self.replacement.as_ref().map(|item| item.progress.clone()))
    }

    /// replacement_status（读取替换状态）：只返回当前稳定编号及设备时钟事实。
    pub fn replacement_status(&self, replacement_id: &str) -> Option<PlaybackReplacementProgress> {
        self.replacement
            .as_ref()
            .filter(|item| item.progress.replacement_id == replacement_id)
            .map(|item| item.progress.clone())
    }

    /// update_output_progress（更新设备内容帧）：旧键队列已空且实际消费到最后一帧才结算。
    pub fn update_output_progress(&mut self, output_frames: u64, device_time_us: u64) {
        debug_assert!(
            output_frames >= self.output_frames && output_frames <= self.submitted_frames
        );
        self.output_frames = output_frames;
        self.device_time_us = device_time_us;
        self.update_key_progress();
        let Some(pending) = self.replacement.as_ref() else {
            return;
        };
        if pending.progress.done {
            return;
        }
        let old_key = pending.progress.old_playback_key.clone();
        let block_align = pending.block_align;
        let target = pending.completion_output_frames;
        if self.queued_frames_for_key(&old_key, block_align) != 0 || output_frames < target {
            return;
        }
        let Some(replacement) = self.replacement.as_mut() else {
            return;
        };
        let reason = if replacement.early_position.is_some() {
            "early_handoff"
        } else if replacement.started_at.elapsed().as_millis() >= u128::from(replacement.max_ms) {
            "deadline"
        } else {
            "envelope_complete"
        };
        replacement.progress.reason = Some(reason.into());
        replacement.progress.finished_device_time_us = Some(device_time_us);
        replacement.progress.finished_output_estimated_ms =
            Some(target.saturating_mul(1_000) / u64::from(replacement.sample_rate));
        replacement
            .progress
            .events_device_time_us
            .insert("old_audio_silenced".into(), device_time_us);
        replacement.progress.done = true;
        if let Some(fact) = self
            .key_facts
            .get_mut(&old_key)
            .filter(|fact| fact.terminal_reason.is_none())
        {
            fact.terminal_reason = Some("replaced".into());
            let fact = fact.clone();
            self.publish_fact(fact);
        }
    }

    /// fill（填充端点缓冲）：不阻塞等待生产者；保留兼容的无键诊断入口。
    pub fn fill(
        &mut self,
        destination: &mut [u8],
        frames: usize,
        block_align: usize,
        silence_byte: u8,
    ) -> Result<usize, String> {
        self.fill_inner(destination, frames, block_align, silence_byte, None, 0)
    }

    /// fill_for_device（按事务键并应用淡出/淡入包络填充 WASAPI）。
    pub fn fill_for_device(
        &mut self,
        destination: &mut [u8],
        frames: usize,
        format: CaptureFormat,
        device_time_us: u64,
    ) -> Result<usize, String> {
        self.fill_inner(
            destination,
            frames,
            format.block_align as usize,
            silence_byte(format.encoding),
            Some(format),
            device_time_us,
        )
    }

    fn fill_inner(
        &mut self,
        destination: &mut [u8],
        frames: usize,
        block_align: usize,
        silence: u8,
        format: Option<CaptureFormat>,
        device_time_us: u64,
    ) -> Result<usize, String> {
        let requested_bytes = frames
            .checked_mul(block_align)
            .ok_or("WASAPI 输出缓冲长度溢出")?;
        if block_align == 0 || destination.len() != requested_bytes {
            return Err("WASAPI 输出缓冲与音频帧布局不一致".into());
        }
        destination.fill(silence);
        let mut filled_frames = 0;
        while filled_frames < frames {
            let Some(packet) = self.packets.front() else {
                break;
            };
            let key = packet.playback_key.clone();
            let source_start = packet.head_offset_bytes;
            let available_bytes = packet.bytes.len().saturating_sub(source_start);
            let available_frames = available_bytes / block_align;
            let count = available_frames.min(frames - filled_frames);
            if count == 0 {
                return Err("播放队列中存在未对齐音频数据".into());
            }
            let source_end = source_start + count * block_align;
            let destination_start = filled_frames * block_align;
            let destination_end = destination_start + count * block_align;
            destination[destination_start..destination_end]
                .copy_from_slice(&packet.bytes[source_start..source_end]);
            if let Some(format) = format {
                for frame_index in 0..count {
                    let gain = self.replacement_gain(&key, device_time_us);
                    if gain < 0.999_999 {
                        let frame_start = destination_start + frame_index * block_align;
                        scale_encoded_frame(
                            &mut destination[frame_start..frame_start + block_align],
                            format,
                            gain,
                        );
                    }
                }
            }
            self.key_spans.push_back(KeyOutputSpan {
                key: key.clone(),
                content_start: self.submitted_frames,
                frames: count as u64,
                consumed: 0,
            });
            filled_frames += count;
            self.submitted_frames = self.submitted_frames.saturating_add(count as u64);
            if let Some(replacement) = self
                .replacement
                .as_mut()
                .filter(|item| !item.progress.done && item.progress.old_playback_key == key)
            {
                // The actual last old frame, even if other keyed packets were
                // ahead of it, owns the final boundary. Successor output does not.
                replacement.completion_output_frames = self.submitted_frames;
            }
            self.queued_frames = self.queued_frames.saturating_sub(count as u64);
            let packet = self.packets.front_mut().expect("读取过的播放队列头仍存在");
            packet.head_offset_bytes = source_end;
            if packet.head_offset_bytes == packet.bytes.len() {
                self.packets.pop_front();
            }
        }
        if let Some(replacement) = self.replacement.as_mut() {
            let now_us = device_time_us;
            if replacement
                .progress
                .events_device_time_us
                .contains_key("new_audio_ready")
                && !replacement
                    .progress
                    .events_device_time_us
                    .contains_key("new_audio_first_output")
                && replacement.rendered_new_frames > 0
            {
                replacement
                    .progress
                    .events_device_time_us
                    .insert("new_audio_first_output".into(), now_us);
            }
        }
        Ok(filled_frames)
    }

    fn replacement_gain(&mut self, playback_key: &str, device_time_us: u64) -> f64 {
        let Some(replacement) = self.replacement.as_mut().filter(|item| !item.progress.done) else {
            return 1.0;
        };
        if playback_key == replacement.progress.old_playback_key {
            let position = replacement.elapsed_frames();
            replacement
                .progress
                .events_device_time_us
                .entry("first_attenuated_audio".into())
                .or_insert(device_time_us);
            let gain = if let Some(early_position) = replacement.early_position {
                let elapsed = position.saturating_sub(early_position);
                replacement.early_gain
                    * (1.0 - elapsed as f64 / replacement.early_frames as f64).max(0.0)
            } else {
                replacement.base_gain(position)
            };
            replacement.rendered_old_frames = replacement.rendered_old_frames.saturating_add(1);
            let attenuated_ms = replacement.rendered_old_frames.saturating_mul(1_000)
                / u64::from(replacement.sample_rate);
            replacement.progress.attenuated_range_ms[1] = replacement
                .initial_played_ms
                .saturating_add(attenuated_ms)
                .min(u64::from(u32::MAX))
                as u32;
            gain
        } else if replacement.progress.successor_playback_key.as_deref() == Some(playback_key) {
            replacement
                .progress
                .events_device_time_us
                .entry("new_audio_first_output".into())
                .or_insert(device_time_us);
            let gain = if replacement.early_position.is_some() {
                (replacement.rendered_new_frames as f64 / replacement.early_frames as f64).min(1.0)
            } else {
                1.0
            };
            replacement.rendered_new_frames = replacement.rendered_new_frames.saturating_add(1);
            gain
        } else {
            1.0
        }
    }

    fn trim_key_frames(&mut self, key: &str, keep_frames: u64, block_align: usize) {
        let mut remaining = keep_frames;
        let mut queued = 0_u64;
        let mut retained = VecDeque::with_capacity(self.packets.len());
        for mut packet in self.packets.drain(..) {
            let available =
                packet.bytes.len().saturating_sub(packet.head_offset_bytes) / block_align;
            if packet.playback_key == key {
                let take = (available as u64).min(remaining) as usize;
                remaining = remaining.saturating_sub(take as u64);
                if take == 0 {
                    continue;
                }
                packet
                    .bytes
                    .truncate(packet.head_offset_bytes + take * block_align);
                queued = queued.saturating_add(take as u64);
            } else {
                queued = queued.saturating_add(available as u64);
            }
            retained.push_back(packet);
        }
        self.packets = retained;
        self.queued_frames = queued;
    }

    fn remove_key_packets(&mut self, key: &str, block_align: usize) {
        self.trim_key_frames(key, 0, block_align);
    }

    fn queued_frames_for_key(&self, key: &str, block_align: usize) -> u64 {
        self.packets
            .iter()
            .filter(|packet| packet.playback_key == key)
            .map(|packet| packet.bytes.len().saturating_sub(packet.head_offset_bytes) / block_align)
            .map(|frames| frames as u64)
            .sum()
    }

    fn remember_closed_key(&mut self, key: &str) {
        if self.closed_keys.insert(key.to_owned()) {
            self.closed_key_order.push_back(key.to_owned());
            while self.closed_key_order.len() > 256 {
                if let Some(old) = self.closed_key_order.pop_front() {
                    self.closed_keys.remove(&old);
                }
            }
        }
    }

    pub fn queued_frames(&self) -> u64 {
        self.queued_frames
    }

    pub fn accepted_frames(&self) -> u64 {
        self.accepted_frames
    }
}

/// Pcm16RenderConverter（PCM 播放转换器）：连续维护输入位置和重采样相位。
#[derive(Clone)]
pub struct Pcm16RenderConverter {
    output: CaptureFormat,         // output（Windows 默认混音格式）。
    source_rate: Option<u32>,      // source_rate（当前输入流采样率）。
    source_frames: u64,            // source_frames（连续输入样本总位置）。
    output_frames: u64,            // output_frames（已生成的累计输出帧数；以整数保持重采样位置）。
    previous: Option<f32>,         // previous（上一滤波输入采样）。
    filter: Option<RenderLowPass>, // filter（连续低通状态）。
}

impl Pcm16RenderConverter {
    pub fn new(output: CaptureFormat) -> Result<Self, String> {
        Ok(Self {
            output: output.validate()?,
            source_rate: None,
            source_frames: 0,
            output_frames: 0,
            previous: None,
            filter: None,
        })
    }

    /// convert_chunk（转换数据块）：跨调用维持重采样相位，速率切换前结清旧尾帧。
    pub fn convert_chunk(&mut self, source_rate: u32, samples: &[i16]) -> Result<Vec<u8>, String> {
        self.validate_chunk(source_rate, samples)?;
        let mut bytes = Vec::new();
        if self.source_rate != Some(source_rate) {
            if self.source_rate.is_some() {
                bytes.extend(self.finish()?);
            }
            self.reset_for_rate(source_rate);
        }
        let estimated_frames = (samples.len() as u64)
            .saturating_mul(self.output.sample_rate as u64)
            .checked_div(source_rate as u64)
            .unwrap_or(0)
            .saturating_add(2) as usize;
        let capacity = estimated_frames
            .checked_mul(self.output.block_align as usize)
            .ok_or("PCM 播放输出长度溢出")?;
        bytes
            .try_reserve_exact(capacity)
            .map_err(|_| "PCM 播放输出缓冲分配失败")?;
        let channels = self.output.channels as usize;
        let bytes_per_sample = self.output.block_align as usize / channels;
        for source in samples {
            let sample = self
                .filter
                .as_mut()
                .map(|filter| filter.process(*source as f32 / 32768.0))
                .unwrap_or(*source as f32 / 32768.0);
            if let Some(previous) = self.previous {
                let output_rate = u128::from(self.output.sample_rate);
                let current_position = u128::from(self.source_frames) * output_rate;
                let lower_position = u128::from(self.source_frames.saturating_sub(1)) * output_rate;
                while u128::from(self.output_frames) * u128::from(source_rate) <= current_position {
                    let position = u128::from(self.output_frames) * u128::from(source_rate);
                    let fraction = (position.saturating_sub(lower_position) as f64
                        / self.output.sample_rate as f64)
                        .clamp(0.0, 1.0) as f32;
                    let output = previous + (sample - previous) * fraction;
                    self.append_output(output, &mut bytes, bytes_per_sample);
                    self.output_frames += 1;
                }
            } else {
                self.append_output(sample, &mut bytes, bytes_per_sample);
                self.output_frames += 1;
            }
            self.previous = Some(sample);
            self.source_frames = self
                .source_frames
                .checked_add(1)
                .ok_or("PCM 播放输入采样位置溢出")?;
        }
        Ok(bytes)
    }

    /// finish（结清尾帧）：流结束时按最后可信采样封住小于一帧的输出尾部。
    pub fn finish(&mut self) -> Result<Vec<u8>, String> {
        let mut bytes = Vec::new();
        let Some(last) = self.previous else {
            return Ok(bytes);
        };
        let output = self.output;
        let channels = output.channels as usize;
        let bytes_per_sample = output.block_align as usize / channels;
        let total_output_frames = (u128::from(self.source_frames) * u128::from(output.sample_rate))
            .div_ceil(u128::from(
                self.source_rate.expect("有采样时必须已经设置输入采样率"),
            ));
        while u128::from(self.output_frames) < total_output_frames {
            self.append_output(last, &mut bytes, bytes_per_sample);
            self.output_frames += 1;
        }
        Ok(bytes)
    }

    fn validate_chunk(&self, source_rate: u32, samples: &[i16]) -> Result<(), String> {
        if !matches!(source_rate, 16_000 | 24_000 | 32_000 | 48_000)
            || samples.is_empty()
            || samples.len() as u64 > source_rate as u64 * MAX_PACKET_MS / 1_000
        {
            return Err("PCM 播放采样率或数据包时长无效".into());
        }
        Ok(())
    }

    fn reset_for_rate(&mut self, source_rate: u32) {
        self.source_rate = Some(source_rate);
        self.source_frames = 0;
        self.output_frames = 0;
        self.previous = None;
        self.filter = RenderLowPass::new(source_rate, self.output.sample_rate);
    }

    fn append_output(&self, sample: f32, bytes: &mut Vec<u8>, width: usize) {
        for _ in 0..self.output.channels {
            encode_sample(sample, self.output.encoding, bytes, width);
        }
    }
}

#[derive(Clone)]
struct RenderLowPass {
    b0: f64,
    b1: f64,
    b2: f64,
    a1: f64,
    a2: f64,
    x1: f64,
    x2: f64,
    y1: f64,
    y2: f64,
}

impl RenderLowPass {
    fn new(source_rate: u32, output_rate: u32) -> Option<Self> {
        if source_rate <= output_rate {
            return None;
        }
        let cutoff = (output_rate as f64 * 0.45).min(source_rate as f64 * 0.45);
        let omega = 2.0 * std::f64::consts::PI * cutoff / source_rate as f64;
        let cosine = omega.cos();
        let alpha = omega.sin() / 2.0_f64.sqrt();
        let a0 = 1.0 + alpha;
        let b0 = ((1.0 - cosine) / 2.0) / a0;
        Some(Self {
            b0,
            b1: (1.0 - cosine) / a0,
            b2: b0,
            a1: (-2.0 * cosine) / a0,
            a2: (1.0 - alpha) / a0,
            x1: 0.0,
            x2: 0.0,
            y1: 0.0,
            y2: 0.0,
        })
    }

    fn process(&mut self, sample: f32) -> f32 {
        let x = sample as f64;
        let y = self.b0 * x + self.b1 * self.x1 + self.b2 * self.x2
            - self.a1 * self.y1
            - self.a2 * self.y2;
        self.x2 = self.x1;
        self.x1 = x;
        self.y2 = self.y1;
        self.y1 = y;
        y as f32
    }
}

/// convert_pcm16_mono（重采样并编码）：短独立样本序列的便利转换入口。
pub fn convert_pcm16_mono(
    samples: &[i16],
    source_rate: u32,
    output: CaptureFormat,
) -> Result<Vec<u8>, String> {
    let mut converter = Pcm16RenderConverter::new(output)?;
    let mut bytes = converter.convert_chunk(source_rate, samples)?;
    bytes.extend(converter.finish()?);
    Ok(bytes)
}

fn encode_sample(sample: f32, encoding: SampleEncoding, bytes: &mut Vec<u8>, width: usize) {
    let sample = sample.clamp(-1.0, 1.0);
    match encoding {
        SampleEncoding::PcmUnsigned8 => {
            let value = (sample * 128.0 + 128.0).round().clamp(0.0, 255.0) as u8;
            bytes.push(value);
        }
        SampleEncoding::PcmSigned16 => {
            let value = (sample * 32768.0).round().clamp(-32768.0, 32767.0) as i16;
            bytes.extend_from_slice(&value.to_le_bytes());
        }
        SampleEncoding::PcmSigned24 => {
            let value = ((sample * 8_388_608.0)
                .round()
                .clamp(-8_388_608.0, 8_388_607.0) as i32)
                .to_le_bytes();
            bytes.extend_from_slice(&value[..3]);
        }
        SampleEncoding::PcmSigned32 => {
            let value = (sample as f64 * 2_147_483_648.0)
                .round()
                .clamp(-2_147_483_648.0, 2_147_483_647.0) as i32;
            bytes.extend_from_slice(&value.to_le_bytes());
        }
        SampleEncoding::Float32 => bytes.extend_from_slice(&sample.to_le_bytes()),
    }
    debug_assert_eq!(bytes.len() % width, 0);
}

fn scale_encoded_frame(frame: &mut [u8], format: CaptureFormat, gain: f64) {
    if gain >= 1.0 {
        return;
    }
    let channels = format.channels as usize;
    let width = format.block_align as usize / channels;
    let gain = gain.clamp(0.0, 1.0);
    for sample in frame.chunks_exact_mut(width) {
        match format.encoding {
            SampleEncoding::PcmUnsigned8 => {
                let centered = sample[0] as f64 - 128.0;
                sample[0] = (centered.mul_add(gain, 128.0).round().clamp(0.0, 255.0)) as u8;
            }
            SampleEncoding::PcmSigned16 => {
                let value = i16::from_le_bytes([sample[0], sample[1]]) as f64;
                let scaled = value.mul_add(gain, 0.0).round().clamp(-32768.0, 32767.0) as i16;
                sample.copy_from_slice(&scaled.to_le_bytes());
            }
            SampleEncoding::PcmSigned24 => {
                let raw = i32::from(sample[0])
                    | (i32::from(sample[1]) << 8)
                    | (i32::from(sample[2]) << 16);
                let signed = if raw & 0x80_0000 != 0 {
                    raw | !0xff_ffff
                } else {
                    raw
                };
                let scaled = (signed as f64 * gain)
                    .round()
                    .clamp(-8_388_608.0, 8_388_607.0) as i32;
                let bytes = scaled.to_le_bytes();
                sample.copy_from_slice(&bytes[..3]);
            }
            SampleEncoding::PcmSigned32 => {
                let value =
                    i32::from_le_bytes(sample.try_into().expect("validated 32-bit sample")) as f64;
                let scaled = (value * gain)
                    .round()
                    .clamp(-2_147_483_648.0, 2_147_483_647.0) as i32;
                sample.copy_from_slice(&scaled.to_le_bytes());
            }
            SampleEncoding::Float32 => {
                let value = f32::from_le_bytes(sample.try_into().expect("validated float sample"));
                sample.copy_from_slice(&(value * gain as f32).to_le_bytes());
            }
        }
    }
}

fn silence_byte(encoding: SampleEncoding) -> u8 {
    match encoding {
        SampleEncoding::PcmUnsigned8 => 128,
        _ => 0,
    }
}

/// Keeps interpolation history inside one logical playback; abandoned keys never flush into a successor.
#[derive(Clone)]
struct KeyedRenderConverter {
    playback_key: Option<String>,
    converter: Pcm16RenderConverter,
}

impl KeyedRenderConverter {
    fn new(output: CaptureFormat) -> Result<Self, String> {
        Ok(Self {
            playback_key: None,
            converter: Pcm16RenderConverter::new(output)?,
        })
    }

    fn convert_chunk(
        &mut self,
        playback_key: &str,
        sample_rate: u32,
        samples: &[i16],
    ) -> Result<Vec<u8>, String> {
        if self.playback_key.as_deref() != Some(playback_key) {
            let mut converter = Pcm16RenderConverter::new(self.converter.output)?;
            let bytes = converter.convert_chunk(sample_rate, samples)?;
            self.converter = converter;
            self.playback_key = Some(playback_key.to_owned());
            return Ok(bytes);
        }
        self.converter.convert_chunk(sample_rate, samples)
    }

    fn finish_for_key(
        &mut self,
        playback_key: &str,
        queue: &mut Pcm16RenderQueue,
    ) -> Result<u64, String> {
        if queue.closed_keys.contains(playback_key) {
            return Ok(0);
        }
        if self.playback_key.as_deref() != Some(playback_key) {
            return Err("播放结束请求与当前转换器的播放键不匹配".into());
        }
        let previous = self.converter.clone();
        let tail = self.converter.finish()?;
        let output = self.converter.output;
        let frames = tail.len() / output.block_align as usize;
        if frames > 0 {
            if let Err(error) = queue.enqueue_for_key(
                playback_key,
                tail,
                frames,
                output.block_align as usize,
                u64::from(output.sample_rate) * MAX_PLAYBACK_QUEUE_MS / 1_000,
            ) {
                self.converter = previous;
                return Err(error);
            }
        }
        queue.remember_closed_key(playback_key);
        queue.finish_source(playback_key, frames as u64);
        Ok(frames as u64)
    }
}

#[cfg(windows)]
mod windows_render {
    use super::*;
    use std::{
        ffi::c_void,
        ptr,
        sync::{
            atomic::{AtomicBool, AtomicU64, Ordering},
            mpsc, Arc, Mutex,
        },
        thread::JoinHandle,
        time::Duration,
    };
    use windows::Win32::{
        Foundation::HANDLE as ComHandle,
        Media::Audio::{
            eConsole, eRender, IAudioClient, IAudioClock, IAudioRenderClient, IMMDeviceEnumerator,
            MMDeviceEnumerator, AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM, AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
            AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY, WAVEFORMATEX,
        },
        System::Com::{
            CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_ALL,
            COINIT_MULTITHREADED,
        },
    };
    use windows_sys::Win32::{
        Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0, WAIT_TIMEOUT},
        System::Threading::{CreateEventW, WaitForSingleObject},
    };

    struct ComApartment;
    impl Drop for ComApartment {
        fn drop(&mut self) {
            unsafe { CoUninitialize() };
        }
    }

    static NEXT_OUTPUT_GENERATION: AtomicU64 = AtomicU64::new(1);

    struct AudioEvent(HANDLE);
    impl Drop for AudioEvent {
        fn drop(&mut self) {
            unsafe { CloseHandle(self.0) };
        }
    }

    pub struct WasapiRenderStream {
        stop: Arc<AtomicBool>,
        control_sender: mpsc::SyncSender<RenderControl>, // control_sender（同线程执行的暂停/恢复请求）。
        paused: Arc<AtomicBool>,                         // paused（设备线程确认的暂停状态）。
        control_unknown: AtomicBool, // control_unknown（控制回执超时后的未知状态保护）。
        queue: Arc<Mutex<Pcm16RenderQueue>>,
        output_format: CaptureFormat,
        converter: Mutex<KeyedRenderConverter>,
        snapshot: Arc<Mutex<PlaybackSnapshot>>,
        total_enqueued_frames: Arc<AtomicU64>,
        terminal_error: Arc<Mutex<Option<String>>>,
        thread: Option<JoinHandle<()>>,
    }

    #[derive(Clone)]
    pub struct RenderReferenceReader {
        queue: Arc<Mutex<Pcm16RenderQueue>>,
        paused: Arc<AtomicBool>,
        terminal_error: Arc<Mutex<Option<String>>>,
        output_format: CaptureFormat,
    }

    impl RenderReferenceReader {
        pub fn reference_for_capture(&self, adc_us: u64) -> Option<[i16; 320]> {
            self.capture_reference(adc_us).1
        }
        pub fn capture_reference(&self, adc_us: u64) -> (u64, Option<[i16; 320]>) {
            let Ok(queue) = self.queue.lock() else {
                return (0, None);
            };
            let epoch = queue.reference_epoch;
            if self.paused.load(Ordering::Acquire)
                || self
                    .terminal_error
                    .lock()
                    .map(|error| error.is_some())
                    .unwrap_or(true)
            {
                return (epoch, None);
            }
            let slices = queue
                .submitted_reference
                .as_ref()
                .and_then(|history| history.window(adc_us, self.output_format.sample_rate));
            drop(queue);
            (
                epoch,
                slices.map(|slices| reference::to_capture_rate(&slices, self.output_format)),
            )
        }
    }

    enum RenderControl {
        Pause(mpsc::SyncSender<Result<(), String>>),
        Resume(mpsc::SyncSender<Result<(), String>>),
    }

    impl WasapiRenderStream {
        /// start_default（启动默认播放）：显式调用时打开系统默认扬声器。
        pub fn start_default() -> Result<Self, String> {
            let stop = Arc::new(AtomicBool::new(false));
            let thread_stop = stop.clone();
            let queue = Arc::new(Mutex::new(Pcm16RenderQueue::default()));
            queue
                .lock()
                .map_err(|_| "播放队列状态不可用")?
                .output_generation = NEXT_OUTPUT_GENERATION.fetch_add(1, Ordering::Relaxed);
            let thread_queue = queue.clone();
            let snapshot = Arc::new(Mutex::new(PlaybackSnapshot {
                enqueued_frames: 0,
                enqueued_ms: 0,
                played_ms: 0,
                buffered_ms: 0,
                output_estimated_ms: 0,
                started: false,
                device_time_us: 0,
            }));
            let thread_snapshot = snapshot.clone();
            let total_enqueued_frames = Arc::new(AtomicU64::new(0));
            let thread_total_enqueued_frames = total_enqueued_frames.clone();
            let terminal_error = Arc::new(Mutex::new(None));
            let thread_error = terminal_error.clone();
            let (control_sender, control_receiver) = mpsc::sync_channel(1);
            let paused = Arc::new(AtomicBool::new(false));
            let thread_paused = paused.clone();
            let control_unknown = AtomicBool::new(false);
            let (ready_tx, ready_rx) = mpsc::sync_channel(1);
            let thread = std::thread::Builder::new()
                .name("wasapi-render".into())
                .spawn(move || {
                    let result = run_render(
                        thread_stop,
                        thread_queue,
                        thread_snapshot,
                        thread_total_enqueued_frames,
                        control_receiver,
                        thread_paused,
                        &ready_tx,
                    );
                    if let Err(error) = result {
                        if let Ok(mut terminal) = thread_error.lock() {
                            *terminal = Some(error.clone());
                        }
                        let _ = ready_tx.send(Err(error));
                    }
                })
                .map_err(|error| format!("无法启动 WASAPI 播放线程：{error}"))?;
            match ready_rx.recv_timeout(Duration::from_secs(10)) {
                Ok(Ok(output_format)) => {
                    let converter = match KeyedRenderConverter::new(output_format) {
                        Ok(converter) => converter,
                        Err(error) => {
                            stop.store(true, Ordering::Release);
                            let _ = thread.join();
                            return Err(error);
                        }
                    };
                    Ok(Self {
                        stop,
                        control_sender,
                        paused,
                        control_unknown,
                        queue,
                        output_format,
                        converter: Mutex::new(converter),
                        snapshot,
                        total_enqueued_frames,
                        terminal_error,
                        thread: Some(thread),
                    })
                }
                Ok(Err(error)) => {
                    let _ = thread.join();
                    Err(error)
                }
                Err(error) => {
                    stop.store(true, Ordering::Release);
                    drop(thread);
                    Err(format!("WASAPI 默认播放启动超时：{error}"))
                }
            }
        }

        /// enqueue_pcm16（入队 PCM）：接受单声道帧并转换为系统混音格式。
        pub fn enqueue_pcm16(&self, sample_rate: u32, samples: &[i16]) -> Result<u64, String> {
            self.enqueue_pcm16_for_key("local-playback", sample_rate, samples)
        }

        /// enqueue_pcm16_for_key（按播放事务键入队）：远端替换淡出淡入依靠稳定键分界。
        pub fn enqueue_pcm16_for_key(
            &self,
            playback_key: &str,
            sample_rate: u32,
            samples: &[i16],
        ) -> Result<u64, String> {
            if self.stop.load(Ordering::Acquire) {
                return Err("WASAPI 播放流正在停止".into());
            }
            self.check_error()?;
            let mut converter = self.converter.lock().map_err(|_| "播放转换器状态不可用")?;
            let previous = converter.clone();
            let encoded = converter.convert_chunk(playback_key, sample_rate, samples)?;
            let frames = encoded.len() / self.output_format.block_align as usize;
            let maximum = self.output_format.sample_rate as u64 * MAX_PLAYBACK_QUEUE_MS / 1_000;
            let mut queue = match self.queue.lock() {
                Ok(queue) => queue,
                Err(_) => {
                    *converter = previous;
                    return Err("播放队列状态不可用".into());
                }
            };
            if queue.closed_keys.contains(playback_key) {
                *converter = previous;
                return Err("该播放键已关闭，迟到音频不能入队".into());
            }
            if let Err(error) = queue.check_source_input(playback_key, sample_rate) {
                *converter = previous;
                return Err(error);
            }
            if encoded.is_empty() {
                queue.record_source_input(
                    playback_key,
                    sample_rate,
                    samples.len() as u64,
                    0,
                    self.output_format.sample_rate,
                )?;
                return Ok(self
                    .total_enqueued_frames
                    .load(Ordering::Acquire)
                    .saturating_mul(1_000)
                    / self.output_format.sample_rate as u64);
            }
            if let Err(error) = queue.enqueue_for_key(
                playback_key,
                encoded,
                frames,
                self.output_format.block_align as usize,
                maximum,
            ) {
                *converter = previous;
                return Err(error);
            }
            queue.record_source_input(
                playback_key,
                sample_rate,
                samples.len() as u64,
                frames as u64,
                self.output_format.sample_rate,
            )?;
            let total = self
                .total_enqueued_frames
                .fetch_add(frames as u64, Ordering::AcqRel)
                .saturating_add(frames as u64);
            Ok(total.saturating_mul(1_000) / self.output_format.sample_rate as u64)
        }

        /// finish_pcm16_for_key（自然结束播放输入）：交付重采样尾部并关闭此键，设备继续排空。
        pub fn finish_pcm16_for_key(&self, playback_key: &str) -> Result<u64, String> {
            if self.stop.load(Ordering::Acquire) {
                return Err("WASAPI 播放流正在停止".into());
            }
            self.check_error()?;
            let mut converter = self.converter.lock().map_err(|_| "播放转换器状态不可用")?;
            let mut queue = self.queue.lock().map_err(|_| "播放队列状态不可用")?;
            let frames = converter.finish_for_key(playback_key, &mut queue)?;
            let total = self
                .total_enqueued_frames
                .fetch_add(frames, Ordering::AcqRel)
                .saturating_add(frames);
            Ok(total.saturating_mul(1_000) / self.output_format.sample_rate as u64)
        }

        /// snapshot（读取播放快照）：仅读取线程缓存，不同步查询 COM 或设备。
        pub fn track_capture_reference(&self, active: bool) {
            if let Ok(mut queue) = self.queue.lock() {
                queue.submitted_reference = (active && cfg!(feature = "native-audio"))
                    .then(reference::SubmittedReference::default);
            }
        }

        pub fn reference_reader(&self) -> RenderReferenceReader {
            RenderReferenceReader {
                queue: self.queue.clone(),
                paused: self.paused.clone(),
                terminal_error: self.terminal_error.clone(),
                output_format: self.output_format,
            }
        }

        pub fn playback_fact(&self, key: &str) -> Option<KeyPlaybackSnapshot> {
            self.queue.lock().ok()?.key_facts.get(key).cloned()
        }

        pub fn current_playback_fact(&self) -> Option<KeyPlaybackSnapshot> {
            let converter = self.converter.lock().ok()?;
            let key = converter.playback_key.as_deref()?;
            self.queue.lock().ok()?.key_facts.get(key).cloned()
        }

        pub fn owns_playback_key(&self, key: &str) -> bool {
            self.can_control_key(key, false)
        }

        pub fn can_stop_playback_key(&self, key: &str) -> bool {
            self.can_control_key(key, true)
        }

        fn can_control_key(&self, key: &str, allow_terminal: bool) -> bool {
            self.converter
                .lock()
                .ok()
                .is_some_and(|converter| converter.playback_key.as_deref() == Some(key))
                && self.queue.lock().ok().is_some_and(|queue| {
                    queue
                        .key_facts
                        .get(key)
                        .is_some_and(|fact| allow_terminal || fact.terminal_reason.is_none())
                })
        }

        pub fn watch_playback_facts(
            &self,
        ) -> (std::sync::mpsc::Receiver<()>, Arc<Mutex<Pcm16RenderQueue>>) {
            let (sender, receiver) = std::sync::mpsc::sync_channel(1);
            if let Ok(mut queue) = self.queue.lock() {
                queue.fact_signal = Some(sender);
            }
            (receiver, self.queue.clone())
        }

        pub fn reference_for_capture(&self, adc_us: u64) -> Option<[i16; 320]> {
            if self.paused.load(Ordering::Acquire) || self.ensure_healthy().is_err() {
                return None;
            }
            let slices = self
                .queue
                .lock()
                .ok()?
                .submitted_reference
                .as_ref()?
                .window(adc_us, self.output_format.sample_rate)?;
            Some(reference::to_capture_rate(&slices, self.output_format))
        }

        pub fn snapshot(&self) -> Result<PlaybackSnapshot, String> {
            self.check_terminal_error()?;
            let mut snapshot = self
                .snapshot
                .lock()
                .map(|snapshot| *snapshot)
                .map_err(|_| "播放快照状态不可用")?;
            let enqueued = self.total_enqueued_frames.load(Ordering::Acquire);
            let new_frames = enqueued.saturating_sub(snapshot.enqueued_frames);
            let rate = u64::from(self.output_format.sample_rate);
            snapshot.enqueued_ms = enqueued * 1_000 / rate;
            snapshot.buffered_ms += (new_frames * 1_000).div_ceil(rate);
            Ok(snapshot)
        }

        /// pause（暂停）：在 WASAPI 所属线程停止端点时钟并等待确认。
        pub fn pause(&self) -> Result<(), String> {
            self.set_paused(true)
        }

        /// resume（恢复）：在 WASAPI 所属线程从冻结的端点位置恢复播放。
        pub fn resume(&self) -> Result<(), String> {
            self.set_paused(false)
        }

        /// prepare_replacement（受理替换）：冻结旧键追加并保留有界设备端淡出尾音。
        pub fn prepare_replacement(
            &self,
            replacement_id: &str,
            old_playback_key: &str,
            max_ms: u32,
        ) -> Result<PlaybackReplacementProgress, String> {
            self.check_error()?;
            let mut queue = self.queue.lock().map_err(|_| "播放队列状态不可用")?;
            queue.prepare_replacement(
                replacement_id,
                old_playback_key,
                max_ms,
                self.output_format.sample_rate,
                self.output_format.block_align as usize,
            )
        }

        pub fn replace_with_fact(
            &self,
            replacement_id: &str,
            old_key: &str,
            successor: Option<&str>,
            max_ms: u32,
        ) -> Result<(PlaybackReplacementProgress, Option<KeyPlaybackSnapshot>), String> {
            self.check_error()?;
            if successor == Some(old_key) {
                return Err("替换后继必须使用新的播放键".into());
            }
            let mut queue = self.queue.lock().map_err(|_| "播放队列状态不可用")?;
            queue.prepare_replacement(
                replacement_id,
                old_key,
                max_ms,
                self.output_format.sample_rate,
                self.output_format.block_align as usize,
            )?;
            if let Some(key) = successor {
                if !queue.bind_replacement(replacement_id, key)? {
                    return Err("替换事务的后继绑定不匹配".into());
                }
            }
            let replacement = queue
                .replacement_status(replacement_id)
                .ok_or("替换事务不存在")?;
            Ok((replacement, queue.key_facts.get(old_key).cloned()))
        }

        /// bind_replacement（绑定固定后继）：后继 PCM 到来后旧音按 30 毫秒提前收尾。
        pub fn bind_replacement(
            &self,
            replacement_id: &str,
            playback_key: &str,
        ) -> Result<bool, String> {
            self.check_error()?;
            self.queue
                .lock()
                .map_err(|_| "播放队列状态不可用")?
                .bind_replacement(replacement_id, playback_key)
        }

        /// abort_replacement（撤销替换）：丢弃旧淡出尾音，保留设备时钟结算状态。
        pub fn abort_replacement(
            &self,
            replacement_id: &str,
            reason: &str,
        ) -> Result<Option<PlaybackReplacementProgress>, String> {
            self.check_terminal_error()?;
            self.queue
                .lock()
                .map_err(|_| "播放队列状态不可用")?
                .abort_replacement(
                    replacement_id,
                    reason,
                    self.output_format.block_align as usize,
                )
        }

        pub fn replacement_status(
            &self,
            replacement_id: &str,
        ) -> Result<Option<PlaybackReplacementProgress>, String> {
            self.check_terminal_error()?;
            Ok(self
                .queue
                .lock()
                .map_err(|_| "播放队列状态不可用")?
                .replacement_status(replacement_id))
        }

        pub fn is_paused(&self) -> bool {
            self.paused.load(Ordering::Acquire)
        }

        /// ensure_healthy（检查端点健康）：默认设备失效后禁止沿用旧播放事务。
        pub fn ensure_healthy(&self) -> Result<(), String> {
            self.check_terminal_error()?;
            if self.control_unknown.load(Ordering::Acquire) {
                return Err("WASAPI 暂停/恢复结果未知；旧播放事务不能继续".into());
            }
            if self
                .thread
                .as_ref()
                .is_some_and(|thread| !thread.is_finished())
            {
                Ok(())
            } else {
                Err("WASAPI 播放线程已结束；旧播放结果保持未知".into())
            }
        }

        fn set_paused(&self, requested: bool) -> Result<(), String> {
            self.check_error()?;
            if self.paused.load(Ordering::Acquire) == requested {
                return Ok(());
            }
            let (reply_sender, reply_receiver) = mpsc::sync_channel(1);
            let command = if requested {
                RenderControl::Pause(reply_sender)
            } else {
                RenderControl::Resume(reply_sender)
            };
            if self.control_sender.send(command).is_err() {
                self.control_unknown.store(true, Ordering::Release);
                return Err("WASAPI 播放控制线程已退出；暂停/恢复结果未知".into());
            }
            match reply_receiver.recv_timeout(Duration::from_secs(2)) {
                Ok(Ok(())) => {
                    self.paused.store(requested, Ordering::Release);
                    Ok(())
                }
                Ok(Err(error)) => {
                    self.control_unknown.store(true, Ordering::Release);
                    Err(error)
                }
                Err(error) => {
                    self.control_unknown.store(true, Ordering::Release);
                    Err(format!("WASAPI 暂停/恢复回执未知：{error}"))
                }
            }
        }

        fn check_error(&self) -> Result<(), String> {
            if self.control_unknown.load(Ordering::Acquire) {
                return Err("WASAPI 暂停/恢复结果未知，播放状态已隔离".into());
            }
            self.check_terminal_error()
        }

        fn check_terminal_error(&self) -> Result<(), String> {
            match self.terminal_error.lock() {
                Ok(error) => match error.as_ref() {
                    Some(error) => Err(error.clone()),
                    None => Ok(()),
                },
                Err(_) => Err("WASAPI 播放错误状态不可用".into()),
            }
        }

        /// stop（停止播放）：停止端点时钟并释放默认输出端点。
        pub fn stop(&mut self) -> Result<(), String> {
            self.stop.store(true, Ordering::Release);
            if let Some(thread) = self.thread.take() {
                if thread.join().is_err() {
                    return Err("WASAPI 播放线程异常退出".into());
                }
            }
            if let Ok(mut queue) = self.queue.lock() {
                queue.settle_keys(if self.check_terminal_error().is_ok() {
                    "stopped"
                } else {
                    "device_failed"
                });
                queue.fact_signal.take();
            }
            self.check_terminal_error()
        }
    }

    impl Drop for WasapiRenderStream {
        fn drop(&mut self) {
            let _ = self.stop();
        }
    }

    struct Session {
        enumerator: IMMDeviceEnumerator, // enumerator（用于检查系统默认播放端点的枚举器）。
        client: IAudioClient,
        renderer: IAudioRenderClient,
        clock: IAudioClock,
        event: AudioEvent,
        format: CaptureFormat,
        buffer_frames: u32,
        endpoint_id: String, // endpoint_id（当前播放流绑定的 Windows 端点编号）。
        client_format: Vec<u8>, // Preserve the full WAVEFORMATEXTENSIBLE descriptor across handoff.
    }

    fn run_render(
        stop: Arc<AtomicBool>,
        queue: Arc<Mutex<Pcm16RenderQueue>>,
        snapshot: Arc<Mutex<PlaybackSnapshot>>,
        total_enqueued_frames: Arc<AtomicU64>,
        control_receiver: mpsc::Receiver<RenderControl>,
        paused: Arc<AtomicBool>,
        ready: &mpsc::SyncSender<Result<CaptureFormat, String>>,
    ) -> Result<(), String> {
        unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }
            .ok()
            .map_err(|error| format!("WASAPI COM 初始化失败：{error}"))?;
        let _apartment = ComApartment;
        let mut session = match Session::open(&stop) {
            Ok(session) => session,
            Err(error) => {
                let _ = ready.send(Err(error.clone()));
                return Err(error);
            }
        };
        if ready.send(Ok(session.format)).is_err() {
            let _ = unsafe { session.client.Stop() };
            return Err("播放启动等待方已退出".into());
        }
        let mut result = Ok(());
        let mut content = EndpointContent::with_initial_silence(u64::from(session.buffer_frames));
        let mut paused_on_audio_thread = false;
        let mut control_faulted = false;
        let mut pending_endpoint = None::<Session>;
        let mut handoff_started = None::<Instant>;
        let mut next_endpoint_check = std::time::Instant::now() + Duration::from_millis(500);
        while !stop.load(Ordering::Acquire) {
            loop {
                let command = match control_receiver.try_recv() {
                    Ok(command) => command,
                    Err(mpsc::TryRecvError::Empty | mpsc::TryRecvError::Disconnected) => break,
                };
                let (requested, reply) = match command {
                    RenderControl::Pause(reply) => (true, reply),
                    RenderControl::Resume(reply) => (false, reply),
                };
                let transition = if paused_on_audio_thread == requested {
                    Ok(())
                } else if requested {
                    unsafe { session.client.Stop() }
                        .map_err(|error| format!("暂停 WASAPI 播放失败：{error}"))
                } else {
                    unsafe { session.client.Start() }
                        .map_err(|error| format!("恢复 WASAPI 播放失败：{error}"))
                };
                let previously_paused = paused_on_audio_thread;
                let (physical_paused, transition) =
                    confirm_render_transition(previously_paused, requested, transition, || {
                        observe_endpoint_progress(&session, &queue, &mut content)
                    });
                paused_on_audio_thread = physical_paused;
                paused.store(physical_paused, Ordering::Release);
                if physical_paused && !previously_paused {
                    if let Ok(mut queue) = queue.lock() {
                        if let Some(history) = queue.submitted_reference.as_mut() {
                            history.clear();
                        }
                    }
                }
                if transition.is_ok() {
                    if !requested && pending_endpoint.is_some() {
                        handoff_started = Some(Instant::now());
                    }
                }
                if let Err(error) = transition {
                    if !paused_on_audio_thread && unsafe { session.client.Stop() }.is_ok() {
                        paused_on_audio_thread = true;
                        paused.store(true, Ordering::Release);
                    }
                    let _ = reply.send(Err(error));
                    control_faulted = true;
                    break;
                }
                let _ = reply.send(Ok(()));
            }
            if control_faulted {
                std::thread::sleep(Duration::from_millis(20));
                continue;
            }
            if std::time::Instant::now() >= next_endpoint_check {
                next_endpoint_check = std::time::Instant::now() + Duration::from_millis(500);
                match session.default_endpoint_id() {
                    Ok(endpoint_id) if endpoint_id == session.endpoint_id => {
                        if let Some(pending) = pending_endpoint.take() {
                            let _ = unsafe { pending.client.Stop() };
                        }
                        handoff_started = None;
                    }
                    Ok(endpoint_id) => {
                        if pending_endpoint
                            .as_ref()
                            .is_none_or(|pending| pending.endpoint_id != endpoint_id)
                        {
                            match Session::open_with_format(
                                &stop,
                                Some((&session.format, &session.client_format)),
                            ) {
                                Ok(next) => {
                                    pending_endpoint = Some(next);
                                    handoff_started = Some(Instant::now());
                                }
                                Err(error) => {
                                    result =
                                        Err(format!("新默认扬声器无法准备；旧输出不重播：{error}"));
                                    break;
                                }
                            }
                        }
                    }
                    Err(error) => {
                        result = Err(format!("默认扬声器状态不可确认；当前播放结果未知：{error}"));
                        break;
                    }
                }
            }
            if result.is_err() {
                break;
            }
            if paused_on_audio_thread {
                std::thread::sleep(Duration::from_millis(20));
                continue;
            }
            if handoff_started.is_some_and(|started| {
                started.elapsed() > Duration::from_millis(MAX_PLAYBACK_QUEUE_MS)
            }) {
                result = Err(
                    "默认扬声器交接未能在现有输出储备预算内确认旧端点排空；原输出保持未知且不重播"
                        .into(),
                );
                break;
            }
            let wait = unsafe { WaitForSingleObject(session.event.0, 50) };
            if wait == WAIT_TIMEOUT {
                continue;
            }
            if wait != WAIT_OBJECT_0 {
                result = Err("等待 WASAPI 播放事件失败".into());
                break;
            }
            if pending_endpoint.is_some() {
                match observe_endpoint_progress(&session, &queue, &mut content) {
                    Ok(()) if content.output_frames == content.submitted_frames => {
                        if let Err(error) = unsafe { session.client.Stop() } {
                            result = Err(format!("旧默认扬声器停止结果未知：{error}"));
                            break;
                        }
                        let next = pending_endpoint.take().expect("prepared endpoint");
                        content.rebase_drained_endpoint(u64::from(next.buffer_frames))?;
                        session = next;
                        handoff_started = None;
                        if let Ok(mut queue) = queue.lock() {
                            queue.handoff_output_generation(
                                NEXT_OUTPUT_GENERATION.fetch_add(1, Ordering::Relaxed),
                            );
                        }
                    }
                    Ok(()) => continue,
                    Err(error) => {
                        result = Err(error);
                        break;
                    }
                }
            }
            if let Err(error) = render_available(
                &mut session,
                &queue,
                &snapshot,
                &total_enqueued_frames,
                &mut content,
            ) {
                result = Err(error);
                break;
            }
        }
        let frozen_position = unsafe { session.client.Stop() }
            .map_err(|error| {
                crate::device_audio::format_wasapi_error("停止 WASAPI 播放流失败", error)
            })
            .and_then(|()| observe_endpoint_progress(&session, &queue, &mut content));
        if result.is_ok() {
            result = frozen_position;
        }
        if result.is_err() {
            if let Ok(mut queue) = queue.lock() {
                queue.settle_keys("device_failed");
            }
        }
        result?;
        Ok(())
    }

    impl Session {
        fn open(stop: &AtomicBool) -> Result<Self, String> {
            Self::open_with_format(stop, None)
        }

        fn open_with_format(
            stop: &AtomicBool,
            requested: Option<(&CaptureFormat, &[u8])>,
        ) -> Result<Self, String> {
            let enumerator: IMMDeviceEnumerator =
                unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                    .map_err(|error| format!("WASAPI 设备枚举器不可用：{error}"))?;
            let device = unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }
                .map_err(|error| format!("系统默认扬声器不可用：{error}"))?;
            let endpoint_id = crate::device_audio::endpoint_id_from_device(&device)?;
            let client: IAudioClient = unsafe { device.Activate(CLSCTX_ALL, None) }
                .map_err(|error| format!("打开默认扬声器失败：{error}"))?;
            let format_ptr = unsafe { client.GetMixFormat() }
                .map_err(|error| format!("读取默认扬声器混音格式失败：{error}"))?;
            if format_ptr.is_null() {
                return Err("WASAPI 返回空扬声器格式".into());
            }
            let mix_format = match crate::wasapi_capture::parse_mix_format(format_ptr) {
                Ok(format) => format,
                Err(error) => {
                    unsafe { CoTaskMemFree(Some(format_ptr.cast::<c_void>())) };
                    return Err(error);
                }
            };
            let format = requested.map(|(format, _)| *format).unwrap_or(mix_format);
            // Keep one application format through a default-device handoff. Windows converts it
            // to the new mix format, so queued bytes and source positions need no second encoding.
            let client_format =
                requested
                    .map(|(_, bytes)| bytes.to_vec())
                    .unwrap_or_else(|| unsafe {
                        std::slice::from_raw_parts(
                            format_ptr.cast::<u8>(),
                            std::mem::size_of::<WAVEFORMATEX>() + usize::from((*format_ptr).cbSize),
                        )
                        .to_vec()
                    });
            let initialize_format = client_format.as_ptr().cast::<WAVEFORMATEX>();
            if stop.load(Ordering::Acquire) {
                unsafe { CoTaskMemFree(Some(format_ptr.cast::<c_void>())) };
                return Err("WASAPI 播放启动已取消".into());
            }
            let initialized = unsafe {
                client.Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_EVENTCALLBACK
                        | if requested.is_some() {
                            AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
                                | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
                        } else {
                            0
                        },
                    0,
                    0,
                    initialize_format,
                    None,
                )
            };
            unsafe { CoTaskMemFree(Some(format_ptr.cast::<c_void>())) };
            initialized.map_err(|error| format!("初始化共享模式播放流失败：{error}"))?;
            let event = unsafe { CreateEventW(ptr::null(), 0, 0, ptr::null()) };
            if event.is_null() {
                return Err("无法创建 WASAPI 播放事件".into());
            }
            let event = AudioEvent(event);
            unsafe { client.SetEventHandle(ComHandle(event.0)) }
                .map_err(|error| format!("注册 WASAPI 播放事件失败：{error}"))?;
            let renderer: IAudioRenderClient = unsafe { client.GetService() }
                .map_err(|error| format!("获取 WASAPI 输出缓冲失败：{error}"))?;
            let clock: IAudioClock = unsafe { client.GetService() }
                .map_err(|error| format!("获取 WASAPI 设备时钟失败：{error}"))?;
            let buffer_frames = unsafe { client.GetBufferSize() }
                .map_err(|error| format!("读取 WASAPI 输出缓冲容量失败：{error}"))?;
            if buffer_frames == 0 {
                return Err("WASAPI 输出缓冲容量无效".into());
            }
            if stop.load(Ordering::Acquire) {
                return Err("WASAPI 播放启动已取消".into());
            }
            let mut session = Self {
                enumerator,
                client,
                renderer,
                clock,
                event,
                format,
                buffer_frames,
                endpoint_id,
                client_format,
            };
            prime_silence(&mut session)?;
            unsafe { session.client.Start() }.map_err(|error| {
                crate::device_audio::format_wasapi_error("启动 WASAPI 播放流失败", error)
            })?;
            Ok(session)
        }

        fn default_endpoint_id(&self) -> Result<String, String> {
            let device = unsafe { self.enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }
                .map_err(|error| format!("读取当前默认扬声器失败：{error}"))?;
            crate::device_audio::endpoint_id_from_device(&device)
        }
    }

    fn observe_endpoint_progress(
        session: &Session,
        queue: &Mutex<Pcm16RenderQueue>,
        content: &mut EndpointContent,
    ) -> Result<(), String> {
        let padding = unsafe { session.client.GetCurrentPadding() }
            .map_err(|error| format!("读取旧输出端点储备失败：{error}"))?;
        let mut position = 0;
        let mut qpc = 0;
        unsafe { session.clock.GetPosition(&mut position, Some(&mut qpc)) }
            .map_err(|error| format!("读取旧输出端点时钟失败：{error}"))?;
        content.advance(u64::from(padding));
        queue
            .lock()
            .map_err(|_| "播放队列状态不可用")?
            .update_output_progress(content.output_frames, qpc / 10);
        Ok(())
    }

    fn prime_silence(session: &mut Session) -> Result<(), String> {
        let data = unsafe { session.renderer.GetBuffer(session.buffer_frames) }
            .map_err(|error| format!("预备 WASAPI 输出缓冲失败：{error}"))?;
        if data.is_null() {
            let _ = unsafe {
                session
                    .renderer
                    .ReleaseBuffer(session.buffer_frames, AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)
            };
            return Err("WASAPI 输出缓冲指针为空".into());
        }
        let length = session.buffer_frames as usize * session.format.block_align as usize;
        let bytes = unsafe { std::slice::from_raw_parts_mut(data, length) };
        bytes.fill(silence_byte(session.format.encoding));
        unsafe { session.renderer.ReleaseBuffer(session.buffer_frames, 0) }
            .map_err(|error| format!("提交 WASAPI 初始静音缓冲失败：{error}"))
    }

    fn render_available(
        session: &mut Session,
        queue: &Mutex<Pcm16RenderQueue>,
        snapshot: &Mutex<PlaybackSnapshot>,
        total_enqueued_frames: &AtomicU64,
        content: &mut EndpointContent,
    ) -> Result<(), String> {
        let mut device_position = 0_u64;
        let mut qpc_position = 0_u64;
        unsafe {
            session
                .clock
                .GetPosition(&mut device_position, Some(&mut qpc_position))
        }
        .map_err(|error| {
            crate::device_audio::format_wasapi_error("读取 WASAPI 设备时钟失败", error)
        })?;
        let padding = unsafe { session.client.GetCurrentPadding() }.map_err(|error| {
            crate::device_audio::format_wasapi_error("读取 WASAPI 输出储备失败", error)
        })?;
        content.advance(u64::from(padding));
        let available = session.buffer_frames.saturating_sub(padding);
        if available > 0 {
            let data = unsafe { session.renderer.GetBuffer(available) }.map_err(|error| {
                crate::device_audio::format_wasapi_error("取得 WASAPI 输出缓冲失败", error)
            })?;
            if data.is_null() {
                let _ = unsafe {
                    session
                        .renderer
                        .ReleaseBuffer(available, AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)
                };
                return Err("WASAPI 输出缓冲指针为空".into());
            }
            let length = available as usize * session.format.block_align as usize;
            let output = unsafe { std::slice::from_raw_parts_mut(data, length) };
            output.fill(silence_byte(session.format.encoding));
            let fill_result = queue
                .lock()
                .map_err(|_| "播放队列状态不可用".to_owned())
                .and_then(|mut queue| {
                    let device_time_us = queue.device_time_us;
                    let filled = queue.fill_for_device(
                        output,
                        available as usize,
                        session.format,
                        device_time_us,
                    );
                    // COM owns the memory again after ReleaseBuffer. Copy only the
                    // content prefix now and publish it only after successful submission.
                    let reference_bytes = filled
                        .as_ref()
                        .ok()
                        .filter(|_| queue.submitted_reference.is_some())
                        .map(|frames| {
                            Arc::<[u8]>::from(
                                &output[..*frames * usize::from(session.format.block_align)],
                            )
                        });
                    // A replacement cannot observe frames removed from the
                    // software queue before their endpoint submission is known.
                    let released =
                        unsafe { session.renderer.ReleaseBuffer(available, 0) }.map_err(|error| {
                            crate::device_audio::format_wasapi_error(
                                "提交 WASAPI 输出缓冲失败",
                                error,
                            )
                        });
                    let filled_frames = filled?;
                    released?;
                    if qpc_position != 0 {
                        let rate = session.format.sample_rate;
                        let start =
                            reference::first_output_sample(qpc_position / 10, padding, rate);
                        if let (Some(history), Some(bytes)) =
                            (queue.submitted_reference.as_mut(), reference_bytes)
                        {
                            history.submit(start, available, rate, padding, bytes);
                        }
                    }
                    content.submit(u64::from(available), filled_frames as u64);
                    debug_assert_eq!(queue.submitted_frames, content.submitted_frames);
                    Ok(filled_frames)
                });
            fill_result?;
        }
        let output_rate = session.format.sample_rate as u64;
        let played_ms = content.submitted_frames * 1_000 / output_rate;
        let output_estimated_ms = content.output_frames * 1_000 / output_rate;
        let (queued_frames, enqueued_frames) = {
            let mut queue = queue.lock().map_err(|_| "播放队列状态不可用")?;
            queue.update_output_progress(content.output_frames, qpc_position / 10);
            (
                queue.queued_frames(),
                total_enqueued_frames.load(Ordering::Acquire),
            )
        };
        let buffered_frames = content.submitted_frames - content.output_frames + queued_frames;
        let next = PlaybackSnapshot {
            enqueued_frames,
            enqueued_ms: enqueued_frames * 1_000 / output_rate,
            played_ms,
            buffered_ms: (buffered_frames * 1_000).div_ceil(output_rate),
            output_estimated_ms,
            started: content.output_frames > 0,
            device_time_us: qpc_position / 10,
        };
        *snapshot.lock().map_err(|_| "播放快照状态不可用")? = next;
        Ok(())
    }
}

#[cfg(windows)]
pub use windows_render::{RenderReferenceReader, WasapiRenderStream};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_frozen_endpoint_with_an_unreadable_position_is_paused_but_unknown() {
        let (paused, result) =
            confirm_render_transition(false, true, Ok(()), || Err("设备时钟不可读".into()));
        assert!(
            paused,
            "a successful physical Stop must not be rolled back after a clock failure"
        );
        assert_eq!(result.unwrap_err(), "设备时钟不可读");
        let (paused, result) = confirm_render_transition(true, false, Ok(()), || {
            panic!("resume does not read a frozen clock")
        });
        assert!(!paused);
        assert!(result.is_ok());
        let (paused, result) =
            confirm_render_transition(false, true, Err("停止失败".into()), || {
                panic!("an unconfirmed Stop has no frozen position")
            });
        assert!(!paused);
        assert!(result.is_err());
    }

    #[test]
    fn replacing_an_already_drained_unfinished_key_publishes_a_terminal_fact() {
        let mut queue = Pcm16RenderQueue::default();
        queue
            .enqueue_for_key("drained", vec![0; 2], 1, 2, 100)
            .unwrap();
        queue
            .record_source_input("drained", 16_000, 1, 1, 16_000)
            .unwrap();
        queue.fill(&mut [0; 2], 1, 2, 0).unwrap();
        queue.update_output_progress(1, 10);
        assert!(queue.drain_playback_facts().is_empty());
        let replacement = queue
            .prepare_replacement("replace", "drained", 120, 16_000, 2)
            .unwrap();
        assert!(replacement.done);
        let facts = queue.drain_playback_facts();
        assert_eq!(facts.len(), 1);
        assert_eq!(facts[0].terminal_reason.as_deref(), Some("replaced"));
        assert_eq!(facts[0].played_samples, 1);
    }

    #[test]
    fn long_session_recycles_completed_fact_notifications_without_blocking_audio() {
        let mut queue = Pcm16RenderQueue::default();
        for index in 0..65 {
            let key = format!("completed-{index}");
            queue.check_source_input(&key, 16_000).unwrap();
            queue.enqueue_for_key(&key, vec![0; 2], 1, 2, 100).unwrap();
            queue
                .record_source_input(&key, 16_000, 1, 1, 16_000)
                .unwrap();
            queue.finish_source(&key, 0);
            queue.fill(&mut [0; 2], 1, 2, 0).unwrap();
            queue.update_output_progress(index + 1, index + 1);
        }
        assert_eq!(queue.key_facts.len(), 64);
        assert!(!queue.key_facts.contains_key("completed-0"));
        assert!(queue.key_facts["completed-64"].output_complete);
        let facts = queue.drain_playback_facts();
        assert_eq!(facts.len(), 64);
        assert_eq!(facts.first().unwrap().playback_key, "completed-1");
        assert_eq!(facts.last().unwrap().playback_key, "completed-64");
    }

    #[test]
    fn drained_endpoint_handoff_keeps_unsubmitted_audio_and_source_positions() {
        let mut queue = Pcm16RenderQueue::default();
        queue.output_generation = 1;
        queue
            .enqueue_for_key("handoff", vec![7; 20], 10, 2, 100)
            .unwrap();
        queue
            .record_source_input("handoff", 16_000, 10, 10, 16_000)
            .unwrap();
        queue.finish_source("handoff", 0);
        let mut endpoint = EndpointContent::with_initial_silence(0);
        queue.fill(&mut [0; 8], 4, 2, 0).unwrap();
        endpoint.submit(4, 4);
        endpoint.advance(2);
        queue.update_output_progress(endpoint.output_frames, 100);
        assert!(endpoint.rebase_drained_endpoint(9).is_err());
        assert_eq!(queue.queued_frames(), 6);
        endpoint.advance(0);
        queue.update_output_progress(endpoint.output_frames, 200);
        endpoint.rebase_drained_endpoint(9).unwrap();
        let mut retired = queue.key_facts["handoff"].clone();
        retired.playback_key = "retired".into();
        retired.terminal_reason = Some("stopped".into());
        queue.key_facts.insert("retired".into(), retired);
        queue.handoff_output_generation(2);
        assert_eq!(queue.key_facts["handoff"].output_generation, 2);
        assert_eq!(queue.key_facts["retired"].output_generation, 1);
        assert_eq!((endpoint.submitted_frames, endpoint.output_frames), (4, 4));
        let mut successor_output = [0; 12];
        queue.fill(&mut successor_output, 6, 2, 0).unwrap();
        assert_eq!(successor_output, [7; 12]);
        endpoint.submit(6, 6);
        endpoint.advance(0);
        queue.update_output_progress(endpoint.output_frames, 300);
        assert_eq!(queue.key_facts["handoff"].played_samples, 10);
        assert!(queue.key_facts["handoff"].output_complete);
        assert_eq!(queue.key_facts["handoff"].accepted_samples, 10);
    }

    #[test]
    fn keyed_source_completion_keeps_all_44583_samples_after_resampling() {
        let output = format(48_000, 1, SampleEncoding::PcmSigned16);
        let mut converter = KeyedRenderConverter::new(output).unwrap();
        let mut queue = Pcm16RenderQueue::default();
        let samples = vec![600_i16; 44_583];
        for chunk in samples.chunks(2048) {
            let bytes = converter.convert_chunk("precise", 32_000, chunk).unwrap();
            let frames = bytes.len() / 2;
            queue
                .enqueue_for_key("precise", bytes, frames, 2, 100_000)
                .unwrap();
            queue
                .record_source_input("precise", 32_000, chunk.len() as u64, frames as u64, 48_000)
                .unwrap();
        }
        converter.finish_for_key("precise", &mut queue).unwrap();
        let frames = queue.queued_frames() as usize;
        queue.fill(&mut vec![0; frames * 2], frames, 2, 0).unwrap();
        queue.update_output_progress(frames as u64 - 1, 1_000_000);
        assert!(!queue.key_facts["precise"].output_complete);
        queue.update_output_progress(frames as u64, 1_000_021);
        let fact = &queue.key_facts["precise"];
        assert_eq!(fact.accepted_samples, 44_583);
        assert_eq!(fact.played_samples, 44_583);
        assert!(fact.output_complete);
        assert_eq!(queue.drain_playback_facts().len(), 1);
        queue.update_output_progress(frames as u64, 1_000_030);
        assert!(queue.drain_playback_facts().is_empty());
    }

    #[test]
    fn keyed_output_progress_does_not_charge_successor_frames_to_stopped_key() {
        let mut queue = Pcm16RenderQueue::default();
        for key in ["old", "next"] {
            queue.enqueue_for_key(key, vec![0; 20], 10, 2, 100).unwrap();
            queue
                .record_source_input(key, 16_000, 10, 10, 16_000)
                .unwrap();
        }
        queue.fill(&mut vec![0; 40], 20, 2, 0).unwrap();
        queue.update_output_progress(13, 1_000_000);
        assert_eq!(queue.key_facts["old"].played_samples, 10);
        assert_eq!(queue.key_facts["next"].played_samples, 3);
        queue.settle_keys("stopped");
        assert!(!queue.key_facts["next"].output_complete);
        assert_eq!(
            queue.key_facts["next"].terminal_reason.as_deref(),
            Some("stopped")
        );
    }

    #[test]
    fn endpoint_progress_counts_only_consumed_content_across_silence() {
        let mut endpoint = EndpointContent::with_initial_silence(480);
        endpoint.advance(240);
        endpoint.submit(240, 100);
        assert_eq!(endpoint.output_frames, 0);
        endpoint.advance(200);
        assert_eq!(endpoint.output_frames, 40);
        endpoint.advance(0);
        assert_eq!(endpoint.output_frames, 100);
        endpoint.submit(240, 0);
        endpoint.advance(0);
        assert_eq!(endpoint.output_frames, 100);
        endpoint.submit(240, 40);
        endpoint.advance(200);
        assert_eq!(endpoint.output_frames, 140);
        assert_eq!(endpoint.submitted_frames, 140);
        assert!(endpoint.pending.is_empty());
    }

    fn format(rate: u32, channels: u16, encoding: SampleEncoding) -> CaptureFormat {
        let bytes = match encoding {
            SampleEncoding::PcmUnsigned8 => 1,
            SampleEncoding::PcmSigned16 => 2,
            SampleEncoding::PcmSigned24 => 3,
            SampleEncoding::PcmSigned32 | SampleEncoding::Float32 => 4,
        };
        CaptureFormat {
            sample_rate: rate,
            channels,
            block_align: (bytes * channels as usize) as u16,
            encoding,
        }
    }

    #[test]
    fn converts_twenty_millisecond_pcm_to_mix_rate_and_duplicates_mono_safely() {
        let samples = vec![16_000; 320];
        let stereo_float =
            convert_pcm16_mono(&samples, 16_000, format(44_100, 2, SampleEncoding::Float32))
                .unwrap();
        assert_eq!(stereo_float.len(), 882 * 2 * 4);
        let left = f32::from_le_bytes(stereo_float[0..4].try_into().unwrap());
        let right = f32::from_le_bytes(stereo_float[4..8].try_into().unwrap());
        assert!((left - 16_000.0 / 32_768.0).abs() < 0.001);
        assert_eq!(left, right);
        let output_format = format(44_100, 2, SampleEncoding::Float32);
        let mut whole = Pcm16RenderConverter::new(output_format).unwrap();
        let mut expected = whole.convert_chunk(16_000, &samples).unwrap();
        expected.extend(whole.finish().unwrap());
        let mut split = Pcm16RenderConverter::new(output_format).unwrap();
        let mut actual = split.convert_chunk(16_000, &samples[..137]).unwrap();
        actual.extend(split.convert_chunk(16_000, &samples[137..]).unwrap());
        actual.extend(split.finish().unwrap());
        assert_eq!(actual, expected);
        assert_eq!(actual.len(), 882 * 2 * 4);
    }

    #[test]
    fn render_queue_is_bounded_and_fills_underrun_with_format_silence() {
        let mut queue = Pcm16RenderQueue::default();
        queue.enqueue(vec![1, 2, 3, 4], 2, 2, 4).unwrap();
        assert_eq!(queue.queued_frames(), 2);
        assert!(queue.enqueue(vec![5, 6, 7, 8, 9, 10], 3, 2, 4).is_err());
        let mut output = [0_u8; 8];
        assert_eq!(queue.fill(&mut output, 4, 2, 128).unwrap(), 2);
        assert_eq!(output, [1, 2, 3, 4, 128, 128, 128, 128]);
        assert_eq!(queue.queued_frames(), 0);
        assert_eq!(queue.accepted_frames(), 2);
    }

    #[test]
    fn replacement_fractional_endpoint_tail_finishes_at_the_real_last_content_frame() {
        let rate = 48_000_u64;
        let mut queue = Pcm16RenderQueue::default();
        let mut endpoint = EndpointContent::with_initial_silence(0);
        let accepted = 489_096_usize;
        queue
            .enqueue_for_key(
                "fractional-old",
                vec![0; accepted * 2],
                accepted,
                2,
                accepted as u64,
            )
            .unwrap();
        let submitted = 472_824_usize;
        queue
            .fill(&mut vec![0; submitted * 2], submitted, 2, 0)
            .unwrap();
        endpoint.submit(submitted as u64, submitted as u64);
        endpoint.advance(1_080);
        assert_eq!(endpoint.output_frames, 471_744);
        assert_eq!(queue.queued_frames(), 16_272);
        let buffered_ms =
            ((endpoint.submitted_frames - endpoint.output_frames + queue.queued_frames()) * 1_000)
                .div_ceil(rate);
        assert_eq!(buffered_ms, 362);
        queue.update_output_progress(endpoint.output_frames, 1_000_000);
        queue
            .prepare_replacement("fractional-tail", "fractional-old", 120, rate as u32, 2)
            .unwrap();
        let retained = queue.queued_frames() as usize;
        assert_eq!(retained, 4_680);
        queue
            .fill(&mut vec![0; retained * 2], retained, 2, 0)
            .unwrap();
        endpoint.submit(retained as u64, retained as u64);
        endpoint.advance(0);
        assert_eq!(endpoint.output_frames, endpoint.submitted_frames);
        assert_eq!(queue.queued_frames(), 0);
        queue.update_output_progress(endpoint.output_frames - 1, 1_119_999);
        assert!(!queue.replacement_status("fractional-tail").unwrap().done);
        queue.update_output_progress(endpoint.output_frames, 1_120_000);
        assert!(queue.replacement_status("fractional-tail").unwrap().done,
            "all real content drained; a rounded millisecond target must not wait for nonexistent audio");
    }

    fn queue_with_submitted_content(
        key: &str,
        submitted: usize,
        output: u64,
        device_time_us: u64,
    ) -> Pcm16RenderQueue {
        let mut queue = Pcm16RenderQueue::default();
        queue
            .enqueue_for_key(key, vec![0; submitted * 2], submitted, 2, submitted as u64)
            .unwrap();
        queue
            .fill(&mut vec![0; submitted * 2], submitted, 2, 0)
            .unwrap();
        queue.update_output_progress(output, device_time_us);
        queue
    }

    #[test]
    fn replacement_fractional_frame_phases_require_the_last_actual_sample() {
        for rate in [44_100_u64, 48_000] {
            for phase in 0..64 {
                let submitted = rate / 50 + phase;
                let output = submitted - (rate * 7 / 1_000 + 1);
                let mut queue = queue_with_submitted_content(
                    "phase-old",
                    submitted as usize,
                    output,
                    1_000_000,
                );
                let software = rate * 300 / 1_000 + 7;
                queue
                    .enqueue_for_key(
                        "phase-old",
                        vec![0; software as usize * 2],
                        software as usize,
                        2,
                        software,
                    )
                    .unwrap();
                queue
                    .prepare_replacement("phase-tail", "phase-old", 120, rate as u32, 2)
                    .unwrap();
                let retained = rate * 120 / 1_000 - (submitted - output);
                assert_eq!(queue.queued_frames(), retained);
                queue
                    .fill(&mut vec![0; retained as usize * 2], retained as usize, 2, 0)
                    .unwrap();
                let target = submitted + retained;
                assert_eq!(queue.submitted_frames, target);
                queue.update_output_progress(target - 1, 1_119_999);
                assert!(!queue.replacement_status("phase-tail").unwrap().done,
                    "rate={rate} phase={phase}: one real sample remains even if its wire millisecond is unchanged");
                queue.update_output_progress(target, 1_120_000);
                let settled = queue.replacement_status("phase-tail").unwrap();
                assert!(
                    settled.done,
                    "rate={rate} phase={phase}: no nonexistent sample may be required"
                );
                assert_eq!(
                    settled.finished_output_estimated_ms,
                    Some(target * 1_000 / rate)
                );
            }
        }
    }

    #[test]
    fn replacement_early_handoff_uses_the_exact_old_content_boundary() {
        let mut queue = queue_with_submitted_content("handoff-old", 8, 3, 1_000_000);
        queue
            .enqueue_for_key("handoff-old", vec![0; 24_000], 12_000, 2, 12_000)
            .unwrap();
        queue
            .prepare_replacement("handoff-tail", "handoff-old", 120, 48_000, 2)
            .unwrap();
        queue.fill(&mut vec![0; 34], 17, 2, 0).unwrap();
        queue.update_output_progress(7, 1_001_000);
        queue
            .bind_replacement("handoff-tail", "handoff-new")
            .unwrap();
        queue
            .enqueue_for_key("handoff-new", vec![0; 1_000], 500, 2, 12_000)
            .unwrap();
        let retained = queue.queued_frames_for_key("handoff-old", 2);
        assert_eq!(retained, 1_440);
        let target = queue.submitted_frames + retained;
        assert_eq!(target, 1_465);
        queue
            .fill(
                &mut vec![0; (retained as usize + 500) * 2],
                retained as usize + 500,
                2,
                0,
            )
            .unwrap();
        assert_eq!((target - 1) * 1_000 / 48_000, target * 1_000 / 48_000);
        queue.update_output_progress(target - 1, 1_029_999);
        assert!(!queue.replacement_status("handoff-tail").unwrap().done);
        queue.update_output_progress(target, 1_030_000);
        let settled = queue.replacement_status("handoff-tail").unwrap();
        assert!(settled.done);
        assert_eq!(settled.reason.as_deref(), Some("early_handoff"));
        assert_eq!(settled.finished_output_estimated_ms, Some(30));
        assert_eq!(
            queue.submitted_frames - queue.output_frames,
            500,
            "the successor's pending endpoint content must remain untouched"
        );
    }

    #[test]
    fn replacement_prepare_uses_queue_frames_committed_after_an_earlier_snapshot() {
        let mut queue = queue_with_submitted_content("racing-old", 30, 10, 1_000_000);
        queue
            .enqueue_for_key("racing-old", vec![0; 400], 200, 2, 500)
            .unwrap();
        let earlier_buffered_ms =
            queue.submitted_frames - queue.output_frames + queue.queued_frames;
        assert_eq!(earlier_buffered_ms, 220);
        // The renderer makes progress after a caller could have read its old
        // cached snapshot. Preparing now can use only this queue's current frames.
        queue.fill(&mut vec![0; 34], 17, 2, 0).unwrap();
        queue.update_output_progress(20, 1_017_000);
        queue
            .prepare_replacement("racing-tail", "racing-old", 120, 1_000, 2)
            .unwrap();
        assert_eq!(queue.queued_frames(), 93);
        queue.fill(&mut vec![0; 186], 93, 2, 0).unwrap();
        assert_eq!(queue.submitted_frames, 140);
        queue.update_output_progress(139, 1_119_000);
        assert!(!queue.replacement_status("racing-tail").unwrap().done);
        queue.update_output_progress(140, 1_120_000);
        assert!(queue.replacement_status("racing-tail").unwrap().done);
    }

    #[test]
    fn replacement_short_barge_tail_fades_without_a_successor_and_waits_for_device_progress() {
        let format = format(1_000, 1, SampleEncoding::PcmSigned16);
        let mut queue = Pcm16RenderQueue::default();
        queue
            .enqueue_for_key(
                "barge-old",
                10_000_i16.to_le_bytes().repeat(200),
                200,
                2,
                500,
            )
            .unwrap();
        let prepared = queue
            .prepare_replacement("barge-tail", "barge-old", 120, 1_000, 2)
            .unwrap();
        assert!(!prepared.done);
        assert_eq!(prepared.successor_playback_key, None);
        assert_eq!(queue.queued_frames_for_key("barge-old", 2), 120);
        assert!(queue
            .enqueue_for_key("barge-old", vec![0; 2], 1, 2, 500)
            .is_err());
        // Drive this envelope by sample progress, independent of scheduler pauses.
        queue.replacement.as_mut().unwrap().started_at =
            Instant::now() + std::time::Duration::from_secs(60);
        let mut output = vec![0_u8; 130 * 2];
        queue
            .fill_for_device(&mut output, 130, format, 1_010_000)
            .unwrap();
        let samples: Vec<i16> = output
            .chunks_exact(2)
            .map(|chunk| i16::from_le_bytes([chunk[0], chunk[1]]))
            .collect();
        assert_eq!(samples[0], 10_000);
        assert!((2_900..=3_100).contains(&samples[72]));
        assert!(samples[119] > 0 && samples[119] < 100);
        assert!(samples[..120].windows(2).all(|pair| pair[0] >= pair[1]));
        assert!(samples[120..].iter().all(|sample| *sample == 0));
        queue.update_output_progress(119, 1_119_000);
        assert!(!queue.replacement_status("barge-tail").unwrap().done);
        queue.update_output_progress(120, 1_120_000);
        let settled = queue.replacement_status("barge-tail").unwrap();
        assert!(settled.done);
        assert_eq!(settled.finished_device_time_us, Some(1_120_000));
        assert_eq!(settled.attenuated_range_ms, [0, 120]);
    }

    #[test]
    fn replacement_short_budget_cannot_claim_a_larger_existing_endpoint_tail_stopped() {
        let mut queue = queue_with_submitted_content("barge-buffered", 200, 0, 1_000_000);
        queue
            .enqueue_for_key(
                "barge-buffered",
                10_000_i16.to_le_bytes().repeat(200),
                200,
                2,
                500,
            )
            .unwrap();
        let prepared = queue
            .prepare_replacement("buffered-tail", "barge-buffered", 120, 1_000, 2)
            .unwrap();
        assert!(!prepared.done);
        assert_eq!(queue.queued_frames_for_key("barge-buffered", 2), 0);
        queue.update_output_progress(120, 1_120_000);
        assert!(!queue.replacement_status("buffered-tail").unwrap().done);
        queue.update_output_progress(200, 1_200_000);
        let settled = queue.replacement_status("buffered-tail").unwrap();
        assert!(settled.done);
        assert_eq!(settled.finished_device_time_us, Some(1_200_000));
        assert!(!settled
            .events_device_time_us
            .contains_key("first_attenuated_audio"));
    }

    #[test]
    fn replacement_queue_closes_old_key_fades_early_tail_and_fades_in_successor() {
        let format = format(1_000, 1, SampleEncoding::PcmSigned16);
        let mut queue = queue_with_submitted_content("speech-old", 100, 100, 1_000_000);
        queue
            .enqueue_for_key(
                "speech-old",
                10_000_i16.to_le_bytes().repeat(100),
                100,
                2,
                500,
            )
            .unwrap();
        let prepared = queue
            .prepare_replacement("replacement-1", "speech-old", 500, 1_000, 2)
            .unwrap();
        assert_eq!(prepared.old_playback_key, "speech-old");
        assert!(!prepared.done);
        assert_eq!(queue.queued_frames_for_key("speech-old", 2), 100);
        assert!(queue
            .enqueue_for_key("speech-old", vec![0; 2], 1, 2, 500)
            .is_err());
        assert!(queue
            .bind_replacement("replacement-1", "speech-new")
            .unwrap());
        queue
            .enqueue_for_key(
                "speech-new",
                10_000_i16.to_le_bytes().repeat(60),
                60,
                2,
                500,
            )
            .unwrap();

        let mut output = vec![0_u8; 35 * 2];
        queue
            .fill_for_device(&mut output, 35, format, 1_002_000)
            .unwrap();
        let samples: Vec<i16> = output
            .chunks_exact(2)
            .map(|chunk| i16::from_le_bytes([chunk[0], chunk[1]]))
            .collect();
        assert!(samples[0] > 9_000);
        assert!(samples[29] < 1_000);
        assert_eq!(samples[30], 0);
        assert!(samples[34] > 0 && samples[34] < 2_000);
        assert_eq!(queue.queued_frames_for_key("speech-old", 2), 0);

        queue.update_output_progress(135, 1_035_000);
        let result = queue.replacement_status("replacement-1").unwrap();
        assert!(result.done);
        assert_eq!(result.reason.as_deref(), Some("early_handoff"));
        assert_eq!(result.finished_device_time_us, Some(1_035_000));
        assert_eq!(result.attenuated_range_ms, [100, 130]);
        assert_eq!(result.finished_output_estimated_ms, Some(130));
        assert!(result
            .events_device_time_us
            .contains_key("first_attenuated_audio"));
        assert!(result
            .events_device_time_us
            .contains_key("new_audio_first_output"));
    }

    #[test]
    fn aborting_replacement_discards_only_old_tail_and_keeps_successor_queue() {
        let mut queue = queue_with_submitted_content("speech-old", 100, 100, 1_000);
        queue
            .enqueue_for_key("speech-old", vec![1; 200], 100, 2, 300)
            .unwrap();
        queue
            .prepare_replacement("replacement-2", "speech-old", 400, 1_000, 2)
            .unwrap();
        queue
            .bind_replacement("replacement-2", "speech-new")
            .unwrap();
        queue
            .enqueue_for_key("speech-new", vec![2; 40], 20, 2, 300)
            .unwrap();
        queue.fill(&mut vec![0; 20], 10, 2, 0).unwrap();
        queue.update_output_progress(110, 1_020);
        let result = queue
            .abort_replacement("replacement-2", "stopped", 2)
            .unwrap()
            .unwrap();
        assert_eq!(result.finished_output_estimated_ms, Some(110));
        assert!(result.done);
        assert_eq!(result.reason.as_deref(), Some("stopped"));
        assert_eq!(queue.queued_frames_for_key("speech-old", 2), 0);
        assert_eq!(queue.queued_frames_for_key("speech-new", 2), 20);
    }

    #[test]
    fn retrying_the_same_replacement_id_returns_the_existing_ticket_without_mutation() {
        let mut queue = queue_with_submitted_content("speech-old", 20, 0, 10_100);
        queue
            .enqueue_for_key("speech-old", vec![1; 200], 100, 2, 500)
            .unwrap();
        let first = queue
            .prepare_replacement("replacement-repeat", "speech-old", 300, 1_000, 2)
            .unwrap();
        let queued_after_first = queue.queued_frames_for_key("speech-old", 2);
        queue.update_output_progress(0, 10_200);
        let repeated = queue
            .prepare_replacement("replacement-repeat", "speech-old", 300, 1_000, 2)
            .unwrap();
        assert_eq!(repeated, first);
        assert_eq!(
            queue.queued_frames_for_key("speech-old", 2),
            queued_after_first
        );
        assert!(queue
            .enqueue_for_key("speech-old", vec![2; 2], 1, 2, 500)
            .is_err());
    }

    #[test]
    fn completed_replacement_accepts_only_an_idempotent_successor_binding() {
        let mut queue = Pcm16RenderQueue::default();
        let progress = queue
            .prepare_replacement("replacement-completed", "speech-old", 300, 1_000, 2)
            .unwrap();
        assert!(progress.done);
        assert!(queue
            .bind_replacement("replacement-completed", "speech-new")
            .unwrap());
        assert!(queue
            .bind_replacement("replacement-completed", "speech-new")
            .unwrap());
        assert!(!queue
            .bind_replacement("replacement-completed", "speech-other")
            .unwrap());
        queue
            .enqueue_for_key("speech-new", vec![2; 40], 20, 2, 500)
            .unwrap();
        assert_eq!(queue.queued_frames_for_key("speech-new", 2), 20);
    }

    #[test]
    fn long_resampling_has_exact_integer_frame_counts_across_chunk_boundaries() {
        let samples: Vec<i16> = (0..725_916).map(|index| (index % 32_767) as i16).collect();
        for rate in [44_100, 48_000] {
            let output = format(rate, 1, SampleEncoding::PcmSigned16);
            let mut reference = Pcm16RenderConverter::new(output).unwrap();
            let mut expected = Vec::new();
            for chunk in samples.chunks(64_000) {
                expected.extend(reference.convert_chunk(32_000, chunk).unwrap());
            }
            expected.extend(reference.finish().unwrap());
            assert_eq!(
                expected.len() / 2,
                (samples.len() as u64 * u64::from(rate)).div_ceil(32_000) as usize
            );
            assert!(reference.finish().unwrap().is_empty());
            let mut split = Pcm16RenderConverter::new(output).unwrap();
            let mut actual = Vec::new();
            for segment in [&samples[..99_939], &samples[99_939..]] {
                for chunk in segment.chunks(577) {
                    actual.extend(split.convert_chunk(32_000, chunk).unwrap());
                }
            }
            actual.extend(split.finish().unwrap());
            assert_eq!(actual, expected);
        }
    }

    #[test]
    fn natural_finish_enqueues_tail_once_and_closes_only_its_playback_key() {
        let mut converter =
            KeyedRenderConverter::new(format(48_000, 1, SampleEncoding::PcmSigned16)).unwrap();
        let mut queue = Pcm16RenderQueue::default();
        let audio = converter
            .convert_chunk("speech-a", 32_000, &vec![16_000; 650])
            .unwrap();
        let initial_frames = audio.len() / 2;
        queue
            .enqueue_for_key("speech-a", audio, initial_frames, 2, 96_000)
            .unwrap();
        assert_eq!(initial_frames, 974);
        assert_eq!(converter.finish_for_key("speech-a", &mut queue).unwrap(), 1);
        assert_eq!(queue.accepted_frames(), 975);
        assert_eq!(converter.finish_for_key("speech-a", &mut queue).unwrap(), 0);
        assert_eq!(queue.accepted_frames(), 975);
        assert!(queue
            .enqueue_for_key("speech-a", vec![0; 2], 1, 2, 96_000)
            .is_err());
        let mut rendered = vec![0; 975 * 2];
        assert_eq!(queue.fill(&mut rendered, 975, 2, 0).unwrap(), 975);
        assert!(rendered
            .chunks_exact(2)
            .all(|sample| sample == 16_000_i16.to_le_bytes()));
        assert!(converter.finish_for_key("unknown-key", &mut queue).is_err());
    }

    #[test]
    fn abandoned_key_drops_interpolation_tail_before_successor_audio() {
        let mut converter =
            KeyedRenderConverter::new(format(48_000, 1, SampleEncoding::PcmSigned16)).unwrap();
        let mut queue = Pcm16RenderQueue::default();
        assert_eq!(
            converter
                .convert_chunk("cancelled", 32_000, &[16_000])
                .unwrap()
                .len(),
            2
        );
        queue.remember_closed_key("cancelled");
        assert_eq!(
            converter.finish_for_key("cancelled", &mut queue).unwrap(),
            0
        );
        let successor = converter
            .convert_chunk("successor", 32_000, &[-16_000])
            .unwrap();
        assert_eq!(successor, (-16_000_i16).to_le_bytes());
        queue
            .enqueue_for_key("successor", successor, 1, 2, 96_000)
            .unwrap();
        assert_eq!(
            converter.finish_for_key("successor", &mut queue).unwrap(),
            1
        );
        let mut rendered = vec![0; 4];
        queue.fill(&mut rendered, 2, 2, 0).unwrap();
        assert_eq!(rendered, (-16_000_i16).to_le_bytes().repeat(2));
    }

    #[test]
    fn converter_rejects_unbounded_or_malformed_audio() {
        assert!(
            convert_pcm16_mono(&[], 16_000, format(48_000, 2, SampleEncoding::PcmSigned16))
                .is_err()
        );
        assert!(convert_pcm16_mono(
            &vec![0; 16_000 * 3],
            16_000,
            format(48_000, 2, SampleEncoding::PcmSigned16)
        )
        .is_err());
        assert!(convert_pcm16_mono(
            &vec![0; 320],
            22_050,
            format(48_000, 2, SampleEncoding::PcmSigned16)
        )
        .is_err());
    }
}
