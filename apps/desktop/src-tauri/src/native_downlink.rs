//! One ordered downlink owner. Control and TTS reception never wait for audio IPC.
use super::*;
use voice_desktop_common::{
    device_protocol::PlaybackMediaHeader,
    device_worker::{PlaybackEvent, WorkerClient},
};

pub(super) const AUDIO_FRAMES: usize = 20; // Existing 400 ms / 20-frame admission window.
pub(super) const CONTROL_MARKERS: usize = 16;

pub(super) enum Input {
    Frame {
        header: PlaybackMediaHeader,
        payload: Vec<u8>,
        _budget: tokio::sync::OwnedSemaphorePermit,
    },
    Finish {
        value: serde_json::Value,
        _budget: tokio::sync::OwnedSemaphorePermit,
    },
}

pub(super) struct Router {
    pub state: Arc<Desktop>,
    pub identity: client_tts_relay::MediaIdentity,
    pub scope: Arc<AtomicBool>,
    pub audio: tokio::sync::mpsc::Sender<Input>,
    pub controls: tokio::sync::mpsc::Sender<MediaReadEvent>,
    pub writer: tokio::sync::mpsc::Sender<MediaWriteCommand>,
    pub audio_budget: Arc<tokio::sync::Semaphore>,
    pub control_budget: Arc<tokio::sync::Semaphore>,
}

impl Router {
    pub async fn receive(
        &self,
        message: voice_desktop_common::ssh_device::SshMediaMessage,
    ) -> Result<bool, String> {
        if !self.scope.load(Ordering::Acquire) {
            return Err("原本机媒体所有者已经退休".into());
        }
        use voice_desktop_common::ssh_device::SshMediaMessage;
        match message {
            SshMediaMessage::Ping(payload) => {
                match self.writer.try_send(MediaWriteCommand::Pong(payload)) {
                    Ok(()) | Err(tokio::sync::mpsc::error::TrySendError::Full(_)) => {}
                    Err(tokio::sync::mpsc::error::TrySendError::Closed(_)) => {
                        return Err("媒体发送已结束".into())
                    }
                }
            }
            SshMediaMessage::Pong(_) => {}
            SshMediaMessage::Binary(bytes) => {
                self.audio
                    .try_send(decode_frame(&bytes, &self.audio_budget)?)
                    .map_err(|_| "下行音频接收队列溢出；输出结果未知")?;
            }
            SshMediaMessage::Text(text) => {
                let value: serde_json::Value =
                    serde_json::from_str(&text).map_err(|_| "主机媒体控制消息不是有效JSON")?;
                let kind = value.get("type").and_then(serde_json::Value::as_str);
                if kind == Some("media.playback.command") {
                    media_playback_control::dispatch(
                        self.state.clone(),
                        &self.identity,
                        &self.scope,
                        value,
                        self.writer.clone(),
                    )
                    .await?;
                    return Ok(true);
                }
                let budget = self
                    .control_budget
                    .clone()
                    .try_acquire_owned()
                    .map_err(|_| "媒体控制接收预算溢出；结果未知")?;
                if kind == Some("media.playback.finish") {
                    self.audio
                        .try_send(Input::Finish {
                            value,
                            _budget: budget,
                        })
                        .map_err(|_| "下行音频结束标记队列溢出；输出结果未知")?;
                } else {
                    self.controls
                        .try_send(MediaReadEvent::Control {
                            text,
                            value,
                            _budget: budget,
                        })
                        .map_err(|_| "媒体控制接收队列溢出；结果未知")?;
                }
            }
            SshMediaMessage::Closed => {
                self.controls
                    .try_send(MediaReadEvent::Message(SshMediaMessage::Closed))
                    .map_err(|_| "媒体连接已关闭")?;
                return Ok(false);
            }
        }
        Ok(true)
    }
}

