//! Windows 播放端点的按需设备资料和桌面操作。
use super::{endpoint_id_from_device, with_enumerator};
use serde::Deserialize;
use serde_json::{json, Value};
use std::time::{SystemTime, UNIX_EPOCH};
use windows::core::{Interface, BSTR, HSTRING};
use windows::Win32::Devices::FunctionDiscovery::PKEY_Device_FriendlyName;
use windows::Win32::Foundation::ERROR_NOT_FOUND;
use windows::Win32::Media::Audio::{
    eCommunications, eConsole, eMultimedia, eRender, Endpoints::IAudioEndpointVolume, IMMDevice,
    IMMDeviceEnumerator, IMMEndpoint, DEVICE_STATE_ACTIVE,
};
use windows::Win32::System::Com::{CLSCTX_ALL, STGM_READ};

fn control(device: &IMMDevice) -> windows::core::Result<IAudioEndpointVolume> {
    unsafe { device.Activate(CLSCTX_ALL, None) }
}

fn friendly_name(device: &IMMDevice) -> windows::core::Result<String> {
    let properties = unsafe { device.OpenPropertyStore(STGM_READ)? };
    let name = unsafe { properties.GetValue(&PKEY_Device_FriendlyName)? };
    Ok(BSTR::try_from(&name)?.to_string())
}

fn percent(scalar: f32) -> u8 {
    (scalar * 100.0).round() as u8
}

fn levels(volume: &IAudioEndpointVolume) -> Value {
    let level = unsafe { volume.GetMasterVolumeLevelScalar() }.map(percent);
    let muted = unsafe { volume.GetMute() }.map(|state| state.as_bool());
    let mut fields = json!({"volume_percent": level.as_ref().ok(), "muted": muted.as_ref().ok()});
    if let Some(error) = level.err().or_else(|| muted.err()) {
        fields["volume_error"] = json!(error.to_string());
    }
    fields
}

pub(crate) fn material() -> Result<Value, String> {
    with_enumerator(|devices| {
        let endpoints = unsafe { devices.EnumAudioEndpoints(eRender, DEVICE_STATE_ACTIVE) }
            .map_err(|e| format!("无法列出播放设备：{e}"))?;
        let mut defaults = Vec::new();
        for (role, label) in [
            (eConsole, "console"),
            (eMultimedia, "multimedia"),
            (eCommunications, "communications"),
        ] {
            match unsafe { devices.GetDefaultAudioEndpoint(eRender, role) } {
                Ok(device) => defaults.push((endpoint_id_from_device(&device)?, label)),
                Err(error) if error.code() == ERROR_NOT_FOUND.to_hresult() => (),
                Err(error) => return Err(format!("无法读取 {label} 默认输出：{error}")),
            }
        }
        let mut items = Vec::new();
        for index in 0..unsafe { endpoints.GetCount() }.map_err(|e| e.to_string())? {
            let device = unsafe { endpoints.Item(index) }.map_err(|e| e.to_string())?;
            let id = endpoint_id_from_device(&device)?;
            let mut item = match control(&device) {
                Ok(volume) => levels(&volume),
                Err(error) => {
                    json!({"volume_percent": null, "muted": null, "volume_error": error.to_string()})
                }
            };
            item["name"] = json!(friendly_name(&device).unwrap_or_else(|_| id.clone()));
            item["default_roles"] = json!(defaults
                .iter()
                .filter(|(key, _)| *key == id)
                .map(|(_, role)| role)
                .collect::<Vec<_>>());
            item["endpoint_id"] = Value::String(id);
            items.push(item);
        }
        let captured_at = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|e| e.to_string())?
            .as_secs_f64();
        Ok(json!({"captured_at": captured_at, "items": items}))
    })
}

fn output(devices: &IMMDeviceEnumerator, id: Option<&str>) -> Result<IMMDevice, String> {
    let Some(id) = id else {
        return unsafe { devices.GetDefaultAudioEndpoint(eRender, eConsole) }
            .map_err(|e| format!("无法取得默认播放设备：{e}"));
    };
    if id.is_empty() || id.contains('\0') {
        return Err("播放端点编号无效".into());
    }
    let device = unsafe { devices.GetDevice(&HSTRING::from(id)) }
        .map_err(|e| format!("指定的播放设备不可用：{e}"))?;
    let endpoint: IMMEndpoint = device.cast().map_err(|e| e.to_string())?;
    if unsafe { endpoint.GetDataFlow() }.map_err(|e| e.to_string())? != eRender
        || unsafe { device.GetState() }.map_err(|e| e.to_string())? != DEVICE_STATE_ACTIVE
    {
        return Err("指定的端点不是可用的播放设备".into());
    }
    Ok(device)
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum AudioAction {
    SetVolume {
        endpoint_id: Option<String>,
        percent: u8,
    },
    AdjustVolume {
        endpoint_id: Option<String>,
        delta_percent: i16,
    },
    SetMute {
        endpoint_id: Option<String>,
        muted: bool,
    },
    OpenSoundSettings {},
}

fn write_output(
    id: Option<String>,
    apply: impl FnOnce(&IAudioEndpointVolume) -> windows::core::Result<(&'static str, Value)>,
) -> Result<Value, String> {
    with_enumerator(|devices| {
        let device = output(devices, id.as_deref())?;
        let endpoint_id = endpoint_id_from_device(&device)?;
        let volume = control(&device).map_err(|e| format!("无法访问播放设备音量：{e}"))?;
        let (field, requested) = apply(&volume).map_err(|e| format!("调整播放设备失败：{e}"))?;
        let mut result = levels(&volume);
        result["confirmed"] = json!(result[field] == requested);
        result["endpoint_id"] = Value::String(endpoint_id);
        Ok(result)
    })
}

fn set_volume(
    volume: &IAudioEndpointVolume,
    value: u8,
) -> windows::core::Result<(&'static str, Value)> {
    unsafe { volume.SetMasterVolumeLevelScalar(f32::from(value) / 100.0, std::ptr::null())? };
    Ok(("volume_percent", json!(value)))
}

pub(crate) fn execute(args: &Value) -> Result<Value, String> {
    match serde_json::from_value(args.clone()).map_err(|e| format!("设备音频参数无效：{e}"))?
    {
        AudioAction::SetVolume {
            endpoint_id,
            percent,
        } if percent <= 100 => write_output(endpoint_id, |volume| set_volume(volume, percent)),
        AudioAction::AdjustVolume {
            endpoint_id,
            delta_percent,
        } if (-100..=100).contains(&delta_percent) => write_output(endpoint_id, |volume| {
            let current = percent(unsafe { volume.GetMasterVolumeLevelScalar()? });
            set_volume(
                volume,
                (i16::from(current) + delta_percent).clamp(0, 100) as u8,
            )
        }),
        AudioAction::SetMute { endpoint_id, muted } => write_output(endpoint_id, |volume| {
            unsafe { volume.SetMute(muted, std::ptr::null())? };
            Ok(("muted", json!(muted)))
        }),
        AudioAction::OpenSoundSettings {} => {
            crate::windows::open_sound_settings()?;
            Ok(json!({"settings_requested": true}))
        }
        _ => Err("音量须为 0～100，相对调整须为 -100～100 个百分点".into()),
    }
}
