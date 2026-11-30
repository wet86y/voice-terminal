//! Windows 播放音采集，复用麦克风的采样转换与设备时钟。
use crate::{
    device_audio::endpoint_id_from_device,
    wasapi_capture::{
        drain_capture_packets, parse_mix_format, CaptureFrame, CapturePacketTiming,
        Pcm16CaptureConverter,
    },
};
use std::{
    ffi::c_void,
    mem::{size_of, ManuallyDrop},
    ptr,
    sync::{mpsc, Arc},
    time::Duration,
};
use windows::Win32::{
    Foundation::HANDLE as ComHandle,
    Media::Audio::{
        eConsole, eRender, ActivateAudioInterfaceAsync, IActivateAudioInterfaceAsyncOperation,
        IActivateAudioInterfaceCompletionHandler, IActivateAudioInterfaceCompletionHandler_Impl,
        IAudioCaptureClient, IAudioClient, IMMDeviceEnumerator, MMDeviceEnumerator,
        AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM,
        AUDCLNT_STREAMFLAGS_EVENTCALLBACK, AUDCLNT_STREAMFLAGS_LOOPBACK,
        AUDIOCLIENT_ACTIVATION_PARAMS, AUDIOCLIENT_ACTIVATION_PARAMS_0,
        AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK, AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS,
        PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE,
        PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE, VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
        WAVEFORMATEX,
    },
    System::{
        Com::{
            CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, IAgileObject,
            IAgileObject_Impl,
            StructuredStorage::{PROPVARIANT, PROPVARIANT_0, PROPVARIANT_0_0, PROPVARIANT_0_0_0},
            BLOB, CLSCTX_ALL, COINIT_MULTITHREADED,
        },
        Variant::VT_BLOB,
    },
};
use windows_core::{implement, Interface, Ref, HRESULT};
use windows_sys::Win32::{
    Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0, WAIT_TIMEOUT},
    System::Threading::{CreateEventW, WaitForSingleObject},
};

const PROCESS_SAMPLE_RATE: u32 = 44_100; // PROCESS_SAMPLE_RATE（虚拟回环原始采样率）。
const PROCESS_GAP_US: u64 = 5_000; // PROCESS_GAP_US（相邻包的时间偏差达到半个典型音频包时标记断点）。

#[derive(Default)]
struct ProcessTimeline {
    next_sample: u64,
    next_time_us: Option<u64>,
}

impl ProcessTimeline {
    fn normalize(&mut self, mut timing: CapturePacketTiming, frames: u32) -> CapturePacketTiming {
        // Windows 虚拟回环的设备采样位置可能始终为零。按包累加样本，用系统单调时间检测间断。
        timing.position = self.next_sample;
        self.next_sample += u64::from(frames);
        if let Some(expected) = self.next_time_us {
            if timing.device_time_us == 0 {
                timing.device_time_us = expected;
            } else if timing.device_time_us.abs_diff(expected) >= PROCESS_GAP_US {
                timing.discontinuity = true;
            }
        }
        if timing.device_time_us != 0 {
            self.next_time_us = Some(
                timing.device_time_us
                    + u64::from(frames) * 1_000_000 / u64::from(PROCESS_SAMPLE_RATE),
            );
        }
        timing
    }
}

struct AudioApartment;

impl Drop for AudioApartment {
    fn drop(&mut self) {
        unsafe { CoUninitialize() };
    }
}

struct EventHandle(HANDLE);

impl Drop for EventHandle {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.0) };
    }
}

#[implement(IActivateAudioInterfaceCompletionHandler, IAgileObject)]
struct ActivationComplete {
    ready: mpsc::SyncSender<()>,
    _params: Arc<AUDIOCLIENT_ACTIVATION_PARAMS>, // 激活回调结束前保持系统参数存活。
}

impl IAgileObject_Impl for ActivationComplete_Impl {}

impl IActivateAudioInterfaceCompletionHandler_Impl for ActivationComplete_Impl {
    fn ActivateCompleted(
        &self,
        _: Ref<IActivateAudioInterfaceAsyncOperation>,
    ) -> windows_core::Result<()> {
        let _ = self.ready.try_send(());
        Ok(())
    }
}

