//! 悬浮窗在桌面线程应用实际位置和尺寸，网页命中区域随窗口一起移动。
use crate::floating_geometry::{Bounds, Contour, Point};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::WebviewWindow;

#[cfg(windows)]
mod desktop_timer {
    use std::cell::RefCell;
    use std::collections::HashMap;
    use std::panic::{catch_unwind, AssertUnwindSafe};
    use std::ptr::null_mut;
    use windows_sys::Win32::Foundation::HWND;
    use windows_sys::Win32::UI::WindowsAndMessaging::{KillTimer, SetTimer};

    type TimerTask = Box<dyn FnMut() -> bool>; // TimerTask（返回是否需要下一帧）。
    thread_local! {
        static TASKS: RefCell<HashMap<usize, TimerTask>> = RefCell::new(HashMap::new());
    }

    unsafe extern "system" fn tick(_: HWND, _: u32, timer: usize, _: u32) {
        // 调整原生窗口可能重入消息循环，先取出任务，避免重复执行同一帧。
        let Some(mut task) = TASKS.with(|tasks| tasks.borrow_mut().remove(&timer)) else {
            return;
        };
        let repeat = catch_unwind(AssertUnwindSafe(&mut task)).unwrap_or(false);
        if repeat {
            TASKS.with(|tasks| tasks.borrow_mut().insert(timer, task));
        } else {
            unsafe { KillTimer(null_mut(), timer) };
        }
    }

    pub(super) fn start(
        interval_ms: u32,
        task: impl FnMut() -> bool + 'static,
    ) -> Result<(), String> {
        let timer = unsafe { SetTimer(null_mut(), 0, interval_ms, Some(tick)) };
        if timer == 0 {
            return Err(format!(
                "无法开始悬浮窗计时：{}",
                std::io::Error::last_os_error()
            ));
        }
        TASKS.with(|tasks| tasks.borrow_mut().insert(timer, Box::new(task)));
        Ok(())
    }
}

/// start_window_timer（窗口计时）：在桌面线程启动，任务返回是否继续更新。
pub fn start_window_timer(
    window: &WebviewWindow,
    interval_ms: u32,
    task: impl FnMut() -> bool + Send + 'static,
) -> Result<(), String> {
    #[cfg(windows)]
    {
        let _ = window;
        desktop_timer::start(interval_ms, task)
    }
    #[cfg(not(windows))]
    {
        let window = window.clone();
        std::thread::spawn(move || {
            let mut task = task;
            loop {
                std::thread::sleep(Duration::from_millis(u64::from(interval_ms)));
                let (reply, done) = std::sync::mpsc::channel();
                if window
                    .run_on_main_thread(move || {
                        let repeat = task();
                        let _ = reply.send((task, repeat));
                    })
                    .is_err()
                {
                    break;
                }
                match done.recv() {
                    Ok((next, true)) => task = next,
                    _ => break,
                }
            }
        });
        Ok(())
    }
}

/// 拖动采样与两个窗口共用桌面合成节拍；等待刷新不会阻塞界面线程，繁忙时合并待绘帧。
#[cfg(windows)]
pub fn start_window_frames(
    window: &WebviewWindow,
    task: impl FnMut() -> bool + Send + 'static,
) -> Result<(), String> {
    use std::cell::{Cell, RefCell};
    use std::panic::{catch_unwind, AssertUnwindSafe};
    use windows_sys::Win32::Graphics::Dwm::DwmFlush;
    type FrameTask = Box<dyn FnMut() -> bool>;
    thread_local! {
        static FRAMES: RefCell<Vec<FrameTask>> = RefCell::new(Vec::new());
        static RUNNING: Cell<bool> = const { Cell::new(false) };
    }
    FRAMES.with(|frames| frames.borrow_mut().push(Box::new(task)));
    if RUNNING.with(|running| running.replace(true)) {
        return Ok(());
    }
    let window = window.clone();
    let started = std::thread::Builder::new()
        .name("floating-vsync".into())
        .spawn(move || {
            use std::sync::atomic::{AtomicBool, Ordering};
            let alive = Arc::new(AtomicBool::new(true));
            let posted = Arc::new(AtomicBool::new(false));
            while alive.load(Ordering::Acquire) {
                let start = Instant::now();
                if unsafe { DwmFlush() } < 0 {
                    // 远程桌面断开等情况下，合成器可能暂时不可用。
                    std::thread::sleep(Duration::from_millis(16).saturating_sub(start.elapsed()));
                }
                if !alive.load(Ordering::Acquire) {
                    break;
                }
                if posted.swap(true, Ordering::AcqRel) {
                    continue;
                }
                let posted = posted.clone();
                let alive = alive.clone();
                if window
                    .run_on_main_thread(move || {
                        if !alive.load(Ordering::Acquire) {
                            return;
                        }
                        let mut tasks = FRAMES.with(|frames| frames.take());
                        tasks.retain_mut(|task| {
                            catch_unwind(AssertUnwindSafe(task)).unwrap_or(false)
                        });
                        let pending = FRAMES.with(|frames| {
                            let mut next = frames.borrow_mut();
                            next.extend(tasks);
                            !next.is_empty()
                        });
                        RUNNING.with(|running| running.set(pending));
                        alive.store(pending, Ordering::Release);
                        posted.store(false, Ordering::Release);
                    })
                    .is_err()
                {
                    break;
                }
            }
        });
    if let Err(error) = started {
        RUNNING.with(|running| running.set(false));
        FRAMES.with(|frames| frames.borrow_mut().clear());
        return Err(error.to_string());
    }
    Ok(())
}

