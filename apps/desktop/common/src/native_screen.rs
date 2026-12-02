//! 原生截图：单窗口合成帧，以及同帧的全局 JPEG（图像格式）和局部 PNG（图像格式）。
use std::{ffi::c_void, fs, os::windows::ffi::OsStrExt, path::Path, ptr::null_mut};
use base64::Engine;
use sha2::{Digest, Sha256};
use windows_sys::{
    core::GUID,
    Win32::{
        Foundation::{CloseHandle, RECT},
        Storage::Xps::PrintWindow,
        Graphics::{
            Gdi::{
                BitBlt, CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GdiFlush,
                GetDC, ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, CAPTUREBLT,
                DIB_RGB_COLORS, HBITMAP, HDC, HGDIOBJ, SRCCOPY,
                GetMonitorInfoW, MonitorFromPoint, MonitorFromWindow, MONITORINFOEXW, MONITOR_DEFAULTTOPRIMARY, HMONITOR,
                StretchBlt, SetStretchBltMode, SetBrushOrgEx, HALFTONE,
            },
            GdiPlus::{
                EncoderParameter, EncoderParameterValueTypeLong, EncoderParameters, EncoderQuality,
                GdipCloneBitmapAreaI, GdipCreateBitmapFromScan0, GdipDeleteGraphics,
                GdipDisposeImage, GdipDrawImageRectI, GdipGetImageGraphicsContext,
                GdipSaveImageToFile, GdipSetInterpolationMode, GdiplusShutdown, GdiplusStartup,
                GdiplusStartupInput, GpBitmap, InterpolationModeHighQualityBicubic, Status,
            },
        },
        System::{
            RemoteDesktop::ProcessIdToSessionId,
            StationsAndDesktops::{CloseDesktop, OpenInputDesktop, DESKTOP_READOBJECTS},
            Threading::{
                OpenProcess, QueryFullProcessImageNameW, PROCESS_QUERY_LIMITED_INFORMATION,
            },
        },
        UI::WindowsAndMessaging::{
            GetForegroundWindow, GetPhysicalCursorPos, GetWindowRect, GetWindowThreadProcessId,
            GetWindowTextW, GetClassNameW, IsIconic, IsWindow, IsHungAppWindow,
        },
        UI::HiDpi::{SetThreadDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, DPI_AWARENESS_CONTEXT},
    },
};

mod cursor_material;
pub use cursor_material::capture_cursor_material;
#[cfg(any(test, feature="ssh-device-test-support"))]
pub use cursor_material::synthetic_cursor_material;

const RGB32: i32 = 0x0002_2009; // RGB32（GDI+ 32 位 RGB，不使用屏幕缓冲区的透明通道）。
const JPEG: GUID = GUID::from_u128(0x557cf401_1a04_11d3_9a73_0000f81ef32e); // 系统 JPEG 编码器。
const PNG: GUID = GUID::from_u128(0x557cf406_1a04_11d3_9a73_0000f81ef32e); // 系统 PNG 编码器。

/// 宿主持有图形令牌；后台预热只编码合成像素，实际截图仍在原授权请求中发生。
#[derive(Default)]
pub struct ScreenCaptureRuntime {
    graphics: std::sync::Mutex<Option<std::sync::Arc<GdiPlus>>>,
    prepared: std::sync::Mutex<bool>,
}

impl ScreenCaptureRuntime {
    fn graphics(&self) -> Result<std::sync::Arc<GdiPlus>, String> {
        let mut graphics = self.graphics.lock().map_err(|_| "截图图形运行时不可用")?;
        if graphics.is_none() {
            *graphics = Some(std::sync::Arc::new(GdiPlus::start()?));
        }
        Ok(graphics.as_ref().unwrap().clone())
    }

    pub fn prepare(&self) -> Result<(), String> {
        let mut prepared = self.prepared.lock().map_err(|_| "截图编码器预热状态不可用")?;
        if *prepared { return Ok(()); }
        let _graphics = self.graphics()?;
        let pixels = [127u8; 16 * 16 * 4];
        let frame = Bitmap::from_pixels(16, 16, pixels.as_ptr())?;
        let scaled = frame.resize(8, 8)?;
        scaled.encode(&JPEG, None)?;
        frame.encode(&PNG, None)?;
        *prepared = true;
        Ok(())
    }
}

/// WindowCaptureRuntime（窗口捕获运行时）：宿主持有的图形运行环境，可由多个采集线程共用。
#[derive(Default)]
pub struct WindowCaptureRuntime(std::sync::Mutex<Option<MtaUsage>>);

// COM（组件对象模型）规定此不透明使用令牌可以跨线程释放。只在宿主关闭时释放一次。
struct MtaUsage(usize);
impl Drop for MtaUsage {
    fn drop(&mut self) {
        use windows::Win32::System::Com::{CoDecrementMTAUsage, CO_MTA_USAGE_COOKIE};
        unsafe { let _ = CoDecrementMTAUsage(CO_MTA_USAGE_COOKIE(self.0 as _)); }
    }
}

impl WindowCaptureRuntime {
    pub(crate) fn keep_mta(&self) -> Result<(), crate::window_graphics_capture::CaptureError> {
        use crate::window_graphics_capture::CaptureError;
        let mut guard = self.0.lock().map_err(|_| CaptureError::Unavailable("窗口捕获运行时不可用".into()))?;
        if guard.is_none() {
            // 单次取帧后系统仍可异步清理会话，短时工作线程退出时保留 MTA（多线程单元）。
            let cookie = unsafe { windows::Win32::System::Com::CoIncrementMTAUsage() }
                .map_err(|err| CaptureError::Unavailable(err.to_string()))?;
            *guard = Some(MtaUsage(cookie.0 as usize));
        }
        Ok(())
    }
}

pub(crate) fn require_interactive_desktop() -> Result<(), String> {
    if !interactive_session() { return Err("当前没有交互用户桌面".into()); }
    // SAFETY: 与既有屏幕捕获使用相同的交互桌面读取边界，锁屏时拒绝采集。
    unsafe {
        let desktop = OpenInputDesktop(0, 0, DESKTOP_READOBJECTS);
        if desktop.is_null() { return Err("当前交互桌面不可读取，可能处于锁屏状态".into()); }
        CloseDesktop(desktop);
    }
    Ok(())
}