pub(super) fn decode_frame(
    bytes: &[u8],
    budget: &Arc<tokio::sync::Semaphore>,
) -> Result<Input, String> {
    // Static wire conversion occurs here once; the owner checks only its dynamic binding/cursor.
    let (header, payload) = voice_desktop_common::device_protocol::decode_playback_frame(bytes)?;
    let permit = budget
        .clone()
        .try_acquire_owned()
        .map_err(|_| "下行音频超过既有400毫秒在途预算；结果未知")?;
    Ok(Input::Frame {
        header,
        payload: payload.to_vec(),
        _budget: permit,
    })
}

fn receipt(header: &PlaybackMediaHeader, accepted: bool, reason: &str) -> String {
    let mut value = serde_json::json!({"type":if accepted {"playback.accepted"}else{"playback.cancelled"},
        "protocol_version":voice_desktop_common::device_protocol::MEDIA_PROTOCOL_VERSION,
        "device_id":header.device_id,"delivery_device_id":header.delivery_device_id,
        "core_session_id":header.core_session_id,"connection_generation":header.connection_generation,
        "executor_generation":header.executor_generation,"interaction_generation":header.interaction_generation,
        "stream_id":header.stream_id,"sequence":header.sequence});
    if !accepted {
        value["reason"] = serde_json::json!(reason);
    }
    value.to_string()
}

pub(super) fn current_worker(state: &Desktop, client: &WorkerClient) -> bool {
    state
        .device_worker
        .lock()
        .ok()
        .and_then(|slot| {
            slot.as_ref()
                .map(|worker| worker.client().is_same_worker(client))
        })
        .unwrap_or(false)
}

pub(super) async fn submit_pcm(
    client: WorkerClient,
    live: Arc<AtomicBool>,
    key: String,
    rate: u32,
    pcm: Vec<u8>,
    start: bool,
) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        client.playback_admit_if_live(&key, rate, &pcm, &live, start)
    })
    .await
    .map_err(|error| error.to_string())?
}

struct SnapshotReply {
    key: Option<String>,
    epoch: u64,
    client: WorkerClient,
    result: Result<(PlaybackSnapshotView, Option<PlaybackEvent>), String>,
}

struct SnapshotTask(Option<tokio::task::JoinHandle<SnapshotReply>>);
impl Drop for SnapshotTask {
    fn drop(&mut self) {
        if let Some(task) = self.0.take() {
            task.abort();
        }
    }
}