fn activate_process(process_id: u32, include: bool) -> Result<IAudioClient, String> {
    let mode = if include {
        PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
    } else {
        PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE
    };
    let params = Arc::new(AUDIOCLIENT_ACTIVATION_PARAMS {
        ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
        Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
            ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                TargetProcessId: process_id,
                ProcessLoopbackMode: mode,
            },
        },
    });
    let (ready, result) = mpsc::sync_channel(1);
    let handler: IActivateAudioInterfaceCompletionHandler = ActivationComplete {
        ready,
        _params: Arc::clone(&params),
    }
    .into();
    // VT_BLOB（借用的参数缓冲）由回调中的 Arc 持有，不能交给 PropVariantClear 释放。
    let variant = ManuallyDrop::new(PROPVARIANT {
        Anonymous: PROPVARIANT_0 {
            Anonymous: ManuallyDrop::new(PROPVARIANT_0_0 {
                vt: VT_BLOB,
                wReserved1: 0,
                wReserved2: 0,
                wReserved3: 0,
                Anonymous: PROPVARIANT_0_0_0 {
                    blob: BLOB {
                        cbSize: size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>() as u32,
                        pBlobData: Arc::as_ptr(&params).cast::<u8>().cast_mut(),
                    },
                },
            }),
        },
    });
    let operation = unsafe {
        ActivateAudioInterfaceAsync(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            &IAudioClient::IID,
            Some(&*variant),
            &handler,
        )
    }
    .map_err(|e| format!("无法激活系统进程回环：{e}"))?;
    result
        .recv_timeout(Duration::from_secs(3))
        .map_err(|_| "系统进程回环激活超时")?;
    let mut status = HRESULT(0);
    let mut interface = None;
    unsafe { operation.GetActivateResult(&mut status, &mut interface) }
        .and_then(|()| status.ok())
        .map_err(|e| format!("系统进程回环未就绪：{e}"))?;
    interface
        .ok_or("系统进程回环未返回音频接口")?
        .cast()
        .map_err(|e| format!("系统进程回环接口无效：{e}"))
}

#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub(crate) struct PlaybackEndpoint {
    pub kind: &'static str, // kind（进程树、设备全局混音或默认播放端点）。
    pub id: String,         // id（目标进程编号、全局标识或播放端点编号）。
}

pub(crate) struct PlaybackLoopback {
    client: IAudioClient,
    capture: IAudioCaptureClient,
    event: EventHandle,
    converter: Pcm16CaptureConverter,
    process_timeline: Option<ProcessTimeline>,
    enumerator: Option<IMMDeviceEnumerator>,
    pub endpoint: PlaybackEndpoint,
    _apartment: AudioApartment,
}

impl PlaybackLoopback {
    pub(crate) fn open(process: Option<u32>) -> Result<Self, String> {
        Self::open_inner(process, false)
    }

    /// AEC uses the whole selected output mix, including our own renderer.
    pub(crate) fn open_system() -> Result<Self, String> {
        Self::open_inner(None, true)
    }