/// capture_window（指定窗口观察）：优先窗口合成帧，兼容窗口绘制，不读取全局屏幕或控件树。
pub fn capture_window(runtime: &WindowCaptureRuntime, root: &Path, arguments: &serde_json::Value) -> Result<serde_json::Value, String> {
    let input = arguments.as_object().ok_or("窗口捕获参数必须为对象")?;
    if input.len() != 2 || !input.contains_key("window_id") || !input.contains_key("include_image") {
        return Err("窗口捕获字段无效".into());
    }
    let id = input["window_id"].as_u64().filter(|v| *v > 0 && *v <= isize::MAX as u64).ok_or("窗口编号无效")?;
    let include_image = input["include_image"].as_bool().ok_or("窗口图片开关无效")?;
    require_interactive_desktop()?;
    let hwnd = id as usize as windows_sys::Win32::Foundation::HWND;
    let previous = unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
    if previous.is_null() { return Err("无法读取窗口物理像素坐标".into()); }
    let _dpi = DpiScope(previous);
    let before = window_identity(hwnd)?;
    let width = before["rect"]["width"].as_i64().ok_or("窗口宽度无效")? as i32;
    let height = before["rect"]["height"].as_i64().ok_or("窗口高度无效")? as i32;
    if width <= 0 || height <= 0 || i64::from(width) * i64::from(height) > 16_000_000 {
        return Err("窗口像素范围无效或超过捕获容量".into());
    }
    let rect = [before["rect"]["x"].as_i64().ok_or("窗口坐标无效")? as i32,
        before["rect"]["y"].as_i64().ok_or("窗口坐标无效")? as i32];
    let outer = [rect[0], rect[1], rect[0].checked_add(width).ok_or("窗口边界溢出")?, rect[1].checked_add(height).ok_or("窗口边界溢出")?];
    crate::capture_indicator::shot(crate::capture_indicator::Selection::Window { id: id as usize, region: None });
    let frame = select_window_capture(
        || { runtime.keep_mta()?; crate::window_graphics_capture::capture(id as usize, outer) },
        || print_window_frame(hwnd, width, height, outer),
    )?;
    let digest = window_frame_hash(&frame);
    let mut snapshot = window_identity(hwnd)?;
    if before != snapshot { return Err("捕获期间窗口身份、位置或前台状态发生变化".into()); }
    let row = snapshot.as_object_mut().ok_or("窗口身份无效")?;
    row.insert("treeHash".into(), serde_json::json!(""));
    row.insert("shotHash".into(), serde_json::json!(digest));
    row.insert("elementCount".into(), serde_json::json!(0));
    let image = if include_image {
        let mut image = encode_window_image(root, frame.width, frame.height, &frame.pixels)?;
        image["capture_method"] = serde_json::json!(frame.method);
        image["capture_rect"] = serde_json::json!({"x":frame.rect[0],"y":frame.rect[1],"width":frame.width,"height":frame.height});
        image["capture_fallback_reason"] = serde_json::json!(frame.fallback_reason);
        image
    } else { serde_json::Value::Null };
    Ok(serde_json::json!({"snapshot":snapshot,"image":image}))
}

fn window_frame_hash(frame: &crate::window_graphics_capture::WindowFrame) -> String {
    // 同色帧也必须区分捕获区域，防止回退方式改变边框后沿用旧图片坐标映射。
    let mut content_hash = Sha256::new();
    for value in frame.rect { content_hash.update(value.to_le_bytes()); }
    content_hash.update(frame.width.to_le_bytes());
    content_hash.update(frame.height.to_le_bytes());
    content_hash.update(&frame.pixels);
    format!("{:x}", content_hash.finalize())
}

fn select_window_capture(
    primary: impl FnOnce() -> Result<crate::window_graphics_capture::WindowFrame, crate::window_graphics_capture::CaptureError>,
    fallback: impl FnOnce() -> Result<crate::window_graphics_capture::WindowFrame, String>,
) -> Result<crate::window_graphics_capture::WindowFrame, String> {
    use crate::window_graphics_capture::CaptureError;
    match primary() {
        Ok(frame) => Ok(frame),
        Err(CaptureError::Denied(reason)) => Err(reason),
        Err(CaptureError::Unavailable(reason)) => {
            let mut frame = fallback().map_err(|error| format!("{reason}；窗口绘制回退也失败：{error}"))?;
            frame.fallback_reason = reason.chars().take(240).collect();
            Ok(frame)
        }
    }
}

fn print_window_frame(hwnd: windows_sys::Win32::Foundation::HWND, width: i32, height: i32, rect: [i32; 4])
    -> Result<crate::window_graphics_capture::WindowFrame, String> {
    let pixels = ScreenPixels::allocate(width, height)?;
    let size = width as usize * height as usize * 4;
    // SAFETY: 仅向内存位图绘制指定窗口，不复制桌面，不推测黑屏应切换捕获来源。
    unsafe {
        std::ptr::write_bytes(pixels.address.cast::<u8>(), 0, size);
        if PrintWindow(hwnd, pixels.memory, 2) == 0 || GdiFlush() == 0 { return Err("目标窗口绘制捕获失败；未改用全局截图".into()); }
    }
    let mut bytes = unsafe { std::slice::from_raw_parts(pixels.address.cast::<u8>(), size) }.to_vec();
    for pixel in bytes.chunks_exact_mut(4) { pixel[3] = 255; }
    Ok(crate::window_graphics_capture::WindowFrame { pixels: bytes, width, height, rect,
        method: "print_window", fallback_reason: String::new() })
}

