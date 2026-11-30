use std::{
    cell::RefCell,
    ptr::{null, null_mut},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::{HWND, LPARAM, LRESULT, POINT, WPARAM},
    Graphics::{Dwm::DwmFlush, Gdi::*},
    System::LibraryLoader::GetModuleHandleW,
    UI::{
        Controls::{CheckRadioButton, BST_CHECKED, BST_UNCHECKED},
        HiDpi::*,
        WindowsAndMessaging::*,
    },
};

const FRAME_MESSAGE: u32 = WM_APP + 1;
const CLASS: &str = "VoiceTerminalCaptureCornersProbe";
pub const BACKGROUND: [u8; 3] = [30, 46, 62];
pub const COVER: [u8; 3] = [32, 104, 80];
const TEXT: [u8; 3] = [237, 240, 247];
const SCREEN: u32 = b'1' as u32;
const WINDOW: u32 = b'2' as u32;
const REGION: u32 = b'3' as u32;
const SHOT: u32 = 0x20;
const WATCH: u32 = b'O' as u32;

pub use super::voice_desktop_common::capture_indicator::render::*;

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

pub fn initialize() -> Result<(), String> {
    if unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) }.is_null()
    {
        return Err("无法进入物理像素坐标上下文".into());
    }
    let class = wide(CLASS);
    let registration = WNDCLASSW {
        lpfnWndProc: Some(window_proc),
        hInstance: unsafe { GetModuleHandleW(null()) },
        hCursor: unsafe { LoadCursorW(null_mut(), IDC_ARROW) },
        lpszClassName: class.as_ptr(),
        ..Default::default()
    };
    win(
        unsafe { RegisterClassW(&registration) }.into(),
        "注册验证窗口",
    )
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum WindowKind {
    Target,
    Cover,
    Demo,
}

