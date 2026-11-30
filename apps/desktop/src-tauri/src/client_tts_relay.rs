//! Client direct TTS（客户端直放语音合成）：服务端临时授权，PCM 只进入客户端原生播放器。
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    future::Future,
    pin::Pin,
    sync::{atomic::{AtomicU64, AtomicUsize, Ordering}, Arc, Mutex},
    time::{Duration, Instant},
};
use tokio::sync::{mpsc, oneshot, OwnedSemaphorePermit, Semaphore};
use voice_desktop_common::{
    client_tts::{
        ClientTtsEvent, ClientTtsPcmFramer, MiniMaxTtsAuthorization, MiniMaxTtsCancellation,
        MiniMaxTtsCredential, MiniMaxTtsHandle, MiniMaxTtsRequest,
    },
    device_protocol::{
        ClientTtsAuthorizationMetadata, ClientTtsPlaybackProgress, MEDIA_PROTOCOL_VERSION,
    },
};

use crate::MediaWriteCommand;

pub(super) const MAX_ACTIVE_REQUESTS: usize = 2; // 当前输出块与一个句窗预取块；生成许可仍只有一个。
const MAX_BUFFERED_AUDIO_BYTES: usize = 64 * 1024 * 1024; // 既有供应商缓存预算，设备储备仍为400ms。
pub(super) const MAX_SEEN_REQUESTS: usize = 4096; // MAX_SEEN_REQUESTS（单媒体租约去重的请求编号上限）。
const MIN_AUDIO_OUTPUT_MS: u64 = 80; // MIN_AUDIO_OUTPUT_MS（有效音频输出的最短设备确认时长）。
const OUTPUT_PROGRESS_INTERVAL: Duration = Duration::from_millis(100); // OUTPUT_PROGRESS_INTERVAL（实际输出进度回执间隔）。
const OUTPUT_STALL_TIMEOUT: Duration = Duration::from_secs(6); // OUTPUT_STALL_TIMEOUT（端点无输出进度的等待上限）。
const OUTPUT_BUFFER_MS: u64 = 400; // OUTPUT_BUFFER_MS（客户端直放储备上限，为 500 毫秒回声参考延迟上限留余量）。
const MAX_ALIGNMENT_BYTES: usize = 2048; // MAX_ALIGNMENT_BYTES（单条对齐数据的字节上限）。

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MediaIdentity {
    pub device_id: String,           // device_id（已配对客户端设备编号）。
    pub core_session_id: String,     // core_session_id（共享主机权威核心运行编号）。
    pub connection_generation: u64,  // connection_generation（SSH 设备连接代次）。
    pub executor_generation: u64,    // executor_generation（设备工作进程代次）。
    pub interaction_generation: u64, // interaction_generation（主机授予的语音占用代次）。
    pub stream_id: String,           // stream_id（当前 SSH 连续音频流编号）。
}

#[derive(Clone)]
pub struct ParsedRequest {
    pub authorization_id: String, // authorization_id（服务端签发的临时授权编号）。
    pub playback_key: String,     // playback_key（固定播放事务编号）。
    pub request_id: String,       // request_id（播放事务内单个文本分段编号）。
    pub segment_index: u64,       // segment_index（播放事务内从零递增的文本分段序号）。
    pub playback_start_sample: u64, // playback_start_sample（本段应接续的播放事务累计采样位置）。
    pub request: MiniMaxTtsRequest, // request（不含接口密钥的 MiniMax 合成参数）。
}

pub struct ParsedCancel {
    pub authorization_id: String, // authorization_id（被撤销或取消操作关联的授权编号）。
    pub playback_key: String,     // playback_key（固定播放事务编号）。
    pub request_id: String,       // request_id（需停止的分段请求编号）。
    pub segment_index: u64,       // segment_index（需停止的分段序号）。
    pub reason: String,           // reason（区分普通打断过渡与权限撤销/强制停止）。
}

impl ParsedCancel {
    pub fn preserves_replacement(&self) -> bool {
        matches!(self.reason.as_str(), "interrupt" | "replace")
    }
}

pub struct ParsedFinish {
    pub authorization_id: String,
    pub playback_key: String,
    pub segment_count: u64,
    pub end_sample: u64,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct PlaybackSequence {
    next_segment_index: u64, // next_segment_index（设备接纳的下一个分段序号）。
    next_sample: u64,        // next_sample（设备接纳的下一个播放事务累计采样位置）。
    active: bool,            // active（当前是否已有该播放键的音频生产者）。
    terminal: bool,          // terminal（当前播放键是否已取消、失败或撤销）。
    input_finished: bool,    // 整轮文本入口已经自然封口。
    sample_rate: u32,
}

struct AuthorizationEntry {
    grant: MiniMaxTtsAuthorization, // grant（带过期时间和清零密钥的临时授权）。
    playback: Arc<Mutex<PlaybackSequence>>, // playback（防止同键重复生产的序号台账）。
    request_ids: HashSet<String>,   // request_ids（此授权已处理的分段请求编号）。
    output_tail: Option<oneshot::Receiver<()>>, // 按提交顺序交接PCM入队所有权。
    audio_budget: Arc<Semaphore>, // 当前块和预取块共享有界生成缓存。
}

/// ClientTtsAuthorizationStore（客户端临时授权台账）：关闭连接或接管时必须调用 clear。
pub struct ClientTtsAuthorizationStore {
    by_id: HashMap<String, AuthorizationEntry>, // by_id（授权编号到临时密钥及播放台账）。
    max_seen_requests: usize,                   // max_seen_requests（请求去重记录上限）。
    pending_outputs: Arc<AtomicUsize>, // 只计尚未实际输出的块，不计已完成的任务回收。
}

impl Default for ClientTtsAuthorizationStore {
    fn default() -> Self {
        Self {
            by_id: HashMap::new(),
            max_seen_requests: MAX_SEEN_REQUESTS,
            pending_outputs: Arc::new(AtomicUsize::new(0)),
        }
    }
}

impl ClientTtsAuthorizationStore {
    fn finish_input(&mut self, request: &ParsedFinish) -> Result<(Arc<Mutex<PlaybackSequence>>, Option<oneshot::Receiver<()>>), String> {
        let entry = self.by_id.get_mut(&request.authorization_id).ok_or("客户端整轮结束没有有效授权。")?;
        let mut sequence = entry.playback.lock().map_err(|_| "客户端播放台账不可用。")?;
        if entry.grant.playback_key != request.playback_key || sequence.terminal || sequence.active
            || sequence.input_finished || sequence.next_segment_index != request.segment_count
            || sequence.next_sample != request.end_sample || request.end_sample == 0 {
            return Err("客户端整轮结束与已确认生成边界不一致。".into());
        }
        sequence.input_finished = true;
        Ok((entry.playback.clone(), entry.output_tail.take()))
    }
    pub fn new(max_seen_requests: usize) -> Result<Self, String> {
        if !(1..=MAX_SEEN_REQUESTS).contains(&max_seen_requests) {
            return Err("客户端直放请求去重上限无效。".into());
        }
        Ok(Self {
            by_id: HashMap::new(),
            max_seen_requests,
            pending_outputs: Arc::new(AtomicUsize::new(0)),
        })
    }

    pub fn authorize(&mut self, grant: MiniMaxTtsAuthorization) -> Result<(), String> {
        if self.by_id.contains_key(&grant.authorization_id)
            || self
                .by_id
                .values()
                .any(|entry| entry.grant.playback_key == grant.playback_key)
        {
            return Err("客户端拒绝重复授权编号或重复绑定播放事务。".into());
        }
        let authorization_id = grant.authorization_id.clone();
        self.by_id.insert(
            authorization_id,
            AuthorizationEntry {
                grant,
                playback: Arc::new(Mutex::new(PlaybackSequence {
                    next_segment_index: 0,
                    next_sample: 0,
                    active: false,
                    terminal: false,
                    input_finished: false,
                    sample_rate: 0,
                })),
                request_ids: HashSet::new(),
                output_tail: None,
                audio_budget: Arc::new(Semaphore::new(MAX_BUFFERED_AUDIO_BYTES)),
            },
        );
        Ok(())
    }

    /// revoke（撤销授权）：drop 受 Zeroizing 管理的密钥；调用方还须按返回键取消正在执行的请求。
    pub fn revoke(
        &mut self,
        authorization_id: &str,
        playback_key: &str,
    ) -> Result<Option<String>, String> {
        let Some(entry) = self.by_id.get(authorization_id) else {
            return Ok(None);
        };
        if entry.grant.playback_key != playback_key {
            return Err("临时授权撤销消息的播放事务编号不匹配。".into());
        }
        let playback_key = entry.grant.playback_key.clone();
        if let Ok(mut playback) = entry.playback.lock() {
            playback.terminal = true;
        }
        self.by_id.remove(authorization_id);
        Ok(Some(playback_key))
    }

    /// clear（清除全部授权）：断线和新客户端接管的清理入口。
    pub fn clear(&mut self) {
        for entry in self.by_id.values() {
            if let Ok(mut playback) = entry.playback.lock() {
                playback.terminal = true;
            }
        }
        self.by_id.clear();
    }

    pub fn cancel_key(&mut self, playback_key: &str) {
        for entry in self.by_id.values().filter(|entry| entry.grant.playback_key == playback_key) {
            if let Ok(mut sequence) = entry.playback.lock() { sequence.terminal = true; sequence.active = false; }
        }
    }

