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
        unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }
            .ok()
            .map_err(|e| format!("播放回环组件初始化失败：{e}"))?;
        let apartment = AudioApartment;
        let mode = process.is_some();
        let mut enumerator = None;
        let (client, endpoint, format, mix_format) =
            match activate_process(process.unwrap_or_else(std::process::id), mode) {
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