fn encode_window_image(root: &Path, width: i32, height: i32, pixels: &[u8]) -> Result<serde_json::Value, String> {
        if width <= 0 || height <= 0 || pixels.len() != width as usize * height as usize * 4 {
            return Err("窗口像素缓冲区大小不匹配".into());
        }
        crate::device_file_channel::reject_reparse_chain(root)?;
        fs::create_dir_all(root).map_err(|e| e.to_string())?;
        let directory = root.join(format!("window-image-{}", crate::workspace::new_id()));
        fs::create_dir(&directory).map_err(|e| e.to_string())?;
        let temporary = WindowImageFile { path: directory.join("window.jpg"), directory };
        let _graphics = GdiPlus::start()?;
        let frame = Bitmap::from_pixels(width, height, pixels.as_ptr())?;
        let mut edge = width.max(height).min(1600);
        loop {
            let scale = f64::from(edge) / f64::from(width.max(height));
            let w = (f64::from(width) * scale).round().max(1.0) as i32;
            let h = (f64::from(height) * scale).round().max(1.0) as i32;
            let resized = frame.resize(w, h)?;
            for mut quality in [90u32, 75, 60, 45] {
                let parameters = EncoderParameters { Count: 1, Parameter: [EncoderParameter {
                    Guid: EncoderQuality, NumberOfValues: 1, Type: EncoderParameterValueTypeLong as u32,
                    Value: (&mut quality as *mut u32).cast(),
                }] };
                if temporary.path.exists() { fs::remove_file(&temporary.path).map_err(|e| e.to_string())?; }
                resized.save(&temporary.path, &JPEG, Some(&parameters))?;
                let raw = fs::read(&temporary.path).map_err(|e| e.to_string())?;
                if raw.len() <= 150 * 1024 {
                    return Ok(serde_json::json!({"data_base64":base64::engine::general_purpose::STANDARD.encode(&raw),
                        "bytes":raw.len(), "sha256":format!("{:x}",Sha256::digest(&raw)), "width":w,"height":h,
                        "source_width":width,"source_height":height,"media_type":"image/jpeg","capture_method":"print_window",
                        "jpeg_quality":quality,"captured_at":std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_err(|e|e.to_string())?.as_secs_f64()}));
                }
            }
            if edge <= 128 { return Err("窗口图片超过设备回执容量".into()); }
            edge = (edge * 3 / 4).max(128);
        }
}

struct WindowImageFile { path: std::path::PathBuf, directory: std::path::PathBuf }
impl Drop for WindowImageFile {
    fn drop(&mut self) { let _ = fs::remove_file(&self.path); let _ = fs::remove_dir(&self.directory); }
}

pub(crate) fn window_identity(hwnd: windows_sys::Win32::Foundation::HWND) -> Result<serde_json::Value, String> {
    let mut rect = RECT::default();
    let mut pid = 0;
    let mut title = [0u16; 1024];
    let mut class = [0u16; 512];
    let mut path = [0u16; 1024];
    let mut size = path.len() as u32;
    // SAFETY: 句柄仅查询，不改变窗口焦点；所有字符串缓冲区按实际长度截取。
    unsafe {
        if IsWindow(hwnd) == 0 || IsIconic(hwnd) != 0 || IsHungAppWindow(hwnd) != 0 || GetWindowRect(hwnd, &mut rect) == 0 { return Err("目标窗口不存在、已最小化、无响应或不可读取".into()); }
        GetWindowThreadProcessId(hwnd, &mut pid);
        let title_len = GetWindowTextW(hwnd, title.as_mut_ptr(), title.len() as i32).max(0) as usize;
        let class_len = GetClassNameW(hwnd, class.as_mut_ptr(), class.len() as i32).max(0) as usize;
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        let executable = if process.is_null() { None } else {
            let ok = QueryFullProcessImageNameW(process, 0, path.as_mut_ptr(), &mut size);
            CloseHandle(process);
            if ok != 0 { Some(String::from_utf16_lossy(&path[..size as usize])) } else { None }
        };
        Ok(serde_json::json!({"windowId":hwnd as usize,"processId":pid,"executablePath":executable,
            "title":String::from_utf16_lossy(&title[..title_len]),"className":String::from_utf16_lossy(&class[..class_len]),
            "rect":{"x":rect.left,"y":rect.top,"width":rect.right-rect.left,"height":rect.bottom-rect.top},
            "foreground":GetForegroundWindow()==hwnd}))
    }
}

pub const OBSERVATION_WIDTH: usize = 1050; // OBSERVATION_WIDTH（持续观察标准档画布宽度）。
pub const OBSERVATION_HEIGHT: usize = 600; // OBSERVATION_HEIGHT（持续观察标准档画布高度）。

pub struct ObservationFrame {
    pub rgb: Vec<u8>, // rgb（标准清晰度红绿蓝原始像素），仅在客户端本机传递。
    pub captured_at: f64, // captured_at（完成采集时的纪元秒）。
    pub device_time_us: u64, // device_time_us（设备QPC单调时刻，微秒）。
    pub monitor_key: String, // monitor_key（目标显示器与几何的稳定段标识）。
    pub monitor_bounds: [i32; 4], // monitor_bounds（物理显示器边界）。
}

pub(crate) struct DpiScope(DPI_AWARENESS_CONTEXT);
impl Drop for DpiScope {
    fn drop(&mut self) {
        // SAFETY: 恢复同一线程进入捕获前的DPI（像素缩放）上下文。
        unsafe { SetThreadDpiAwarenessContext(self.0); }
    }
}

struct Monitor {
    bounds: [i32; 4],
    name: String,
    primary: bool,
}

fn monitor_info(handle: HMONITOR) -> Result<Monitor, String> {
    let mut info = MONITORINFOEXW::default();
    info.monitorInfo.cbSize = std::mem::size_of::<MONITORINFOEXW>() as u32;
    if handle.is_null() || unsafe { GetMonitorInfoW(handle, &mut info.monitorInfo) } == 0 {
        return Err("绑定的显示器不可用".into());
    }
    let r = info.monitorInfo.rcMonitor;
    let end = info.szDevice.iter().position(|c| *c == 0).unwrap_or(info.szDevice.len());
    Ok(Monitor {
        bounds: [r.left, r.top, r.right, r.bottom],
        name: String::from_utf16_lossy(&info.szDevice[..end]),
        primary: info.monitorInfo.dwFlags & 1 != 0,
    })
}

fn monitors() -> Result<Vec<Monitor>, String> {
    use windows_sys::Win32::{Foundation::LPARAM, Graphics::Gdi::{EnumDisplayMonitors, HDC}};
    unsafe extern "system" fn collect(handle: HMONITOR, _: HDC, _: *mut RECT, data: LPARAM) -> i32 {
        match monitor_info(handle) {
            Ok(info) => {
                // EnumDisplayMonitors 在当前调用完成前同步使用此列表。
                unsafe { &mut *(data as *mut Vec<Monitor>) }.push(info);
                1
            }
            Err(_) => 0,
        }
    }
    let mut outputs = Vec::new();
    if unsafe { EnumDisplayMonitors(null_mut(), std::ptr::null(), Some(collect), &mut outputs as *mut _ as isize) } == 0 {
        return Err("无法枚举交互桌面显示器".into());
    }
    Ok(outputs)
}

