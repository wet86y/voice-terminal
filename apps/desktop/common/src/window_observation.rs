//! 指定窗口的持续陪伴。采集身份来自设备执行层的一次窗口观察。
use crate::{
    observation_client::{CaptureSource, CaptureRegion},
    native_screen::{self, ObservationFrame, OBSERVATION_HEIGHT, OBSERVATION_WIDTH},
    window_graphics_capture::{WindowFrame, WindowSession},
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WindowTarget {
    window_id: usize, // window_id（执行层核对的窗口句柄）。
    process_id: u32, // process_id（窗口所属进程编号）。
    class_name: String, // class_name（窗口类名，标题可以随任务进展变化）。
}

impl WindowTarget {
    pub(crate) fn process_id(&self) -> u32 {
        self.process_id
    }

    fn identity(&self) -> Result<Value, String> {
        let identity = native_screen::window_identity(self.window_id as _)?;
        if identity["processId"] != self.process_id || identity["className"] != self.class_name {
            return Err("执行层选定的窗口身份已变化，请重新观察窗口".into());
        }
        Ok(identity)
    }

    pub(crate) fn validate_audio_target(&self) -> Result<(), String> {
        self.identity().map(|_| ())
    }
}

pub(crate) struct WindowSource {
    target: WindowTarget,
    region: Option<CaptureRegion>,
    session: Option<WindowSession>,
    _runtime: native_screen::WindowCaptureRuntime, // 暂停期间仍持有多线程组件运行环境。
    indicator: crate::capture_indicator::Watch,
}

impl WindowSource {
    pub(crate) fn new(target: WindowTarget, region: Option<CaptureRegion>) -> Result<Self, String> {
        let runtime = native_screen::WindowCaptureRuntime::default();
        runtime.keep_mta().map_err(|error| format!("窗口图形运行时不可用：{error:?}"))?;
        let mut source = Self { target, region, session: None, _runtime: runtime, indicator: Default::default() };
        source.bounds()?;
        source.open()?;
        Ok(source)
    }

    fn bounds(&self) -> Result<[i32; 4], String> {
        native_screen::require_interactive_desktop()?;
        let _dpi = native_screen::observation_dpi_scope()?;
        let identity = self.target.identity()?;
        let r = &identity["rect"];
        let coord = |key: &str| r[key].as_i64().and_then(|v| i32::try_from(v).ok()).ok_or("窗口物理边界无效");
        let (x, y) = (coord("x")?, coord("y")?);
        Ok([x, y, x.checked_add(coord("width")?).ok_or("窗口宽度无效")?,
            y.checked_add(coord("height")?).ok_or("窗口高度无效")?])
    }

    fn open(&mut self) -> Result<(), String> {
        self.session = Some(WindowSession::open(self.target.window_id).map_err(|e| format!("无法打开指定窗口的图形捕获：{e}"))?);
        Ok(())
    }
}

impl CaptureSource for WindowSource {
    fn capture(&mut self) -> Result<Option<ObservationFrame>, String> {
        let _dpi = native_screen::observation_dpi_scope()?;
        // 移动或缩放期间丢弃几何不一致的帧，在原周期内重建所需的捕获资源。
        let mut remaining = 4;
        let (frame, device_time_us) = loop {
            let bounds = self.bounds()?;
            if self.session.is_none() { self.open()?; }
            self.indicator.update(crate::capture_indicator::Selection::Window { id: self.target.window_id, region: self.region });
            let result = self.session.as_ref().unwrap().next(bounds, false);
            let changed = self.bounds()? != bounds;
            match result {
                Ok(Some(pair)) if !changed => break pair,
                Ok(None) if !changed => return Ok(None),
                Err(error) if !changed && error.code() != windows::Win32::Graphics::Dxgi::DXGI_ERROR_MORE_DATA =>
                    return Err(error.to_string()),
                _ if remaining == 0 => return Err("窗口尺寸或位置持续变化，无法稳定定位选区".into()),
                _ => { remaining -= 1; self.session = None; }
            }
        };
        let crop = match self.region { Some(r) => r.bounds(frame.rect)?, None => frame.rect };
        let now = crate::wasapi_capture::monotonic_device_time_us()?;
        let age = now.checked_sub(device_time_us).filter(|age| *age <= 2_000_000).ok_or("窗口画面时间已过期")?;
        let wall = SystemTime::now().duration_since(UNIX_EPOCH).map_err(|_| "窗口采集墙钟无效")?;
        Ok(Some(ObservationFrame {
            rgb: canvas(&frame, crop),
            captured_at: wall.as_secs_f64() - age as f64 / 1e6,
            device_time_us,
            monitor_key: format!("window:{}:{}x{}", self.target.window_id, frame.width, frame.height),
            monitor_bounds: crop,
        }))
    }
    fn suspend(&mut self) { self.indicator.suspend(); self.session = None; }
    fn describe(&self) -> Value {
        json!({"capture_engine":"windows_graphics_capture", "capture_time_source":"window_system_relative_time",
               "fields":{"capture_engine":"指定窗口图形捕获","capture_time_source":"系统窗口帧的设备单调时钟"}})
    }
}

fn canvas(frame: &WindowFrame, crop: [i32;4]) -> Vec<u8> {
    let (w, h) = ((crop[2]-crop[0]) as usize, (crop[3]-crop[1]) as usize);
    let (cw, ch) = (OBSERVATION_WIDTH, OBSERVATION_HEIGHT);
    let (tw, th) = if w * ch >= h * cw { (cw, (h * cw / w).max(1)) } else { ((w * ch / h).max(1), ch) };
    let (left, top) = ((cw - tw) / 2, (ch - th) / 2);
    let mut rgb = vec![0; cw * ch * 3];
    for y in 0..th {
        let sy = (2 * y + 1) * h / (2 * th);
        for x in 0..tw {
            let sx = (2 * x + 1) * w / (2 * tw);
            let src = ((sy + (crop[1]-frame.rect[1]) as usize) * frame.width as usize + sx + (crop[0]-frame.rect[0]) as usize) * 4;
            let dst = ((y + top) * cw + x + left) * 3;
            rgb[dst..dst + 3].copy_from_slice(&[frame.pixels[src + 2], frame.pixels[src + 1], frame.pixels[src]]);
        }
    }
    rgb
}
