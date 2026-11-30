//! Event-driven native capture uplink. The worker and network writer share one 64-frame budget.
use super::*;
use voice_desktop_common::device_worker::{CaptureEvent, WorkerCaptureFrame};

pub(super) struct NativeCapturePacket {
    pub stream_id: String,
    pub bytes: Arc<Vec<u8>>,
    pub budget: Option<Arc<tokio::sync::OwnedSemaphorePermit>>,
}

#[derive(Default)]
struct CaptureCursor {
    generation: u64,
    sequence_base: u64,
    sample_base: u64,
    next_sequence: u64,
    next_sample: u64,
    gap_pending: bool,
}

impl CaptureCursor {
    fn started(&mut self, status: &serde_json::Value) -> Result<u64, String> {
        let generation = status["capture_generation"]
            .as_u64()
            .ok_or("设备采集启动缺少代次")?;
        self.generation = generation;
        self.sequence_base = self.next_sequence;
        self.sample_base = self.next_sample;
        Ok(generation)
    }

    fn reset_stream(&mut self) {
        self.next_sequence = 0;
        self.next_sample = 0;
        self.gap_pending = false;
    }

    fn map_frame(&mut self, mut frame: WorkerCaptureFrame) -> Option<WorkerCaptureFrame> {
        if frame.capture_generation != self.generation {
            return None;
        }
        frame.sequence = frame.sequence.saturating_add(self.sequence_base);
        frame.start_sample = frame.start_sample.saturating_add(self.sample_base);
        self.next_sequence = frame.sequence.saturating_add(1);
        self.next_sample = frame.start_sample.saturating_add(320);
        frame.discontinuity_before |= std::mem::take(&mut self.gap_pending);
        Some(frame)
    }
}

enum CaptureRead {
    StateChanged,
    Event(Option<CaptureEvent>),
}

async fn next_capture_event(
    requested: &mut tokio::sync::watch::Receiver<Option<(bool, String)>>,
    events: &Arc<tokio::sync::Mutex<tokio::sync::mpsc::Receiver<CaptureEvent>>>,
) -> CaptureRead {
    if requested.has_changed().unwrap_or(true) {
        return CaptureRead::StateChanged;
    }
    tokio::select! {
        _ = requested.changed() => CaptureRead::StateChanged,
        event = async { events.lock().await.recv().await } => CaptureRead::Event(event),
    }
}

fn encode_capture_packet(
    identity: &client_tts_relay::MediaIdentity,
    capture_stream_id: &str,
    frame: &WorkerCaptureFrame,
    audio_codec: voice_desktop_common::device_protocol::AudioCodec,
    payload: &[u8],
    source_pcm_all_zero: bool,
) -> Result<Vec<u8>, String> {
    use voice_desktop_common::device_protocol::{
        AudioProcessingHealth, AudioProcessingMetadata, MediaHeader, NullableMetadata,
    };
    let state = match frame.audio_processing.state.as_str() {
        "ready" => AudioProcessingHealth::Ready,
        "degraded" => AudioProcessingHealth::Degraded,
        "error" => AudioProcessingHealth::Error,
        _ => AudioProcessingHealth::Unavailable,
    };
    let header = MediaHeader {
        protocol_version: voice_desktop_common::device_protocol::MEDIA_PROTOCOL_VERSION,
        device_id: identity.device_id.clone(),
        core_session_id: identity.core_session_id.clone(),
        connection_generation: identity.connection_generation,
        executor_generation: identity.executor_generation,
        interaction_generation: identity.interaction_generation,
        stream_id: capture_stream_id.to_owned(),
        sequence: frame.sequence,
        start_sample: frame.start_sample,
        sample_count: 320,
        device_time_us: frame.device_time_us,
        audio_codec,
        source_pcm_all_zero,
        discontinuity_before: frame.discontinuity_before,
        audio_processing: AudioProcessingMetadata {
            state,
            near_end_voice: NullableMetadata(frame.audio_processing.near_end_voice),
            protected_interruption_available: frame
                .audio_processing
                .protected_interruption_available,
            reverse_generation: frame.audio_processing.reverse_generation,
            error: NullableMetadata(frame.audio_processing.error.clone()),
            fields: Default::default(),
        },
    };
    voice_desktop_common::device_protocol::encode_frame(&header, payload)
}

