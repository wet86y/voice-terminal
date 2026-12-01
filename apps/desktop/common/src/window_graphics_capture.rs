//! Windows Graphics Capture（Windows 图形捕获）：只绑定指定窗口，不创建显示器捕获项。
use std::time::{Duration, Instant};
use windows::{
    core::{factory, Error, Interface, Result as WinResult, HRESULT},
    Graphics::{
        Capture::{Direct3D11CaptureFrame, Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession},
        DirectX::{Direct3D11::IDirect3DDevice, DirectXPixelFormat},
    },
    Win32::{
        Foundation::{HMODULE, HWND},
        Graphics::{
            Direct3D::D3D_DRIVER_TYPE_HARDWARE,
            Direct3D11::{D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC,
                D3D11_USAGE_STAGING, D3D11_CPU_ACCESS_READ, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE},
            Dxgi::{IDXGIDevice, Common::DXGI_FORMAT_B8G8R8A8_UNORM},
        },
        System::WinRT::{RoInitialize, RoUninitialize, RO_INIT_MULTITHREADED,
            Direct3D11::{CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess},
            Graphics::Capture::IGraphicsCaptureItemInterop},
    },
};
use windows_sys::Win32::{Foundation::RECT, Graphics::Dwm::{DwmGetWindowAttribute, DWMWA_EXTENDED_FRAME_BOUNDS}};

/// WindowFrame（窗口帧）：紧密排列的 BGRA（蓝绿红透明）像素及真实屏幕区域。
pub(crate) struct WindowFrame {
    pub pixels: Vec<u8>,
    pub width: i32,
    pub height: i32,
    pub rect: [i32; 4],
    pub method: &'static str,
    pub fallback_reason: String,
}

/// CaptureError（捕获失败）：系统拒绝不能改用其他接口继续尝试。
#[derive(Debug)]
pub(crate) enum CaptureError { Denied(String), Unavailable(String) }

struct Apartment(bool);
impl Drop for Apartment {
    fn drop(&mut self) { if self.0 { unsafe { RoUninitialize(); } } }
}
struct CaptureScope { pool: Direct3D11CaptureFramePool, session: Option<GraphicsCaptureSession> }
impl Drop for CaptureScope {
    fn drop(&mut self) {
        if let Some(session) = &self.session { let _ = session.Close(); }
        let _ = self.pool.Close();
    }
}
struct FrameScope(Direct3D11CaptureFrame);
impl Drop for FrameScope { fn drop(&mut self) { let _ = self.0.Close(); } }

fn failure(message: &str) -> Error { Error::new(HRESULT(0x80004005u32 as i32), message) }

fn next_available_frame<T>(wait_for_frame: bool, mut take: impl FnMut() -> WinResult<T>) -> WinResult<Option<T>> {
    let start = Instant::now();
    loop {
        match take() {
            Ok(frame) => return Ok(Some(frame)),
            // 空接口表示暂无更新；持续观察沿原采样节奏再取，不关闭会话或强制重绘。
            Err(error) if error.code() != Error::empty().code() => return Err(error),
            Err(_) if !wait_for_frame => return Ok(None),
            Err(_) => (),
        }
        if start.elapsed() >= Duration::from_secs(2) { return Err(failure("等待目标窗口新图形帧超时")); }
        std::thread::sleep(Duration::from_millis(10));
    }
}

pub(crate) fn capture(hwnd: usize, window_rect: [i32; 4]) -> Result<WindowFrame, CaptureError> {
    WindowSession::open(hwnd).and_then(|session| session.next(window_rect, true)?
        .map(|(frame, _)| frame).ok_or_else(|| failure("未取得目标窗口图形帧"))).map_err(|error| {
        let message = format!("Windows 图形捕获失败：{error}");
        if error.code().0 as u32 == 0x80070005 { CaptureError::Denied(message) }
        else { CaptureError::Unavailable(message) }
    })
}

/// 持续持有同一窗口的捕获项、帧池和设备，仅在所属观察线程使用。
pub(crate) struct WindowSession {
    scope: CaptureScope,
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    hwnd: usize,
    size: (i32, i32),
    _apartment: Apartment, // 图形对象释放后才退出线程的组件单元。
}