    fn begin_request(
        &mut self,
        request: &ParsedRequest,
    ) -> Result<(MiniMaxTtsCredential, RequestPermit), String> {
        if self.pending_outputs() >= MAX_ACTIVE_REQUESTS {
            return Err("客户端当前块和预取块已占满。".into());
        }
        if self
            .by_id
            .values()
            .map(|entry| entry.request_ids.len())
            .sum::<usize>()
            >= self.max_seen_requests
        {
            return Err("客户端直放请求去重台账已满。".into());
        }
        if self
            .by_id
            .get(&request.authorization_id)
            .is_some_and(|entry| entry.grant.is_expired())
        {
            self.by_id.remove(&request.authorization_id);
            return Err("客户端 MiniMax 临时授权已过期。".into());
        }
        let entry = self
            .by_id
            .get_mut(&request.authorization_id)
            .ok_or("客户端没有服务端授权的 MiniMax 临时凭据。")?;
        if entry.grant.playback_key != request.playback_key {
            return Err("客户端合成请求与临时授权的固定播放事务不匹配。".into());
        }
        if !entry.request_ids.insert(request.request_id.clone()) {
            return Err("客户端合成分段请求编号重复，未创建第二个音频生产者。".into());
        }
        let mut sequence = entry
            .playback
            .lock()
            .map_err(|_| "客户端播放事务台账不可用。")?;
        if sequence.terminal || sequence.input_finished
            || sequence.active
            || sequence.next_segment_index != request.segment_index
            || sequence.next_sample != request.playback_start_sample
            || sequence.sample_rate != 0 && sequence.sample_rate != request.request.sample_rate
        {
            entry.request_ids.remove(&request.request_id);
            return Err("客户端拒绝旧播放代次、重复生产或非连续分段。".into());
        }
        sequence.active = true;
        sequence.sample_rate = request.request.sample_rate;
        let (release, successor) = oneshot::channel();
        let output_order = OutputOrder { predecessor: entry.output_tail.take(), release: Some(release) };
        entry.output_tail = Some(successor);
        self.pending_outputs.fetch_add(1, Ordering::AcqRel);
        let permit = RequestPermit {
            playback: entry.playback.clone(),
            request_id: request.request_id.clone(),
            segment_index: request.segment_index,
            start_sample: request.playback_start_sample,
            settled: false,
            output_order: Some(output_order),
            audio_budget: entry.audio_budget.clone(),
            output_slot: Some(OutputSlot(self.pending_outputs.clone())),
        };
        drop(sequence);
        let credential = entry
            .grant
            .credential_for_request(&request.authorization_id, &request.playback_key)?;
        Ok((credential, permit))
    }

    pub fn pending_outputs(&self) -> usize { self.pending_outputs.load(Ordering::Acquire) }
}

impl Drop for ClientTtsAuthorizationStore {
    fn drop(&mut self) {
        self.clear();
    }
}

struct RequestPermit {
    playback: Arc<Mutex<PlaybackSequence>>, // playback（该键唯一的生产顺序状态）。
    request_id: String,                     // request_id（此生产者的唯一分段编号）。
    segment_index: u64,                     // segment_index（此生产者持有的分段顺序）。
    start_sample: u64,                      // start_sample（此生产者持有的累计采样起点）。
    settled: bool,                          // settled（生成完成或终止状态已记账）。
    output_order: Option<OutputOrder>,
    audio_budget: Arc<Semaphore>,
    output_slot: Option<OutputSlot>,
}

struct OutputSlot(Arc<AtomicUsize>);
impl Drop for OutputSlot {
    fn drop(&mut self) { self.0.fetch_sub(1, Ordering::AcqRel); }
}

struct OutputOrder {
    predecessor: Option<oneshot::Receiver<()>>,
    release: Option<oneshot::Sender<()>>,
}

impl OutputOrder {
    fn release(&mut self) {
        if let Some(release) = self.release.take() { let _ = release.send(()); }
    }
}

impl RequestPermit {
    fn complete(mut self, sample_count: u64) -> Result<u64, String> {
        if sample_count == 0 {
            self.fail();
            return Err("客户端合成没有产生可播放的非空 PCM。".into());
        }
        let end_sample = self
            .start_sample
            .checked_add(sample_count)
            .ok_or("客户端播放事务采样位置溢出。")?;
        let playback_state = self.playback.clone();
        let mut playback = playback_state
            .lock()
            .map_err(|_| "客户端播放事务台账不可用。")?;
        if !playback.active
            || playback.terminal
            || playback.next_segment_index != self.segment_index
            || playback.next_sample != self.start_sample
        {
            return Err("客户端播放事务在输出期间已被撤销或替换。".into());
        }
        playback.next_segment_index = playback.next_segment_index.saturating_add(1);
        playback.next_sample = end_sample;
        playback.active = false;
        self.settled = true;
        Ok(end_sample)
    }