fn mouse_position() -> Option<windows_sys::Win32::Foundation::POINT> {
    let mut point = windows_sys::Win32::Foundation::POINT::default();
    (unsafe { GetPhysicalCursorPos(&mut point) } != 0).then_some(point)
}

/// 桌面查询、截图和持续观察使用相同的显示器身份及物理像素坐标。
pub(crate) fn desktop_info(operation: &str) -> Result<serde_json::Value, String> {
    require_interactive_desktop()?;
    let _dpi = observation_dpi_scope()?;
    match operation {
        "displays" => Ok(serde_json::Value::Array(monitors()?.into_iter().enumerate().map(|(index, m)| {
            let [x,y,right,bottom] = m.bounds;
            serde_json::json!({"index":index, "monitor_id":m.name, "primary":m.primary,
                "rect":{"x":x,"y":y,"width":right-x,"height":bottom-y}})
        }).collect())),
        "cursorPosition" => mouse_position().map(|p| serde_json::json!({"x":p.x,"y":p.y}))
            .ok_or_else(|| "无法定位鼠标".into()),
        _ => Err("未知桌面信息查询".into()),
    }
}

fn focused_monitor() -> Result<Monitor, String> {
    monitor_info(unsafe { MonitorFromWindow(GetForegroundWindow(), MONITOR_DEFAULTTOPRIMARY) })
}

pub(crate) fn bound_monitor(id: Option<&str>) -> Result<([i32; 4], String), String> {
    require_interactive_desktop()?;
    let _dpi = observation_dpi_scope()?;
    let monitor = match id {
        Some(id) => monitors()?.into_iter().find(|m| m.name == id).ok_or("绑定的显示器已断开")?,
        None => focused_monitor()?,
    };
    Ok((monitor.bounds, monitor.name))
}

/// observation_target（观察采集目标）：仅查询交互桌面和物理显示器，不读取像素。
pub(crate) fn observation_target() -> Result<([i32; 4], String), String> {
    bound_monitor(None)
}

/// observation_dpi_scope（物理像素作用域）：系统目标与图形输出枚举必须使用相同缩放口径。
pub(crate) fn observation_dpi_scope() -> Result<DpiScope, String> {
    let previous = unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
    if previous.is_null() { return Err("无法进入显示器物理像素上下文。".into()); }
    Ok(DpiScope(previous))
}

pub fn capture_observation() -> Result<ObservationFrame, String> {
    let (bounds, key) = observation_target()?;
    capture_observation_rect(bounds, key)
}

pub(crate) fn capture_observation_rect(bounds: [i32;4], key: String) -> Result<ObservationFrame,String> {
    require_interactive_desktop()?;
    let _dpi = observation_dpi_scope()?;
    let width = bounds[2].checked_sub(bounds[0]).filter(|v| *v > 0).ok_or("显示器宽度无效")?;
    let height = bounds[3].checked_sub(bounds[1]).filter(|v| *v > 0).ok_or("显示器高度无效")?;
    let scale = (OBSERVATION_WIDTH as f64 / width as f64).min(OBSERVATION_HEIGHT as f64 / height as f64);
    let w = ((width as f64 * scale).floor() as i32).max(1);
    let h = ((height as f64 * scale).floor() as i32).max(1);
    let pixels = ScreenPixels::allocate(OBSERVATION_WIDTH as i32, OBSERVATION_HEIGHT as i32)?;
    // SAFETY: 分配的DIB（设备无关位图）为固定32位画布；整屏等比缩放到画布，余量补黑。
    unsafe {
        std::ptr::write_bytes(pixels.address.cast::<u8>(), 0, OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 4);
        SetStretchBltMode(pixels.memory, HALFTONE);
        SetBrushOrgEx(pixels.memory, 0, 0, null_mut());
        if StretchBlt(pixels.memory, (OBSERVATION_WIDTH as i32 - w) / 2, (OBSERVATION_HEIGHT as i32 - h) / 2,
            w, h, pixels.display, bounds[0], bounds[1], width, height, SRCCOPY | CAPTUREBLT) == 0 || GdiFlush() == 0 {
            return Err("焦点显示器采集失败。".into());
        }
    }
    let device_time_us = crate::wasapi_capture::monotonic_device_time_us()?;
    let captured_at = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_err(|_| "系统时间无效")?.as_secs_f64();
    let source = unsafe { std::slice::from_raw_parts(pixels.address.cast::<u8>(), OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 4) };
    let mut rgb = Vec::with_capacity(OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 3);
    for pixel in source.chunks_exact(4) { rgb.extend_from_slice(&[pixel[2], pixel[1], pixel[0]]); }
    Ok(ObservationFrame { rgb, captured_at, device_time_us, monitor_key: key, monitor_bounds: bounds })
}

/// interactive_session（交互会话能力）：远端客户端必须运行在用户会话。
pub fn interactive_session() -> bool {
    let mut session = 0;
    // SAFETY: session 是可写的 Win32 会话编号。
    unsafe { ProcessIdToSessionId(std::process::id(), &mut session) != 0 && session != 0 }
}

/// 本机按需截图使用与设备客户端相同的原生采集。调用方拥有独立临时目录。
pub fn capture_command(args: &[String]) -> Result<(), String> {
    let [edge, width, height] = args else { return Err("截屏需要最长边和局部宽高".into()); };
    let parse = |s: &str, low, high| s.parse::<i32>().ok().filter(|n| (low..=high).contains(n)).ok_or("截屏尺寸无效");
    let edge = parse(edge, 1280, 4096)?;
    let crop = (parse(width, 256, 2048)?, parse(height, 256, 2048)?);
    let bundle = Path::new("capture.bin");
    let local = Path::new("crop.png");
    for path in [bundle, local] {
        fs::File::create_new(path).map_err(|e| format!("无法新建截图临时文件：{e}"))?;
    }
    println!("{}", capture_to_file(bundle, local, edge, crop)?);
    Ok(())
}

