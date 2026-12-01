//! 整屏陪伴：保留可见桌面的遮挡关系，桌面复制失败时回退到同一焦点显示器的传统采集。
use crate::{
    native_screen::{self, ObservationFrame},
    observation_client::CaptureSource,
    wasapi_capture::monotonic_device_time_us,
};
use serde_json::{json, Value};
use std::time::{SystemTime, UNIX_EPOCH};
use windows::{
    core::{Interface, Result as WinResult},
    Win32::{
        Foundation::HMODULE,
        Graphics::{
            Direct3D::D3D_DRIVER_TYPE_HARDWARE,
            Direct3D11::*,
            Dxgi::{
                Common::DXGI_MODE_ROTATION_IDENTITY, IDXGIDevice, IDXGIOutput1,
                IDXGIOutputDuplication, DXGI_ERROR_WAIT_TIMEOUT, DXGI_OUTDUPL_FRAME_INFO,
            },
        },
    },
};

mod resize;
use resize::DesktopCanvas;

struct Duplication {
    output: IDXGIOutputDuplication,
    canvas: DesktopCanvas,
    latest: Option<Vec<u8>>,
}

impl Duplication {
    fn open(bounds: [i32; 4], crop: [i32; 4]) -> Result<Self, String> {
        let _dpi = native_screen::observation_dpi_scope()?;
        let mut device = None;
        let mut context = None;
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(|e| e.to_string())?;
        let device = device.ok_or("桌面图形设备不可用")?;
        let context = context.ok_or("桌面图形上下文不可用")?;
        let dxgi: IDXGIDevice = device.cast().map_err(|e| e.to_string())?;
        let adapter = unsafe { dxgi.GetAdapter() }.map_err(|e| e.to_string())?;
        for i in 0.. {
            let Ok(output) = (unsafe { adapter.EnumOutputs(i) }) else {
                break;
            };
            let desc = unsafe { output.GetDesc() }.map_err(|e| e.to_string())?;
            let r = desc.DesktopCoordinates;
            if !desc.AttachedToDesktop.as_bool() || bounds != [r.left, r.top, r.right, r.bottom] {
                continue;
            }
            if desc.Rotation != DXGI_MODE_ROTATION_IDENTITY {
                return Err("旋转显示器改用保持系统方向的传统采集".into());
            }
            let output: IDXGIOutput1 = output.cast().map_err(|e| e.to_string())?;
            let output = unsafe { output.DuplicateOutput(&device) }.map_err(|e| e.to_string())?;
            let canvas = DesktopCanvas::for_region(
                &device,
                context,
                (r.right - r.left) as u32,
                (r.bottom - r.top) as u32,
                [(crop[0]-r.left) as u32,(crop[1]-r.top) as u32,(crop[2]-r.left) as u32,(crop[3]-r.top) as u32],
            )
            .map_err(|e| format!("桌面缩放初始化失败：{e}"))?;
            return Ok(Self {
                output,
                canvas,
                latest: None,
            });
        }
        Err("焦点显示器不在默认显卡的活动输出中".into())
    }

    fn sample(&mut self) -> Result<(Vec<u8>, u64), String> {
        let mut info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource = None;
        // 首帧允许驱动建立复制会话，之后由观察线程以每秒 12 次的节奏采样。
        let timeout = if self.latest.is_some() { 0 } else { 500 };
        match unsafe {
            self.output
                .AcquireNextFrame(timeout, &mut info, &mut resource)
        } {
            Err(e) if e.code() == DXGI_ERROR_WAIT_TIMEOUT => {
                let time = monotonic_device_time_us()?;
                return self
                    .latest
                    .clone()
                    .map(|rgb| (rgb, time))
                    .ok_or_else(|| "桌面复制等待首帧超时".into());
            }
            Err(e) => return Err(format!("桌面复制失效：{e}")),
            Ok(()) => (),
        }
        let sampled_at = monotonic_device_time_us();
        let changed = self.latest.is_none() || info.LastPresentTime != 0;
        // 没有绘入桌面的硬件光标更新无需重新缩放；每次成功获取都要释放系统帧。
        let result: WinResult<()> = (|| {
            if changed {
                let source: ID3D11Texture2D = resource
                    .as_ref()
                    .ok_or_else(windows::core::Error::empty)?
                    .cast()?;
                self.canvas.copy_input(&source)?;
            }
            Ok(())
        })();
        let released = unsafe { self.output.ReleaseFrame() };
        result
            .and(released)
            .map_err(|e| format!("读取桌面复制帧失败：{e}"))?;
        if changed {
            self.latest = Some(
                self.canvas
                    .read()
                    .map_err(|e| format!("读取桌面画布失败：{e}"))?,
            );
        }
        Ok((
            self.latest.clone().ok_or("桌面复制没有有效画面")?,
            sampled_at?,
        ))
    }
}