    fn fail(&mut self) {
        let playback_state = self.playback.clone();
        if let Ok(mut playback) = playback_state.lock() {
            playback.active = false;
            playback.terminal = true;
        }
        self.settled = true;
    }
}

impl Drop for RequestPermit {
    fn drop(&mut self) {
        if !self.settled {
            self.fail();
        }
    }
}

pub type PlaybackFuture<T> = Pin<Box<dyn Future<Output = Result<T, String>> + Send + 'static>>; // PlaybackFuture（可跨线程的播放器回调 Future）。

pub type EnqueuePcmCallback = Arc<dyn Fn(String, u32, Vec<u8>) -> PlaybackFuture<()> + Send + Sync>; // EnqueuePcmCallback（按播放键提交本地 PCM 的受管回调）。
pub type PlaybackProgressCallback =
    Arc<dyn Fn(String, u32) -> PlaybackFuture<ClientTtsPlaybackProgress> + Send + Sync>; // PlaybackProgressCallback（读取按键设备输出时钟快照的回调）。
pub type StopPlaybackCallback =
    Arc<dyn Fn(String, bool) -> PlaybackFuture<ClientTtsPlaybackProgress> + Send + Sync>; // 第二参数仅允许已受理的替换尾音自然结算；权限撤销/硬停为 false。
pub type FinishPlaybackCallback = Arc<dyn Fn(String) -> PlaybackFuture<()> + Send + Sync>;
pub type BeginPlaybackCallback =
    Arc<dyn Fn(String, u32, MiniMaxTtsCancellation) -> PlaybackFuture<()> + Send + Sync>; // BeginPlaybackCallback（登记当前分段的播放键、采样率和取消信号）。

/// DirectPlaybackCallbacks（客户端原生播放器回调）：PCM 不离开客户端进程。
#[derive(Clone)]
pub struct DirectPlaybackCallbacks {
    pub begin: BeginPlaybackCallback, // begin（在首批音频前登记当前直放分段）。
    pub enqueue_pcm: EnqueuePcmCallback, // enqueue_pcm（按固定播放事务加入既有原生播放器）。
    pub progress: PlaybackProgressCallback, // progress（读取该播放键在设备时钟上的实际输出进度）。
    pub stop_and_snapshot: StopPlaybackCallback, // stop_and_snapshot（按键停止并读取真实设备结果）。
    pub finish: FinishPlaybackCallback, // 自然末尾结清重采样器；取消不经过此入口。
}

pub fn parse_authorization(
    value: &mut Value,
    identity: &MediaIdentity,
) -> Result<MiniMaxTtsAuthorization, String> {
    let keys = [
        "type",
        "protocol_version",
        "device_id",
        "core_session_id",
        "connection_generation",
        "executor_generation",
        "interaction_generation",
        "stream_id",
        "authorization_id",
        "playback_key",
        "provider",
        "ttl_ms",
        "credential",
        "fields",
    ];
    validate_envelope(value, "media.tts.authorize", identity, &keys)?;
    let credential = match value
        .as_object_mut()
        .and_then(|object| object.get_mut("credential"))
    {
        Some(slot) => match std::mem::replace(slot, Value::Null) {
            Value::String(secret) => secret,
            _ => return Err("服务端 MiniMax 临时凭据字段无效。".into()),
        },
        None => return Err("服务端 MiniMax 授权缺少临时凭据。".into()),
    };
    let metadata = ClientTtsAuthorizationMetadata {
        authorization_id: string_field(value, "authorization_id")?,
        playback_key: string_field(value, "playback_key")?,
        provider: string_field(value, "provider")?,
        ttl_ms: value["ttl_ms"]
            .as_u64()
            .ok_or("客户端合成授权时限字段无效。")?,
    };
    let authorization = MiniMaxTtsAuthorization::new(
        metadata.authorization_id.clone(),
        metadata.playback_key.clone(),
        metadata.ttl_ms,
        credential,
    )?;
    metadata.validate().map_err(str::to_owned)?;
    Ok(authorization)
}

pub fn parse_request(value: &Value, identity: &MediaIdentity) -> Result<ParsedRequest, String> {
    let keys = [
        "type",
        "protocol_version",
        "device_id",
        "core_session_id",
        "connection_generation",
        "executor_generation",
        "interaction_generation",
        "stream_id",
        "authorization_id",
        "playback_key",
        "request_id",
        "segment_index",
        "playback_start_sample",
        "text",
        "model",
        "voice_id",
        "sample_rate",
        "speed",
        "volume",
        "emotion",
        "fields",
    ];
    validate_envelope(value, "media.tts.request", identity, &keys)?;
    let authorization_id = string_field(value, "authorization_id")?;
    let playback_key = string_field(value, "playback_key")?;
    let request_id = string_field(value, "request_id")?;
    validate_id(&authorization_id, "authorization_id")?;
    validate_playback_key(&playback_key)?;
    validate_id(&request_id, "request_id")?;
    let segment_index = safe_integer(value, "segment_index")?;
    let playback_start_sample = safe_integer(value, "playback_start_sample")?;
    let sample_rate = value["sample_rate"]
        .as_u64()
        .and_then(|rate| u32::try_from(rate).ok())
        .ok_or("客户端合成采样率字段无效。")?;
    let speed = value["speed"].as_f64().ok_or("客户端语速字段无效。")?;
    let volume = value["volume"].as_f64().ok_or("客户端音量字段无效。")?;
    let emotion = match &value["emotion"] {
        Value::Null => None,
        Value::String(value) => Some(value.clone()),
        _ => return Err("客户端合成情绪字段无效。".into()),
    };
    Ok(ParsedRequest {
        authorization_id,
        playback_key,
        request_id: request_id.clone(),
        segment_index,
        playback_start_sample,
        request: MiniMaxTtsRequest {
            task_id: request_id,
            text: string_field(value, "text")?,
            model: string_field(value, "model")?,
            voice_id: string_field(value, "voice_id")?,
            sample_rate,
            speed,
            volume,
            emotion,
        },
    })
}

pub fn parse_cancel(value: &Value, identity: &MediaIdentity) -> Result<ParsedCancel, String> {
    let keys = [
        "type",
        "protocol_version",
        "device_id",
        "core_session_id",
        "connection_generation",
        "executor_generation",
        "interaction_generation",
        "stream_id",
        "authorization_id",
        "playback_key",
        "request_id",
        "segment_index",
        "reason",
        "fields",
    ];
    validate_envelope(value, "media.tts.cancel", identity, &keys)?;
    let cancel = ParsedCancel {
        authorization_id: string_field(value, "authorization_id")?,
        playback_key: string_field(value, "playback_key")?,
        request_id: string_field(value, "request_id")?,
        segment_index: safe_integer(value, "segment_index")?,
        reason: string_field(value, "reason")?,
    };
    validate_id(&cancel.authorization_id, "authorization_id")?;
    validate_playback_key(&cancel.playback_key)?;
    validate_id(&cancel.request_id, "request_id")?;
    let reason = &cancel.reason;
    if reason.len() > 64
        || !matches!(
            reason.as_str(),
            "stop" | "replace" | "interrupt" | "authorization_revoked"
        )
    {
        return Err("客户端直放取消原因字段无效。".into());
    }
    Ok(cancel)
}

pub fn parse_revocation(
    value: &Value,
    identity: &MediaIdentity,
) -> Result<(String, String), String> {
    let keys = [
        "type",
        "protocol_version",
        "device_id",
        "core_session_id",
        "connection_generation",
        "executor_generation",
        "interaction_generation",
        "stream_id",
        "authorization_id",
        "playback_key",
        "fields",
    ];
    validate_envelope(value, "media.tts.authorization_revoked", identity, &keys)?;
    let authorization_id = string_field(value, "authorization_id")?;
    let playback_key = string_field(value, "playback_key")?;
    validate_id(&authorization_id, "authorization_id")?;
    validate_playback_key(&playback_key)?;
    Ok((authorization_id, playback_key))
}

pub fn parse_finish(value: &Value, identity: &MediaIdentity) -> Result<ParsedFinish, String> {
    validate_envelope(value, "media.tts.finish", identity, &[
        "type","protocol_version","device_id","core_session_id","connection_generation",
        "executor_generation","interaction_generation","stream_id","authorization_id",
        "playback_key","segment_count","end_sample","fields",
    ])?;
    let authorization_id = string_field(value,"authorization_id")?;
    let playback_key = string_field(value,"playback_key")?;
    validate_id(&authorization_id,"authorization_id")?;
    validate_playback_key(&playback_key)?;
    Ok(ParsedFinish { authorization_id, playback_key, segment_count:safe_integer(value,"segment_count")?,
        end_sample:safe_integer(value,"end_sample")? })
}

pub fn parse_playback_finish(value: &Value, identity: &MediaIdentity) -> Result<(String, u64, u32), String> {
    validate_envelope(value, "media.playback.finish", identity, &[
        "type","protocol_version","device_id","delivery_device_id","core_session_id","connection_generation",
        "executor_generation","interaction_generation","stream_id","playback_key","end_sample","sample_rate","fields",
    ])?;
    if value["delivery_device_id"].as_str() != Some(identity.device_id.as_str()) {
        return Err("播放自然结束的固定设备不匹配。".into());
    }
    let key = string_field(value,"playback_key")?;
    validate_playback_key(&key)?;
    let rate = u32::try_from(safe_integer(value,"sample_rate")?).map_err(|_| "播放自然结束采样率无效。")?;
    if !matches!(rate,16000|24000|32000|48000) { return Err("播放自然结束采样率无效。".into()); }
    Ok((key,safe_integer(value,"end_sample")?,rate))
}

pub fn finish_playback(
    request: ParsedFinish, identity: MediaIdentity, authorizations: &mut ClientTtsAuthorizationStore,
    playback: DirectPlaybackCallbacks, writer: mpsc::Sender<MediaWriteCommand>,
) -> Result<tauri::async_runtime::JoinHandle<()>, String> {
    let (sequence, predecessor) = authorizations.finish_input(&request)?;
    Ok(tauri::async_runtime::spawn(async move {
        let result = async {
            if let Some(predecessor) = predecessor {
                predecessor.await.map_err(|_| "客户端末段音频没有完成有序入队。")?;
            }
            if sequence.lock().map_err(|_| "客户端播放台账不可用。")?.terminal {
                return Err("客户端播放事务已经终止。".to_owned());
            }
            (playback.finish)(request.playback_key.clone()).await?;
            let sample_rate = sequence.lock().map_err(|_| "客户端播放台账不可用。")?.sample_rate;
            let mut deadline = Instant::now() + OUTPUT_STALL_TIMEOUT;
            let mut played = 0;
            loop {
                if sequence.lock().map_err(|_| "客户端播放台账不可用。")?.terminal {
                    return Err("客户端播放事务已经终止。".to_owned());
                }
                // Sample rate is fixed by the first request and retained by the
                // callback ledger. The finish callback does not reset its clock.
                let progress = (playback.progress)(request.playback_key.clone(), sample_rate).await?;
                validate_progress(&progress,&request.playback_key)?;
                if progress.accepted_samples == request.end_sample && progress.played_samples == request.end_sample
                    && progress.buffered_samples == 0 && progress.output_complete { return Ok(progress); }
                if progress.played_samples > played { played=progress.played_samples; deadline=Instant::now()+OUTPUT_STALL_TIMEOUT; }
                if Instant::now() >= deadline { return Err("客户端设备没有在时限内确认完整播放输出。".to_owned()); }
                tokio::time::sleep(OUTPUT_PROGRESS_INTERVAL).await;
            }
        }.await;
        let mut fields = labels(&[("authorization_id","临时授权编号"),("playback_key","播放事务编号"),
            ("success","整轮是否真实输出完成"),("end_sample","整轮生成最终累计采样")]);
        let mut extra = json!({"authorization_id":request.authorization_id,"playback_key":request.playback_key,
            "success":result.is_ok(),"end_sample":request.end_sample});
        match result {
            Ok(progress) => { merge_object(&mut extra,progress_json(&progress)); fields.extend(progress_labels()); }
            Err(error) => {
                if let Ok(mut state)=sequence.lock() { state.terminal=true; state.active=false; }
                extra["error"]=json!(safe_runtime_error(&error));
                fields.insert("error","脱敏输出失败原因");
                if let Ok(progress)=(playback.stop_and_snapshot)(request.playback_key.clone(), true).await {
                    merge_object(&mut extra,progress_json(&progress)); fields.extend(progress_labels());
                }
            }
        }
        let _=send_control(&writer,&identity,"media.tts.finished",extra,fields).await;
    }))
}

pub async fn send_authorization_accepted(
    writer: &mpsc::Sender<MediaWriteCommand>,
    identity: &MediaIdentity,
    authorization_id: &str,
    playback_key: &str,
) -> Result<(), String> {
    send_control(
        writer,
        identity,
        "media.tts.authorization_accepted",
        json!({
            "authorization_id": authorization_id,
            "playback_key": playback_key,
        }),
        labels(&[
            ("authorization_id", "服务端签发的临时授权编号"),
            ("playback_key", "授权固定绑定的播放事务编号"),
        ]),
    )
    .await
}

pub async fn send_start_failure(
    writer: &mpsc::Sender<MediaWriteCommand>,
    identity: &MediaIdentity,
    request: &ParsedRequest,
    error: &str,
) -> Result<(), String> {
    send_request_status(
        writer,
        identity,
        request,
        "media.tts.accepted",
        json!({
            "accepted": false,
            "error": safe_error(error),
        }),
        labels(&[
            ("accepted", "客户端是否接纳此播放分段"),
            ("error", "不含凭据或请求正文的错误摘要"),
        ]),
    )
    .await
}

pub async fn start_request(
    parsed: ParsedRequest,
    identity: MediaIdentity,
    authorizations: &mut ClientTtsAuthorizationStore,
    playback: DirectPlaybackCallbacks,
    writer: mpsc::Sender<MediaWriteCommand>,
    finished: mpsc::UnboundedSender<String>,
) -> Result<(MiniMaxTtsCancellation, tauri::async_runtime::JoinHandle<()>), String> {
    let (credential, permit) = authorizations.begin_request(&parsed)?;
    let mut handle = MiniMaxTtsHandle::start(parsed.request.clone(), credential)?;
    let cancellation = handle.cancellation_handle();
    (playback.begin)(
        parsed.playback_key.clone(),
        parsed.request.sample_rate,
        cancellation.clone(),
    )
    .await?;
    send_request_status(
        &writer,
        &identity,
        &parsed,
        "media.tts.accepted",
        json!({"accepted":true}),
        labels(&[("accepted", "客户端已固定接纳此播放事务分段")]),
    )
    .await?;
    let request_id = parsed.request_id.clone();
    let task = tauri::async_runtime::spawn(async move {
        if let Err(error) = forward_events(&mut handle, &parsed, &identity, &playback, &writer, permit)
            .await
        {
            handle.request_cancel();
            let stop_receipt = (playback.stop_and_snapshot)(parsed.playback_key.clone(), true)
                .await
                .ok()
                .filter(|progress| validate_progress(progress, &parsed.playback_key).is_ok());
            let mut failure = json!({
                "error": safe_runtime_error(&error),
            });
            let mut failure_labels = labels(&[("error", "不含凭据或请求正文的固定失败摘要")]);
            if let Some(progress) = stop_receipt.as_ref() {
                merge_object(&mut failure, progress_json(progress));
                failure_labels.extend(progress_labels());
            }
            let _ = send_request_status(
                &writer,
                &identity,
                &parsed,
                "media.tts.failed",
                failure,
                failure_labels,
            )
            .await;
            // A local error can stop the receipt task before the provider's
            // terminal event. Drain only this error path so a full event queue
            // cannot block cancellation or join indefinitely.
            loop {
                match tokio::time::timeout(Duration::from_secs(3), handle.recv()).await {
                    Ok(Some(ClientTtsEvent::Completed {..} | ClientTtsEvent::Cancelled {..} | ClientTtsEvent::Failed {..}))
                    | Ok(None) => break,
                    Ok(Some(_)) => continue,
                    Err(_) => { handle.abort_after_cancel_timeout().await; break; }
                }
            }
        }
        let _ = handle.join().await;
        let _ = finished.send(request_id);
    });
    Ok((cancellation, task))
}

struct BufferedEvent {
    event: Result<ClientTtsEvent, String>,
    _credit: Option<OwnedSemaphorePermit>,
}

async fn forward_events(
    handle: &mut MiniMaxTtsHandle,
    request: &ParsedRequest,
    identity: &MediaIdentity,
    playback: &DirectPlaybackCallbacks,
    writer: &mpsc::Sender<MediaWriteCommand>,
    mut permit: RequestPermit,
) -> Result<(), String> {
    let mut order = permit.output_order.take().ok_or("客户端播放顺序凭据缺失。")?;
    let slot = permit.output_slot.take().ok_or("客户端输出容量凭据缺失。")?;
    let budget = permit.audio_budget.clone();
    let sequence = permit.playback.clone();
    let generated = Arc::new(AtomicU64::new(0));
    let final_samples = Arc::new(AtomicU64::new(0));
    let cancellation = handle.cancellation_handle();
    let (buffered, events) = mpsc::unbounded_channel();
    // Cloud receipt and PCM output have independent backpressure. This is the
    // existing 64MiB provider spool, shared by the current and prefetched block.
    let generate = async {
        let result = buffer_synthesis(handle, request, identity, writer, permit,
            &generated, &final_samples, budget, &buffered).await;
        if let Err(error) = &result {
            let _ = buffered.send(BufferedEvent { event: Err(error.clone()), _credit: None });
        }
        result
    };
    let output = async {
        let result = play_buffered_events(events, request, identity, playback, writer,
            &mut order, slot, &cancellation, generated.clone(), final_samples.clone(), sequence.clone()).await;
        if result.is_err() { cancellation.request_cancel(); }
        result
    };
    tokio::pin!(generate);
    tokio::pin!(output);
    // A prefetched supplier failure must stop the key immediately, even while
    // its output is waiting for the predecessor's FIFO handoff.
    let result = tokio::select! {
        result = &mut generate => match result {
            Ok(()) => output.await,
            Err(error) => { cancellation.request_cancel(); Err(error) }
        },
        result = &mut output => {
            if result.is_err() { cancellation.request_cancel(); }
            let generation = generate.await;
            result.and(generation)
        }
    };
    if result.is_err() || cancellation.is_cancelled() {
        if let Ok(mut state) = sequence.lock() { state.active = false; state.terminal = true; }
    }
    result
}

async fn buffer_synthesis(
    handle: &mut MiniMaxTtsHandle,
    request: &ParsedRequest,
    identity: &MediaIdentity,
    writer: &mpsc::Sender<MediaWriteCommand>,
    permit: RequestPermit,
    generated: &AtomicU64,
    final_samples: &AtomicU64,
    budget: Arc<Semaphore>,
    events: &mpsc::UnboundedSender<BufferedEvent>,
) -> Result<(), String> {
    let cancellation = handle.cancellation_handle();
    let mut permit = Some(permit);
    loop {
        let mut event = handle.recv().await.ok_or("MiniMax 合成事件流在终态回执前关闭。")?;
        if let ClientTtsEvent::ProviderEvent { alignment, .. } = &mut event {
            if alignment.as_ref().is_some_and(|value| serde_json::to_vec(value)
                .map_or(true, |bytes| bytes.len() > MAX_ALIGNMENT_BYTES)) {
                *alignment = None;
            }
        }
        match &event {
            ClientTtsEvent::Started { task_id } => {
                if task_id != &request.request_id { return Err("MiniMax 合成事件任务编号不匹配。".into()); }
                send_request_status(writer, identity, request, "media.tts.started", Value::Null, labels(&[])).await?;
                continue;
            }
            ClientTtsEvent::Audio { task_id, sample_rate, pcm, .. } => {
                if task_id != &request.request_id || *sample_rate != request.request.sample_rate
                    || pcm.is_empty() || pcm.len() % 2 != 0 || final_samples.load(Ordering::Acquire) != 0
                { return Err("MiniMax PCM 分段编号、采样率或长度无效。".into()); }
                let total = generated.load(Ordering::Acquire).checked_add((pcm.len() / 2) as u64)
                    .ok_or("MiniMax PCM 样本位置溢出。")?;
                generated.store(total, Ordering::Release);
                let credit = loop {
                    if cancellation.is_cancelled() { break None; }
                    match tokio::time::timeout(OUTPUT_PROGRESS_INTERVAL,
                        budget.clone().acquire_many_owned(pcm.len() as u32)).await {
                        Ok(value) => break Some(value.map_err(|_| "客户端生成缓存已经关闭。")?),
                        Err(_) => continue,
                    }
                };
                if credit.is_none() { continue; }
                events.send(BufferedEvent { event: Ok(event), _credit: credit })
                    .map_err(|_| "客户端音频输出已经关闭。")?;
                continue;
            }
            ClientTtsEvent::SegmentFinished { task_id, text_chars, end_sample } => {
                if task_id != &request.request_id || *end_sample != generated.load(Ordering::Acquire)
                    || *end_sample < minimum_samples(request.request.sample_rate)
                    || final_samples.load(Ordering::Acquire) != 0
                { return Err("MiniMax 文本段完成位置与实际 PCM 采样数不一致。".into()); }
                final_samples.store(*end_sample, Ordering::Release);
                // Release only the supplier generation permit. The output
                // order token remains with the single FIFO PCM producer.
                permit.take().ok_or("客户端生成许可已结束。")?.complete(*end_sample)?;
                send_request_status(writer, identity, request, "media.tts.segment_finished", json!({
                    "text_chars":text_chars, "start_sample":request.playback_start_sample,
                    "end_sample":request.playback_start_sample + end_sample,
                }), labels(&[("text_chars","本段文字字符数"),("start_sample","本段累计起始样本"),
                    ("end_sample","本段累计最终生成样本")])).await?;
                continue;
            }
            ClientTtsEvent::Completed { task_id, total_samples } => {
                if task_id != &request.request_id || *total_samples == 0
                    || *total_samples != final_samples.load(Ordering::Acquire)
                { return Err("MiniMax 合成完成回执与分段 PCM 数量不匹配。".into()); }
            }
            ClientTtsEvent::ProviderEvent { task_id, sample_cursor, sentence_start_sample, .. } => {
                if task_id != &request.request_id || *sample_cursor > generated.load(Ordering::Acquire)
                    || sentence_start_sample > sample_cursor {
                    return Err("MiniMax 对齐事件编号或样本位置无效。".into());
                }
            }
            ClientTtsEvent::Failed { task_id, error } => {
                if task_id != &request.request_id { return Err("MiniMax 终态任务编号不匹配。".into()); }
                return Err(error.clone());
            }
            ClientTtsEvent::Cancelled { task_id } => {
                if task_id != &request.request_id { return Err("MiniMax 终态任务编号不匹配。".into()); }
            }
        }
        let terminal = matches!(event, ClientTtsEvent::Completed {..} | ClientTtsEvent::Cancelled {..} | ClientTtsEvent::Failed {..});
        events.send(BufferedEvent { event: Ok(event), _credit: None })
            .map_err(|_| "客户端音频输出已经关闭。")?;
        if terminal { return Ok(()); }
    }
}

async fn play_buffered_events(
    mut events: mpsc::UnboundedReceiver<BufferedEvent>,
    request: &ParsedRequest,
    identity: &MediaIdentity,
    playback: &DirectPlaybackCallbacks,
    writer: &mpsc::Sender<MediaWriteCommand>,
    order: &mut OutputOrder,
    slot: OutputSlot,
    cancellation: &MiniMaxTtsCancellation,
    generated: Arc<AtomicU64>,
    final_samples: Arc<AtomicU64>,
    playback_sequence: Arc<Mutex<PlaybackSequence>>,
) -> Result<(), String> {
    let mut framer = ClientTtsPcmFramer::new(request.request.sample_rate)?;
    let mut output = OutputProgress { playback, writer, identity, request, sequence: 0,
        last_progress: None, generated: generated.clone(), final_samples: final_samples.clone(), playback_sequence };
    if let Some(mut predecessor) = order.predecessor.take() {
        loop {
            if cancellation.is_cancelled() { return output.cancelled().await; }
            output.ensure_active()?;
            match tokio::time::timeout(OUTPUT_PROGRESS_INTERVAL, &mut predecessor).await {
                Ok(result) => { result.map_err(|_| "前一客户端音频段未完成有序交接。")?; break; }
                Err(_) => continue,
            }
        }
    }
    let initial = (playback.progress)(request.playback_key.clone(), request.request.sample_rate).await?;
    validate_progress(&initial, &request.playback_key)?;
    if initial.accepted_samples != request.playback_start_sample {
        return Err("客户端播放器接纳位置与固定播放事务的分段起点不一致。".into());
    }
    let mut pending = initial.accepted_samples - initial.played_samples;
    let mut tick = tokio::time::interval(OUTPUT_PROGRESS_INTERVAL);
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        if cancellation.is_cancelled() { return output.cancelled().await; }
        tokio::select! {
            event = events.recv() => {
                let item = event.ok_or("MiniMax 合成缓存在终态前关闭。")?;
                match item.event? {
                    ClientTtsEvent::Audio { sample_rate, pcm, .. } => {
                        for frame in framer.push(&pcm)? {
                            if !enqueue_frame(&mut output, || cancellation.is_cancelled(), &mut pending,
                                generated.load(Ordering::Acquire), sample_rate, frame.pcm).await? { break; }
                        }
                    }
                    ClientTtsEvent::ProviderEvent { event, sample_cursor, sentence_index, sentence_start_sample, alignment, .. } => {
                        let alignment = alignment.unwrap_or(Value::Null);
                        send_request_status(writer, identity, request, "media.tts.alignment", json!({
                            "event":clip(&event,64), "sample_cursor":request.playback_start_sample + sample_cursor,
                            "generated_samples":generated.load(Ordering::Acquire), "sentence_index":sentence_index,
                            "sentence_start_sample":request.playback_start_sample + sentence_start_sample, "alignment":alignment,
                        }), labels(&[("event","供应商对齐事件"),("sample_cursor","累计采样位置"),
                            ("generated_samples","本段已生成样本"),("sentence_index","句子序号"),
                            ("sentence_start_sample","句子起始样本"),("alignment","字词对齐数据")])).await?;
                    }
                    ClientTtsEvent::Completed { .. } => {
                        // Only the actual supplier EOF closes the PCM framer.
                        if let Some(frame) = framer.finish() {
                            if !enqueue_frame(&mut output, || cancellation.is_cancelled(), &mut pending,
                                generated.load(Ordering::Acquire), frame.sample_rate, frame.pcm).await? {
                                return output.cancelled().await;
                            }
                        }
                        order.release();
                        break;
                    }
                    ClientTtsEvent::Cancelled {..} => return output.cancelled().await,
                    ClientTtsEvent::Failed { error, .. } => return Err(error),
                    _ => return Err("客户端音频缓存包含错误阶段的事件。".into()),
                }
            }
            _ = tick.tick() => {
                if generated.load(Ordering::Acquire) > 0 {
                    let progress = output.report(generated.load(Ordering::Acquire)).await?;
                    pending = progress.accepted_samples - progress.played_samples;
                }
            }
        }
    }
    let total = final_samples.load(Ordering::Acquire);
    let end = request.playback_start_sample.checked_add(total).ok_or("客户端播放样本位置溢出。")?;
    let mut deadline = Instant::now() + OUTPUT_STALL_TIMEOUT;
    let mut played = 0;
    let progress = loop {
        if cancellation.is_cancelled() { return output.cancelled().await; }
        let progress = output.report(total).await?;
        if progress.accepted_samples == end && progress.played_samples == end && progress.output_complete { break progress; }
        if progress.played_samples > played { played = progress.played_samples; deadline = Instant::now() + OUTPUT_STALL_TIMEOUT; }
        if Instant::now() >= deadline { return Err("客户端设备没有在时限内确认完整播放输出。".into()); }
        tokio::time::sleep(OUTPUT_PROGRESS_INTERVAL).await;
    };
    let mut completed = progress_json(&progress);
    drop(slot); // 完成证据发出前释放块容量，不等待异步任务回收。
    completed["total_samples"] = json!(total);
    completed["playback_end_sample"] = json!(end);
    let mut fields = progress_labels();
    fields.insert("total_samples","本段最终生成样本数");
    fields.insert("playback_end_sample","本段实际输出累计终点");
    send_request_status(writer, identity, request, "media.tts.completed", completed, fields).await
}