/// 物理鼠标位置同时决定目标屏和中心。焦点与窗口矩形只在定位失败时使用。
fn screenshot_target(
    cursor: Option<(i32, i32, ([i32; 4], String))>,
    focused: impl FnOnce() -> Result<([i32; 4], String), String>,
    window: RECT,
) -> Result<([i32; 4], String, i32, i32, &'static str), String> {
    if let Some((x, y, (bounds, id))) = cursor {
        if (bounds[0]..bounds[2]).contains(&x) && (bounds[1]..bounds[3]).contains(&y) {
            return Ok((bounds, id, x - bounds[0], y - bounds[1], "cursor"));
        }
    }
    let (bounds, id) = focused()?;
    let [x, y, right, bottom] = bounds;
    let left = window.left.max(x);
    let top = window.top.max(y);
    let r = window.right.min(right);
    let b = window.bottom.min(bottom);
    if r > left && b > top {
        return Ok((bounds, id, left - x + (r-left)/2, top - y + (b-top)/2, "window_center"));
    }
    Ok((bounds, id, (right-x)/2, (bottom-y)/2, "screen_center"))
}

/// capture_to_file（截屏并写双图）：按 JPEG、PNG 顺序合并到一份二进制传输文件。
/// 两个路径均由宿主在同一个新建受管目录中生成。
pub fn capture_to_file(
    bundle: &Path,
    local_file: &Path,
    max_side: i32,
    requested_crop: (i32, i32),
) -> Result<serde_json::Value, String> {
    let (bytes, capture) = capture_to_memory(max_side, requested_crop)?;
    let split = capture["global_bytes"].as_u64().ok_or("双图偏移无效")? as usize;
    fs::write(bundle, &bytes).map_err(|e| e.to_string())?;
    fs::write(local_file, &bytes[split..]).map_err(|e| e.to_string())?;
    Ok(capture)
}

/// 按需双图直接编码到内存；同一次采集、格式及裁剪元数据与文件入口共用。
pub fn capture_to_memory(max_side: i32, requested_crop: (i32, i32)) -> Result<(Vec<u8>, serde_json::Value), String> {
    capture_with_runtime(&ScreenCaptureRuntime::default(), max_side, requested_crop)
}

pub fn capture_with_runtime(runtime: &ScreenCaptureRuntime, max_side: i32, requested_crop: (i32, i32)) -> Result<(Vec<u8>, serde_json::Value), String> {
    if !interactive_session() || max_side <= 0 || requested_crop.0 <= 0 || requested_crop.1 <= 0 {
        return Err("截屏参数无效或当前没有交互用户会话。".into());
    }
    let _dpi = observation_dpi_scope()?;
    require_interactive_desktop()?;
    use windows_sys::Win32::UI::WindowsAndMessaging::{GetCursorInfo, CURSORINFO, CURSOR_SHOWING};
    let mut cursor = CURSORINFO { cbSize: std::mem::size_of::<CURSORINFO>() as u32, ..Default::default() };
    let cursor_visible = unsafe { GetCursorInfo(&mut cursor) } != 0 && cursor.flags & CURSOR_SHOWING != 0;
    let located = mouse_position().and_then(|point| {
        let monitor = monitor_info(unsafe { MonitorFromPoint(point, 0) }).ok()?;
        Some((point.x, point.y, (monitor.bounds, monitor.name)))
    });
    let hwnd = unsafe { GetForegroundWindow() };
    let (rect, executable) = foreground(hwnd);
    let ([mx, my, right, bottom], monitor_id, x, y, center_source) = screenshot_target(
        located, || focused_monitor().map(|m| (m.bounds, m.name)), rect)?;
    let facts = capture_facts(hwnd, [mx, my, right, bottom], cursor_visible);
    let cursor_in_monitor = center_source == "cursor";
    let (width, height) = (right - mx, bottom - my);
    let crop_width = requested_crop.0.min(width);
    let crop_height = requested_crop.1.min(height);
    let left = (x - crop_width / 2).clamp(0, width - crop_width);
    let top = (y - crop_height / 2).clamp(0, height - crop_height);
    crate::capture_indicator::shot(crate::capture_indicator::Selection::Screen([mx, my, right, bottom]));
    if crop_width < width || crop_height < height {
        crate::capture_indicator::shot(crate::capture_indicator::Selection::Screen([
            mx + left, my + top, mx + left + crop_width, my + top + crop_height,
        ]));
    }
    let _graphics = runtime.graphics()?;
    let pixels = ScreenPixels::capture(mx, my, width, height)?;
    // GDI+ 原图借用 pixels（屏幕像素缓冲区），在 pixels 释放之前销毁。
    let frame = Bitmap::from_pixels(width, height, pixels.address.cast())?;
    let (bytes, global_bytes) = encode_dual_frame(&frame, width, height, max_side, [left, top, crop_width, crop_height])?;
    Ok((bytes, serde_json::json!({
        "desktop_facts":facts, "monitor_id":monitor_id,"monitor_left":mx,"monitor_top":my,"monitor_width":width, "monitor_height":height, "center_x":x, "center_y":y,
        "center_source":center_source, "cursor_visible":cursor_visible, "cursor_in_monitor":cursor_in_monitor,
        "executable":executable, "crop_left":left, "crop_top":top,
        "crop_width":crop_width, "crop_height":crop_height, "global_bytes":global_bytes,
        "fields":{"desktop_facts":"前台全屏、鼠标限制及系统通知状态","monitor_id":"显示器标识","monitor_left":"显示器物理左边界","monitor_top":"显示器物理上边界","monitor_width":"屏幕宽度","monitor_height":"屏幕高度","center_x":"裁剪中心横坐标",
            "center_y":"裁剪中心纵坐标","center_source":"裁剪中心来源","executable":"前台进程路径",
            "cursor_visible":"鼠标是否可见","cursor_in_monitor":"可见鼠标是否位于采集屏幕",
            "crop_left":"局部图左边界","crop_top":"局部图上边界","crop_width":"局部图宽度",
            "crop_height":"局部图高度","global_bytes":"全局 JPEG 字节数，也是局部 PNG 起始偏移"}
    })))
}

