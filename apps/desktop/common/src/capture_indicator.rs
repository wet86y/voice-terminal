//! 客户端原生采集动效。生产者仅投递有界通知，绘制和合成等待由专用线程完成。
#[doc(hidden)]
pub mod render;

use render::{animation, reduced_motion, Bounds, Corners, Target};
use std::{
    ptr::{null, null_mut},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        mpsc::{self, SyncSender},
        Arc, OnceLock,
    },
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::{HWND, LPARAM, LRESULT, WPARAM},
    Graphics::Dwm::DwmFlush,
    System::LibraryLoader::GetModuleHandleW,
    UI::{HiDpi::*, WindowsAndMessaging::*},
};

const WAKE: u32 = WM_APP + 12;
const SHOT_REGION: u32 = WM_APP + 13;
const CLASS: &str = "VoiceTerminalCaptureIndicator";
static WORKER: OnceLock<Option<Sender>> = OnceLock::new();

#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Selection {
    Screen([i32; 4]),
    Window {
        id: usize,
        region: Option<crate::observation_client::CaptureRegion>,
    },
}

impl Selection {
    fn target(self) -> Target {
        match self {
            Self::Screen([l, t, r, b]) => Target::Screen(Bounds(l, t, r, b)),
            Self::Window { id, region } => Target::WindowRegion {
                hwnd: id as HWND,
                region,
            },
        }
    }
}

struct Event {
    selection: Selection,
    at: Instant,
    active: Option<Arc<AtomicBool>>,
}

impl Drop for Event {
    fn drop(&mut self) {
        if let Some(active) = &self.active {
            active.store(false, Ordering::Release);
        }
    }
}

struct Sender {
    events: SyncSender<Event>,
    hwnd: Arc<AtomicUsize>,
}

impl Sender {
    fn send(&self, event: Event) -> bool {
        if self.events.try_send(event).is_err() {
            return false;
        }
        let hwnd = self.hwnd.load(Ordering::Acquire) as HWND;
        if !hwnd.is_null() {
            unsafe {
                PostMessageW(hwnd, WAKE, 0, 0);
            }
        }
        true
    }
}

fn worker(publish: bool) -> Option<&'static Sender> {
    WORKER
        .get_or_init(|| {
            let (events, receiver) = mpsc::sync_channel(32);
            let hwnd = Arc::new(AtomicUsize::new(0));
            let address = hwnd.clone();
            thread::Builder::new()
                .name("capture-indicator".into())
                .spawn(move || {
                    if let Err(error) = run(receiver, address.clone(), publish) {
                        eprintln!("原生采集动效已退出：{error}");
                    }
                    address.store(0, Ordering::Release);
                })
                .ok()?;
            Some(Sender { events, hwnd })
        })
        .as_ref()
}

/// 正式客户端启动时异步准备，也接收本机短截图进程的单向显示通知。
pub fn prepare() {
    let _ = worker(true);
}

/// 按需截图的启动通知。短进程只向常驻原生窗口投递坐标，无回执或播放等待。
pub(crate) fn shot(selection: Selection) {
    if let Some(Some(sender)) = WORKER.get() {
        sender.send(Event {
            selection,
            at: Instant::now(),
            active: None,
        });
        return;
    }
    let Selection::Screen(bounds) = selection else {
        return;
    };
    let class = wide(CLASS);
    let title = broker_title();
    let hwnd = unsafe { FindWindowW(class.as_ptr(), title.as_ptr()) };
    if !hwnd.is_null() {
        let pack = |a: i32, b: i32| a as u32 as u64 | ((b as u32 as u64) << 32);
        unsafe {
            PostMessageW(
                hwnd,
                SHOT_REGION,
                pack(bounds[0], bounds[1]) as usize,
                pack(bounds[2], bounds[3]) as isize,
            );
        }
    }
}

/// 与实际采集源同寿命。暂停、错误和退出通过原有 suspend/drop 边界撤销显示。
pub(crate) struct Watch {
    current: Option<(Selection, Arc<AtomicBool>)>,
}

impl Default for Watch {
    fn default() -> Self {
        let _ = worker(false);
        Self { current: None }
    }
}

impl Watch {
    pub(crate) fn update(&mut self, selection: Selection) {
        if self
            .current
            .as_ref()
            .is_some_and(|(old, active)| *old == selection && active.load(Ordering::Acquire))
        {
            return;
        }
        self.suspend();
        let active = Arc::new(AtomicBool::new(true));
        if worker(false).is_some_and(|sender| {
            sender.send(Event {
                selection,
                at: Instant::now(),
                active: Some(active.clone()),
            })
        }) {
            self.current = Some((selection, active));
        }
    }

    pub(crate) fn suspend(&mut self) {
        if let Some((_, active)) = self.current.take() {
            active.store(false, Ordering::Release);
        }
    }
}

impl Drop for Watch {
    fn drop(&mut self) {
        self.suspend();
    }
}

struct Layer {
    event: Event,
    shot: Option<Instant>,
    corners: Corners,
}

impl Layer {
    fn alive(&self) -> bool {
        self.event
            .active
            .as_ref()
            .is_some_and(|active| active.load(Ordering::Acquire))
            || self
                .shot
                .is_some_and(|at| at.elapsed() < render::SHOT_DURATION)
    }
    fn render(&mut self, reduced: bool) -> Result<(), String> {
        let watching = self
            .event
            .active
            .as_ref()
            .is_some_and(|active| active.load(Ordering::Acquire));
        self.corners.render(
            self.event.selection.target(),
            animation(
                self.shot.map(|at| at.elapsed()),
                watching.then(|| self.event.at.elapsed()),
                reduced,
            ),
        )
    }
}