pub(super) async fn run_remote_capture_uplink(
    state: Arc<Desktop>,
    mut requested: tokio::sync::watch::Receiver<Option<(bool, String)>>,
    audio_sender: tokio::sync::mpsc::Sender<NativeCapturePacket>,
    physical_capture: Arc<AtomicBool>,
    identity: client_tts_relay::MediaIdentity,
    uplink_codec: voice_desktop_common::device_protocol::AudioCodec,
    encoder_pre_skip_samples: u32,
) -> Result<(), String> {
    let events = {
        let slot = state
            .device_worker
            .lock()
            .map_err(|_| "设备工作进程不可用")?;
        slot.as_ref()
            .ok_or("设备工作进程尚未启动")?
            .capture_events()
    };
    #[cfg(feature = "native-audio")]
    let mut encoder = match uplink_codec {
        voice_desktop_common::device_protocol::AudioCodec::Pcm => None,
        voice_desktop_common::device_protocol::AudioCodec::Opus => {
            Some(OpusEncoderWorker::start(encoder_pre_skip_samples)?)
        }
    };
    let mut capture_stream_id = identity.stream_id.clone();
    let mut active = false;
    let mut started = false;
    let mut generation = 0;
    let mut retry_at = Instant::now();
    let mut cursor = CaptureCursor::default();
    let mut last_failure = None;
    let result = async {
        loop {
            if requested.has_changed().is_err() { break; }
            let Some((desired, stream_id)) = requested.borrow_and_update().clone() else { break; };
            let changed = stream_id != capture_stream_id;
            if desired != active || changed {
                if started && (!desired || changed) {
                    device_worker_action(state.clone(), move |worker| worker.capture_stop_for_generation(generation)).await?;
                    started = false;
                    physical_capture.store(false,Ordering::Release);
                }
                if changed {
                    #[cfg(feature = "native-audio")]
                    if desired && uplink_codec == voice_desktop_common::device_protocol::AudioCodec::Opus {
                        encoder = Some(OpusEncoderWorker::start(encoder_pre_skip_samples)?);
                    }
                    cursor.reset_stream();
                }
                capture_stream_id = stream_id;
                active = desired;
                retry_at = Instant::now();
                last_failure = None;
                client_event(&state,"client.capture_state",serde_json::json!({"device_id":identity.device_id,
                    "stream_id":identity.stream_id,"capture_stream_id":capture_stream_id,
                    "state":if desired {"requested"} else {"stopped"}}));
            }
            if !active {
                if requested.changed().await.is_err() { break; }
                continue;
            }
            if !started {
                if Instant::now() < retry_at {
                    tokio::select! { _ = requested.changed() => {}, _ = tokio::time::sleep_until(retry_at.into()) => {} }
                    continue;
                }
                match device_worker_action(state.clone(),|worker| worker.capture_start()).await {
                    Ok(status) => {
                        generation = cursor.started(&status)?;
                        started = true;
                        physical_capture.store(true,Ordering::Release);
                        last_failure = None;
                        client_event(&state,"client.capture_state",serde_json::json!({"device_id":identity.device_id,
                            "stream_id":identity.stream_id,"capture_stream_id":capture_stream_id,"state":"started"}));
                    }
                    Err(error) => {
                        if last_failure.as_ref() != Some(&error) {
                            client_event(&state,"client.capture_unavailable",serde_json::json!({"device_id":identity.device_id,
                                "stream_id":identity.stream_id,"capture_stream_id":capture_stream_id,"reason":error}));
                        }
                        last_failure = Some(error);
                        retry_at = Instant::now()+Duration::from_secs(1);
                        continue;
                    }
                }
            }
            let event = match next_capture_event(&mut requested,&events).await {
                CaptureRead::StateChanged => continue,
                CaptureRead::Event(event) => event,
            };
            let Some(event) = event else { return Err("设备采集事件管道已关闭".to_owned()); };
            let mut frame = match event {
                CaptureEvent::Frame(frame) => match cursor.map_frame(frame) {
                    Some(frame) => frame,
                    None => continue,
                },
                CaptureEvent::Stopped {capture_generation} | CaptureEvent::Failed {capture_generation,..}
                    if capture_generation != generation => continue,
                CaptureEvent::Stopped {..} | CaptureEvent::Failed {..} => {
                    let _ = device_worker_action(state.clone(),move |worker| worker.capture_stop_for_generation(generation)).await;
                    started = false;
                    physical_capture.store(false,Ordering::Release);
                    cursor.gap_pending = true;
                    retry_at = Instant::now()+Duration::from_secs(1);
                    continue;
                }
            };
            #[cfg(feature = "native-audio")]
            let (payload, source_pcm_all_zero) = match encoder.as_ref() {
                Some(encoder) => encoder.encode(frame.pcm.clone()).await?,
                None => (frame.pcm.clone(), false),
            };
            #[cfg(not(feature = "native-audio"))]
            let (payload, source_pcm_all_zero) = (frame.pcm.clone(), false);
            let bytes = encode_capture_packet(&identity,&capture_stream_id,&frame,uplink_codec,&payload,source_pcm_all_zero)?;
            let packet = NativeCapturePacket {stream_id:capture_stream_id.clone(),bytes:Arc::new(bytes),budget:frame.budget.take()};
            match audio_sender.try_send(packet) {
                Ok(()) => {},
                Err(tokio::sync::mpsc::error::TrySendError::Full(_)) => cursor.gap_pending = true,
                Err(tokio::sync::mpsc::error::TrySendError::Closed(_)) => break,
            }
        }
        Ok(())
    }.await;
    physical_capture.store(false, Ordering::Release);
    if started {
        let stopped = device_worker_action(state, move |worker| {
            worker.capture_stop_for_generation(generation)
        })
        .await;
        if result.is_ok() {
            return stopped;
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use voice_desktop_common::{
        device_protocol::{decode_frame, AudioCodec, AudioProcessingHealth},
        device_worker::ProcessingEvidence,
    };

    fn frame(generation: u64, sequence: u64) -> WorkerCaptureFrame {
        WorkerCaptureFrame {
            capture_generation: generation,
            sequence,
            start_sample: sequence * 320,
            device_time_us: 20_000 + sequence * 20_000,
            discontinuity_before: false,
            pcm: vec![0; 640],
            budget: None,
            audio_processing: ProcessingEvidence {
                state: "ready".into(),
                near_end_voice: Some(true),
                protected_interruption_available: true,
                reverse_generation: 7,
                error: None,
            },
        }
    }

    fn identity() -> client_tts_relay::MediaIdentity {
        client_tts_relay::MediaIdentity {
            device_id: "device-a".into(),
            core_session_id: "core-a".into(),
            stream_id: "media-a".into(),
            connection_generation: 2,
            executor_generation: 3,
            interaction_generation: 4,
        }
    }

    #[test]
    fn endpoint_recovery_keeps_positions_and_discards_retired_generation_events() {
        let mut cursor = CaptureCursor::default();
        assert_eq!(
            cursor
                .started(&serde_json::json!({"capture_generation":11}))
                .unwrap(),
            11
        );
        assert_eq!(cursor.map_frame(frame(11, 0)).unwrap().sequence, 0);
        assert_eq!(cursor.map_frame(frame(11, 1)).unwrap().start_sample, 320);
        cursor.gap_pending = true;
        cursor
            .started(&serde_json::json!({"capture_generation":12}))
            .unwrap();
        assert!(cursor.map_frame(frame(11, 2)).is_none());
        let recovered = cursor.map_frame(frame(12, 0)).unwrap();
        assert_eq!((recovered.sequence, recovered.start_sample), (2, 640));
        assert!(recovered.discontinuity_before);
        let continuous = cursor.map_frame(frame(12, 1)).unwrap();
        assert_eq!((continuous.sequence, continuous.start_sample), (3, 960));
        assert!(!continuous.discontinuity_before);
        cursor.reset_stream();
        cursor
            .started(&serde_json::json!({"capture_generation":13}))
            .unwrap();
        let successor = cursor.map_frame(frame(13, 0)).unwrap();
        assert_eq!((successor.sequence, successor.start_sample), (0, 0));
    }

    #[test]
    fn capture_readiness_requires_the_workers_actual_generation() {
        let mut cursor = CaptureCursor::default();
        assert!(cursor
            .started(&serde_json::json!({"capturing":true}))
            .is_err());
        assert_eq!(cursor.generation, 0);
        cursor
            .started(&serde_json::json!({"capture_generation":4}))
            .unwrap();
        assert_eq!(cursor.map_frame(frame(4, 0)).unwrap().sequence, 0);
    }

    #[tokio::test]
    async fn capture_event_wait_is_cancelled_by_owner_without_a_pull_request() {
        let (_sender, events) = tokio::sync::mpsc::channel(65);
        let events = Arc::new(tokio::sync::Mutex::new(events));
        let (requested, mut capture) = tokio::sync::watch::channel(Some((true, "input-a".into())));
        let next = tokio::spawn(async move { next_capture_event(&mut capture, &events).await });
        tokio::task::yield_now().await;
        assert!(!next.is_finished());
        requested.send_replace(None);
        assert!(matches!(
            tokio::time::timeout(Duration::from_millis(200), next)
                .await
                .unwrap()
                .unwrap(),
            CaptureRead::StateChanged
        ));
    }

    #[tokio::test]
    async fn capture_events_drain_ready_frames_and_reuse_the_receiver_after_reconfiguration() {
        let (sender, events) = tokio::sync::mpsc::channel(65);
        let events = Arc::new(tokio::sync::Mutex::new(events));
        let (requested, mut capture) = tokio::sync::watch::channel(Some((true, "input-a".into())));
        for sequence in 0..64 {
            sender
                .try_send(CaptureEvent::Frame(frame(1, sequence)))
                .unwrap();
        }
        tokio::time::timeout(Duration::from_millis(200), async {
            for sequence in 0..64 {
                match next_capture_event(&mut capture, &events).await {
                    CaptureRead::Event(Some(CaptureEvent::Frame(frame))) => {
                        assert_eq!(frame.sequence, sequence)
                    }
                    _ => panic!("ready capture frame was lost"),
                }
            }
        })
        .await
        .unwrap();
        requested.send_replace(Some((true, "input-b".into())));
        assert!(matches!(
            next_capture_event(&mut capture, &events).await,
            CaptureRead::StateChanged
        ));
        capture.borrow_and_update();
        sender.try_send(CaptureEvent::Frame(frame(2, 0))).unwrap();
        assert!(matches!(
            next_capture_event(&mut capture, &events).await,
            CaptureRead::Event(Some(CaptureEvent::Frame(WorkerCaptureFrame {
                capture_generation: 2,
                ..
            })))
        ));
        drop(sender);
        assert!(matches!(
            next_capture_event(&mut capture, &events).await,
            CaptureRead::Event(None)
        ));
    }

    #[test]
    fn typed_pcm_packet_preserves_same_frame_evidence_without_chinese_labels() {
        let identity = identity();
        let mut source = frame(1, 3);
        for (state, health) in [
            ("ready", AudioProcessingHealth::Ready),
            ("degraded", AudioProcessingHealth::Degraded),
            ("error", AudioProcessingHealth::Error),
            ("unavailable", AudioProcessingHealth::Unavailable),
        ] {
            source.audio_processing.state = state.into();
            if state != "ready" {
                source.audio_processing.near_end_voice = None;
                source.audio_processing.protected_interruption_available = false;
                source.audio_processing.error = Some("前处理降级".into());
            }
            let packet =
                encode_capture_packet(&identity, "input-a", &source, AudioCodec::Pcm, &source.pcm, false)
                    .unwrap();
            let (header, pcm) = decode_frame(&packet).unwrap();
            assert_eq!(pcm, source.pcm);
            assert_eq!(header.sequence, 3);
            assert_eq!(header.start_sample, 960);
            assert_eq!(header.sample_count, 320);
            assert_eq!(header.audio_processing.state, health);
            assert_eq!(header.audio_processing.reverse_generation, 7);
            assert_eq!(
                header.audio_processing.near_end_voice.0,
                source.audio_processing.near_end_voice
            );
            assert!(header.audio_processing.fields.is_empty());
        }
    }

    #[cfg(feature = "native-audio")]
    #[tokio::test]
    async fn typed_opus_packet_uses_the_owned_encoder_and_keeps_exact_frame_metadata() {
        use voice_desktop_common::native_opus::{OpusDecoder, OpusEncoder};
        let pre_skip = OpusEncoder::new(16_000, None).unwrap().lookahead_samples();
        let encoder = OpusEncoderWorker::start(pre_skip).unwrap();
        let mut decoder = OpusDecoder::new(16_000).unwrap();
        for sequence in 0..8 {
            let mut source = frame(1, sequence);
            source.pcm = (0..320_u64)
                .flat_map(|index| {
                    let sample = (8_000.0_f64
                        * (2.0 * std::f64::consts::PI * 330.0 * (sequence * 320 + index) as f64
                            / 16_000.0)
                            .sin()) as i16;
                    sample.to_le_bytes()
                })
                .collect();
            let (payload, source_pcm_all_zero) = encoder.encode(source.pcm.clone()).await.unwrap();
            let packet =
                encode_capture_packet(&identity(), "input-a", &source, AudioCodec::Opus, &payload, source_pcm_all_zero)
                    .unwrap();
            let (header, payload) = decode_frame(&packet).unwrap();
            assert_eq!(header.audio_codec, AudioCodec::Opus);
            assert_eq!(
                (header.sequence, header.start_sample, header.sample_count),
                (sequence, sequence * 320, 320)
            );
            assert_eq!(header.audio_processing.reverse_generation, 7);
            assert_eq!(decoder.decode(payload).unwrap().len(), 320);
        }
    }

    #[cfg(feature = "native-audio")]
    #[tokio::test]
    async fn opus_zero_fact_is_from_original_pcm_and_never_from_voice_classification() {
        use voice_desktop_common::native_opus::OpusEncoder;
        let encoder = OpusEncoderWorker::start(OpusEncoder::new(16_000,None).unwrap().lookahead_samples()).unwrap();
        for (pcm,expected) in [(vec![0;640],true),([1_i16,-1].repeat(160).into_iter().flat_map(i16::to_le_bytes).collect(),false)] {
            let mut source=frame(1,0);
            source.pcm=pcm;
            source.audio_processing.near_end_voice=Some(false);
            let (payload,zero)=encoder.encode(source.pcm.clone()).await.unwrap();
            assert_eq!(zero,expected);
            let packet=encode_capture_packet(&identity(),"input-a",&source,AudioCodec::Opus,&payload,zero).unwrap();
            assert_eq!(decode_frame(&packet).unwrap().0.source_pcm_all_zero,expected);
        }
    }
}