async fn enqueue_frame(
    output: &mut OutputProgress<'_>,
    is_cancelled: impl Fn() -> bool,
    pending_samples: &mut u64,
    generated_samples: u64,
    sample_rate: u32,
    pcm: Vec<u8>,
) -> Result<bool, String> {
    if pcm.is_empty() || pcm.len() % 2 != 0 {
        return Err("客户端拒绝空或不完整 PCM 帧，不创建静音补帧。".into());
    }
    let samples = (pcm.len() / 2) as u64;
    let limit = u64::from(sample_rate) * OUTPUT_BUFFER_MS / 1_000;
    let mut deadline = Instant::now() + OUTPUT_STALL_TIMEOUT;
    while pending_samples.saturating_add(samples) > limit {
        if is_cancelled() {
            return Ok(false);
        }
        let progress = output.report(generated_samples).await;
        if is_cancelled() {
            return Ok(false);
        }
        let progress = progress?;
        let pending = progress.accepted_samples - progress.played_samples;
        if pending < *pending_samples {
            deadline = Instant::now() + OUTPUT_STALL_TIMEOUT;
        }
        *pending_samples = pending;
        if pending.saturating_add(samples) <= limit {
            break;
        }
        if Instant::now() >= deadline {
            return Err("客户端本轮播放储备未释放。".into());
        }
        tokio::time::sleep(OUTPUT_PROGRESS_INTERVAL).await;
    }
    if is_cancelled() {
        return Ok(false);
    }
    let enqueued =
        (output.playback.enqueue_pcm)(output.request.playback_key.clone(), sample_rate, pcm).await;
    if is_cancelled() {
        return Ok(false);
    }
    enqueued?;
    *pending_samples += samples;
    Ok(true)
}