thread_local! { static INCOMING: std::cell::RefCell<Vec<Event>> = const { std::cell::RefCell::new(Vec::new()) }; }

unsafe extern "system" fn window_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    if msg == SHOT_REGION {
        let unpack = |v: u64| (v as u32 as i32, (v >> 32) as u32 as i32);
        let (l, t) = unpack(wparam as u64);
        let (r, b) = unpack(lparam as u64);
        // 外部显示通知仅携带矩形，限定尺寸以保护原生绘制资源。
        if r.checked_sub(l).is_some_and(|v| (8..=65535).contains(&v))
            && b.checked_sub(t).is_some_and(|v| (8..=65535).contains(&v))
        {
            INCOMING.with(|slot| {
                let mut events = slot.borrow_mut();
                if events.len() < 32 {
                    events.push(Event {
                        selection: Selection::Screen([l, t, r, b]),
                        at: Instant::now(),
                        active: None,
                    });
                }
            });
        }
        return 0;
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

fn wide(value: &str) -> Vec<u16> {
    value.encode_utf16().chain([0]).collect()
}

fn broker_title() -> Vec<u16> {
    // 可执行文件绝对路径区分开发和安装实例，无磁盘写入或端点发现往返。
    wide(
        &std::env::current_exe()
            .map(|p| p.to_string_lossy().to_lowercase())
            .unwrap_or_default(),
    )
}

fn run(
    receiver: mpsc::Receiver<Event>,
    address: Arc<AtomicUsize>,
    publish: bool,
) -> Result<(), String> {
    unsafe {
        SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
    let name = wide(CLASS);
    let registration = WNDCLASSW {
        lpfnWndProc: Some(window_proc),
        hInstance: unsafe { GetModuleHandleW(null()) },
        lpszClassName: name.as_ptr(),
        ..Default::default()
    };
    render::win(
        unsafe { RegisterClassW(&registration) }.into(),
        "注册采集动效消息窗口",
    )?;
    let title = broker_title();
    let hwnd = unsafe {
        CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            name.as_ptr(),
            title.as_ptr(),
            0,
            0,
            0,
            0,
            0,
            if publish { null_mut() } else { HWND_MESSAGE },
            null_mut(),
            GetModuleHandleW(null()),
            null(),
        )
    };
    if hwnd.is_null() {
        return Err("无法创建采集动效消息窗口".into());
    }
    address.store(hwnd as usize, Ordering::Release);
    let reduced = reduced_motion();
    let mut layers: Vec<Layer> = Vec::new();
    let mut message = MSG::default();
    loop {
        while unsafe { PeekMessageW(&mut message, null_mut(), 0, 0, PM_REMOVE) } != 0 {
            if message.message == WM_QUIT {
                unsafe {
                    DestroyWindow(hwnd);
                }
                return Ok(());
            }
            unsafe {
                DispatchMessageW(&message);
            }
        }
        layers.retain(Layer::alive);
        let events = receiver.try_iter().chain(INCOMING.with(|slot| slot.take()));
        for event in events {
            // 同一目标共用四角，截图在观察样式上跳动，再回到呼吸样式。
            if let Some(layer) = layers.iter_mut().find(|layer| {
                layer.event.selection == event.selection
                    && (event.active.is_none()
                        || layer
                            .event
                            .active
                            .as_ref()
                            .is_none_or(|active| !active.load(Ordering::Acquire)))
            }) {
                if event.active.is_none() {
                    layer.shot = Some(event.at);
                } else {
                    layer.event = event;
                }
            } else if layers.len() < 32 {
                if let Ok(corners) = Corners::new() {
                    let shot = event.active.is_none().then_some(event.at);
                    layers.push(Layer {
                        event,
                        shot,
                        corners,
                    });
                }
            }
        }
        layers.retain_mut(|layer| layer.alive() && layer.render(reduced).is_ok());
        if layers.is_empty() {
            if unsafe { GetMessageW(&mut message, null_mut(), 0, 0) } <= 0 {
                break;
            }
            unsafe {
                DispatchMessageW(&message);
            }
        } else {
            let started = Instant::now();
            let status = unsafe { DwmFlush() };
            let delay = if status < 0 { 16 } else { 4 };
            if started.elapsed() < Duration::from_millis(2) {
                thread::sleep(Duration::from_millis(delay));
            }
        }
    }
    unsafe {
        DestroyWindow(hwnd);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stalled_renderer_drops_notifications_without_waiting_for_capacity() {
        let (events, receiver) = mpsc::sync_channel(1);
        let sender = Sender {
            events,
            hwnd: Arc::new(AtomicUsize::new(0)),
        };
        let event = || Event {
            selection: Selection::Screen([0, 0, 800, 600]),
            at: Instant::now(),
            active: None,
        };
        assert!(sender.send(event()));
        let started = Instant::now();
        for _ in 0..1000 {
            assert!(!sender.send(event()));
        }
        assert!(started.elapsed() < Duration::from_millis(100));
        drop(receiver);
        assert!(!sender.send(event()));
    }

    #[test]
    fn stopped_or_failed_observation_cannot_leave_a_live_layer() {
        let active = Arc::new(AtomicBool::new(true));
        let mut watch = Watch {
            current: Some((Selection::Screen([0, 0, 800, 600]), active.clone())),
        };
        watch.suspend();
        assert!(!active.load(Ordering::Acquire));
        active.store(true, Ordering::Release);
        drop(Event {
            selection: Selection::Screen([0, 0, 800, 600]),
            at: Instant::now(),
            active: Some(active.clone()),
        });
        assert!(!active.load(Ordering::Acquire));
    }
}
