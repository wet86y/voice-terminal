//! Immediate media controls. Device ownership is captured before asynchronous
//! terminal observation; neither inference nor the media reader waits for a tail.
use super::*;
use serde::Deserialize;
use serde_json::{json, Value};
use voice_desktop_common::device_worker::{PlaybackEvent, WorkerClient};

fn journal(
    state: &Desktop,
) -> Result<Arc<voice_desktop_common::device_receipts::DeviceTaskReceiptJournal>, String> {
    let data = state.context().ok_or("设备工作区尚未就绪")?.data;
    state.receipt_journal_for(&data)
}

pub(super) fn replay_results(
    state: Arc<Desktop>,
    device_id: &str,
    sender: tokio::sync::mpsc::Sender<MediaWriteCommand>,
) {
    let Ok(journal) = journal(&state) else {
        return;
    };
    let device_id = device_id.to_owned();
    tauri::async_runtime::spawn(async move {
        let rows = tauri::async_runtime::spawn_blocking(move || {
            journal.pending_media_results_for_device(&device_id)
        })
        .await;
        if let Ok(Ok(rows)) = rows {
            for result in rows {
                if sender
                    .send(MediaWriteCommand::Text(result.to_string()))
                    .await
                    .is_err()
                {
                    break;
                }
            }
        }
    });
}