struct OutputProgress<'a> {
    playback: &'a DirectPlaybackCallbacks, // playback（设备播放器回调）。
    writer: &'a mpsc::Sender<MediaWriteCommand>, // writer（设备媒体回执发送队列）。
    identity: &'a MediaIdentity,           // identity（当前设备媒体租约）。
    request: &'a ParsedRequest,            // request（当前直放分段）。
    sequence: u64,                         // sequence（当前分段单调递增的进度编号）。
    last_progress: Option<ClientTtsPlaybackProgress>, // last_progress（上次发送的设备进度）。
    generated: Arc<AtomicU64>, // 云端已生成而不一定已进入设备的样本。
    final_samples: Arc<AtomicU64>, // 真正生成终界，0表示仍在生成。
    playback_sequence: Arc<Mutex<PlaybackSequence>>, // 同键任一生成/输出失败立即通知所有输出等待者。
}

impl OutputProgress<'_> {
    fn ensure_active(&self) -> Result<(), String> {
        if self.playback_sequence.lock().map_err(|_| "客户端播放事务台账不可用。")?.terminal {
            return Err("客户端播放事务已经终止。".into());
        }
        Ok(())
    }
    async fn cancelled(&self) -> Result<(), String> {
        let progress = (self.playback.stop_and_snapshot)(self.request.playback_key.clone(), true).await?;
        validate_progress(&progress, &self.request.playback_key)?;
        send_request_status(
            self.writer,
            self.identity,
            self.request,
            "media.tts.cancelled",
            progress_json(&progress),
            progress_labels(),
        )
        .await?;
        Ok(())
    }

    async fn report(
        &mut self,
        generated_samples: u64,
    ) -> Result<ClientTtsPlaybackProgress, String> {
        self.ensure_active()?;
        let request = self.request;
        let mut progress =
            (self.playback.progress)(request.playback_key.clone(), request.request.sample_rate)
                .await?;
        validate_progress(&progress, &request.playback_key)?;
        let generated_samples = generated_samples.max(self.generated.load(Ordering::Acquire));
        let max_accepted = request
            .playback_start_sample
            .saturating_add(generated_samples);
        // A successor may already have entered the same device queue. This
        // receipt closes only this request's sample interval, not the key.
        progress.accepted_samples = progress.accepted_samples.min(max_accepted);
        progress.played_samples = progress.played_samples.min(progress.accepted_samples);
        progress.buffered_samples = progress.buffered_samples.min(
            progress.accepted_samples.saturating_sub(progress.played_samples.max(request.playback_start_sample)));
        progress.output_complete = self.final_samples.load(Ordering::Acquire) > 0
            && progress.accepted_samples == max_accepted && progress.played_samples == max_accepted;
        if progress.accepted_samples < request.playback_start_sample
            || self.last_progress.as_ref().is_some_and(|prior| {
                progress.accepted_samples < prior.accepted_samples
                    || progress.played_samples < prior.played_samples
            })
        {
            return Err("客户端设备播放进度跨越了固定键或 PCM 样本单调性边界。".into());
        }
        if self.last_progress.as_ref() != Some(&progress) {
            self.sequence = self.sequence.saturating_add(1);
            let mut extra = progress_json(&progress);
            extra["progress_sequence"] = json!(self.sequence);
            extra["generated_samples"] = json!(generated_samples);
            let mut fields = progress_labels();
            fields.insert("progress_sequence", "当前分段内单调递增的输出进度序号");
            fields.insert("generated_samples", "客户端本段已经生成的 PCM 样本数");
            send_request_status(
                self.writer,
                self.identity,
                request,
                "media.tts.output_progress",
                extra,
                fields,
            )
            .await?;
            self.last_progress = Some(progress.clone());
        }
        Ok(progress)
    }
}