    fn open_inner(process: Option<u32>, system: bool) -> Result<Self, String> {
        unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }
            .ok()
            .map_err(|e| format!("播放回环组件初始化失败：{e}"))?;
        let apartment = AudioApartment;
        let mode = process.is_some();
        let mut enumerator = None;
        let (client, endpoint, format, mix_format) =
            match if system { Err("使用输出端点混音".into()) }
                else { activate_process(process.unwrap_or_else(std::process::id), mode) } {
                Ok(client) => {
                    // 采用系统进程回环示例的立体声 44.1 千赫兹整数格式，随后统一转换。
                    let format = WAVEFORMATEX {
                        wFormatTag: 1,
                        nChannels: 2,
                        nSamplesPerSec: PROCESS_SAMPLE_RATE,
                        nAvgBytesPerSec: PROCESS_SAMPLE_RATE * 4,
                        nBlockAlign: 4,
                        wBitsPerSample: 16,
                        cbSize: 0,
                    };
                    let endpoint = match process {
                        Some(id) => PlaybackEndpoint {
                            kind: "process_tree",
                            id: id.to_string(),
                        },
                        None => PlaybackEndpoint {
                            kind: "device_mix",
                            id: "system-playback".into(),
                        },
                    };
                    (client, endpoint, format, None)
                }
                Err(error) if mode => return Err(error), // 指定窗口仅能采集已绑定的进程树。
                Err(_) => {
                    let devices: IMMDeviceEnumerator =
                        unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                            .map_err(|e| format!("播放端点枚举失败：{e}"))?;
                    let device = unsafe { devices.GetDefaultAudioEndpoint(eRender, eConsole) }
                        .map_err(|e| format!("默认播放端点不可用：{e}"))?;
                    let endpoint = PlaybackEndpoint {
                        kind: "output_endpoint",
                        id: endpoint_id_from_device(&device)?,
                    };
                    let client: IAudioClient = unsafe { device.Activate(CLSCTX_ALL, None) }
                        .map_err(|e| format!("默认播放端点激活失败：{e}"))?;
                    let raw = unsafe { client.GetMixFormat() }
                        .map_err(|e| format!("播放端点格式不可读：{e}"))?;
                    let mix = MixFormat::new(raw)?;
                    enumerator = Some(devices);
                    (client, endpoint, WAVEFORMATEX::default(), Some(mix))
                }
            };
        let mut format = format;
        let pointer = mix_format
            .as_ref()
            .map_or(&mut format as *mut WAVEFORMATEX, |mix| mix.0);
        let converter = Pcm16CaptureConverter::new(parse_mix_format(pointer)?)?;
        let flags = AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_EVENTCALLBACK
            | if enumerator.is_none() {
                AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            } else {
                0
            };
        unsafe { client.Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 0, 0, pointer, None) }
            .map_err(|e| format!("播放回环初始化失败：{e}"))?;
        let capture =
            unsafe { client.GetService() }.map_err(|e| format!("播放回环缓冲不可用：{e}"))?;
        let handle = unsafe { CreateEventW(ptr::null(), 0, 0, ptr::null()) };
        if handle.is_null() {
            return Err("无法创建播放回环事件".into());
        }
        let event = EventHandle(handle);
        unsafe { client.SetEventHandle(ComHandle(event.0)) }
            .map_err(|e| format!("无法绑定播放回环事件：{e}"))?;
        unsafe { client.Start() }.map_err(|e| format!("无法启动播放回环：{e}"))?;
        let process_timeline = enumerator.is_none().then(ProcessTimeline::default);
        Ok(Self {
            client,
            capture,
            event,
            converter,
            process_timeline,
            enumerator,
            endpoint,
            _apartment: apartment,
        })
    }

    pub(crate) fn poll(
        &mut self,
        emit: impl FnMut(CaptureFrame) -> Result<(), String>,
    ) -> Result<(), String> {
        let status = unsafe { WaitForSingleObject(self.event.0, 40) };
        if status != WAIT_OBJECT_0 && status != WAIT_TIMEOUT {
            return Err("等待播放回环事件失败".into());
        }
        // 较旧的输出端点回环可能不触发事件，超时也读取包。
        drain_capture_packets(
            &self.capture,
            &mut self.converter,
            |timing, frames| match &mut self.process_timeline {
                Some(timeline) => timeline.normalize(timing, frames),
                None => timing,
            },
            emit,
        )
    }

    pub(crate) fn default_endpoint_changed(&self) -> Result<bool, String> {
        let Some(enumerator) = &self.enumerator else {
            return Ok(false);
        };
        let current = unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }
            .map_err(|e| format!("默认播放端点不可用：{e}"))?;
        Ok(endpoint_id_from_device(&current)? != self.endpoint.id)
    }
}

impl Drop for PlaybackLoopback {
    fn drop(&mut self) {
        let _ = unsafe { self.client.Stop() };
    }
}

struct MixFormat(*mut WAVEFORMATEX);

/// Background endpoint capture. The microphone reads a ready window with
/// try_lock; opening, event waits, reconnects and conversion stay off its path.
pub(crate) struct SystemReference {
    state: Arc<std::sync::Mutex<SystemReferenceBuffer>>,
    running: Arc<std::sync::atomic::AtomicBool>,
    thread: Option<std::thread::JoinHandle<()>>,
}

#[derive(Default)]
struct SystemReferenceBuffer {
    frames: std::collections::VecDeque<CaptureFrame>,
    generation: u64,
    error: Option<String>,
}

impl SystemReferenceBuffer {
    fn push(&mut self, frame: CaptureFrame) {
        if frame.discontinuity_before || self.frames.back().is_some_and(|last|
            frame.start_sample != last.start_sample + last.pcm.len() as u64) {
            self.retire(None);
        }
        if self.frames.len() == 26 { self.frames.pop_front(); }
        self.frames.push_back(frame);
        self.error = None;
    }