unsafe extern "system" fn window_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_NCCREATE => {
            let creation = unsafe { &*(lparam as *const CREATESTRUCTW) };
            unsafe { SetWindowLongPtrW(hwnd, GWLP_USERDATA, creation.lpCreateParams as isize) };
            unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
        }
        WM_PAINT => {
            let kind = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) };
            let color = if kind == WindowKind::Cover as isize {
                COVER
            } else {
                BACKGROUND
            };
            let mut paint = PAINTSTRUCT::default();
            unsafe {
                let dc = BeginPaint(hwnd, &mut paint);
                let brush = CreateSolidBrush(u32::from_le_bytes([color[0], color[1], color[2], 0]));
                FillRect(dc, &paint.rcPaint, brush);
                DeleteObject(brush);
                if kind == WindowKind::Demo as isize {
                    SetBkMode(dc, TRANSPARENT as i32);
                    SetTextColor(dc, u32::from_le_bytes([TEXT[0], TEXT[1], TEXT[2], 0]));
                    let dpi = GetDpiForWindow(hwnd) as i32;
                    let scale = |n| n * dpi / 96;
                    for (y, line) in [
                        (24, "选一个范围，再播放截图或开启持续观察。"),
                        (165, "拖动、缩放窗口，或用其他窗口盖住其中一角。"),
                    ] {
                        let text = wide(line);
                        TextOutW(
                            dc,
                            scale(24),
                            scale(y),
                            text.as_ptr(),
                            (text.len() - 1) as i32,
                        );
                    }
                }
                EndPaint(hwnd, &paint);
            }
            0
        }
        WM_COMMAND
            if lparam != 0
                && wparam >> 16 == BN_CLICKED as usize
                && unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) }
                    == WindowKind::Demo as isize =>
        {
            drive_demo(|demo| demo.key((wparam & 0xffff) as u32));
            0
        }
        WM_WINDOWPOSCHANGED
            if unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } == WindowKind::Demo as isize =>
        {
            let position = unsafe { &*(lparam as *const WINDOWPOS) };
            if position.flags & (SWP_NOMOVE | SWP_NOSIZE) != SWP_NOMOVE | SWP_NOSIZE
                || position.flags & (SWP_HIDEWINDOW | SWP_SHOWWINDOW) != 0
            {
                drive_demo(Demo::follow);
            }
            unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
        }
        FRAME_MESSAGE => {
            on_frame(wparam);
            0
        }
        WM_GETMINMAXINFO
            if unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } == WindowKind::Demo as isize =>
        {
            let dpi = unsafe { GetDpiForWindow(hwnd) } as i32;
            let limits = unsafe { &mut *(lparam as *mut MINMAXINFO) };
            limits.ptMinTrackSize.x = 440 * dpi / 96;
            limits.ptMinTrackSize.y = 250 * dpi / 96;
            0
        }
        WM_DESTROY
            if unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } == WindowKind::Demo as isize =>
        {
            unsafe { PostQuitMessage(0) };
            0
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

pub struct Window(pub HWND);

impl Window {
    pub fn create(kind: WindowKind, bounds: Bounds) -> Result<Self, String> {
        let (extended, style, title) = match kind {
            WindowKind::Demo => (
                WS_EX_CONTROLPARENT,
                WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN,
                "截图与观察 · 四角动效验证",
            ),
            _ => (
                WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST,
                WS_POPUP,
                "",
            ),
        };
        let class = wide(CLASS);
        let title = wide(title);
        let hwnd = unsafe {
            CreateWindowExW(
                extended,
                class.as_ptr(),
                title.as_ptr(),
                style,
                bounds.0,
                bounds.1,
                bounds.width(),
                bounds.height(),
                null_mut(),
                null_mut(),
                GetModuleHandleW(null()),
                kind as usize as *const _,
            )
        };
        if hwnd.is_null() {
            return Err(format!("创建验证窗口：{}", std::io::Error::last_os_error()));
        }
        Ok(Self(hwnd))
    }

    pub fn show(&self, activate: bool) {
        unsafe {
            ShowWindow(self.0, if activate { SW_SHOW } else { SW_SHOWNOACTIVATE });
            UpdateWindow(self.0);
        }
    }

    pub fn hide(&self) {
        unsafe { ShowWindow(self.0, SW_HIDE) };
    }
}

impl Drop for Window {
    fn drop(&mut self) {
        unsafe { DestroyWindow(self.0) };
    }
}

fn add_demo_controls(hwnd: HWND) -> Result<(), String> {
    let class = wide("BUTTON");
    let dpi = unsafe { GetDpiForWindow(hwnd) } as i32;
    let scale = |n| n * dpi / 96;
    for (id, text, x, y, width, style) in [
        (
            SHOT,
            "播放截图（空格）",
            24,
            58,
            156,
            BS_DEFPUSHBUTTON as u32 | WS_GROUP,
        ),
        (
            WATCH,
            "持续观察（O）",
            192,
            58,
            156,
            (BS_AUTOCHECKBOX | BS_PUSHLIKE) as u32,
        ),
        (
            SCREEN,
            "整屏双图",
            24,
            109,
            112,
            (BS_AUTORADIOBUTTON | BS_PUSHLIKE) as u32 | WS_GROUP,
        ),
        (
            WINDOW,
            "当前窗口",
            148,
            109,
            112,
            (BS_AUTORADIOBUTTON | BS_PUSHLIKE) as u32,
        ),
        (
            REGION,
            "窗口内选区",
            272,
            109,
            112,
            (BS_AUTORADIOBUTTON | BS_PUSHLIKE) as u32,
        ),
    ] {
        let label = wide(text);
        let control = unsafe {
            CreateWindowExW(
                0,
                class.as_ptr(),
                label.as_ptr(),
                WS_CHILD | WS_VISIBLE | WS_TABSTOP | style,
                scale(x),
                scale(y),
                scale(width),
                scale(34),
                hwnd,
                id as usize as _,
                GetModuleHandleW(null()),
                null(),
            )
        };
        if control.is_null() {
            return Err(format!("创建演示控件：{}", std::io::Error::last_os_error()));
        }
        unsafe {
            SendMessageW(
                control,
                WM_SETFONT,
                GetStockObject(DEFAULT_GUI_FONT) as usize,
                0,
            )
        };
    }
    unsafe { CheckRadioButton(hwnd, SCREEN as i32, REGION as i32, WINDOW as i32) };
    Ok(())
}

struct Demo {
    hwnd: HWND,
    corners: Corners,
    crop_corners: Corners,
    target: Target,
    watch: Option<Instant>,
    shot: Option<Instant>,
    shot_crop: Option<Target>,
    reduce: bool,
    pose: Option<Pose>,
    frame_epoch: usize,
    clock: Option<FrameClock>,
    error: Option<String>,
}

impl Demo {
    fn follow(&mut self) -> Result<(), String> {
        if self.pose.is_some() && matches!(self.target, Target::Window { .. }) {
            self.corners.render(self.target, self.pose)?;
        }
        Ok(())
    }

    fn key(&mut self, key: u32) -> Result<(), String> {
        match key {
            0x1B => unsafe { PostQuitMessage(0) },
            SCREEN..=REGION => {
                self.target = if key == SCREEN {
                    Target::Screen(
                        display(unsafe { MonitorFromWindow(self.hwnd, MONITOR_DEFAULTTONEAREST) })?
                            .bounds,
                    )
                } else {
                    Target::Window {
                        hwnd: self.hwnd,
                        region: key == REGION,
                    }
                };
                self.corners.hide();
                self.crop_corners.hide();
                self.shot = None;
                self.shot_crop = None;
                unsafe { CheckRadioButton(self.hwnd, SCREEN as i32, REGION as i32, key as i32) };
            }
            SHOT => {
                self.shot = Some(Instant::now());
                self.shot_crop =
                    if let Target::Screen(screen) = self.target {
                        let mut point = POINT::default();
                        win(
                            unsafe { GetPhysicalCursorPos(&mut point) },
                            "读取局部截图中心",
                        )?;
                        let w = screen.width().min(960);
                        let h = screen.height().min(640);
                        let x = (point.x - w / 2).clamp(screen.0, screen.2 - w);
                        let y = (point.y - h / 2).clamp(screen.1, screen.3 - h);
                        (w < screen.width() || h < screen.height())
                            .then_some(Target::Screen(Bounds(x, y, x + w, y + h)))
                    } else {
                        None
                    };
            }
            WATCH => {
                self.watch = if self.watch.is_some() {
                    None
                } else {
                    Some(Instant::now())
                };
                let checked = if self.watch.is_some() {
                    BST_CHECKED
                } else {
                    BST_UNCHECKED
                };
                unsafe {
                    SendDlgItemMessageW(self.hwnd, WATCH as i32, BM_SETCHECK, checked as usize, 0)
                };
            }
            _ => {}
        }
        self.update()
    }

    fn update(&mut self) -> Result<(), String> {
        let age = self.shot.map(|at| at.elapsed());
        let current = animation(age, self.watch.map(|at| at.elapsed()), self.reduce);
        self.corners.render(self.target, current)?;
        self.pose = current;
        if let Some(crop) = self.shot_crop {
            let faint = animation(age, None, self.reduce).map(|mut style| {
                style.alpha = (f32::from(style.alpha) * 0.55).round() as u8;
                style
            });
            self.crop_corners.render(crop, faint)?;
            if faint.is_none() {
                self.shot_crop = None;
            }
        }
        if current.is_some() && self.clock.is_none() {
            self.frame_epoch = self.frame_epoch.wrapping_add(1);
            self.clock = Some(FrameClock::start(self.hwnd, self.frame_epoch)?);
        } else if current.is_none() {
            self.clock = None;
        }
        Ok(())
    }
}

struct FrameClock {
    active: Arc<AtomicBool>,
    posted: Arc<AtomicBool>,
}

impl FrameClock {
    fn start(hwnd: HWND, epoch: usize) -> Result<Self, String> {
        let clock = Self {
            active: Arc::new(AtomicBool::new(true)),
            posted: Arc::new(AtomicBool::new(false)),
        };
        let active = clock.active.clone();
        let posted = clock.posted.clone();
        let hwnd = hwnd as usize;
        thread::Builder::new()
            .name("capture-corners-vsync".into())
            .spawn(move || {
                // 合成等待留在后台，拖动的系统消息循环也能分派窗口帧消息。
                while active.load(Ordering::Acquire) {
                    let start = Instant::now();
                    let status = unsafe { DwmFlush() };
                    if status < 0 {
                        thread::sleep(Duration::from_millis(16).saturating_sub(start.elapsed()));
                    } else if start.elapsed() < Duration::from_millis(2) {
                        // 未等待合成就返回时留出调度间隔，避免后台线程空转。
                        thread::sleep(Duration::from_millis(4));
                    }
                    if active.load(Ordering::Acquire)
                        && !posted.swap(true, Ordering::AcqRel)
                        && unsafe { PostMessageW(hwnd as HWND, FRAME_MESSAGE, epoch, 0) } == 0
                    {
                        posted.store(false, Ordering::Release);
                    }
                }
            })
            .map_err(|error| format!("启动角线合成节拍：{error}"))?;
        FRAME_POST.with(|slot| slot.replace(Some((epoch, clock.posted.clone()))));
        Ok(clock)
    }
}

impl Drop for FrameClock {
    fn drop(&mut self) {
        self.active.store(false, Ordering::Release);
        FRAME_POST.with(|slot| slot.take());
    }
}

thread_local! {
    static DEMO: RefCell<Option<Demo>> = const { RefCell::new(None) };
    static FRAME_POST: RefCell<Option<(usize, Arc<AtomicBool>)>> = const { RefCell::new(None) };
}

fn on_frame(epoch: usize) {
    let posted = FRAME_POST.with(|slot| {
        slot.borrow()
            .as_ref()
            .filter(|(current, _)| *current == epoch)
            .map(|(_, posted)| posted.clone())
    });
    if let Some(posted) = posted {
        drive_demo(Demo::update);
        // 若系统在原生调用期间重入消息循环，跳过这帧后仍允许发送下一帧。
        posted.store(false, Ordering::Release);
    }
}

fn drive_demo(update: impl FnOnce(&mut Demo) -> Result<(), String>) {
    DEMO.with(|slot| {
        let Ok(mut slot) = slot.try_borrow_mut() else {
            return;
        };
        if let Some(demo) = slot.as_mut() {
            if let Err(error) = update(demo) {
                demo.error = Some(error);
                unsafe { PostQuitMessage(1) };
            }
        }
    });
}

pub fn demo() -> Result<(), String> {
    initialize()?;
    let mut cursor = POINT::default();
    win(unsafe { GetPhysicalCursorPos(&mut cursor) }, "读取鼠标位置")?;
    let Bounds(left, top, right, bottom) =
        display(unsafe { MonitorFromPoint(cursor, MONITOR_DEFAULTTOPRIMARY) })?.bounds;
    let x = left + ((right - left - 650) / 2).max(0);
    let y = top + ((bottom - top - 410) / 2).max(0);
    let window = Window::create(WindowKind::Demo, Bounds(x, y, x + 650, y + 410))?;
    add_demo_controls(window.0)?;
    let corners = Corners::new()?;
    let crop_corners = Corners::new()?;
    let excluded = corners
        .affinity(WDA_EXCLUDEFROMCAPTURE)
        .and_then(|()| crop_corners.affinity(WDA_EXCLUDEFROMCAPTURE));
    if let Err(error) = excluded {
        eprintln!("本机仅演示叠层：{error}");
    }
    DEMO.with(|slot| {
        slot.replace(Some(Demo {
            hwnd: window.0,
            corners,
            crop_corners,
            target: Target::Window {
                hwnd: window.0,
                region: false,
            },
            watch: None,
            shot: None,
            shot_crop: None,
            reduce: reduced_motion(),
            pose: None,
            frame_epoch: 0,
            clock: None,
            error: None,
        }))
    });
    window.show(true);
    let mut msg = MSG::default();
    let result = loop {
        match unsafe { GetMessageW(&mut msg, null_mut(), 0, 0) } {
            0 => break Ok(()),
            -1 => break Err("读取验证窗口消息失败".into()),
            _ => {}
        }
        if msg.message == WM_KEYDOWN && msg.lParam & (1 << 30) == 0 {
            let key = msg.wParam as u32;
            if (msg.hwnd == window.0 && key == SHOT)
                || (matches!(key, 0x1B | WATCH | SCREEN..=REGION)
                    && (msg.hwnd == window.0 || unsafe { IsChild(window.0, msg.hwnd) } != 0))
            {
                drive_demo(|demo| demo.key(key));
                continue;
            }
        }
        unsafe {
            if IsDialogMessageW(window.0, &msg) == 0 {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    };
    let finished = DEMO.with(|slot| slot.take()).unwrap();
    result.and_then(|()| finished.error.map_or(Ok(()), Err))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "在交互桌面上对照合成节拍及普通窗口定时器"]
    fn measure_frame_clock() {
        let class = wide("STATIC");
        let window = Window(unsafe {
            CreateWindowExW(
                0,
                class.as_ptr(),
                null(),
                0,
                0,
                0,
                0,
                0,
                HWND_MESSAGE,
                null_mut(),
                GetModuleHandleW(null()),
                null(),
            )
        });
        assert!(!window.0.is_null());
        let clock = FrameClock::start(window.0, 1).unwrap();
        let legacy = unsafe { SetTimer(window.0, 1, 16, None) };
        let stop = unsafe { SetTimer(window.0, 2, 1000, None) };
        assert!(legacy != 0 && stop != 0);
        let mut message = MSG::default();
        let (mut frames, mut legacy_ticks) = (0, 0);
        let start = Instant::now();
        loop {
            assert!(unsafe { GetMessageW(&mut message, window.0, 0, 0) } > 0);
            match (message.message, message.wParam) {
                (FRAME_MESSAGE, 1) => {
                    frames += 1;
                    clock.posted.store(false, Ordering::Release);
                }
                (WM_TIMER, id) if id == legacy => legacy_ticks += 1,
                (WM_TIMER, id) if id == stop => break,
                _ => {}
            }
        }
        println!(
            "用时 {} ms，合成帧消息 {frames}，旧定时器消息 {legacy_ticks}",
            start.elapsed().as_millis()
        );
        assert!(frames > 0 && legacy_ticks > 0);
        assert!(unsafe { GetMessageW(&mut message, window.0, FRAME_MESSAGE, FRAME_MESSAGE) } > 0);
        // 暂缓消费一个帧通知，合成线程不会继续累加未处理消息。
        thread::sleep(Duration::from_millis(70));
        assert_eq!(
            unsafe {
                PeekMessageW(
                    &mut message,
                    window.0,
                    FRAME_MESSAGE,
                    FRAME_MESSAGE,
                    PM_REMOVE,
                )
            },
            0
        );
    }
}