#[derive(Default)]
pub(crate) struct DesktopCapture {
    monitor_id: Option<String>,
    region: Option<crate::observation_client::CaptureRegion>,
    target: Option<([i32; 4], String)>,
    duplication: Option<Duplication>,
    fallback: Option<String>,
    indicator: crate::capture_indicator::Watch,
}

impl DesktopCapture {
    pub(crate) fn bind(id: Option<&str>, region: Option<crate::observation_client::CaptureRegion>) -> Result<Self,String> {
        let (_, name) = native_screen::bound_monitor(id)?;
        Ok(Self { monitor_id: Some(name), region, ..Default::default() })
    }
}

impl CaptureSource for DesktopCapture {
    fn capture(&mut self) -> Result<Option<ObservationFrame>, String> {
        let target = native_screen::bound_monitor(self.monitor_id.as_deref())?;
        self.monitor_id.get_or_insert_with(|| target.1.clone());
        let crop = match self.region { Some(r) => r.bounds(target.0)?, None => target.0 };
        if self.target.as_ref() != Some(&target) {
            self.suspend();
            match Duplication::open(target.0, crop) {
                Ok(session) => self.duplication = Some(session),
                Err(reason) => self.fallback = Some(reason),
            }
            self.target = Some(target.clone());
        }
        if let Some(duplication) = &mut self.duplication {
            match duplication.sample() {
                Ok((rgb, device_time_us)) => {
                    let age = monotonic_device_time_us()?
                        .checked_sub(device_time_us)
                        .filter(|us| *us <= 2_000_000)
                        .ok_or("桌面画面已过期")?;
                    let captured_at = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .map_err(|_| "采样时间无效")?
                        .as_secs_f64()
                        - age as f64 / 1e6;
                    if native_screen::bound_monitor(self.monitor_id.as_deref())? != target {
                        return Err("采集期间焦点显示器已变化".into());
                    }
                    self.indicator.update(crate::capture_indicator::Selection::Screen(crop));
                    return Ok(Some(ObservationFrame {
                        rgb,
                        captured_at,
                        device_time_us,
                        monitor_key: format!("{}:{}x{}:desktop_duplication", target.1, crop[2] - crop[0], crop[3] - crop[1]),
                        monitor_bounds: crop,
                    }));
                }
                Err(reason) => {
                    self.duplication = None;
                    self.fallback = Some(reason);
                }
            }
        }
        let mut frame = native_screen::capture_observation_rect(crop,target.1.clone()).map_err(|e| {
            format!(
                "桌面复制：{}；传统采集：{e}",
                self.fallback.as_deref().unwrap_or("")
            )
        })?;
        if native_screen::bound_monitor(self.monitor_id.as_deref())? != target {
            return Err("回退采集期间焦点显示器已变化".into());
        }
        frame.monitor_key.push_str(&format!(":{}x{}:gdi", crop[2] - crop[0], crop[3] - crop[1]));
        self.indicator.update(crate::capture_indicator::Selection::Screen(crop));
        Ok(Some(frame))
    }

    fn suspend(&mut self) {
        self.indicator.suspend();
        self.target = None;
        self.duplication = None;
        self.fallback = None;
    }

    fn describe(&self) -> Value {
        json!({"capture_engine": if self.duplication.is_some() {"desktop_duplication"} else {"gdi"},
            "capture_time_source":"native_sample_clock", "capture_fallback_reason":self.fallback,
            "fields":{"capture_engine":"实际整屏采集后端","capture_time_source":"设备单调采样时钟",
                      "capture_fallback_reason":"桌面复制不可用的原因"}})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "实屏专项：仅显式运行时捕获，不保存像素"]
    fn real_native_desktop_capture_and_gdi_preserve_focus_bounds() {
        let mut source = DesktopCapture::default();
        let first = source.capture().unwrap().unwrap();
        let facts = source.describe();
        println!("整屏采集状态：{facts}");
        assert_eq!(
            first.rgb.len(),
            native_screen::OBSERVATION_WIDTH * native_screen::OBSERVATION_HEIGHT * 3
        );
        assert_eq!(
            first.monitor_bounds,
            native_screen::observation_target().unwrap().0
        );
        assert!(
            facts["capture_engine"] == "desktop_duplication"
                || facts["capture_fallback_reason"].is_string()
        );
        // 模拟已选用回退后端，验证它能继续同屏采样，并在恢复时重新选择。
        source.duplication = None;
        source.fallback = Some("专项强制传统采集".into());
        let next = source.capture().unwrap().unwrap();
        assert_eq!(source.describe()["capture_engine"], "gdi");
        assert_eq!(first.monitor_bounds, next.monitor_bounds);
        assert!(first.device_time_us < next.device_time_us);
        source.suspend();
        assert!(source.target.is_none() && source.duplication.is_none());
        assert!(source.capture().unwrap().unwrap().device_time_us > next.device_time_us);
    }
}