    fn read(&self, at_us: u64) -> Option<[i16; 320]> {
        let anchor = self.frames.back()?;
        if at_us == 0 || anchor.device_time_us == 0 { return None; }
        // Map the complete window once using the current device-clock anchor.
        // Adjacent PCM is indexed by samples, never by independently jittering QPCs.
        let delta = (i128::from(at_us) - i128::from(anchor.device_time_us)) * 16_000;
        let start = i128::from(anchor.start_sample)
            + (delta + delta.signum() * 500_000) / 1_000_000;
        let mut result = [0; 320];
        let mut cursor = 0;
        for frame in &self.frames {
            let first = start + cursor as i128 - i128::from(frame.start_sample);
            if first < 0 { return None; }
            let first = first as usize;
            if first >= frame.pcm.len() { continue; }
            let count = (320 - cursor).min(frame.pcm.len() - first);
            result[cursor..cursor + count].copy_from_slice(&frame.pcm[first..first + count]);
            cursor += count;
            if cursor == 320 { return Some(result); }
        }
        None
    }

    fn retire(&mut self, error: Option<String>) {
        self.frames.clear();
        self.generation += 1;
        self.error = error;
    }
}

impl SystemReference {
    pub(crate) fn start() -> Result<Self, String> {
        use std::sync::atomic::{AtomicBool, Ordering};
        let state = Arc::new(std::sync::Mutex::new(SystemReferenceBuffer::default()));
        let running = Arc::new(AtomicBool::new(true));
        let (shared, active) = (state.clone(), running.clone());
        let thread = std::thread::Builder::new().name("system-aec-reference".into()).spawn(move || {
            while active.load(Ordering::Acquire) {
                let result = (|| {
                    let mut stream = PlaybackLoopback::open_system()?;
                    let mut next_endpoint_check = std::time::Instant::now() + Duration::from_millis(500);
                    while active.load(Ordering::Acquire) {
                        stream.poll(|frame| {
                            if let Ok(mut state) = shared.lock() { state.push(frame); }
                            Ok(())
                        })?;
                        if std::time::Instant::now() >= next_endpoint_check {
                            next_endpoint_check = std::time::Instant::now() + Duration::from_millis(500);
                            if stream.default_endpoint_changed()? { break; }
                        }
                    }
                    Ok::<(), String>(())
                })();
                if let Ok(mut state) = shared.lock() {
                    state.retire(result.err());
                }
                // Reopening is a background recovery, never a microphone gate.
                if active.load(Ordering::Acquire) { std::thread::park_timeout(Duration::from_millis(500)); }
            }
        }).map_err(|error| format!("无法启动系统回声参考：{error}"))?;
        Ok(Self { state, running, thread: Some(thread) })
    }

    pub(crate) fn read(&self, at_us: u64) -> Option<(u64, Option<[i16; 320]>, Option<String>)> {
        let state = self.state.try_lock().ok()?;
        Some((state.generation, state.read(at_us), state.error.clone()))
    }
}

impl Drop for SystemReference {
    fn drop(&mut self) {
        self.running.store(false, std::sync::atomic::Ordering::Release);
        if let Some(thread) = self.thread.take() {
            thread.thread().unpark();
            // Its owner releases COM on return. A slow endpoint activation or
            // driver teardown must not hold capture_stop or the next capture.
            drop(thread);
        }
    }
}

impl MixFormat {
    fn new(pointer: *mut WAVEFORMATEX) -> Result<Self, String> {
        if pointer.is_null() {
            Err("默认播放端点返回空格式".into())
        } else {
            Ok(Self(pointer))
        }
    }
}