fn encode_dual_frame(frame: &Bitmap, width: i32, height: i32, max_side: i32,
                     [left, top, crop_width, crop_height]: [i32; 4]) -> Result<(Vec<u8>, usize), String> {
    let local = frame.crop(left, top, crop_width, crop_height)?;
    let longest = width.max(height);
    let scaled = if longest > max_side {
        let scale = f64::from(max_side) / f64::from(longest);
        Some(frame.resize(
            ((f64::from(width) * scale).round() as i32).max(1),
            ((f64::from(height) * scale).round() as i32).max(1),
        )?)
    } else {
        None
    };
    let mut quality = 85u32; // quality（全局 JPEG 编码质量）：与主机路径一致。
    let parameters = EncoderParameters {
        Count: 1,
        Parameter: [EncoderParameter {
            Guid: EncoderQuality,
            NumberOfValues: 1,
            Type: EncoderParameterValueTypeLong as u32,
            Value: (&mut quality as *mut u32).cast(),
        }],
    };
    let mut bytes = scaled
        .as_ref()
        .unwrap_or(&frame)
        .encode(&JPEG, Some(&parameters))?;
    let global_bytes = bytes.len();
    bytes.extend_from_slice(&local.encode(&PNG, None)?);
    Ok((bytes, global_bytes))
}

/// 模拟测试只替换像素来源；缩放、裁剪、编码与真实捕获共用同一实现。
#[cfg(test)]
pub(crate) fn encode_simulated_screen(runtime: &ScreenCaptureRuntime, pixels: &[u8])
    -> Result<(Vec<u8>, serde_json::Value), String> {
    assert_eq!(pixels.len(), 2560 * 1440 * 4);
    let _graphics = runtime.graphics()?;
    let frame = Bitmap::from_pixels(2560, 1440, pixels.as_ptr())?;
    let (bytes, split) = encode_dual_frame(&frame, 2560, 1440, 1920, [800, 400, 960, 640])?;
    Ok((bytes, serde_json::json!({"desktop_facts":{},"monitor_id":"synthetic",
        "monitor_left":0,"monitor_top":0,"monitor_width":2560,"monitor_height":1440,
        "center_x":1280,"center_y":720,"center_source":"cursor","cursor_visible":true,
        "cursor_in_monitor":true,"executable":"synthetic.exe","crop_left":800,"crop_top":400,
        "crop_width":960,"crop_height":640,"global_bytes":split})))
}
/// 截图附带的桌面状态与本帧使用同一焦点句柄及物理显示器边界。
fn capture_facts(hwnd: windows_sys::Win32::Foundation::HWND, bounds: [i32; 4], cursor_visible: bool)
    -> serde_json::Value {
    use windows_sys::Win32::{Foundation::POINT, Graphics::Gdi::ClientToScreen, UI::{
        Shell::SHQueryUserNotificationState,
        WindowsAndMessaging::{GetClientRect, GetClipCursor, GetGUIThreadInfo, GUITHREADINFO},
    }};
    let mut client = RECT::default();
    let mut origin = POINT::default();
    let mut clip = RECT::default();
    let mut notification = 0;
    let mut gui = GUITHREADINFO { cbSize: std::mem::size_of::<GUITHREADINFO>() as u32, ..Default::default() };
    // 这些查询只读系统状态，窗口退出或无法读取某一项时仍交付其余捕获事实。
    let (client, clip, notification, captured) = unsafe {
        let client = (!hwnd.is_null() && GetClientRect(hwnd, &mut client) != 0 && ClientToScreen(hwnd, &mut origin) != 0)
            .then(|| [origin.x, origin.y, origin.x.saturating_add(client.right), origin.y.saturating_add(client.bottom)]);
        let clip = (GetClipCursor(&mut clip) != 0).then_some([clip.left, clip.top, clip.right, clip.bottom]);
        let state = (SHQueryUserNotificationState(&mut notification) >= 0).then_some(notification);
        let thread = GetWindowThreadProcessId(hwnd, null_mut());
        (client, clip, state, thread != 0 && GetGUIThreadInfo(thread, &mut gui) != 0 && !gui.hwndCapture.is_null())
    };
    let fullscreen = client.is_some_and(|r| r.iter().zip(bounds).all(|(a,b)| a.abs_diff(b) <= 2));
    let confined = client.zip(clip).is_some_and(|(r,c)| c[0]>=r[0] && c[1]>=r[1] && c[2]<=r[2] && c[3]<=r[3]);
    serde_json::json!({"fullscreen":fullscreen, "lock_inferred":!cursor_visible && confined, "capture_detected":captured,
        "clip_bounds":clip, "notification_state":notification, "exclusive":(fullscreen && notification==Some(3)).then_some(true)})
}

fn foreground(hwnd: windows_sys::Win32::Foundation::HWND) -> (RECT, String) {
    let mut rect = RECT::default();
    let mut path = [0u16; 1024];
    let mut size = path.len() as u32;
    // SAFETY: 缓冲区大小与 Win32 参数一致；查询失败时退回主屏幕中心。
    unsafe {
        if hwnd.is_null() || GetWindowRect(hwnd, &mut rect) == 0 {
            return (RECT::default(), String::new());
        }
        let mut pid = 0;
        GetWindowThreadProcessId(hwnd, &mut pid);
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if process.is_null() {
            return (rect, String::new());
        }
        let ok = QueryFullProcessImageNameW(process, 0, path.as_mut_ptr(), &mut size);
        CloseHandle(process);
        (
            rect,
            if ok != 0 {
                String::from_utf16_lossy(&path[..size as usize])
            } else {
                String::new()
            },
        )
    }
}

#[derive(Default)]
struct ScreenPixels {
    display: HDC,
    memory: HDC,
    bitmap: HBITMAP,
    previous: HGDIOBJ,
    address: *mut c_void,
}

impl ScreenPixels {
    fn allocate(width: i32, height: i32) -> Result<Self, String> {
        Self::allocate_canvas(width, height, true)
    }