pub(super) fn acknowledge_results(state: Arc<Desktop>, message: &Value) {
    let Some(ids) = message
        .get("settled_playback_commands")
        .and_then(Value::as_array)
    else {
        return;
    };
    if ids.len() > 64 {
        return;
    }
    let ids = ids
        .iter()
        .filter_map(Value::as_str)
        .filter(|id| !id.is_empty() && id.len() <= 128)
        .map(str::to_owned)
        .collect::<Vec<_>>();
    let Ok(journal) = journal(&state) else {
        return;
    };
    tauri::async_runtime::spawn_blocking(move || {
        for id in ids {
            if let Err(error) = journal.acknowledge_media_result(&id) {
                eprintln!("media receipt cleanup: {error}");
            }
        }
    });
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Command {
    #[serde(rename = "type")]
    kind: String,
    protocol_version: u32,
    device_id: String,
    core_session_id: String,
    connection_generation: u64,
    executor_generation: u64,
    interaction_generation: u64,
    stream_id: String,
    command_id: String,
    operation: String,
    playback_key: String,
    successor_playback_key: Option<String>,
    fade_ms: u32,
}

impl Command {
    fn parse(value: Value, identity: &client_tts_relay::MediaIdentity) -> Result<Self, String> {
        let command: Self = serde_json::from_value(value).map_err(|_| "播放控制字段无效")?;
        if command.kind != "media.playback.command"
            || command.protocol_version
                != voice_desktop_common::device_protocol::MEDIA_PROTOCOL_VERSION
            || command.device_id != identity.device_id
            || command.core_session_id != identity.core_session_id
            || command.connection_generation != identity.connection_generation
            || command.executor_generation != identity.executor_generation
            || command.interaction_generation != identity.interaction_generation
            || command.stream_id != identity.stream_id
        {
            return Err("播放控制不属于当前媒体租约".into());
        }
        for key in [&command.command_id, &command.playback_key] {
            if key.is_empty()
                || key.len() > 128
                || key.trim() != key
                || key.chars().any(char::is_control)
            {
                return Err("播放控制编号无效".into());
            }
        }
        if !matches!(
            command.operation.as_str(),
            "stop" | "pause" | "resume" | "replace"
        ) || command.fade_ms > 600
            || (command.operation == "replace") != command.successor_playback_key.is_some()
        {
            return Err("播放控制操作或包络无效".into());
        }
        if let Some(key) = &command.successor_playback_key {
            if key.is_empty()
                || key.len() > 128
                || key == &command.playback_key
                || key.trim() != key
                || key.chars().any(char::is_control)
            {
                return Err("后继播放键无效".into());
            }
        }
        Ok(command)
    }

    fn matches(&self, control: &RemotePlaybackControlState) -> bool {
        control.device_id.as_deref() == Some(&self.device_id)
            && control.core_session_id.as_deref() == Some(&self.core_session_id)
            && control.connection_generation == self.connection_generation
            && control.executor_generation == self.executor_generation
            && control.interaction_generation == self.interaction_generation
            && control.stream_id.as_deref() == Some(self.stream_id.as_str())
    }

    fn response(&self, outcome: &str) -> Value {
        json!({"type":"media.playback.result", "protocol_version":self.protocol_version,
            "device_id":self.device_id,"core_session_id":self.core_session_id,
            "connection_generation":self.connection_generation,"executor_generation":self.executor_generation,
            "interaction_generation":self.interaction_generation,"stream_id":self.stream_id,
            "command_id":self.command_id,"operation":self.operation,"playback_key":self.playback_key,
            "outcome":outcome})
    }
}

pub(super) struct SettledCommand {
    command: Command,
    result: Value,
}

pub(super) fn client_progress(
    fact: &PlaybackEvent,
) -> voice_desktop_common::device_protocol::ClientTtsPlaybackProgress {
    voice_desktop_common::device_protocol::ClientTtsPlaybackProgress {
        playback_key: fact.playback_key.clone(),
        accepted_samples: fact.accepted_samples,
        played_samples: fact.played_samples,
        buffered_samples: if fact.terminal_reason.is_some() {
            0
        } else {
            fact.accepted_samples.saturating_sub(fact.played_samples)
        },
        output_complete: fact.output_complete,
        device_time_us: fact.device_time_us,
    }
}

fn snapshot(fact: &PlaybackEvent) -> Value {
    let rate = u64::from(fact.source_sample_rate).max(1);
    let played = fact.played_samples.saturating_mul(1000) / rate;
    let buffered = if fact.terminal_reason.is_some() {
        0
    } else {
        fact.accepted_samples
            .saturating_sub(fact.played_samples)
            .saturating_mul(1000)
            .div_ceil(rate)
    };
    json!({"playback_key":fact.playback_key,"enqueued_ms":fact.accepted_samples.saturating_mul(1000)/rate,
        "played_ms":played,"output_estimated_ms":played,"buffered_ms":buffered,
        "started":fact.played_samples>0,"device_time_us":fact.device_time_us,"precision":"device_time"})
}

pub(super) async fn retire_finished_control(
    state: &Desktop,
    scope: &Arc<AtomicBool>,
    message: &Value,
) {
    if message["type"] != "media.tts.finished" || message["output_complete"] != true {
        return;
    }
    let Some(key) = message["playback_key"].as_str() else {
        return;
    };
    let native = native_owner(state)
        .ok()
        .and_then(|owner| owner.terminal(key));
    let mut control = state.remote_playback_control.lock().await;
    retire_finished_owner(&mut control, scope, message, native.as_ref());
}

fn retire_finished_owner(
    control: &mut RemotePlaybackControlState,
    scope: &Arc<AtomicBool>,
    message: &Value,
    native: Option<&PlaybackEvent>,
) -> bool {
    if !scope.load(Ordering::Acquire)
        || !Arc::ptr_eq(scope, &control.media_owner.0)
        || message["type"] != "media.tts.finished"
        || message["output_complete"] != true
        || message["device_id"].as_str() != control.device_id.as_deref()
        || message["core_session_id"].as_str() != control.core_session_id.as_deref()
        || message["stream_id"].as_str() != control.stream_id.as_deref()
        || message["connection_generation"].as_u64() != Some(control.connection_generation)
        || message["executor_generation"].as_u64() != Some(control.executor_generation)
        || message["interaction_generation"].as_u64() != Some(control.interaction_generation)
    {
        return false;
    }
    let Some(key) = message["playback_key"].as_str() else {
        return false;
    };
    let Some((accepted, played, buffered, time)) = message["accepted_samples"]
        .as_u64()
        .zip(message["played_samples"].as_u64())
        .zip(message["buffered_samples"].as_u64())
        .zip(message["device_time_us"].as_u64())
        .map(|(((a, p), b), t)| (a, p, b, t))
    else {
        return false;
    };
    // These are the original validated native progress counters carried by the
    // producer, never source counts reconstructed from display milliseconds.
    let progress = voice_desktop_common::device_protocol::ClientTtsPlaybackProgress {
        playback_key: key.into(),
        accepted_samples: accepted,
        played_samples: played,
        buffered_samples: buffered,
        output_complete: true,
        device_time_us: time,
    };
    let native = native.filter(|fact| {
        fact.playback_key == key
            && fact.output_complete
            && fact.accepted_samples == accepted
            && fact.played_samples == played
    });
    let rate = control
        .client_tts
        .get(key)
        .map(|entry| entry.sample_rate)
        .or_else(|| native.map(|fact| fact.source_sample_rate));
    let snapshot = if let Some(fact) = native {
        snapshot(fact)
    } else if let Some(rate) = rate.filter(|rate| *rate > 0) {
        let rate = u64::from(rate);
        let played_ms = played.saturating_mul(1000) / rate;
        json!({"playback_key":key,"enqueued_ms":accepted.saturating_mul(1000)/rate,
            "played_ms":played_ms,"output_estimated_ms":played_ms,"buffered_ms":0,
            "started":played>0,"device_time_us":time,"precision":"device_time"})
    } else if let Some(receipt) = control.stopped_receipts.get(key) {
        receipt.snapshot.clone()
    } else {
        return false;
    };
    remember_remote_stopped_key(control, key);
    control.stopped_receipts.insert(
        key.into(),
        RemotePlaybackStopReceipt {
            snapshot,
            client_tts: Some(progress),
        },
    );
    let was_active = control.active_key.as_deref() == Some(key);
    control.forget_client_tts(key);
    if was_active {
        control.paused = false;
    }
    control.samples.remove(key);

    control.opus_decoders.remove(key);
    true
}

#[derive(Clone)]
struct NativeOwner {
    client: WorkerClient,
    changes: tokio::sync::watch::Receiver<u64>,
}

fn native_owner(state: &Desktop) -> Result<NativeOwner, String> {
    let guard = state
        .device_worker
        .lock()
        .map_err(|error| error.to_string())?;
    let worker = guard.as_ref().ok_or("设备工作进程尚未启动")?;
    Ok(NativeOwner {
        client: worker.client(),
        changes: worker.playback_events(),
    })
}

impl NativeOwner {
    fn terminal(&self, key: &str) -> Option<PlaybackEvent> {
        self.client
            .playback_terminals()
            .into_iter()
            .find(|fact| fact.playback_key == key)
    }

    async fn wait(mut self, key: &str) -> Result<PlaybackEvent, String> {
        tokio::time::timeout(Duration::from_secs(4), async {
            loop {
                if let Some(fact) = self.terminal(key) {
                    return Ok(fact);
                }
                self.changes
                    .changed()
                    .await
                    .map_err(|_| "原设备输出事件通道已关闭".to_owned())?;
            }
        })
        .await
        .map_err(|_| "原设备未确认尾音终态，结果未知".to_owned())?
    }
}

pub(super) async fn stop_client_source(
    state: Arc<Desktop>,
    identity: &client_tts_relay::MediaIdentity,
    scope: &Arc<AtomicBool>,
    key: &str,
    preserve_replacement: bool,
) -> Result<voice_desktop_common::device_protocol::ClientTtsPlaybackProgress, String> {
    // Capture the original worker before either future can yield. A restarted
    // worker must never supply the old provider's terminal observation.
    let owner = native_owner(&state);
    let terminal = owner.as_ref().ok().and_then(|owner| owner.terminal(key));
    let waiter = owner.as_ref().cloned().map_err(Clone::clone);
    let stopper = owner.map(|owner| owner.client);
    let wait_key = key.to_owned();
    let stop_key = key.to_owned();
    stop_client_source_with_facts(
        state,
        identity,
        scope,
        key,
        preserve_replacement,
        terminal,
        async move { waiter?.wait(&wait_key).await },
        move |scope: Arc<AtomicBool>| async move {
            let client = stopper?;
            let data = client
                .begin_playback_control_if_live("stop", &stop_key, "", None, 0, &scope)?
                .wait_data(Duration::from_secs(3))
                .await?;
            serde_json::from_value(data["playback_fact"].clone())
                .map_err(|_| "原键停止回执缺少原生采样事实".into())
        },
    )
    .await
}

/// Same source-stop algorithm for live native facts and isolated fact/event
/// tests. The supplied futures remain lazy; one owner chooses wait OR stop.
pub(super) async fn stop_client_source_with_facts<Wait, Stop, StopFuture>(
    state: Arc<Desktop>,
    identity: &client_tts_relay::MediaIdentity,
    scope: &Arc<AtomicBool>,
    key: &str,
    preserve_replacement: bool,
    native_terminal: Option<PlaybackEvent>,
    wait: Wait,
    stop: Stop,
) -> Result<voice_desktop_common::device_protocol::ClientTtsPlaybackProgress, String>
where
    Wait: Future<Output = Result<PlaybackEvent, String>> + Send,
    Stop: FnOnce(Arc<AtomicBool>) -> StopFuture + Send,
    StopFuture: Future<Output = Result<PlaybackEvent, String>> + Send,
{
    enum Action {
        Fact(PlaybackEvent),
        Wait,
        Stop,
    }
    let (action, scope) = {
        let mut control = scoped_client_tts_playback_control(&state, identity, scope).await?;
        let scope = scope.clone();
        let admission_pending = control.admissions.contains_key(key);
        cancel_provider(&mut control, key);
        if let Some(progress) = control
            .stopped_receipts
            .get(key)
            .and_then(|receipt| receipt.client_tts.clone())
        {
            return Ok(progress);
        }
        let action = if let Some(fact) = cached_stop_fact(&control, key).or(native_terminal) {
            Action::Fact(fact)
        } else if let Some(rate) = control
            .client_tts
            .get(key)
            .filter(|entry| {
                entry.accepted_samples == 0
                    && !admission_pending
                    && !remote_playback_key_is_terminal(&control, key)
            })
            .map(|entry| entry.sample_rate)
        {
            remember_remote_replaced_key(&mut control, key);
            Action::Fact(zero_source_fact(
                key,
                rate,
                voice_desktop_common::wasapi_capture::monotonic_device_time_us()?,
            ))
        } else if preserve_replacement
            && (control
                .pending_replacement
                .as_ref()
                .is_some_and(|pending| pending.old_playback_key == key)
                || control.media_commands.values().any(|command| {
                    command.playback_key == key
                        && matches!(command.operation.as_str(), "stop" | "replace")
                }))
        {
            Action::Wait
        } else if control.active_key.as_deref() == Some(key) || admission_pending {
            remember_remote_replaced_key(&mut control, key);
            Action::Stop
        } else {
            return Err("原播放键已失去输出，且没有原生终态事实".into());
        };
        (action, scope)
    };
    let fact = match action {
        Action::Fact(fact) => fact,
        Action::Wait => wait.await?,
        Action::Stop => stop(scope.clone()).await?,
    };
    if fact.playback_key != key || fact.source_sample_rate == 0 || !terminal_is_known(&fact) {
        return Err("原键设备停止结果未知或输出失败".into());
    }
    let progress = client_progress(&fact);
    if let Ok(mut control) = scoped_client_tts_playback_control(&state, identity, &scope).await {
        if !scope.load(Ordering::Acquire) || !Arc::ptr_eq(&scope, &control.media_owner.0) {
            return Ok(progress);
        }
        remember_remote_stopped_key(&mut control, key);
        control.stopped_receipts.insert(
            key.into(),
            RemotePlaybackStopReceipt {
                snapshot: snapshot(&fact),
                client_tts: Some(progress.clone()),
            },
        );
        if control.active_key.as_deref() == Some(key) {
            control.active_key = None;
            control.paused = false;
            state
                .remote_playback_stop_epoch
                .fetch_add(1, Ordering::AcqRel);
        }
        control.client_tts.remove(key);
        control.samples.remove(key);

        if control
            .pending_replacement
            .as_ref()
            .is_some_and(|pending| pending.old_playback_key == key)
        {
            control.pending_replacement = None;
        }
    }
    Ok(progress)
}

fn cancel_provider(control: &mut RemotePlaybackControlState, key: &str) {
    if control
        .client_tts_cancellation
        .as_ref()
        .is_some_and(|(owner, _)| owner == key)
    {
        if let Some((_, cancellations)) = control.client_tts_cancellation.take() {
            for cancellation in cancellations {
                cancellation.request_cancel();
            }
        }
    }
}

fn zero_source_fact(key: &str, rate: u32, device_time_us: u64) -> PlaybackEvent {
    // The source ledger proves that no source sample ever reached the device.
    // This fact does not convert a displayed duration back into source samples.
    PlaybackEvent {
        playback_key: key.into(),
        source_sample_rate: rate,
        accepted_samples: 0,
        played_samples: 0,
        rendered_frames: 0,
        output_frames: 0,
        output_sample_rate: rate,
        output_generation: 0,
        input_finished: false,
        output_complete: false,
        device_time_us,
        terminal_reason: Some("stopped".into()),
    }
}

fn terminal_is_known(fact: &PlaybackEvent) -> bool {
    matches!(
        fact.terminal_reason.as_deref(),
        Some("stopped" | "replaced" | "completed")
    )
}

fn applied_result(command: &Command, fact: &PlaybackEvent, data: &Value) -> Result<Value, String> {
    if fact.playback_key != command.playback_key || fact.source_sample_rate == 0 {
        return Err("设备事实不属于原播放键或缺少采样率".into());
    }
    let pause = matches!(command.operation.as_str(), "pause" | "resume");
    if pause {
        if data.get("paused").and_then(Value::as_bool) != Some(command.operation == "pause")
            || fact.terminal_reason.is_some()
        {
            return Err("设备未确认原播放键的暂停状态".into());
        }
    } else if !terminal_is_known(fact) {
        return Err("原设备输出失败或终态未知".into());
    }
    let mut result = command.response("applied");
    result["snapshot"] = snapshot(fact);
    result["samples"] = serde_json::to_value(fact).map_err(|error| error.to_string())?;
    if pause {
        result["paused"] = data["paused"].clone();
    }
    if command.operation == "replace" {
        let prepared = data
            .get("replacement")
            .ok_or("替换受理回执缺少原设备事实")?;
        let start = prepared
            .get("started_device_time_us")
            .and_then(Value::as_u64)
            .ok_or("替换受理回执缺少设备开始时刻")?;
        let initial: PlaybackEvent = serde_json::from_value(data["playback_fact"].clone())
            .map_err(|_| "替换受理回执缺少原键采样事实")?;
        if initial.playback_key != fact.playback_key
            || initial.source_sample_rate != fact.source_sample_rate
            || initial.output_generation != fact.output_generation
            || initial.played_samples > fact.played_samples
        {
            return Err("替换受理与终态的原键采样事实不连续".into());
        }
        let rate = u64::from(fact.source_sample_rate);
        let range = [
            initial.played_samples.saturating_mul(1000) / rate,
            fact.played_samples.saturating_mul(1000) / rate,
        ];
        result["replacement"] = json!({"reason":fact.terminal_reason,
            "started_device_time_us":start,"finished_device_time_us":fact.device_time_us,
            "events_device_time_us":{"old_audio_silenced":fact.device_time_us},
            "attenuated_range_ms":range});
    }
    Ok(result)
}

fn cached_stop_fact(control: &RemotePlaybackControlState, key: &str) -> Option<PlaybackEvent> {
    control
        .media_results
        .values()
        .filter(|entry| entry.command.playback_key == key)
        .filter_map(|entry| {
            serde_json::from_value::<PlaybackEvent>(entry.result.get("samples")?.clone()).ok()
        })
        .find(terminal_is_known)
}

fn settle_control(
    control: &mut RemotePlaybackControlState,
    command: &Command,
    result: &Value,
) -> bool {
    if !command.matches(control) {
        return false;
    }
    let reset_endpoint = result["outcome"] == "applied"
        && command.fade_ms == 0
        && matches!(command.operation.as_str(), "stop" | "replace")
        && control.active_key.as_deref() == Some(command.playback_key.as_str());
    if matches!(command.operation.as_str(), "pause" | "resume") {
        // A late pause result belongs only to its captured key, never its successor.
        if control.active_key.as_deref() == Some(command.playback_key.as_str()) {
            if result["outcome"] == "applied" {
                control.paused = result["paused"] == true;
            } else if result["outcome"] == "unknown" {
                control.control_uncertain = true;
            }
        }
    } else if result["outcome"] == "applied" {
        remember_remote_stopped_key(control, &command.playback_key);
        let progress = serde_json::from_value::<PlaybackEvent>(result["samples"].clone())
            .ok()
            .map(|fact| client_progress(&fact));
        control.stopped_receipts.insert(
            command.playback_key.clone(),
            RemotePlaybackStopReceipt {
                snapshot: result["snapshot"].clone(),
                client_tts: progress,
            },
        );
        if control.active_key.as_deref() == Some(command.playback_key.as_str()) {
            control.active_key = None;
            control.paused = false;
        }
        control.client_tts.remove(&command.playback_key);

        control.samples.remove(&command.playback_key);
    }
    if control
        .pending_replacement
        .as_ref()
        .is_some_and(|item| item.replacement_id == command.command_id)
    {
        control.pending_replacement = None;
    }
    reset_endpoint
}

fn persist_result(state: &Desktop, result: &Value) {
    if let Ok(journal) = journal(state) {
        let saved = result.clone();
        tauri::async_runtime::spawn_blocking(move || {
            if let Err(error) = journal.record_media_result(&saved) {
                eprintln!("media receipt persistence: {error}");
            }
        });
    }
}

async fn publish_result(
    state: Arc<Desktop>,
    command: Command,
    result: Value,
    sender: tokio::sync::mpsc::Sender<MediaWriteCommand>,
    received_device_time_us: Option<u64>,
    scope: Arc<AtomicBool>,
) -> Result<(), String> {
    {
        let mut control = state.remote_playback_control.lock().await;
        if command.matches(&control)
            && scope.load(Ordering::Acquire)
            && Arc::ptr_eq(&scope, &control.media_owner.0)
        {
            if settle_control(&mut control, &command, &result) {
                state
                    .remote_playback_stop_epoch
                    .fetch_add(1, Ordering::AcqRel);
            }
            control.media_commands.remove(&command.command_id);
            if !control.media_results.contains_key(&command.command_id)
                && control.media_results.len() >= MAX_REMOTE_PLAYBACK_TOMBSTONES
            {
                if let Some(key) = control.media_results.keys().next().cloned() {
                    control.media_results.remove(&key);
                }
            }
            control.media_results.insert(
                command.command_id.clone(),
                SettledCommand {
                    command: command.clone(),
                    result: result.clone(),
                },
            );
        }
    }
    let mut diagnostic = command_diagnostic(&command, "result", received_device_time_us);
    diagnostic["state"] = result["outcome"].clone();
    client_event(&state, "client.playback_result", diagnostic);
    // Every produced outcome, including early rejects and reused terminal facts,
    // shares this background archive boundary. Physical action never waits on disk.
    persist_result(&state, &result);
    sender
        .send(MediaWriteCommand::Text(result.to_string()))
        .await
        .map_err(|_| "媒体发送已结束".into())
}

pub(super) async fn dispatch(
    state: Arc<Desktop>,
    identity: &client_tts_relay::MediaIdentity,
    scope: &Arc<AtomicBool>,
    value: Value,
    sender: tokio::sync::mpsc::Sender<MediaWriteCommand>,
) -> Result<(), String> {
    let command = Command::parse(value, identity)?;
    // Optional diagnostics never authorize or prevent the action. Source/native
    // playback timestamps stay in the actual result; none is renamed admission.
    let received_device_time_us =
        voice_desktop_common::wasapi_capture::monotonic_device_time_us().ok();
    client_event(
        &state,
        "client.playback_command",
        command_diagnostic(&command, "received", received_device_time_us),
    );
    let owner = native_owner(&state);
    let scope = scope.clone();
    let immediate = {
        let mut control = scoped_client_tts_playback_control(&state, identity, &scope).await?;
        if let Some(previous) = control.media_results.get(&command.command_id) {
            if previous.command != command {
                return Err("同一媒体命令编号不能改变原信封".into());
            }
            let result = previous.result.clone();
            drop(control);
            persist_result(&state, &result);
            tauri::async_runtime::spawn(async move {
                let _ = sender
                    .send(MediaWriteCommand::Text(result.to_string()))
                    .await;
            });
            return Ok(());
        }
        if let Some(previous) = control.media_commands.get(&command.command_id) {
            return if previous == &command {
                Ok(())
            } else {
                Err("同一媒体命令编号不能改变原信封".into())
            };
        }
        {
            control
                .media_commands
                .insert(command.command_id.clone(), command.clone());
            let stops = matches!(command.operation.as_str(), "stop" | "replace");
            let admission_pending = control.admissions.contains_key(&command.playback_key);
            let source_rate = control
                .client_tts
                .get(&command.playback_key)
                .filter(|entry| entry.accepted_samples == 0)
                .map(|entry| entry.sample_rate);
            if stops
                && source_rate.is_some()
                && !admission_pending
                && !remote_playback_key_is_terminal(&control, &command.playback_key)
            {
                // In particular, an in-flight provider with zero accepted samples
                // must be cancelled before returning; it may otherwise start later.
                cancel_provider(&mut control, &command.playback_key);
                remember_remote_replaced_key(&mut control, &command.playback_key);
                Some(
                    match voice_desktop_common::wasapi_capture::monotonic_device_time_us() {
                        Ok(now) => {
                            let fact =
                                zero_source_fact(&command.playback_key, source_rate.unwrap(), now);
                            let data = json!({"playback_fact":fact,"replacement":{"started_device_time_us":now,
                            "attenuated_range_ms":[0,0]}});
                            applied_result(&command, &fact, &data)
                                .unwrap_or_else(|error| unknown_result(&command, error))
                        }
                        Err(error) => unknown_result(&command, error),
                    },
                )
            } else if control.active_key.as_deref() != Some(command.playback_key.as_str())
                && !admission_pending
            {
                let fact = if command.operation == "stop" {
                    cached_stop_fact(&control, &command.playback_key)
                        .or_else(|| owner.as_ref().ok()?.terminal(&command.playback_key))
                } else {
                    None
                };
                if let Some(fact) = fact {
                    cancel_provider(&mut control, &command.playback_key);
                    Some(
                        applied_result(&command, &fact, &json!({}))
                            .unwrap_or_else(|error| unknown_result(&command, error)),
                    )
                } else {
                    let mut result = command.response(
                        if remote_playback_key_is_terminal(&control, &command.playback_key) {
                            "unknown"
                        } else {
                            "rejected"
                        },
                    );
                    result["error"] =
                        json!("原播放键已不再拥有设备输出，且没有可复用的原生终态事实");
                    Some(result)
                }
            } else if let Err(error) = &owner {
                if stops {
                    cancel_provider(&mut control, &command.playback_key);
                    remember_remote_replaced_key(&mut control, &command.playback_key);
                }
                Some(unknown_result(&command, error.clone()))
            } else {
                if stops {
                    remember_remote_replaced_key(&mut control, &command.playback_key);
                    cancel_provider(&mut control, &command.playback_key);
                    if command.fade_ms > 0 {
                        control.pending_replacement = Some(RemoteReplacementBinding {
                            replacement_id: command.command_id.clone(),
                            old_playback_key: command.playback_key.clone(),
                            successor_playback_key: command.successor_playback_key.clone(),
                            candidate_successor_key: None,
                            candidate_next_sample: 0,
                        });
                    }
                }
                None
            }
        }
    };
    if let Some(result) = immediate {
        tauri::async_runtime::spawn(async move {
            let _ = publish_result(
                state,
                command,
                result,
                sender,
                received_device_time_us,
                scope,
            )
            .await;
        });
        return Ok(());
    }
    let owner = owner.map_err(|error| error.to_string())?;
    // Register and write in media command order, using the existing IPC writer.
    // The same request's reply is observed asynchronously, never on this reader.
    let operation = if command.operation == "replace" && command.fade_ms == 0 {
        "stop"
    } else {
        command.operation.as_str()
    };
    let admission = owner.client.begin_playback_control_if_live(
        operation,
        &command.playback_key,
        &command.command_id,
        command.successor_playback_key.as_deref(),
        command.fade_ms,
        &scope,
    );
    if admission.is_ok() {
        client_event(
            &state,
            "client.playback_command",
            command_diagnostic(&command, "written", received_device_time_us),
        );
    }
    tauri::async_runtime::spawn(async move {
        let result = async {
            let mut data = admission?.wait_data(Duration::from_secs(3)).await?;
            client_event(&state,"client.playback_command",command_diagnostic(&command,"native_reply_received",received_device_time_us));
            let fact = if matches!(command.operation.as_str(), "pause" | "resume") {
                // This exact native reply already contains both facts; no follow-up IPC.
                serde_json::from_value(data["playback_fact"].clone()).map_err(|_| "设备受理回执缺少原播放事实".to_owned())?
            } else if let Some(fact) = serde_json::from_value::<PlaybackEvent>(data["playback_fact"].clone())
                .ok().filter(|fact|fact.terminal_reason.is_some()) {
                fact
            } else {
                owner.wait(&command.playback_key).await?
            };
            if command.operation == "replace" && command.fade_ms == 0 {
                data["replacement"] = json!({"started_device_time_us":fact.device_time_us,
                    "attenuated_range_ms":[fact.played_samples.saturating_mul(1000)/u64::from(fact.source_sample_rate).max(1),
                        fact.played_samples.saturating_mul(1000)/u64::from(fact.source_sample_rate).max(1)]});
            }
            applied_result(&command, &fact, &data)
        }.await.unwrap_or_else(|error| unknown_result(&command, error));
        let _ = publish_result(
            state,
            command,
            result,
            sender,
            received_device_time_us,
            scope,
        )
        .await;
    });
    Ok(())
}

fn command_diagnostic(command: &Command, state: &str, received: Option<u64>) -> Value {
    let mut value = json!({"command_id":command.command_id,"operation":command.operation,
        "device_id":command.device_id,"core_session_id":command.core_session_id,
        "stream_id":command.stream_id,"connection_generation":command.connection_generation,
        "executor_generation":command.executor_generation,"interaction_generation":command.interaction_generation,
        "playback_key":command.playback_key,"state":state});
    if let Some(time) = received {
        value["received_device_time_us"] = json!(time);
    }
    value
}

fn unknown_result(command: &Command, error: String) -> Value {
    let mut result = command.response("unknown");
    result["error"] = json!(error);
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    fn identity() -> client_tts_relay::MediaIdentity {
        client_tts_relay::MediaIdentity {
            device_id: "device-a".into(),
            core_session_id: "core-a".into(),
            connection_generation: 2,
            executor_generation: 3,
            interaction_generation: 4,
            stream_id: "stream-a".into(),
        }
    }

    fn wire(id: &str, operation: &str) -> Value {
        json!({"type":"media.playback.command",
            "protocol_version":voice_desktop_common::device_protocol::MEDIA_PROTOCOL_VERSION,
            "device_id":"device-a","core_session_id":"core-a",
            "connection_generation":2,"executor_generation":3,"interaction_generation":4,
            "stream_id":"stream-a","command_id":id,"operation":operation,
            "playback_key":"old","successor_playback_key":null,"fade_ms":0})
    }

    fn control() -> RemotePlaybackControlState {
        RemotePlaybackControlState {
            device_id: Some("device-a".into()),
            core_session_id: Some("core-a".into()),
            stream_id: Some("stream-a".into()),
            connection_generation: 2,
            executor_generation: 3,
            interaction_generation: 4,
            ..Default::default()
        }
    }

    fn fact() -> PlaybackEvent {
        PlaybackEvent {
            playback_key: "old".into(),
            source_sample_rate: 24_000,
            accepted_samples: 44_583,
            played_samples: 44_583,
            rendered_frames: 89_166,
            output_frames: 89_166,
            output_sample_rate: 48_000,
            output_generation: 9,
            input_finished: true,
            output_complete: true,
            device_time_us: 3_000_000,
            terminal_reason: Some("completed".into()),
        }
    }

    fn finished(fact: &PlaybackEvent) -> Value {
        json!({"type":"media.tts.finished","device_id":"device-a","core_session_id":"core-a",
            "connection_generation":2,"executor_generation":3,"interaction_generation":4,
            "stream_id":"stream-a","playback_key":fact.playback_key,"accepted_samples":fact.accepted_samples,
            "played_samples":fact.played_samples,"buffered_samples":0,"output_complete":true,
            "device_time_us":fact.device_time_us})
    }

    #[tokio::test]
    async fn more_than_256_normal_finishes_retire_only_their_own_live_source_and_reuse_real_close_fact(
    ) {
        let mut owned = control();
        let scope = owned.media_owner.0.clone();
        let mut last = fact();
        for index in 0..300 {
            let key = format!("natural-{index}");
            last.playback_key = key.clone();
            owned.active_key = Some(key.clone());
            owned.client_tts.insert(
                key.clone(),
                ClientTtsPlaybackLedger {
                    sample_rate: last.source_sample_rate,
                    accepted_samples: last.accepted_samples,
                    played_samples: last.played_samples,

                },
            );
            owned.samples.insert(
                key.clone(),
                (last.source_sample_rate, last.accepted_samples),
            );
            let admission = owned.admission(&key);
            assert!(retire_finished_owner(
                &mut owned,
                &scope,
                &finished(&last),
                Some(&last)
            ));
            assert!(!admission.load(Ordering::Acquire));
            assert!(owned.client_tts.is_empty());
            assert!(owned.admissions.is_empty());
            assert!(owned.samples.is_empty());
            assert!(owned.active_key.is_none());
            assert!(owned.stopped_receipts.len() <= MAX_REMOTE_PLAYBACK_TOMBSTONES);
        }
        let successor = owned.admission("successor");
        owned.active_key = Some("successor".into());
        owned.paused = true;
        assert!(retire_finished_owner(
            &mut owned,
            &scope,
            &finished(&last),
            Some(&last)
        ));
        assert_eq!(owned.active_key.as_deref(), Some("successor"));
        assert!(owned.paused);
        assert!(successor.load(Ordering::Acquire));
        let state = super::super::tests::replacement_test_desktop();
        *state.remote_playback_control.lock().await = owned;
        let closed = stop_client_source_with_facts(
            state,
            &identity(),
            &scope,
            &last.playback_key,
            false,
            None,
            async { panic!("normal completed provider close must not wait for another terminal") },
            |_| async { panic!("normal completed provider close must not issue another stop") },
        )
        .await
        .unwrap();
        assert!(closed.output_complete);
        assert_eq!(closed.played_samples, 44_583);
        let mut new_owner = control();
        new_owner.active_key = Some(last.playback_key.clone());
        assert!(!retire_finished_owner(
            &mut new_owner,
            &scope,
            &finished(&last),
            Some(&last)
        ));
        assert_eq!(
            new_owner.active_key.as_deref(),
            Some(last.playback_key.as_str())
        );
    }

    #[tokio::test]
    async fn a_written_unacknowledged_first_frame_cannot_take_the_zero_sample_stop_shortcut() {
        let state = super::super::tests::replacement_test_desktop();
        let mut current = control();
        current.client_tts.insert(
            "old".into(),
            ClientTtsPlaybackLedger {
                sample_rate: 24_000,
                accepted_samples: 0,
                played_samples: 0,

            },
        );
        let admission = current.admission("old");
        let stopped_admission = admission.clone();
        assert!(current.active_key.is_none());
        let scope = current.media_owner.0.clone();
        *state.remote_playback_control.lock().await = current;
        let mut actual = fact();
        actual.accepted_samples = 640;
        actual.played_samples = 320;
        actual.output_complete = false;
        actual.input_finished = false;
        actual.terminal_reason = Some("stopped".into());
        let stopped = stop_client_source_with_facts(
            state.clone(),
            &identity(),
            &scope,
            "old",
            false,
            None,
            async { panic!("hardstop must not wait for a separate observer") },
            move |scope| async move {
                assert!(scope.load(Ordering::Acquire));
                assert!(!stopped_admission.load(Ordering::Acquire));
                Ok(actual)
            },
        )
        .await
        .unwrap();
        assert_eq!(stopped.accepted_samples, 640);
        assert_eq!(stopped.played_samples, 320);
        assert!(!admission.load(Ordering::Acquire));
        assert!(state
            .remote_playback_control
            .lock()
            .await
            .stopped_receipts
            .contains_key("old"));
    }

    #[tokio::test]
    async fn a_revoked_pending_first_frame_cannot_later_be_mistaken_for_never_written_audio() {
        let state = super::super::tests::replacement_test_desktop();
        let mut current = control();
        current.client_tts.insert(
            "old".into(),
            ClientTtsPlaybackLedger {
                sample_rate: 24_000,
                accepted_samples: 0,
                played_samples: 0,

            },
        );
        let admission = current.admission("old");
        remember_remote_replaced_key(&mut current, "old");
        assert!(!admission.load(Ordering::Acquire));
        assert!(current.admissions.is_empty());
        let scope = current.media_owner.0.clone();
        *state.remote_playback_control.lock().await = current;
        let error = stop_client_source_with_facts(
            state.clone(),
            &identity(),
            &scope,
            "old",
            false,
            None,
            async { panic!("there is no terminal observation yet") },
            |_| async { panic!("this close must not invent a new physical owner") },
        )
        .await
        .unwrap_err();
        assert!(error.contains("没有原生终态事实"));
        let (sender, mut messages) = tokio::sync::mpsc::channel(1);
        dispatch(
            state.clone(),
            &identity(),
            &scope,
            wire("second-stop", "stop"),
            sender,
        )
        .await
        .unwrap();
        let MediaWriteCommand::Text(message) = messages.recv().await.unwrap() else {
            panic!("expected original command result")
        };
        let result: Value = serde_json::from_str(&message).unwrap();
        assert_eq!(result["outcome"], "unknown");
        assert!(result.get("samples").is_none());
        assert!(state
            .remote_playback_control
            .lock()
            .await
            .stopped_receipts
            .is_empty());
        // Once the original worker supplies a real terminal, the same close
        // uses that fact even though the ledger never committed its first reply.
        let actual = fact();
        let progress = stop_client_source_with_facts(
            state,
            &identity(),
            &scope,
            "old",
            false,
            Some(actual),
            async { panic!("cached native facts need no observer") },
            |_| async { panic!("cached native facts need no second stop") },
        )
        .await
        .unwrap();
        assert_eq!(progress.accepted_samples, 44_583);
        assert_eq!(progress.played_samples, 44_583);
    }

    #[tokio::test]
    async fn an_old_reader_or_provider_cannot_recapture_a_same_identity_successor_scope() {
        let state = super::super::tests::replacement_test_desktop();
        let old = control();
        let old_scope = old.media_owner.0.clone();
        drop(old);
        let mut successor = control();
        let cancellation =
            voice_desktop_common::client_tts::MiniMaxTtsCancellation::pending_for_test();
        successor.active_key = Some("old".into());
        successor.client_tts_cancellation = Some(("old".into(), vec![cancellation.clone()]));
        successor.client_tts.insert(
            "old".into(),
            ClientTtsPlaybackLedger {
                sample_rate: 24_000,
                accepted_samples: 0,
                played_samples: 0,

            },
        );
        let live = successor.admission("old");
        *state.remote_playback_control.lock().await = successor;
        let (sender, mut messages) = tokio::sync::mpsc::channel(1);
        assert!(dispatch(
            state.clone(),
            &identity(),
            &old_scope,
            wire("old-reader", "stop"),
            sender
        )
        .await
        .is_err());
        assert!(messages.try_recv().is_err());
        assert!(stop_client_source_with_facts(
            state.clone(),
            &identity(),
            &old_scope,
            "old",
            false,
            Some(fact()),
            async { panic!("old scope must not observe a successor") },
            |_| async { panic!("old scope must not stop a successor") }
        )
        .await
        .is_err());
        assert!(!cancellation.is_cancelled());
        assert!(live.load(Ordering::Acquire));
        let current = state.remote_playback_control.lock().await;
        assert_eq!(current.active_key.as_deref(), Some("old"));
        assert!(current.media_commands.is_empty());
        assert!(current.stopped_receipts.is_empty());
    }

    #[test]
    fn command_binds_original_media_identity_and_rejects_nonidentical_duplicate_body() {
        let original = Command::parse(wire("one", "stop"), &identity()).unwrap();
        let mut other = wire("one", "stop");
        other["fade_ms"] = 120.into();
        assert_ne!(original, Command::parse(other, &identity()).unwrap());
        let mut other = wire("one", "stop");
        other["stream_id"] = "different-stream".into();
        assert!(Command::parse(other, &identity()).is_err());
        let mut other = wire("one", "stop");
        other["playback_key"] = "bad\nkey".into();
        assert!(Command::parse(other, &identity()).is_err());
    }

    #[test]
    fn diagnostic_timing_is_optional_and_never_substitutes_a_terminal_or_zero_timestamp() {
        let command = Command::parse(wire("one", "stop"), &identity()).unwrap();
        let missing = command_diagnostic(&command, "received", None);
        assert!(missing.get("received_device_time_us").is_none());
        assert!(missing.get("admitted_device_time_us").is_none());
        let written = command_diagnostic(&command, "written", Some(1234));
        assert_eq!(written["received_device_time_us"], 1234);
        assert_eq!(written["state"], "written");
        assert_eq!(written["command_id"], "one");
        assert!(written.get("admitted_device_time_us").is_none());
    }

    #[test]
    fn applied_results_keep_exact_source_samples_and_do_not_accept_device_failure() {
        let command = Command::parse(wire("one", "stop"), &identity()).unwrap();
        let mut fact = fact();
        let result = applied_result(&command, &fact, &json!({})).unwrap();
        assert_eq!(result["samples"]["played_samples"], 44_583);
        assert_eq!(result["samples"]["output_generation"], 9);
        fact.terminal_reason = Some("device_failed".into());
        assert!(applied_result(&command, &fact, &json!({})).is_err());
        fact.terminal_reason = None;
        assert!(applied_result(&command, &fact, &json!({})).is_err());
    }

    #[test]
    fn pause_uses_native_reply_state_and_original_fact_without_an_extra_query() {
        let command = Command::parse(wire("one", "pause"), &identity()).unwrap();
        let mut fact = fact();
        fact.terminal_reason = None;
        let result = applied_result(&command, &fact, &json!({"paused":true})).unwrap();
        assert_eq!(result["paused"], true);
        assert_eq!(result["samples"]["played_samples"], 44_583);
        assert!(applied_result(&command, &fact, &json!({"paused":false})).is_err());
        assert!(applied_result(&command, &fact, &json!({})).is_err());
    }

    #[test]
    fn replacement_range_uses_native_admission_and_terminal_source_positions() {
        let mut value = wire("one", "replace");
        value["successor_playback_key"] = "new".into();
        value["fade_ms"] = 120.into();
        let command = Command::parse(value, &identity()).unwrap();
        let terminal = fact();
        let mut initial = terminal.clone();
        initial.played_samples = 24_000;
        initial.terminal_reason = None;
        let data = json!({"playback_fact":initial,"replacement":{
            "started_device_time_us":2_900_000,"attenuated_range_ms":[0,120]}});
        let result = applied_result(&command, &terminal, &data).unwrap();
        assert_eq!(
            result["replacement"]["attenuated_range_ms"],
            json!([1000, 1857])
        );
        assert_eq!(result["samples"]["played_samples"], 44_583);
        assert!(applied_result(
            &command,
            &terminal,
            &json!({"replacement":{
            "started_device_time_us":2_900_000,"attenuated_range_ms":[0,120]}})
        )
        .is_err());
    }

    #[test]
    fn old_terminal_or_pause_never_clears_or_changes_a_successor_key() {
        let mut control = control();
        control.active_key = Some("new".into());
        control.paused = true;
        control.pending_replacement = Some(RemoteReplacementBinding {
            replacement_id: "new-command".into(),
            old_playback_key: "new".into(),
            successor_playback_key: None,
            candidate_successor_key: None,
            candidate_next_sample: 0,
        });
        let stop = Command::parse(wire("one", "stop"), &identity()).unwrap();
        let result = applied_result(&stop, &fact(), &json!({})).unwrap();
        assert!(!settle_control(&mut control, &stop, &result));
        assert_eq!(control.active_key.as_deref(), Some("new"));
        assert!(control.paused);
        assert_eq!(
            control.pending_replacement.as_ref().unwrap().replacement_id,
            "new-command"
        );
        let resume = Command::parse(wire("two", "resume"), &identity()).unwrap();
        settle_control(
            &mut control,
            &resume,
            &unknown_result(&resume, "worker lost".into()),
        );
        assert!(control.paused);
        assert!(!control.control_uncertain);
    }

    #[test]
    fn only_the_still_active_original_hard_stop_owner_resets_endpoint_start_state() {
        let command = Command::parse(wire("one", "stop"), &identity()).unwrap();
        let mut original = control();
        original.active_key = Some("old".into());
        let mut terminal = fact();
        terminal.terminal_reason = Some("stopped".into());
        let result = applied_result(&command, &terminal, &json!({})).unwrap();
        assert!(settle_control(&mut original, &command, &result));
        assert!(original.active_key.is_none());
        let mut successor = control();
        successor.active_key = Some("new".into());
        assert!(!settle_control(&mut successor, &command, &result));
        assert_eq!(successor.active_key.as_deref(), Some("new"));
        let mut other_stream = control();
        other_stream.active_key = Some("old".into());
        other_stream.stream_id = Some("new-stream".into());
        assert!(!settle_control(&mut other_stream, &command, &result));
        assert_eq!(other_stream.active_key.as_deref(), Some("old"));
    }

    #[tokio::test]
    async fn zero_sample_stop_cancels_pending_provider_and_reuses_the_original_result() {
        let state = super::super::tests::replacement_test_desktop();
        let cancellation =
            voice_desktop_common::client_tts::MiniMaxTtsCancellation::pending_for_test();
        let mut initial = control();
        initial.active_key = Some("new".into());
        initial.paused = true;
        initial.client_tts_cancellation = Some(("old".into(), vec![cancellation.clone()]));
        initial.client_tts.insert(
            "old".into(),
            ClientTtsPlaybackLedger {
                sample_rate: 24_000,
                accepted_samples: 0,
                played_samples: 0,

            },
        );
        let scope = initial.media_owner.0.clone();
        *state.remote_playback_control.lock().await = initial;
        let (sender, mut results) = tokio::sync::mpsc::channel(4);
        dispatch(
            state.clone(),
            &identity(),
            &scope,
            wire("one", "stop"),
            sender.clone(),
        )
        .await
        .unwrap();
        let MediaWriteCommand::Text(first) = results.recv().await.unwrap() else {
            panic!("expected text result")
        };
        let first: Value = serde_json::from_str(&first).unwrap();
        assert_eq!(first["outcome"], "applied");
        assert_eq!(first["samples"]["accepted_samples"], 0);
        assert_eq!(first["samples"]["played_samples"], 0);
        assert!(cancellation.is_cancelled());
        let current = state.remote_playback_control.lock().await;
        assert_eq!(current.active_key.as_deref(), Some("new"));
        assert!(current.paused);
        assert!(current.replaced_keys.contains("old"));
        assert!(!current.client_tts.contains_key("old"));
        drop(current);
        dispatch(
            state.clone(),
            &identity(),
            &scope,
            wire("one", "stop"),
            sender.clone(),
        )
        .await
        .unwrap();
        let MediaWriteCommand::Text(replayed) = results.recv().await.unwrap() else {
            panic!("expected replay")
        };
        assert_eq!(serde_json::from_str::<Value>(&replayed).unwrap(), first);
        let mut conflicting = wire("one", "stop");
        conflicting["fade_ms"] = 120.into();
        assert!(
            dispatch(state.clone(), &identity(), &scope, conflicting, sender)
                .await
                .is_err()
        );
        assert_eq!(
            state
                .remote_playback_control
                .lock()
                .await
                .media_results
                .len(),
            1
        );
    }

    #[tokio::test]
    async fn early_reject_and_cached_terminal_use_the_background_receipt_journal() {
        use voice_desktop_common::ssh_device::{RemoteDeviceTask, RemoteDeviceTaskResult};
        let state = super::super::tests::replacement_test_desktop();
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../../.local/tmp")
            .join(format!(
                "media-control-{}",
                voice_desktop_common::workspace::new_id()
            ));
        let data = root.join("data");
        *state.context.lock().unwrap() = Some(LaunchContext {
            channel: voice_desktop_common::LaunchChannel::Product,
            workspace_id: "media-receipts-test".into(),
            install: root.clone(),
            program: root.clone(),
            data: data.clone(),
            python: root.join("missing-python.exe"),
            models: None,
            webview2: None,
            dsh: None,
            node: None,
            dev: false,
            diagnostic: false,
        });
        let task_journal = state.receipt_journal_for(&data).unwrap();
        assert!(Arc::ptr_eq(&task_journal, &journal(&state).unwrap()));
        let task_write = tokio::task::spawn_blocking(move || {
            let task = RemoteDeviceTask {
                request_id: "task-a".into(), task_id: "task-a".into(), device_id: "device-a".into(),
                core_session_id: "core-a".into(), connection_generation: 1, executor_generation: 1,
                sequence: 1, operation: "notify".into(), arguments: json!({}),
            };
            let outcome = RemoteDeviceTaskResult { succeeded: true, result: json!({"ok":true}), material: None };
            task_journal.record(&task, &outcome).unwrap()
        });
        let mut initial = control();
        let old = Command::parse(wire("previous", "stop"), &identity()).unwrap();
        initial.media_results.insert(
            "previous".into(),
            SettledCommand {
                result: applied_result(&old, &fact(), &json!({})).unwrap(),
                command: old,
            },
        );
        let scope = initial.media_owner.0.clone();
        *state.remote_playback_control.lock().await = initial;
        let (sender, mut results) = tokio::sync::mpsc::channel(4);
        dispatch(
            state.clone(),
            &identity(),
            &scope,
            wire("cached", "stop"),
            sender.clone(),
        )
        .await
        .unwrap();
        let MediaWriteCommand::Text(cached) = results.recv().await.unwrap() else {
            panic!("expected terminal")
        };
        assert_eq!(
            serde_json::from_str::<Value>(&cached).unwrap()["samples"]["played_samples"],
            44_583
        );
        let mut rejected = wire("rejected", "pause");
        rejected["playback_key"] = "foreign".into();
        dispatch(state.clone(), &identity(), &scope, rejected, sender)
            .await
            .unwrap();
        let MediaWriteCommand::Text(rejected) = results.recv().await.unwrap() else {
            panic!("expected rejection")
        };
        assert_eq!(
            serde_json::from_str::<Value>(&rejected).unwrap()["outcome"],
            "rejected"
        );
        let journal = journal(&state).unwrap();
        tokio::time::timeout(Duration::from_secs(3), async {
            loop {
                let results = journal
                    .pending_media_results_for_device("device-a")
                    .unwrap();
                if results.len() == 2 {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        let recorded = task_write.await.unwrap();
        let reopened = voice_desktop_common::device_receipts::DeviceTaskReceiptJournal::new(data);
        assert_eq!(reopened.pending_for_device("device-a").unwrap(), vec![recorded]);
        assert_eq!(reopened.pending_media_results_for_device("device-a").unwrap().len(), 2);
        std::fs::remove_dir_all(root).unwrap();
    }
}