impl WindowSession {
    pub(crate) fn open(hwnd: usize) -> WinResult<Self> {
        // SAFETY: 成功初始化的次数与作用域回收配对；不更改已经存在的线程单元。
        let initialized = unsafe { RoInitialize(RO_INIT_MULTITHREADED) };
        let _apartment = match initialized {
            Ok(()) => Apartment(true),
            Err(error) if error.code().0 as u32 == 0x80010106 => Apartment(false),
            Err(error) => return Err(error),
        };
        if !GraphicsCaptureSession::IsSupported()? { return Err(failure("当前系统不支持单窗口图形捕获")); }
        let interop = factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()?;
        let item: GraphicsCaptureItem = unsafe { interop.CreateForWindow(HWND(hwnd as *mut _))? };
        let size = item.Size()?;
        if !valid_size(size.Width, size.Height) { return Err(failure("目标窗口图形帧范围无效")); }
        let mut device: Option<ID3D11Device> = None;
        let mut context: Option<ID3D11DeviceContext> = None;
        unsafe {
            D3D11CreateDevice(None, D3D_DRIVER_TYPE_HARDWARE, HMODULE::default(), D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None, D3D11_SDK_VERSION, Some(&mut device), None, Some(&mut context))?;
        }
        let device = device.ok_or_else(|| failure("未取得图形设备"))?;
        let context = context.ok_or_else(|| failure("未取得图形上下文"))?;
        let dxgi: IDXGIDevice = device.cast()?;
        let direct: IDirect3DDevice = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi)? }.cast()?;
        let pool = Direct3D11CaptureFramePool::CreateFreeThreaded(&direct, DirectXPixelFormat::B8G8R8A8UIntNormalized, 2, size)?;
        let mut scope = CaptureScope { pool, session: None };
        scope.session = Some(scope.pool.CreateCaptureSession(&item)?);
        let session = scope.session.as_ref().ok_or_else(|| failure("未创建窗口捕获会话"))?;
        let _ = session.SetIsCursorCaptureEnabled(false);
        // 保留系统捕获提示边框；不请求关闭边框或修改系统捕获权限。
        session.StartCapture()?;
        Ok(Self { scope, device, context, hwnd, size: (size.Width, size.Height), _apartment })
    }

    pub(crate) fn next(&self, window_rect: [i32; 4], wait_for_frame: bool) -> WinResult<Option<(WindowFrame, u64)>> {
        // 帧池最多两张；持续采集只排空本次可能积压的帧，不在采样内等新帧。
        let mut remaining = 2;
        let (frame, device_us) = loop {
            let Some(value) = next_available_frame(wait_for_frame, || self.scope.pool.TryGetNextFrame())? else { return Ok(None); };
            let frame = FrameScope(value);
            let time = frame.0.SystemRelativeTime()?.Duration;
            let stamp = u64::try_from(time).map_err(|_| failure("窗口采样时钟无效"))? / 10;
            if wait_for_frame { break (frame, stamp); }
            // 取出并释放积压帧。合成器也可能用下一显示时刻标记帧，等到该时刻再移交。
            let now = crate::wasapi_capture::monotonic_device_time_us().map_err(|e| failure(&e))?;
            if now.saturating_sub(stamp) <= 2_000_000 && stamp.saturating_sub(now) <= 100_000 {
                if stamp > now { std::thread::sleep(Duration::from_micros(stamp - now)); }
                break (frame, stamp);
            }
            remaining -= 1;
            if remaining == 0 { return Ok(None); }
        };
        let content = frame.0.ContentSize()?;
        if (content.Width, content.Height) != self.size { return Err(Error::new(windows::Win32::Graphics::Dxgi::DXGI_ERROR_MORE_DATA, "捕获期间窗口尺寸变化")); }
        let rect = capture_rect(self.hwnd, content.Width, content.Height, window_rect)?;
        let access: IDirect3DDxgiInterfaceAccess = frame.0.Surface()?.cast()?;
        let texture: ID3D11Texture2D = unsafe { access.GetInterface()? };
        let mut description = D3D11_TEXTURE2D_DESC::default();
        unsafe { texture.GetDesc(&mut description); }
        if description.Format != DXGI_FORMAT_B8G8R8A8_UNORM || description.Width < content.Width as u32
            || description.Height < content.Height as u32 || description.SampleDesc.Count != 1 {
            return Err(failure("窗口图形帧格式不受支持"));
        }
        description.Usage = D3D11_USAGE_STAGING;
        description.BindFlags = 0;
        description.MiscFlags = 0;
        description.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
        let mut staging = None;
        unsafe { self.device.CreateTexture2D(&description, None, Some(&mut staging))?; }
        let staging = staging.ok_or_else(|| failure("未创建图形帧读回缓冲区"))?;
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        unsafe {
            self.context.CopyResource(&staging, &texture);
            self.context.Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))?;
        }
        // SAFETY: 已映射资源至少包含 ContentSize（有效内容尺寸），逐行只复制有效像素，不返回填充区域。
        let pixels = unsafe { copy_mapped_rows(mapped.pData.cast(), mapped.RowPitch as usize, content.Width, content.Height) };
        unsafe { self.context.Unmap(&staging, 0); }
        Ok(Some((WindowFrame { pixels: pixels?, width: content.Width, height: content.Height, rect,
            method: "windows_graphics_capture", fallback_reason: String::new() }, device_us)))
    }
}