async fn send_request_status(
    writer: &mpsc::Sender<MediaWriteCommand>,
    identity: &MediaIdentity,
    request: &ParsedRequest,
    kind: &str,
    extra: Value,
    extra_labels: BTreeMap<&'static str, &'static str>,
) -> Result<(), String> {
    let mut message = base_message(identity, kind);
    message["authorization_id"] = json!(request.authorization_id);
    message["playback_key"] = json!(request.playback_key);
    message["request_id"] = json!(request.request_id);
    message["segment_index"] = json!(request.segment_index);
    merge_object(&mut message, extra);
    let mut field_labels = base_labels();
    field_labels.extend([
        ("authorization_id", "服务端签发的临时授权编号"),
        ("playback_key", "固定播放事务编号"),
        ("request_id", "单个文本分段请求编号"),
        ("segment_index", "播放事务内从零递增的文本分段序号"),
    ]);
    field_labels.extend(extra_labels);
    write_json(writer, message, field_labels).await
}

async fn send_control(
    writer: &mpsc::Sender<MediaWriteCommand>,
    identity: &MediaIdentity,
    kind: &str,
    extra: Value,
    extra_labels: BTreeMap<&'static str, &'static str>,
) -> Result<(), String> {
    let mut message = base_message(identity, kind);
    merge_object(&mut message, extra);
    let mut field_labels = base_labels();
    field_labels.extend(extra_labels);
    write_json(writer, message, field_labels).await
}

async fn write_json(
    writer: &mpsc::Sender<MediaWriteCommand>,
    message: Value,
    field_labels: BTreeMap<&'static str, &'static str>,
) -> Result<(), String> {
    let _ = field_labels; // Descriptions live in the formal contract, not realtime messages.
    let encoded=super::encode_media_control(message)?;
    writer
        .send(MediaWriteCommand::Control(encoded))
        .await
        .map_err(|_| "SSH 媒体写入队列已关闭，客户端直放回执未能发送。".into())
}

fn base_message(identity: &MediaIdentity, kind: &str) -> Value {
    json!({
        "type":kind,
        "protocol_version":MEDIA_PROTOCOL_VERSION,
        "device_id":identity.device_id,
        "core_session_id":identity.core_session_id,
        "connection_generation":identity.connection_generation,
        "executor_generation":identity.executor_generation,
        "interaction_generation":identity.interaction_generation,
        "stream_id":identity.stream_id,
    })
}

fn base_labels() -> BTreeMap<&'static str, &'static str> {
    BTreeMap::from([
        ("type", "设备媒体控制消息类型"),
        ("protocol_version", "设备媒体协议版本，必须为 5"),
        ("device_id", "固定目标设备编号"),
        ("core_session_id", "权威核心运行编号"),
        ("connection_generation", "SSH 设备连接代次"),
        ("executor_generation", "设备工作进程代次"),
        ("interaction_generation", "主机授予的语音占用代次"),
        ("stream_id", "SSH 连续媒体流编号"),
    ])
}

fn validate_envelope(
    value: &Value,
    expected_type: &str,
    identity: &MediaIdentity,
    expected_keys: &[&str],
) -> Result<(), String> {
    let expected = expected_keys.iter().copied().filter(|name| *name != "fields").collect::<Vec<_>>();
    let object = value
        .as_object()
        .ok_or("客户端直放控制消息必须为 JSON 对象。")?;
    if object.len() != expected.len() + usize::from(object.contains_key("fields"))
        || expected.iter().any(|key| !object.contains_key(*key))
        || value["type"].as_str() != Some(expected_type)
        || value["protocol_version"].as_u64() != Some(u64::from(MEDIA_PROTOCOL_VERSION))
        || value["device_id"].as_str() != Some(identity.device_id.as_str())
        || value["core_session_id"].as_str() != Some(identity.core_session_id.as_str())
        || value["stream_id"].as_str() != Some(identity.stream_id.as_str())
        || value["connection_generation"].as_u64() != Some(identity.connection_generation)
        || value["executor_generation"].as_u64() != Some(identity.executor_generation)
        || value["interaction_generation"].as_u64() != Some(identity.interaction_generation)
    {
        return Err("客户端直放控制消息身份、媒体代次或字段与当前租约不匹配。".into());
    }
    Ok(())
}

fn validate_progress(
    progress: &ClientTtsPlaybackProgress,
    playback_key: &str,
) -> Result<(), String> {
    progress.validate().map_err(str::to_owned)?;
    if progress.playback_key != playback_key {
        return Err("客户端设备播放进度没有绑定当前播放事务编号。".into());
    }
    Ok(())
}

fn progress_json(progress: &ClientTtsPlaybackProgress) -> Value {
    json!({
        "accepted_samples":progress.accepted_samples,
        "played_samples":progress.played_samples,
        "buffered_samples":progress.buffered_samples,
        "output_complete":progress.output_complete,
        "device_time_us":progress.device_time_us,
    })
}

fn progress_labels() -> BTreeMap<&'static str, &'static str> {
    BTreeMap::from([
        (
            "accepted_samples",
            "固定播放事务内设备已接纳的累计 PCM 样本数",
        ),
        (
            "played_samples",
            "固定播放事务内设备时钟确认已输出的累计 PCM 样本数",
        ),
        (
            "buffered_samples",
            "该固定播放事务仍在设备缓冲的 PCM 样本数",
        ),
        ("output_complete", "设备是否已确认固定播放事务输出完成"),
        ("device_time_us", "客户端设备单调时钟微秒值"),
    ])
}

fn safe_error(_error: &str) -> String {
    "客户端 MiniMax 授权或设备播放器未能接纳本次分段。".into()
}

/// 只保留原生合成模块的固定诊断与数值错误码，不回传供应商正文或任意执行层异常。
fn safe_runtime_error(error: &str) -> String {
    if matches!(error,
        "客户端语音合成任务异常退出。"
        | "MiniMax WebSocket 连接超时。"
        | "MiniMax WebSocket 连接失败；未记录密钥或请求内容。"
        | "MiniMax 未返回 connected_success 握手回执。"
        | "等待 MiniMax Bidi 响应超时。"
        | "读取 MiniMax WebSocket 消息失败。"
        | "MiniMax 返回了无效 JSON。"
        | "MiniMax 返回了非文本 Bidi 消息。"
        | "MiniMax 在任务确认前关闭了 WebSocket。"
        | "MiniMax 未确认当前文本分段完成。"
        | "发送 MiniMax 合成控制消息超时。"
        | "发送 MiniMax 合成控制消息失败。"
        | "MiniMax 在线合成失败；提供方未返回错误编号。") {
        return error.to_owned();
    }
    if let Some(code) = error.strip_prefix("MiniMax 在线合成失败（错误码 ")
        .and_then(|value| value.strip_suffix("）。"))
        .and_then(|value| value.parse::<i64>().ok()) {
        return format!("MiniMax 在线合成失败（错误码 {code}）。");
    }
    "客户端合成或设备输出失败，未取得完整输出回执。".into()
}

fn labels(values: &[(&'static str, &'static str)]) -> BTreeMap<&'static str, &'static str> {
    values.iter().copied().collect()
}

fn merge_object(target: &mut Value, extra: Value) {
    if let (Value::Object(target), Value::Object(extra)) = (target, extra) {
        target.extend(extra);
    }
}

fn string_field(value: &Value, key: &str) -> Result<String, String> {
    value
        .get(key)
        .and_then(Value::as_str)
        .map(str::to_owned)
        .ok_or_else(|| format!("客户端直放字段 {key}（文本）无效。"))
}

fn safe_integer(value: &Value, key: &str) -> Result<u64, String> {
    value
        .get(key)
        .and_then(Value::as_u64)
        .filter(|value| *value <= ((1_u64 << 53) - 1))
        .ok_or_else(|| format!("客户端直放字段 {key}（安全整数）无效。"))
}

fn validate_id(value: &str, field: &str) -> Result<(), String> {
    if value.is_empty()
        || value.len() > 128
        || value.trim() != value
        || !value.is_ascii()
        || !value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
    {
        return Err(format!("客户端直放字段 {field}（编号）无效。"));
    }
    Ok(())
}

fn validate_playback_key(value: &str) -> Result<(), String> {
    if value.is_empty() || value.len() > 128 || value.trim() != value || value.contains('\0') {
        return Err("客户端直放 playback_key（播放事务编号）无效。".into());
    }
    Ok(())
}

fn minimum_samples(sample_rate: u32) -> u64 {
    u64::from(sample_rate).saturating_mul(MIN_AUDIO_OUTPUT_MS) / 1_000
}