impl Drop for MixFormat {
    fn drop(&mut self) {
        unsafe { CoTaskMemFree(Some(self.0.cast::<c_void>())) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reference_frame(start_sample: u64, at_us: u64, value: i16, gap: bool) -> CaptureFrame {
        CaptureFrame { sequence: start_sample / 320, start_sample, device_time_us: at_us,
            discontinuity_before: gap, pcm: vec![value; 320] }
    }

    #[test]
    fn system_reference_reads_only_complete_timestamped_windows() {
        let mut buffer = SystemReferenceBuffer::default();
        buffer.push(reference_frame(0, 1_000_000, 100, false));
        assert!(buffer.read(1_010_000).is_none());
        buffer.push(reference_frame(320, 1_020_000, 200, false));
        let samples = buffer.read(1_010_000).unwrap();
        assert!(samples[..160].iter().all(|value| *value == 100));
        assert!(samples[160..].iter().all(|value| *value == 200));
        assert!(buffer.read(990_000).is_none());
        assert!(buffer.read(1_040_000).is_none());
    }

    #[test]
    fn system_reference_gap_retires_the_old_output_generation() {
        let mut buffer = SystemReferenceBuffer::default();
        buffer.push(reference_frame(0, 1_000_000, 100, false));
        buffer.push(reference_frame(640, 1_040_000, 200, false));
        assert!(buffer.read(1_010_000).is_none());
        assert_eq!(buffer.generation, 1);
        buffer.push(reference_frame(0, 2_000_000, 300, true));
        assert_eq!(buffer.generation, 2);
        assert!(buffer.read(1_000_000).is_none());
        assert_eq!(buffer.read(2_000_000), Some([300; 320]));
    }

    #[test]
    fn system_reference_packet_qpc_jitter_does_not_make_sample_holes() {
        let mut buffer = SystemReferenceBuffer::default();
        for i in 0..60_u64 {
            let jitter = [0, 150, 50, 200][i as usize % 4];
            buffer.push(reference_frame(i * 320, 1_000_000 + i * 20_000 + jitter, 100, false));
            if i > 1 {
                assert_eq!(buffer.read(1_000_000 + i * 20_000 - 10_000), Some([100; 320]));
            }
        }
        assert_eq!(buffer.generation, 0);
        assert!(buffer.read(0).is_none());
    }

    #[test]
    fn system_reference_failure_retires_audio_and_is_in_the_frame_snapshot() {
        let state = Arc::new(std::sync::Mutex::new(SystemReferenceBuffer::default()));
        state.lock().unwrap().push(reference_frame(0, 1_000_000, 100, false));
        state.lock().unwrap().retire(Some("output_endpoint_unavailable".into()));
        let reference = SystemReference {
            state, running: Arc::new(std::sync::atomic::AtomicBool::new(true)), thread: None,
        };
        let (generation, pcm, error) = reference.read(1_000_000).unwrap();
        assert_eq!(generation, 1);
        assert!(pcm.is_none());
        assert_eq!(error.as_deref(), Some("output_endpoint_unavailable"));
    }

    #[test]
    fn system_reference_stop_does_not_wait_for_a_blocked_endpoint_owner() {
        let (release, blocked) = mpsc::channel();
        let (finished, done) = mpsc::channel();
        let thread = std::thread::spawn(move || {
            let _ = blocked.recv();
            let _ = finished.send(());
        });
        let reference = SystemReference {
            state: Arc::new(std::sync::Mutex::new(SystemReferenceBuffer::default())),
            running: Arc::new(std::sync::atomic::AtomicBool::new(true)), thread: Some(thread),
        };
        let (dropped, released) = mpsc::channel();
        let dropper = std::thread::spawn(move || { drop(reference); let _ = dropped.send(()); });
        let result = released.recv_timeout(Duration::from_millis(250));
        let _ = release.send(());
        assert!(done.recv_timeout(Duration::from_secs(2)).is_ok());
        dropper.join().unwrap();
        assert!(result.is_ok(), "capture stop waited for the endpoint driver");
    }

    #[test]
    fn process_loopback_counts_samples_and_detects_gaps_with_zero_device_position() {
        let mut timeline = ProcessTimeline::default();
        let mut packet = |time| {
            timeline.normalize(
                CapturePacketTiming {
                    position: 0,
                    device_time_us: time,
                    discontinuity: false,
                },
                441,
            )
        };
        let first = packet(20_000);
        let second = packet(30_000);
        let unstamped = packet(0);
        let after_gap = packet(80_000);
        assert_eq!(
            (
                first.position,
                second.position,
                unstamped.position,
                after_gap.position
            ),
            (0, 441, 882, 1_323)
        );
        assert_eq!(unstamped.device_time_us, 40_000);
        assert!(!first.discontinuity && !second.discontinuity && !unstamped.discontinuity);
        assert!(after_gap.discontinuity);
    }
}