fn valid_size(width: i32, height: i32) -> bool {
    width > 0 && height > 0 && i64::from(width) * i64::from(height) <= 16_000_000
}

unsafe fn copy_mapped_rows(source: *const u8, pitch: usize, width: i32, height: i32) -> WinResult<Vec<u8>> {
    if source.is_null() || !valid_size(width, height) { return Err(failure("窗口像素缓冲区无效")); }
    let row = width as usize * 4;
    if pitch < row || pitch > 1024 * 1024 { return Err(failure("窗口像素行跨度无效")); }
    let mut output = Vec::with_capacity(row * height as usize);
    for index in 0..height as usize {
        output.extend_from_slice(unsafe { std::slice::from_raw_parts(source.add(index * pitch), row) });
    }
    for pixel in output.chunks_exact_mut(4) { pixel[3] = 255; }
    Ok(output)
}

fn capture_rect(hwnd: usize, width: i32, height: i32, outer: [i32; 4]) -> WinResult<[i32; 4]> {
    let mut rect = RECT::default();
    let result = unsafe { DwmGetWindowAttribute(hwnd as *mut _, DWMWA_EXTENDED_FRAME_BOUNDS as u32,
        (&mut rect as *mut RECT).cast(), std::mem::size_of::<RECT>() as u32) };
    let visible = [rect.left, rect.top, rect.right, rect.bottom];
    select_rect(width, height, outer, (result >= 0).then_some(visible))
        .ok_or_else(|| failure("图形帧无法与窗口物理边界精确对应"))
}

fn select_rect(width: i32, height: i32, outer: [i32; 4], visible: Option<[i32; 4]>) -> Option<[i32; 4]> {
    [visible, Some(outer)].into_iter().flatten().find(|rect| {
        rect[0] >= outer[0] && rect[1] >= outer[1] && rect[2] <= outer[2] && rect[3] <= outer[3]
            && rect[2].checked_sub(rect[0]) == Some(width) && rect[3].checked_sub(rect[1]) == Some(height)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn continuous_empty_frame_pool_is_idle_and_real_failures_propagate() {
        // 任意多次空池读取都立即返回；只有一次性截图才在调用内有界等帧。
        for _ in 0..10_000 {
            let mut reads = 0;
            let frame: Option<()> = next_available_frame(false, || { reads += 1; Err(Error::empty()) }).unwrap();
            assert!(frame.is_none());
            assert_eq!(reads, 1);
        }
        assert_eq!(next_available_frame(false, || Ok(42)).unwrap(), Some(42));
        let denied = HRESULT(0x80070005u32 as i32);
        let error = next_available_frame::<()>(false, || Err(Error::new(denied, "拒绝捕获"))).unwrap_err();
        assert_eq!(error.code(), denied);
        let mut reads = 0;
        assert_eq!(next_available_frame(true, || {
            reads += 1;
            if reads == 1 { Err(Error::empty()) } else { Ok(42) }
        }).unwrap(), Some(42));
        assert_eq!(reads, 2);
    }

    #[test]
    fn frame_bounds_account_for_invisible_window_borders_without_guessing() {
        let outer = [100, 200, 900, 800];
        assert_eq!(select_rect(784, 592, outer, Some([108, 200, 892, 792])), Some([108, 200, 892, 792]));
        assert_eq!(select_rect(800, 600, outer, None), Some(outer));
        assert_eq!(select_rect(780, 590, outer, None), None);
        assert_eq!(select_rect(900, 600, outer, Some([0, 200, 900, 800])), None);
    }
    #[test]
    fn pitched_frames_exclude_padding_and_normalize_alpha() {
        let source = [1, 2, 3, 0, 4, 5, 6, 0, 99, 99, 99, 99, 7, 8, 9, 0, 10, 11, 12, 0, 99, 99, 99, 99];
        let packed = unsafe { copy_mapped_rows(source.as_ptr(), 12, 2, 2) }.unwrap();
        assert_eq!(packed, [1, 2, 3, 255, 4, 5, 6, 255, 7, 8, 9, 255, 10, 11, 12, 255]);
        assert!(unsafe { copy_mapped_rows(source.as_ptr(), 4, 2, 2) }.is_err());
    }
}