fn clip(value: &str, maximum: usize) -> String {
    value.chars().take(maximum).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn retains_safe_provider_failures_without_exposing_arbitrary_error_text() {
        for safe in ["客户端语音合成任务异常退出。", "MiniMax WebSocket 连接失败；未记录密钥或请求内容。",
            "等待 MiniMax Bidi 响应超时。", "MiniMax 在线合成失败（错误码 1004）。"] {
            assert_eq!(safe_runtime_error(safe), safe);
        }
        for unsafe_text in ["Bearer provider-secret; request=private text",
            "客户端语音合成任务异常退出。 private text",
            "MiniMax 在线合成失败（错误码 provider-secret）。",
            "MiniMax 在线合成失败（错误码 1004）。 private text"] {
            assert_eq!(safe_runtime_error(unsafe_text),
                "客户端合成或设备输出失败，未取得完整输出回执。");
        }
    }

    fn identity() -> MediaIdentity {
        MediaIdentity {
            device_id: "client-a".into(),
            core_session_id: "core-a".into(),
            connection_generation: 2,
            executor_generation: 3,
            interaction_generation: 4,
            stream_id: "media-a".into(),
        }
    }

    #[test]
    fn client_tts_cancel_reason_preserves_only_replacement_transitions() {
        let identity = identity();
        let mut message = json!({"type":"media.tts.cancel","protocol_version":MEDIA_PROTOCOL_VERSION,
            "device_id":"client-a","core_session_id":"core-a","connection_generation":2,
            "executor_generation":3,"interaction_generation":4,"stream_id":"media-a",
            "authorization_id":"auth-a","playback_key":"speech-a","request_id":"request-a",
            "segment_index":0,"reason":"interrupt"});
        fields(&mut message);
        for (reason, preserve) in [("interrupt", true), ("replace", true), ("stop", false), ("authorization_revoked", false)] {
            message["reason"] = json!(reason);
            let parsed = parse_cancel(&message, &identity).unwrap();
            assert_eq!(parsed.reason, reason);
            assert_eq!(parsed.preserves_replacement(), preserve);
        }
        message["reason"] = json!("other");
        assert!(parse_cancel(&message, &identity).is_err());
        message["reason"] = json!("interrupt");
        message["interaction_generation"] = json!(5);
        assert!(parse_cancel(&message, &identity).is_err());
    }

    #[tokio::test]
    async fn client_tts_automatic_cancel_preserves_a_pending_replacement() {
        let identity = identity();
        let request = parse_request(&request(), &identity).unwrap();
        let (writer, mut written) = mpsc::channel(4);
        let playback = DirectPlaybackCallbacks {
            begin: Arc::new(|_, _, _| Box::pin(async { Ok(()) })),
            enqueue_pcm: Arc::new(|_, _, _| Box::pin(async { panic!("取消后不得继续入队") })),
            progress: Arc::new(|_, _| Box::pin(async { panic!("取消必须读取固定停止回执") })),
            stop_and_snapshot: Arc::new(|playback_key, preserve_replacement| Box::pin(async move {
                assert!(preserve_replacement);
                Ok(ClientTtsPlaybackProgress { playback_key, accepted_samples: 640, played_samples: 320,
                    buffered_samples: 0, output_complete: false, device_time_us: 10_000 })
            })),
            finish: Arc::new(|_| Box::pin(async { panic!("取消不得发自然完成") })),
        };
        let output = OutputProgress {
            playback: &playback, writer: &writer, identity: &identity, request: &request,
            sequence: 0, last_progress: None, generated: Arc::new(AtomicU64::new(640)),
            final_samples: Arc::new(AtomicU64::new(0)),
            playback_sequence: Arc::new(Mutex::new(PlaybackSequence::default())),
        };
        output.cancelled().await.unwrap();
        let MediaWriteCommand::Control(control) = written.try_recv().unwrap() else { panic!("需要原设备取消回执") };
        let message=control.message;
        assert_eq!(message["type"], "media.tts.cancelled");
        assert_eq!(message["played_samples"], 320);
        assert_eq!(message["buffered_samples"], 0);
        assert_eq!(message["output_complete"], false);
    }

    #[tokio::test]
    async fn oversized_control_fails_only_its_producer_and_keeps_following_media_replies_sendable() {
        let (writer,mut outgoing)=mpsc::channel(4);
        let identity=identity();
        let error=send_control(&writer,&identity,"media.tts.segment_finished",
            json!({"alignment":"x".repeat(voice_desktop_common::device_protocol::MAX_CONTROL_BYTES)}),
            BTreeMap::new()).await.unwrap_err();
        assert!(error.contains("16 KiB"));
        assert!(matches!(outgoing.try_recv(),Err(mpsc::error::TryRecvError::Empty)));
        assert!(!writer.is_closed());
        send_authorization_accepted(&writer,&identity,"auth-one","speech-one").await.unwrap();
        send_authorization_accepted(&writer,&identity,"auth-two","speech-two").await.unwrap();
        let mut sent=Vec::new();
        for _ in 0..2 {
            let MediaWriteCommand::Control(control)=outgoing.recv().await.unwrap() else {panic!("expected an encoded media control")};
            let wire:Value=serde_json::from_str(&control.encoded).unwrap();
            assert_eq!(wire,control.message);
            assert_eq!(wire["type"],"media.tts.authorization_accepted");
            sent.push(wire["authorization_id"].as_str().unwrap().to_owned());
        }
        assert_eq!(sent,["auth-one","auth-two"]);
        assert!(!writer.is_closed());
    }

    #[tokio::test]
    async fn client_tts_buffered_output_keeps_the_real_tail_and_fifo_before_completion() {
        let rate=32000;
        let accepted=Arc::new(AtomicU64::new(0));
        let chunks=Arc::new(Mutex::new(Vec::<u8>::new()));
        let enqueue_accepted=accepted.clone();
        let enqueue_chunks=chunks.clone();
        let progress_accepted=accepted.clone();
        let callbacks=DirectPlaybackCallbacks {
            begin:Arc::new(|_,_,_| Box::pin(async { Ok(()) })),
            enqueue_pcm:Arc::new(move |_,_,pcm| {
                let accepted=enqueue_accepted.clone(); let chunks=enqueue_chunks.clone();
                Box::pin(async move { accepted.fetch_add((pcm.len()/2) as u64,Ordering::AcqRel);
                    chunks.lock().unwrap().extend(pcm); Ok(()) })
            }),
            progress:Arc::new(move |key,_| { let samples=progress_accepted.clone(); Box::pin(async move {
                let n=samples.load(Ordering::Acquire);
                Ok(ClientTtsPlaybackProgress { playback_key:key,accepted_samples:n,played_samples:n,
                    buffered_samples:0,output_complete:true,device_time_us:n+1 })
            }) }),
            stop_and_snapshot:Arc::new(|_,_| Box::pin(async { panic!("正常输出不得停播") })),
            finish:Arc::new(|_| Box::pin(async { Ok(()) })),
        };
        let identity=identity();
        let first=parse_request(&request(),&identity).unwrap();
        let mut second=first.clone(); second.request_id="request-b".into();
        second.request.task_id="request-b".into(); second.segment_index=1; second.playback_start_sample=3201;
        let a=vec![17_u8;6402]; let b=vec![29_u8;6406];
        let make_events=|request:&ParsedRequest,pcm:Vec<u8>| {
            let (tx,rx)=mpsc::unbounded_channel();
            let samples=(pcm.len()/2) as u64;
            tx.send(BufferedEvent { event:Ok(ClientTtsEvent::Audio {task_id:request.request_id.clone(),
                sequence:0,start_sample:0,sample_count:samples,sample_rate:rate,pcm}),_credit:None }).unwrap();
            tx.send(BufferedEvent { event:Ok(ClientTtsEvent::Completed {task_id:request.request_id.clone(),total_samples:samples}),_credit:None }).unwrap();
            rx
        };
        let first_events=make_events(&first,a.clone()); let second_events=make_events(&second,b.clone());
        let (tx,rx)=oneshot::channel();
        let mut first_order=OutputOrder {predecessor:None,release:Some(tx)};
        let mut second_order=OutputOrder {predecessor:Some(rx),release:None};
        let pending=Arc::new(AtomicUsize::new(2));
        let (writer,mut messages)=mpsc::channel(64);
        let cancellation=MiniMaxTtsCancellation::pending_for_test();
        let (r1,r2)=tokio::join!(
            play_buffered_events(first_events,&first,&identity,&callbacks,&writer,&mut first_order,OutputSlot(pending.clone()),
                &cancellation,Arc::new(AtomicU64::new(3201)),Arc::new(AtomicU64::new(3201)),Arc::new(Mutex::new(PlaybackSequence::default()))),
            play_buffered_events(second_events,&second,&identity,&callbacks,&writer,&mut second_order,OutputSlot(pending.clone()),
                &cancellation,Arc::new(AtomicU64::new(3203)),Arc::new(AtomicU64::new(3203)),Arc::new(Mutex::new(PlaybackSequence::default()))),
        );
        assert!(r1.is_ok(),"{r1:?}"); assert!(r2.is_ok(),"{r2:?}");
        assert_eq!(*chunks.lock().unwrap(),[a,b].concat());
        assert_eq!(accepted.load(Ordering::Acquire),6404);
        assert_eq!(pending.load(Ordering::Acquire),0);
        let mut ends=Vec::new();
        while let Ok(MediaWriteCommand::Control(control))=messages.try_recv() {
            let value=control.message;
            if value["type"]=="media.tts.completed" { ends.push(value["playback_end_sample"].as_u64().unwrap()); }
        }
        assert_eq!(ends,[3201,6404]);
    }

    #[tokio::test]
    async fn client_tts_prefetch_progress_does_not_attribute_predecessor_buffer_to_successor() {
        let identity=identity(); let mut request=parse_request(&request(),&identity).unwrap();
        request.playback_start_sample=320000;
        let playback=DirectPlaybackCallbacks {
            begin:Arc::new(|_,_,_|Box::pin(async { Ok(()) })),
            enqueue_pcm:Arc::new(|_,_,_|Box::pin(async { Ok(()) })),
            progress:Arc::new(|playback_key,_|Box::pin(async move { Ok(ClientTtsPlaybackProgress {
                playback_key,accepted_samples:320640,played_samples:307840,buffered_samples:12800,
                output_complete:false,device_time_us:9000000 }) })),
            stop_and_snapshot:Arc::new(|_,_|Box::pin(async { panic!("不得停播") })),
            finish:Arc::new(|_|Box::pin(async { Ok(()) })),
        };
        let (writer,_rx)=mpsc::channel(8);
        let mut progress=OutputProgress {playback:&playback,writer:&writer,identity:&identity,request:&request,
            sequence:0,last_progress:None,generated:Arc::new(AtomicU64::new(3200)),final_samples:Arc::new(AtomicU64::new(3200)),playback_sequence:Arc::new(Mutex::new(PlaybackSequence::default()))};
        let snapshot=progress.report(3200).await.unwrap();
        assert_eq!(snapshot.buffered_samples,640);
        assert_eq!(snapshot.played_samples,307840);
        assert!(!snapshot.output_complete);
    }

    fn fields(value: &mut Value) {
        let fields = value
            .as_object()
            .unwrap()
            .keys()
            .cloned()
            .map(|key| (key, Value::String("设备媒体字段中文说明".into())))
            .collect();
        value["fields"] = Value::Object(fields);
    }

    fn authorization() -> Value {
        let mut value = json!({
            "type":"media.tts.authorize","protocol_version":MEDIA_PROTOCOL_VERSION,"device_id":"client-a",
            "core_session_id":"core-a","connection_generation":2,"executor_generation":3,
            "interaction_generation":4,"stream_id":"media-a","authorization_id":"auth-a",
            "playback_key":"speech-a","provider":"minimax","ttl_ms":120000,
            "credential":"provider-secret-that-must-not-be-serialized-again",
        });
        fields(&mut value);
        value
    }

    fn request() -> Value {
        let mut value = json!({
            "type":"media.tts.request","protocol_version":MEDIA_PROTOCOL_VERSION,"device_id":"client-a",
            "core_session_id":"core-a","connection_generation":2,"executor_generation":3,
            "interaction_generation":4,"stream_id":"media-a","authorization_id":"auth-a",
            "playback_key":"speech-a","request_id":"request-a","segment_index":0,
            "playback_start_sample":0,"text":"你好。","model":"speech-2.8-hd",
            "voice_id":"voice-a","sample_rate":32000,"speed":1.2,"volume":0.8,"emotion":"happy",
        });
        fields(&mut value);
        value
    }

    #[test]
    fn client_tts_finish_uses_confirmed_generation_boundary_and_rejects_stale_identity() {
        let identity=identity();
        let mut store=ClientTtsAuthorizationStore::default();
        store.authorize(MiniMaxTtsAuthorization::new("auth-a".into(),"speech-a".into(),60000,"fixture-key".into()).unwrap()).unwrap();
        let parsed=parse_request(&request(),&identity).unwrap();
        let (_,permit)=store.begin_request(&parsed).unwrap();
        let mut message=json!({"type":"media.tts.finish","protocol_version":MEDIA_PROTOCOL_VERSION,
            "device_id":"client-a","core_session_id":"core-a","connection_generation":2,
            "executor_generation":3,"interaction_generation":4,"stream_id":"media-a",
            "authorization_id":"auth-a","playback_key":"speech-a","segment_count":1,"end_sample":3201});
        fields(&mut message);
        let finish=parse_finish(&message,&identity).unwrap();
        assert!(store.finish_input(&finish).is_err());
        permit.complete(3201).unwrap();
        assert!(store.finish_input(&finish).is_ok());
        assert!(store.begin_request(&parsed).is_err());
        message["interaction_generation"]=json!(99);
        assert!(parse_finish(&message,&identity).is_err());
    }

    #[tokio::test]
    async fn reports_audible_progress_while_a_large_provider_chunk_waits_for_queue_credit() {
        let identity = identity();
        let request = parse_request(&request(), &identity).unwrap();
        let (writer, mut written) = mpsc::channel(4);
        let rate = request.request.sample_rate;
        let reserved = u64::from(rate) * OUTPUT_BUFFER_MS / 1_000;
        let playback = DirectPlaybackCallbacks {
            begin: Arc::new(|_, _, _| Box::pin(async { Ok(()) })),
            enqueue_pcm: Arc::new(|_, _, _| Box::pin(async { Ok(()) })),
            progress: Arc::new(move |playback_key, _| {
                Box::pin(async move {
                    Ok(ClientTtsPlaybackProgress {
                        playback_key,
                        accepted_samples: reserved,
                        played_samples: reserved / 2,
                        buffered_samples: reserved / 2,
                        output_complete: false,
                        device_time_us: 10_000,
                    })
                })
            }),
            stop_and_snapshot: Arc::new(|_,_| {
                Box::pin(async { panic!("正常入队不会停止设备") })
            }),
            finish: Arc::new(|_| Box::pin(async { Ok(()) })),
        };
        let mut output = OutputProgress {
            playback: &playback,
            writer: &writer,
            identity: &identity,
            request: &request,
            sequence: 0,
            last_progress: None,
            generated: Arc::new(AtomicU64::new(0)),
            final_samples: Arc::new(AtomicU64::new(0)),
            playback_sequence: Arc::new(Mutex::new(PlaybackSequence::default())),
        };
        let mut pending = reserved;
        assert!(enqueue_frame(
            &mut output,
            || false,
            &mut pending,
            reserved + 640,
            rate,
            vec![0; 1_280],
        )
        .await
        .unwrap());
        let MediaWriteCommand::Control(control) = written.try_recv().unwrap() else {
            panic!("需要设备实际输出进度回执");
        };
        let progress=control.message;
        assert_eq!(progress["type"], "media.tts.output_progress");
        assert_eq!(progress["played_samples"], reserved / 2);
        assert_eq!(pending, reserved / 2 + 640);
    }

    #[test]
    fn parses_v2_authorization_without_leaving_a_serializable_credential_copy() {
        let mut value = authorization();
        let authorization = parse_authorization(&mut value, &identity()).unwrap();
        assert_eq!(authorization.authorization_id, "auth-a");
        assert_eq!(authorization.playback_key, "speech-a");
        assert!(value["credential"].is_null());
        assert!(!format!("{authorization:?}").contains("provider-secret"));
    }

    #[test]
    fn parses_v2_request_and_rejects_stale_generations_or_extra_fields() {
        let parsed = parse_request(&request(), &identity()).unwrap();
        assert_eq!(parsed.playback_key, "speech-a");
        assert_eq!(parsed.request_id, "request-a");
        assert_eq!(parsed.segment_index, 0);
        assert_eq!(parsed.request.task_id, "request-a");
        let mut stale = request();
        stale["interaction_generation"] = json!(99);
        assert!(parse_request(&stale, &identity()).is_err());
        let mut extra = request();
        extra["credential"] = json!("forbidden-on-request");
        assert!(parse_request(&extra, &identity()).is_err());
    }

    #[test]
    fn request_permit_prevents_same_key_duplicate_and_requires_sequential_segments() {
        let grant = MiniMaxTtsAuthorization::new(
            "auth-a".into(),
            "speech-a".into(),
            60_000,
            "not-a-real-provider-secret".into(),
        )
        .unwrap();
        let mut store = ClientTtsAuthorizationStore::new(8).unwrap();
        store.authorize(grant).unwrap();
        let parsed = parse_request(&request(), &identity()).unwrap();
        let (_credential, permit) = store.begin_request(&parsed).unwrap();
        assert!(store.begin_request(&parsed).is_err());
        permit.complete(3_200).unwrap();
        let mut next = parsed;
        next.request_id = "request-b".into();
        next.request.task_id = "request-b".into();
        next.segment_index = 1;
        next.playback_start_sample = 3_200;
        let (_credential, second) = store.begin_request(&next).unwrap();
        second.complete(3_200).unwrap();
    }

    #[test]
    fn revoking_and_clearing_authorizations_make_the_old_key_unusable() {
        let grant = MiniMaxTtsAuthorization::new(
            "auth-a".into(),
            "speech-a".into(),
            60_000,
            "not-a-real-provider-secret".into(),
        )
        .unwrap();
        let mut store = ClientTtsAuthorizationStore::new(8).unwrap();
        store.authorize(grant).unwrap();
        assert_eq!(
            store.revoke("auth-a", "speech-a").unwrap().as_deref(),
            Some("speech-a")
        );
        assert!(store
            .begin_request(&parse_request(&request(), &identity()).unwrap())
            .is_err());
        store
            .authorize(
                MiniMaxTtsAuthorization::new(
                    "auth-b".into(),
                    "speech-b".into(),
                    60_000,
                    "another-test-key".into(),
                )
                .unwrap(),
            )
            .unwrap();
        store.clear();
        assert!(store.by_id.is_empty());
    }
}