#[cfg(not(windows))]
pub fn start_window_frames(
    window: &WebviewWindow,
    task: impl FnMut() -> bool + Send + 'static,
) -> Result<(), String> {
    start_window_timer(window, 16, task)
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Motion {
    Instant, // Instant（立即布局）：用于首帧和显示器变化。
    Animate, // Animate（过渡至目标）：贴边、脱离、悬停。
    Follow,  // Follow（跟随拖动）：沿用未完成的过渡，否则直接定位。
}

#[derive(Default)]
struct MotionState {
    generation: u64,        // generation（窗口过渡代次）。
    target: Option<Bounds>, // target（当前过渡目标）。
}

#[derive(Default)]
pub struct WindowMotion(Arc<Mutex<MotionState>>);

#[derive(Default)]
struct ClipState {
    generation: u64,
    target: Option<Contour>,
    painted: Option<Contour>,
    polygon: Option<[(i32, i32); 36]>,
}

#[derive(Default)]
pub struct WindowClip(Arc<Mutex<ClipState>>);

pub fn window_bounds(window: &WebviewWindow) -> Result<Bounds, String> {
    let position = window.outer_position().map_err(|error| error.to_string())?;
    let size = window.outer_size().map_err(|error| error.to_string())?;
    Ok(Bounds {
        origin: Point {
            x: f64::from(position.x),
            y: f64::from(position.y),
        },
        width: f64::from(size.width),
        height: f64::from(size.height),
    })
}

fn reposition(
    window: &WebviewWindow,
    bounds: Bounds,
    above_orb: bool,
    resize: bool,
) -> Result<(), String> {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            SetWindowPos, HWND_TOPMOST, SWP_NOACTIVATE, SWP_NOCOPYBITS, SWP_NOSIZE, SWP_NOZORDER,
        };
        let handle = window.hwnd().map_err(|error| error.to_string())?;
        // 展示窗可以覆盖球体宿主的透明边缘，命中区仍随实际展示边界移动。
        let (after, flags) = if above_orb {
            (HWND_TOPMOST, SWP_NOACTIVATE)
        } else {
            (std::ptr::null_mut(), SWP_NOACTIVATE | SWP_NOZORDER)
        };
        let result = unsafe {
            SetWindowPos(
                handle.0,
                after,
                bounds.origin.x.round() as i32,
                bounds.origin.y.round() as i32,
                bounds.width.round() as i32,
                bounds.height.round() as i32,
                flags | SWP_NOCOPYBITS | if resize { 0 } else { SWP_NOSIZE },
            )
        };
        if result == 0 {
            return Err(std::io::Error::last_os_error().to_string());
        }
    }
    #[cfg(not(windows))]
    {
        let _ = above_orb;
        window
            .set_position(tauri::PhysicalPosition::new(
                bounds.origin.x.round() as i32,
                bounds.origin.y.round() as i32,
            ))
            .map_err(|error| error.to_string())?;
        if !resize {
            return Ok(());
        }
        window
            .set_size(tauri::PhysicalSize::new(
                bounds.width.round() as u32,
                bounds.height.round() as u32,
            ))
            .map_err(|error| error.to_string())?;
    }
    Ok(())
}

fn animations_enabled() -> bool {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            SystemParametersInfoW, SPI_GETCLIENTAREAANIMATION,
        };
        let mut enabled = 1_i32;
        unsafe {
            SystemParametersInfoW(
                SPI_GETCLIENTAREAANIMATION,
                0,
                (&mut enabled as *mut i32).cast(),
                0,
            )
        };
        enabled != 0
    }
    #[cfg(not(windows))]
    true
}

fn paint_contour(window: &WebviewWindow, polygon: &[(i32, i32); 36]) -> Result<(), String> {
    #[cfg(windows)]
    {
        use windows_sys::Win32::Foundation::POINT;
        use windows_sys::Win32::Graphics::Gdi::{
            CreatePolygonRgn, DeleteObject, SetWindowRgn, WINDING,
        };
        let handle = window.hwnd().map_err(|e| e.to_string())?;
        let points = polygon.map(|(x, y)| POINT { x, y });
        let region = unsafe { CreatePolygonRgn(points.as_ptr(), points.len() as i32, WINDING) };
        if region.is_null() {
            return Err("无法建立悬浮窗轮廓。".into());
        }
        if unsafe { SetWindowRgn(handle.0, region, 1) } == 0 {
            unsafe { DeleteObject(region) };
            return Err("无法应用悬浮窗轮廓。".into());
        }
    }
    #[cfg(not(windows))]
    let _ = (window, polygon);
    Ok(())
}