pub(super) async fn run(
    state: Arc<Desktop>,
    identity: client_tts_relay::MediaIdentity,
    scope: Arc<AtomicBool>,
    mut input: tokio::sync::mpsc::Receiver<Input>,
    sender: tokio::sync::mpsc::Sender<MediaWriteCommand>,
    stop: Arc<AtomicBool>,
) -> Result<(), String> {
    let mut next_sequence = 0;
    let mut positions = HashMap::new();
    let mut latest = HashMap::new();
    let mut started = false;
    let mut epoch = state.remote_playback_stop_epoch.load(Ordering::Acquire);
    let mut last_snapshot = Instant::now();
    let mut last_buffer = (0_u64, 0_u64, false);
    let mut receipt_sequence = 1_u64;
    let mut snapshot_task = SnapshotTask(None);
    let mut ready_snapshot: Option<SnapshotReply> = None;
    let mut ready_input: Option<Input> = None;
    loop {
        if stop.load(Ordering::Acquire) || !scope.load(Ordering::Acquire) {
            return Ok(());
        }
        let current_epoch = state.remote_playback_stop_epoch.load(Ordering::Acquire);
        if epoch != current_epoch {
            started = false;
            epoch = current_epoch;
        }
        if let Some(event) = ready_input.take() {
            match event {
                Input::Frame {
                    header,
                    payload,
                    _budget,
                } => {
                    let client = device_worker_client(&state)?.ok_or("设备工作进程尚未启动")?;
                    let (prepared, live, first_source) = {
                        let mut control =
                            scoped_client_tts_playback_control(&state, &identity, &scope).await?;
                        let prepared = prepare_remote_playback_frame(
                            header,
                            payload,
                            &identity.device_id,
                            &identity.core_session_id,
                            &identity.stream_id,
                            identity.connection_generation,
                            identity.executor_generation,
                            identity.interaction_generation,
                            &mut next_sequence,
                            &mut positions,
                            &mut latest,
                            &mut control,
                        )?;
                        let mut first_source = false;
                        let live = if let PreparedRemotePlayback::Frame { header, .. } = &prepared {
                            let key = &header.playback_key;
                            if !control.samples.contains_key(key)
                                && control.samples.len() >= MAX_REMOTE_PLAYBACK_KEYS
                            {
                                return Err("未结算远端播放键达到上限".into());
                            }
                            if control
                                .samples
                                .get(key)
                                .is_some_and(|(rate, _)| *rate != header.sample_rate)
                            {
                                return Err("同一播放键在输出期间更换了采样率".into());
                            }
                            first_source = control
                                .samples
                                .get(key)
                                .is_none_or(|(_, count)| *count == 0);
                            control
                                .samples
                                .entry(key.clone())
                                .or_insert((header.sample_rate, 0));
                            Some(control.admission(key))
                        } else {
                            None
                        };
                        (prepared, live, first_source)
                    };
                    match prepared {
                        PreparedRemotePlayback::Cancelled { header, reason } => {
                            next_sequence = next_sequence.saturating_add(1);
                            sender
                                .send(MediaWriteCommand::Text(receipt(&header, false, reason)))
                                .await
                                .map_err(|_| "媒体发送已结束")?;
                        }
                        PreparedRemotePlayback::Frame {
                            header,
                            pcm,
                            next_sample,
                        } => {
                            let key = header.playback_key.clone();
                            let live = live.expect("prepared frame has one admission owner");
                            let result = submit_pcm(
                                client.clone(),
                                live.clone(),
                                key.clone(),
                                header.sample_rate,
                                pcm,
                                first_source || !started,
                            )
                            .await;
                            let mut control =
                                scoped_client_tts_playback_control(&state, &identity, &scope)
                                    .await?;
                            let owns =
                                control.admits(&key, &live) && current_worker(&state, &client);
                            let accepted = result.is_ok();
                            if accepted {
                                positions.insert(key.clone(), next_sample);
                                if owns {
                                    let entry = control
                                        .samples
                                        .get_mut(&key)
                                        .ok_or("播放样本所有者已清除")?;
                                    entry.1 = entry.1.saturating_add(header.sample_count);
                                    control.active_key = Some(key.clone());
                                    latest.insert(key.clone(), header.sequence);
                                    if let Some(replacement) =
                                        control.pending_replacement.as_mut().filter(|replacement| {
                                            replacement.candidate_successor_key.as_deref()
                                                == Some(key.as_str())
                                        })
                                    {
                                        replacement.candidate_successor_key = None;
                                        replacement.candidate_next_sample = 0;
                                    }
                                    started = true;
                                }
                            } else if owns {
                                fail_remote_playback(&mut control, &key);
                                started = false;
                            }
                            drop(control);
                            next_sequence = next_sequence.saturating_add(1);
                            sender
                                .send(MediaWriteCommand::Text(receipt(
                                    &header,
                                    accepted,
                                    if live.load(Ordering::Acquire) {
                                        "output_unavailable"
                                    } else {
                                        "stopped"
                                    },
                                )))
                                .await
                                .map_err(|_| "媒体发送已结束")?;
                            if let Err(error) = result {
                                if owns {
                                    client_event(
                                        &state,
                                        "client.playback_failed",
                                        serde_json::json!({"device_id":identity.device_id,"stream_id":identity.stream_id,"reason":error}),
                                    );
                                }
                            }
                        }
                    }
                    drop(_budget);
                }
                Input::Finish { value, _budget } => {
                    let (key, end, rate) =
                        client_tts_relay::parse_playback_finish(&value, &identity)?;
                    let (live, client) = {
                        let control =
                            scoped_client_tts_playback_control(&state, &identity, &scope).await?;
                        if remote_playback_key_is_terminal(&control, &key) {
                            continue;
                        }
                        if control.active_key.as_deref() != Some(key.as_str())
                            || positions.get(&key) != Some(&end)
                            || control.samples.get(&key) != Some(&(rate, end))
                        {
                            return Err("播放自然结束与接纳音频边界不一致".into());
                        }
                        (
                            control
                                .admissions
                                .get(&key)
                                .cloned()
                                .ok_or("播放输入所有者已撤销")?,
                            device_worker_client(&state)?.ok_or("设备工作进程尚未启动")?,
                        )
                    };
                    let finish_key = key.clone();
                    let finish_live = live.clone();
                    let result = tauri::async_runtime::spawn_blocking(move || {
                        client.playback_finish_if_live(&finish_key, &finish_live)
                    })
                    .await
                    .map_err(|error| error.to_string())?;
                    let control =
                        scoped_client_tts_playback_control(&state, &identity, &scope).await?;
                    if control.admits(&key, &live) {
                        result?;
                        latest.insert(key, next_sequence.saturating_sub(1));
                    }
                    drop(_budget);
                }
            }
        }
        if let Some(reply) = ready_snapshot.take() {
            let mut progress = None;
            let mut failure: Option<(String, String)> = None;
            let mut buffer = None;
            {
                let mut control =
                    scoped_client_tts_playback_control(&state, &identity, &scope).await?;
                if control.active_key == reply.key
                    && reply.epoch == state.remote_playback_stop_epoch.load(Ordering::Acquire)
                    && current_worker(&state, &reply.client)
                {
                    match reply.result {
                        Ok((snapshot, fact)) => {
                            buffer = Some((next_sequence, snapshot.buffered_ms, control.paused));
                            if let Some(fact) = fact.filter(|fact| {
                                Some(fact.playback_key.as_str()) == reply.key.as_deref()
                            }) {
                                if let Some(sequence) = latest.get(&fact.playback_key).copied() {
                                    let rate = u64::from(fact.source_sample_rate).max(1);
                                    let pending = if fact.terminal_reason.is_some() {
                                        0
                                    } else {
                                        fact.accepted_samples.saturating_sub(fact.played_samples)
                                    };
                                    progress = Some(serde_json::json!({"type":"playback.progress",
                                        "protocol_version":voice_desktop_common::device_protocol::MEDIA_PROTOCOL_VERSION,
                                        "device_id":identity.device_id,"delivery_device_id":identity.device_id,
                                        "core_session_id":identity.core_session_id,"connection_generation":identity.connection_generation,
                                        "executor_generation":identity.executor_generation,"interaction_generation":identity.interaction_generation,
                                        "stream_id":identity.stream_id,"playback_key":fact.playback_key,"sequence":sequence,
                                        "receipt_sequence":receipt_sequence,"enqueued_ms":fact.accepted_samples*1000/rate,
                                        "played_ms":fact.played_samples*1000/rate,"output_estimated_ms":fact.played_samples*1000/rate,
                                        "buffered_ms":(pending*1000).div_ceil(rate),"started":fact.played_samples>0,
                                        "device_time_us":fact.device_time_us,"precision":"device_time",
                                        "input_finished":fact.input_finished,"samples":fact}));
                                    if fact.output_complete {
                                        latest.remove(&fact.playback_key);
                                        remember_remote_stopped_key(
                                            &mut control,
                                            &fact.playback_key,
                                        );
                                        control.stopped_receipts.insert(fact.playback_key.clone(),RemotePlaybackStopReceipt {
                                            snapshot:serde_json::json!({"playback_key":fact.playback_key,
                                                "enqueued_ms":fact.accepted_samples*1000/rate,"played_ms":fact.played_samples*1000/rate,
                                                "buffered_ms":0,"output_estimated_ms":fact.played_samples*1000/rate,
                                                "started":fact.played_samples>0,"device_time_us":fact.device_time_us,"precision":"device_time"}),
                                            client_tts:None,
                                        });
                                        control.samples.remove(&fact.playback_key);

                                        control.opus_decoders.remove(&fact.playback_key);
                                        positions.remove(&fact.playback_key);

                                    }
                                }
                            }
                        }
                        Err(error) => {
                            if let Some(key) = reply.key {
                                fail_remote_playback(&mut control, &key);
                                failure = Some((key, error));
                                started = false;
                            }
                            buffer = Some((next_sequence, 0, false));
                        }
                    }
                }
            }
            if let Some(report) = buffer {
                if report != last_buffer || report.1 > 0 {
                    sender
                        .send(MediaWriteCommand::Text(
                            serde_json::json!({"type":"playback.buffer","next_sequence":report.0,
                        "buffered_ms":report.1,"paused":report.2})
                            .to_string(),
                        ))
                        .await
                        .map_err(|_| "媒体发送已结束")?;
                    last_buffer = report;
                }
            }
            if let Some((key, error)) = failure {
                client_event(
                    &state,
                    "client.playback_failed",
                    serde_json::json!({"device_id":identity.device_id,"stream_id":identity.stream_id,"reason":error}),
                );
                sender
                    .send(MediaWriteCommand::Text(
                        serde_json::json!({"type":"playback.failed","playback_key":key})
                            .to_string(),
                    ))
                    .await
                    .map_err(|_| "媒体发送已结束")?;
            }
            if let Some(progress) = progress {
                sender
                    .send(MediaWriteCommand::Text(progress.to_string()))
                    .await
                    .map_err(|_| "媒体发送已结束")?;
                receipt_sequence = receipt_sequence.saturating_add(1);
            }
            last_snapshot = Instant::now();
        }
        if snapshot_task.0.is_none()
            && last_snapshot.elapsed() >= Duration::from_millis(80)
            && (next_sequence != last_buffer.0 || last_buffer.1 > 0 || !latest.is_empty())
        {
            let key = {
                let mut control =
                    scoped_client_tts_playback_control(&state, &identity, &scope).await?;
                prune_remote_playback_tracking(
                    &control,
                    &mut positions,
                    &mut latest,
                );
                prune_remote_opus_decoder_states(&mut control, &positions, &latest);
                control.active_key.clone()
            };
            if !started {
                if last_buffer != (next_sequence, 0, false) {
                    sender.send(MediaWriteCommand::Text(serde_json::json!({"type":"playback.buffer","next_sequence":next_sequence,
                        "buffered_ms":0,"paused":false}).to_string())).await.map_err(|_|"媒体发送已结束")?;
                    last_buffer = (next_sequence, 0, false);
                }
                last_snapshot = Instant::now();
            } else if let Some(client) = device_worker_client(&state)? {
                let query = client.clone();
                let captured_epoch = epoch;
                snapshot_task.0 = Some(tokio::spawn(async move {
                    let result = tauri::async_runtime::spawn_blocking(move || {
                        let value = query.playback_snapshot()?;
                        let snapshot = decode_worker_playback_snapshot(&value)?;
                        let fact = if value["playback_fact"].is_null() {
                            None
                        } else {
                            Some(
                                serde_json::from_value::<PlaybackEvent>(
                                    value["playback_fact"].clone(),
                                )
                                .map_err(|_| "原生采样事实无效")?,
                            )
                        };
                        Ok((snapshot, fact))
                    })
                    .await
                    .map_err(|error| error.to_string())
                    .and_then(|value| value);
                    SnapshotReply {
                        key,
                        epoch: captured_epoch,
                        client,
                        result,
                    }
                }));
            } else {
                return Err("设备工作进程尚未启动".into());
            }
        }
        tokio::select! {
            event=input.recv()=>match event {Some(event)=>ready_input=Some(event),None=>return Ok(())},
            reply=async {snapshot_task.0.as_mut().expect("enabled snapshot task").await},if snapshot_task.0.is_some()=>{
                snapshot_task.0=None;
                ready_snapshot=Some(reply.map_err(|error|error.to_string())?);
            },
            _=tokio::time::sleep(Duration::from_millis(80))=>{},
        }
    }
}