    fn allocate_canvas(width: i32, height: i32, with_display: bool) -> Result<Self, String> {
        let mut pixels = Self::default();
        // SAFETY: 逐步登记句柄，失败时由 Drop（作用域清理）按逆序释放。
        unsafe {
            if with_display {
                pixels.display = GetDC(null_mut());
                if pixels.display.is_null() {
                    return Err("无法取得主屏幕设备上下文。".into());
                }
            }
            pixels.memory = CreateCompatibleDC(pixels.display);
            if pixels.memory.is_null() {
                return Err("无法创建截图内存设备上下文。".into());
            }
            let mut info = BITMAPINFO::default();
            info.bmiHeader = BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: width,
                biHeight: -height,
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB,
                ..Default::default()
            };
            pixels.bitmap = CreateDIBSection(
                pixels.display,
                &info,
                DIB_RGB_COLORS,
                &mut pixels.address,
                null_mut(),
                0,
            );
            if pixels.bitmap.is_null() || pixels.address.is_null() {
                return Err("无法分配截图像素缓冲区。".into());
            }
            pixels.previous = SelectObject(pixels.memory, pixels.bitmap);
            if pixels.previous.is_null()
                || pixels.previous as isize == -1
            {
                return Err("截图位图选择失败。".into());
            }
        }
        Ok(pixels)
    }

    fn capture(x: i32, y: i32, width: i32, height: i32) -> Result<Self, String> {
        let pixels = Self::allocate(width, height)?;
        // SAFETY: 缓冲区尺寸匹配原有按需捕获；持续观察使用独立全屏缩放入口。
        unsafe {
            if BitBlt(
                    pixels.memory,
                    0,
                    0,
                    width,
                    height,
                    pixels.display,
                    x,
                    y,
                    SRCCOPY | CAPTUREBLT,
                ) == 0
                || GdiFlush() == 0
            {
                return Err("主屏幕像素复制失败。".into());
            }
        }
        Ok(pixels)
    }
}

impl Drop for ScreenPixels {
    fn drop(&mut self) {
        // SAFETY: 先恢复原位图，再释放本次持有的缓冲区和设备上下文。
        unsafe {
            if !self.previous.is_null() && self.previous as isize != -1 {
                SelectObject(self.memory, self.previous);
            }
            if !self.bitmap.is_null() {
                DeleteObject(self.bitmap);
            }
            if !self.memory.is_null() {
                DeleteDC(self.memory);
            }
            if !self.display.is_null() {
                ReleaseDC(null_mut(), self.display);
            }
        }
    }
}

struct GdiPlus(usize);

impl GdiPlus {
    fn start() -> Result<Self, String> {
        let mut token = 0;
        let input = GdiplusStartupInput {
            GdiplusVersion: 1,
            SuppressExternalCodecs: 1,
            ..Default::default()
        };
        // SAFETY: 参数与令牌均在启动调用期间有效。
        check(
            unsafe { GdiplusStartup(&mut token, &input, null_mut()) },
            "初始化截图编码器",
        )?;
        Ok(Self(token))
    }
}

impl Drop for GdiPlus {
    fn drop(&mut self) {
        // SAFETY: 令牌属于本作用域，图像先于令牌释放。
        unsafe {
            GdiplusShutdown(self.0);
        }
    }
}

struct Bitmap(*mut GpBitmap);

impl Bitmap {
    fn encode(&self, codec:&GUID, parameters:Option<&EncoderParameters>)->Result<Vec<u8>,String>{
        use windows::core::Interface;
        use windows::Win32::{Foundation::HGLOBAL, System::Com::{StructuredStorage::CreateStreamOnHGlobal,
            STATSTG,STATFLAG_NONAME,STREAM_SEEK_SET}};
        // 内存 IStream 在离开此作用域时释放；位图与编码参数始终由当前采集线程持有。
        unsafe {
            let stream=CreateStreamOnHGlobal(HGLOBAL::default(),true).map_err(|e|e.to_string())?;
            check(windows_sys::Win32::Graphics::GdiPlus::GdipSaveImageToStream(self.0.cast(),stream.as_raw(),codec,
                parameters.map_or(std::ptr::null(),|v|v)),"编码截图")?;
            let mut stat=STATSTG::default();
            stream.Stat(&mut stat,STATFLAG_NONAME).map_err(|e|e.to_string())?;
            let size=usize::try_from(stat.cbSize).map_err(|_|"截图编码长度溢出")?;
            if size==0 || size>128*1024*1024{return Err("截图编码超过材料预算".into());}
            stream.Seek(0,STREAM_SEEK_SET,None).map_err(|e|e.to_string())?;
            let mut bytes=vec![0;size];let mut read=0;
            stream.Read(bytes.as_mut_ptr().cast(),size as u32,Some(&mut read)).ok().map_err(|e|e.to_string())?;
            if read as usize!=size{return Err("截图内存编码不完整".into());}
            Ok(bytes)
        }
    }
    fn from_pixels(width: i32, height: i32, data: *const u8) -> Result<Self, String> {
        let mut bitmap = null_mut();
        let stride = width.checked_mul(4).ok_or("截图位图跨度溢出。")?;
        // SAFETY: data 是同线程的 32 位屏幕缓冲区，或为空以创建自有位图。
        check(
            unsafe { GdipCreateBitmapFromScan0(width, height, stride, RGB32, data, &mut bitmap) },
            "创建截图位图",
        )?;
        Ok(Self(bitmap))
    }

    fn crop(&self, left: i32, top: i32, width: i32, height: i32) -> Result<Self, String> {
        let mut bitmap = null_mut();
        // SAFETY: 原位图仍存活，矩形已约束在屏幕范围内。
        check(
            unsafe { GdipCloneBitmapAreaI(left, top, width, height, RGB32, self.0, &mut bitmap) },
            "裁剪局部图",
        )?;
        Ok(Self(bitmap))
    }

    fn resize(&self, width: i32, height: i32) -> Result<Self, String> {
        let target = Self::from_pixels(width, height, std::ptr::null())?;
        let mut graphics = null_mut();
        // SAFETY: 上下文在目标位图存活期间使用，并在本次缩放后立即释放。
        unsafe {
            check(
                GdipGetImageGraphicsContext(target.0.cast(), &mut graphics),
                "创建全局缩放画布",
            )?;
            let result = check(
                GdipSetInterpolationMode(graphics, InterpolationModeHighQualityBicubic),
                "设置全局缩放模式",
            )
            .and_then(|()| {
                check(
                    GdipDrawImageRectI(graphics, self.0.cast(), 0, 0, width, height),
                    "缩放全局图",
                )
            });
            GdipDeleteGraphics(graphics);
            result?;
        }
        Ok(target)
    }