impl WindowClip {
    pub fn cancel(&self) {
        let mut state = self.0.lock().unwrap();
        *state = ClipState {
            generation: state.generation.wrapping_add(1),
            ..ClipState::default()
        };
    }

    pub fn apply(
        &self,
        window: &WebviewWindow,
        target: Contour,
        duration_ms: u64,
    ) -> Result<(), String> {
        let (from, generation) = {
            let mut state = self.0.lock().unwrap();
            if state.target == Some(target) {
                return Ok(());
            }
            state.target = Some(target);
            state.generation += 1;
            (state.painted, state.generation)
        };
        let state = self.0.clone();
        let render = window.clone();
        let paint = move |shape: Contour| -> Result<bool, String> {
            let polygon = shape.outline();
            {
                let mut state = state.lock().unwrap();
                if state.generation != generation {
                    return Ok(false);
                }
                state.painted = Some(shape);
                if state.polygon.as_ref() == Some(&polygon) {
                    return Ok(true);
                }
            }
            // SetWindowRgn 可能重入窗口消息循环，调用时不持有状态锁。
            let result = paint_contour(&render, &polygon);
            let mut state = state.lock().unwrap();
            if state.generation == generation {
                if result.is_ok() {
                    state.polygon = Some(polygon)
                } else {
                    state.target = None;
                    state.polygon = None
                }
            }
            result.map(|_| true)
        };
        if let Some(from) = from.filter(|_| {
            duration_ms > 0 && animations_enabled() && window.is_visible().unwrap_or(false)
        }) {
            let start = Instant::now();
            let next = paint.clone();
            if start_window_frames(window, move || {
                let t = (start.elapsed().as_secs_f64() * 1000. / duration_ms as f64).min(1.);
                next(from.interpolate(target, 1. - (1. - t).powi(3))).unwrap_or(false) && t < 1.
            })
            .is_ok()
            {
                return Ok(());
            }
        }
        paint(target).map(|_| ())
    }
}

impl WindowMotion {
    pub fn cancel(&self) {
        self.0.lock().unwrap().target = None;
    }

    pub fn active(&self) -> bool {
        self.0.lock().unwrap().target.is_some()
    }

    pub fn apply(
        &self,
        window: &WebviewWindow,
        target: Bounds,
        motion: Motion,
        above_orb: bool,
    ) -> Result<(), String> {
        if motion == Motion::Follow {
            if let Some(pending) = self.0.lock().unwrap().target.as_mut() {
                *pending = target;
                return Ok(());
            }
        }
        self.cancel();
        if motion != Motion::Animate
            || !animations_enabled()
            || !window.is_visible().unwrap_or(false)
        {
            return reposition(window, target, above_orb, true);
        }
        let origin = window_bounds(window)?;
        if origin == target {
            return reposition(window, target, above_orb, true);
        }
        let generation = {
            let mut state = self.0.lock().unwrap();
            state.generation += 1;
            state.target = Some(target);
            state.generation
        };
        let state = self.0.clone();
        let render = window.clone();
        let start = Instant::now();
        let duration = Duration::from_millis(160); // 与共享界面的常规过渡时长一致。
        let mut last_bounds = origin;
        let scheduled = start_window_frames(window, move || {
            let fraction = (start.elapsed().as_secs_f64() / duration.as_secs_f64()).min(1.);
            let target = {
                let mut state = state.lock().unwrap();
                if state.generation != generation {
                    return false;
                }
                if fraction == 1. {
                    state.target.take()
                } else {
                    state.target
                }
            };
            let Some(target) = target else { return false };
            let eased = 1. - (1. - fraction).powi(3);
            let mut bounds = origin.interpolate(target, eased);
            // 移动期间保持网页绘制表面尺寸稳定，只在过渡两端分配或收紧画布。
            if fraction < 1. {
                bounds.width = target.width.max(origin.width);
                bounds.height = target.height.max(origin.height);
            }
            let resize = bounds.width.round() != last_bounds.width.round()
                || bounds.height.round() != last_bounds.height.round();
            let moved = resize
                || bounds.origin.x.round() != last_bounds.origin.x.round()
                || bounds.origin.y.round() != last_bounds.origin.y.round();
            last_bounds = bounds;
            if moved && reposition(&render, bounds, false, resize).is_err() {
                let mut state = state.lock().unwrap();
                if state.generation == generation {
                    state.target = None;
                }
                return false;
            }
            fraction < 1.
        });
        if scheduled.is_err() {
            self.cancel();
            return reposition(window, target, above_orb, true);
        }
        Ok(())
    }
}