pub(super) fn capture_teardown_keys(control: &mut RemotePlaybackControlState) -> Vec<String> {
    control.closing = true;
    let mut keys = Vec::new();
    if let Some(key) = &control.active_key {
        keys.push(key.clone());
    }
    for key in control.admissions.keys() {
        let unobserved = control
            .samples
            .get(key)
            .is_some_and(|(_, samples)| *samples == 0)
            || control
                .client_tts
                .get(key)
                .is_some_and(|entry| entry.accepted_samples == 0);
        if unobserved && !keys.contains(key) {
            keys.push(key.clone());
        }
    }
    control.revoke_all_admissions();
    keys
}

pub(super) async fn teardown_output(
    state: Arc<Desktop>,
    identity: &client_tts_relay::MediaIdentity,
    client: Option<WorkerClient>,
    scope: Arc<AtomicBool>,
    keys: Vec<String>,
) -> Result<(), String> {
    let mut pending = Vec::new();
    let mut failure = None;
    if let Some(client) = client {
        // Submit every captured owner before waiting for any reply or capture join.
        for key in keys {
            match client.begin_playback_control_if_live(
                "stop",
                &key,
                "media-close",
                None,
                0,
                &scope,
            ) {
                Ok(reply) => pending.push((key, reply)),
                Err(error) => {
                    if failure.is_none() {
                        failure = Some(error);
                    }
                }
            }
        }
    } else if !keys.is_empty() {
        failure = Some("设备工作进程不可用，原输出结果未知".into());
    }
    scope.store(false, Ordering::Release);
    let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
    for (key, reply) in pending {
        let result=async {
            let data=reply.wait_data(deadline.saturating_duration_since(tokio::time::Instant::now())).await?;
            let fact:PlaybackEvent=serde_json::from_value(data["playback_fact"].clone()).map_err(|_|"原输出停止缺少采样事实")?;
            if fact.playback_key!=key||fact.terminal_reason.is_none()||fact.terminal_reason.as_deref()==Some("device_failed") {
                return Err("原输出停止结果未知".to_owned());
            }
            if let Ok(mut control)=client_tts_playback_control(&state,identity).await {
                if Arc::ptr_eq(&control.media_owner.0,&scope) {
                    let rate=u64::from(fact.source_sample_rate).max(1);
                    let client_progress=control.client_tts.get_mut(&key).map(|entry| {
                        entry.accepted_samples=entry.accepted_samples.max(fact.accepted_samples);
                        voice_desktop_common::device_protocol::ClientTtsPlaybackProgress {
                            playback_key:key.clone(),accepted_samples:fact.accepted_samples,played_samples:fact.played_samples,
                            buffered_samples:0,output_complete:fact.output_complete,device_time_us:fact.device_time_us,
                        }
                    });
                    remember_remote_stopped_key(&mut control,&key);
                    control.stopped_receipts.insert(key.clone(),RemotePlaybackStopReceipt {
                        snapshot:serde_json::json!({"playback_key":key,"enqueued_ms":fact.accepted_samples*1000/rate,
                            "played_ms":fact.played_samples*1000/rate,"buffered_ms":0,
                            "output_estimated_ms":fact.played_samples*1000/rate,"started":fact.played_samples>0,
                            "device_time_us":fact.device_time_us,"precision":"device_time"}),
                        client_tts:client_progress,
                    });
                    if control.active_key.as_deref()==Some(key.as_str()) {control.active_key=None;control.paused=false;}
                    control.samples.remove(&key);
                }
            }
            Ok::<(),String>(())
        }.await;
        if let Err(error) = result {
            if failure.is_none() {
                failure = Some(error);
            }
        }
    }
    failure.map_or(Ok(()), Err)
}