    fn save(
        &self,
        path: &Path,
        codec: &GUID,
        parameters: Option<&EncoderParameters>,
    ) -> Result<(), String> {
        let path: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
        // SAFETY: 文件名以零结尾，编码参数的所有引用有效至写图结束。
        check(
            unsafe {
                GdipSaveImageToFile(
                    self.0.cast(),
                    path.as_ptr(),
                    codec,
                    parameters.map_or(std::ptr::null(), |item| item),
                )
            },
            "保存截图",
        )
    }
}

impl Drop for Bitmap {
    fn drop(&mut self) {
        // SAFETY: 位图归此实例独占。
        unsafe {
            GdipDisposeImage(self.0.cast());
        }
    }
}

fn check(status: Status, action: &str) -> Result<(), String> {
    if status == 0 {
        Ok(())
    } else {
        Err(format!("{action}失败，GDI+（图像接口）状态：{status}。"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn screenshot_uses_mouse_monitor_and_falls_back_only_without_position() {
        let focus = || Ok(([0, 0, 1920, 1080], "primary".to_owned()));
        let window = RECT { left: 20, top: 100, right: 1020, bottom: 500 };
        let second = ([-1600, -200, 0, 700], "left".to_owned());
        let (_, id, x, y, source) = screenshot_target(Some((-1500, -150, second)),
            || panic!("鼠标定位成功时不应查询焦点屏"), window).unwrap();
        assert_eq!((id.as_str(), x, y, source), ("left", 100, 50, "cursor"));
        let (_, id, x, y, source) = screenshot_target(None, focus, window).unwrap();
        assert_eq!((id.as_str(), x, y, source), ("primary", 520, 300, "window_center"));
        let (_, _, x, y, source) = screenshot_target(None, focus, RECT::default()).unwrap();
        assert_eq!((x, y, source), (960, 540, "screen_center"));
    }

    #[test]
    fn window_capture_rejects_invalid_arguments_without_desktop_access() {
        for value in [serde_json::json!({}), serde_json::json!({"window_id":0,"include_image":true}),
            serde_json::json!({"window_id":1,"include_image":true,"whole_screen":true})] {
            assert!(capture_window(&WindowCaptureRuntime::default(), Path::new("unused"), &value).is_err());
        }
    }

    #[test]
    fn window_hash_binds_capture_region_even_when_pixels_are_identical() {
        let mut frame = crate::window_graphics_capture::WindowFrame { pixels: vec![0, 0, 0, 255], width: 1, height: 1,
            rect: [0, 0, 1, 1], method: "windows_graphics_capture", fallback_reason: String::new() };
        let original = window_frame_hash(&frame);
        frame.method = "print_window";
        assert_eq!(window_frame_hash(&frame), original);
        frame.rect = [8, 0, 9, 1];
        assert_ne!(window_frame_hash(&frame), original);
    }

    #[test]
    fn screen_dual_image_codecs_encode_in_memory() {
        let runtime = ScreenCaptureRuntime::default();
        runtime.prepare().unwrap();
        runtime.prepare().unwrap();
        let _graphics = runtime.graphics().unwrap();
        assert!(std::sync::Arc::ptr_eq(&_graphics, &runtime.graphics().unwrap()));
        let pixels = vec![127u8; 32 * 24 * 4];
        let frame = Bitmap::from_pixels(32, 24, pixels.as_ptr()).unwrap();
        let jpeg = frame.encode(&JPEG, None).unwrap();
        let png = frame.encode(&PNG, None).unwrap();
        assert!(jpeg.starts_with(&[0xff, 0xd8]) && jpeg.ends_with(&[0xff, 0xd9]));
        assert!(png.starts_with(b"\x89PNG\r\n\x1a\n"));
        assert_eq!(u32::from_be_bytes(png[16..20].try_into().unwrap()), 32);
        assert_eq!(u32::from_be_bytes(png[20..24].try_into().unwrap()), 24);
    }

    #[test]
    fn window_image_is_bounded_and_cleans_private_files() {
        let root = std::env::temp_dir().join(format!("window-image-test-{}", crate::workspace::new_id()));
        fs::create_dir(&root).unwrap();
        let (width, height) = (1600, 1000);
        let mut pixels = vec![0u8; width as usize * height as usize * 4];
        let mut state = 1234567u32;
        for value in &mut pixels { state ^= state << 13; state ^= state >> 17; state ^= state << 5; *value = state as u8; }
        let image = encode_window_image(&root, width, height, &pixels).unwrap();
        let raw = base64::engine::general_purpose::STANDARD.decode(image["data_base64"].as_str().unwrap()).unwrap();
        assert!(raw.len() <= 150 * 1024 && raw.starts_with(&[0xff, 0xd8]));
        assert_eq!(image["sha256"], format!("{:x}", Sha256::digest(&raw)));
        assert_eq!(image["source_width"], width);
        assert_eq!(image["source_height"], height);
        assert_eq!(image["capture_method"], "print_window");
        assert_eq!(fs::read_dir(&root).unwrap().count(), 0);
        fs::remove_dir(&root).unwrap();
    }

    #[test]
    fn window_capture_fallback_distinguishes_unavailable_and_denied() {
        use crate::window_graphics_capture::{CaptureError, WindowFrame};
        let make = || WindowFrame { pixels: vec![0, 0, 0, 255], width: 1, height: 1,
            rect: [0, 0, 1, 1], method: "print_window", fallback_reason: String::new() };
        let fallback_called = std::cell::Cell::new(false);
        let denied = select_window_capture(|| Err(CaptureError::Denied("系统拒绝".into())), || {
            fallback_called.set(true); Ok(make())
        });
        assert!(denied.is_err());
        assert!(!fallback_called.get());
        let recovered = select_window_capture(|| Err(CaptureError::Unavailable("旧系统".into())), || {
            fallback_called.set(true); Ok(make())
        }).unwrap();
        assert!(fallback_called.get());
        assert_eq!(recovered.method, "print_window");
        assert_eq!(recovered.fallback_reason, "旧系统");
        let captured = select_window_capture(|| {
            let mut frame = make(); frame.method = "windows_graphics_capture"; Ok(frame)
        }, || panic!("图形捕获成功后不应调用回退")).unwrap();
        assert_eq!(captured.method, "windows_graphics_capture");
    }
}
