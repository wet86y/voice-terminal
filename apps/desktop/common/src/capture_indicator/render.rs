//! Windows 原生四角描边，正式采集与独立演示共用。
use std::{
    mem::size_of,
    ptr::{null, null_mut},
    sync::OnceLock,
    time::Duration,
};
use windows_sys::Win32::{
    Foundation::{HWND, POINT, RECT, SIZE},
    Graphics::{
        Dwm::{DwmGetWindowAttribute, DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS},
        Gdi::*,
    },
    System::LibraryLoader::GetModuleHandleW,
    UI::WindowsAndMessaging::*,
};
pub const SHOT_DURATION: Duration = Duration::from_millis(750);
const SUBPIXELS: i32 = 8;
pub fn accent() -> [u8; 3] {
    static ACCENT: OnceLock<[u8; 3]> = OnceLock::new();
    *ACCENT.get_or_init(|| {
        let css = include_str!("../../../../frontend/src/interface/design.css");
        let color = css
            .lines()
            .find_map(|line| line.trim().strip_prefix("--accent:"))
            .and_then(|value| value.trim().strip_prefix('#')?.strip_suffix(';'))
            .filter(|value| value.len() == 6 && value.bytes().all(|byte| byte.is_ascii_hexdigit()))
            .expect("设计系统的 --accent 使用六位十六进制颜色");
        std::array::from_fn(|i| u8::from_str_radix(&color[i * 2..i * 2 + 2], 16).unwrap())
    })
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Bounds(pub i32, pub i32, pub i32, pub i32);

impl From<[i32; 4]> for Bounds {
    fn from([l, t, r, b]: [i32; 4]) -> Self {
        Self(l, t, r, b)
    }
}

impl From<RECT> for Bounds {
    fn from(r: RECT) -> Self {
        Self(r.left, r.top, r.right, r.bottom)
    }
}

impl Bounds {
    pub fn width(self) -> i32 {
        self.2 - self.0
    }

    pub fn height(self) -> i32 {
        self.3 - self.1
    }

    fn inset(self, x: i32, y: i32) -> Self {
        Self(self.0 + x, self.1 + y, self.2 - x, self.3 - y)
    }
}

pub struct Display {
    pub bounds: Bounds,
    pub id: String,
}

pub fn display(monitor: HMONITOR) -> Result<Display, String> {
    let mut info = MONITORINFOEXW::default();
    info.monitorInfo.cbSize = size_of::<MONITORINFOEXW>() as u32;
    win(
        unsafe { GetMonitorInfoW(monitor, &mut info.monitorInfo) },
        "读取显示器",
    )?;
    let end = info
        .szDevice
        .iter()
        .position(|&c| c == 0)
        .unwrap_or(info.szDevice.len());
    Ok(Display {
        bounds: info.monitorInfo.rcMonitor.into(),
        id: String::from_utf16_lossy(&info.szDevice[..end]),
    })
}

pub fn win(result: i32, action: &str) -> Result<(), String> {
    if result == 0 {
        return Err(format!("{action}：{}", std::io::Error::last_os_error()));
    }
    Ok(())
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

struct Window(HWND);
impl Window {
    fn create() -> Result<Self, String> {
        static CLASS: OnceLock<Result<(), String>> = OnceLock::new();
        let name = wide("VoiceTerminalCaptureCorner");
        CLASS
            .get_or_init(|| {
                let registration = WNDCLASSW {
                    lpfnWndProc: Some(DefWindowProcW),
                    hInstance: unsafe { GetModuleHandleW(null()) },
                    lpszClassName: name.as_ptr(),
                    ..Default::default()
                };
                win(
                    unsafe { RegisterClassW(&registration) }.into(),
                    "注册四角窗口",
                )
            })
            .clone()?;
        let hwnd = unsafe {
            CreateWindowExW(
                WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED,
                name.as_ptr(),
                null(),
                WS_POPUP,
                0,
                0,
                1,
                1,
                null_mut(),
                null_mut(),
                GetModuleHandleW(null()),
                null(),
            )
        };
        if hwnd.is_null() {
            return Err(format!("创建四角窗口：{}", std::io::Error::last_os_error()));
        }
        let window = Self(hwnd);
        win(
            unsafe { SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE) },
            "排除四角截屏",
        )?;
        Ok(window)
    }
    fn hide(&self) {
        unsafe {
            ShowWindow(self.0, SW_HIDE);
        }
    }
}
impl Drop for Window {
    fn drop(&mut self) {
        unsafe {
            DestroyWindow(self.0);
        }
    }
}
#[derive(Clone, Copy)]
pub enum Target {
    Screen(Bounds),
    WindowRegion {
        hwnd: HWND,
        region: Option<crate::observation_client::CaptureRegion>,
    },
    Window {
        hwnd: HWND,
        region: bool,
    },
}

impl Target {
    pub fn bounds(self) -> Option<Bounds> {
        match self {
            Self::Screen(bounds) => Some(bounds),
            Self::WindowRegion { hwnd, region } => {
                let bounds = Self::Window {
                    hwnd,
                    region: false,
                }
                .bounds()?;
                let mapped = match region {
                    Some(r) => r.bounds([bounds.0, bounds.1, bounds.2, bounds.3]).ok()?,
                    None => return Some(bounds),
                };
                Some(Bounds(mapped[0], mapped[1], mapped[2], mapped[3]))
            }
            Self::Window { hwnd, region } => {
                if unsafe { IsWindowVisible(hwnd) == 0 || IsIconic(hwnd) != 0 } {
                    return None;
                }
                let mut cloaked = 0u32;
                if unsafe {
                    DwmGetWindowAttribute(
                        hwnd,
                        DWMWA_CLOAKED as u32,
                        (&mut cloaked as *mut u32).cast(),
                        4,
                    )
                } >= 0
                    && cloaked != 0
                {
                    return None;
                }
                let mut rect = RECT::default();
                if unsafe {
                    DwmGetWindowAttribute(
                        hwnd,
                        DWMWA_EXTENDED_FRAME_BOUNDS as u32,
                        (&mut rect as *mut RECT).cast(),
                        size_of::<RECT>() as u32,
                    )
                } < 0
                    && unsafe { GetWindowRect(hwnd, &mut rect) } == 0
                {
                    return None;
                }
                let bounds = Bounds::from(rect);
                Some(if region {
                    bounds.inset(bounds.width() / 4, bounds.height() / 4)
                } else {
                    bounds
                })
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Pose {
    pub alpha: u8,
    pub offset: i32, // 向内位移，以八分之一物理像素为单位。
}

pub fn animation(
    shot: Option<Duration>,
    watching: Option<Duration>,
    reduced: bool,
) -> Option<Pose> {
    let rest = watching.map(|age| {
        if reduced {
            return Pose {
                alpha: 70,
                offset: 0,
            };
        }
        let wave = (age.as_secs_f64() / 3.0 * std::f64::consts::TAU).cos();
        Pose {
            alpha: (69.0 - 20.0 * wave).round() as u8,
            offset: ((1.0 - wave) * f64::from(SUBPIXELS)).round() as i32,
        }
    });
    let Some(age) = shot.filter(|age| *age < SHOT_DURATION) else {
        return rest;
    };
    let ms = age.as_secs_f64() * 1000.0;
    let rest_alpha = rest.map_or(0.0, |value| f64::from(value.alpha));
    let fade = ((750.0 - ms) / 450.0).clamp(0.0, 1.0);
    let offset = if reduced {
        0.0
    } else if ms < 140.0 {
        1.0 + 5.0 * (1.0 - (1.0 - ms / 140.0).powi(2))
    } else {
        6.0 * ((300.0 - ms) / 160.0).clamp(0.0, 1.0).powi(2)
    };
    Some(Pose {
        alpha: (rest_alpha + (245.0 - rest_alpha) * fade).round() as u8,
        offset: ((offset * f64::from(SUBPIXELS)).round() as i32)
            .max(rest.map_or(0, |value| value.offset)),
    })
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Shape {
    arm: i32,
    stroke: i32,
}

impl Shape {
    fn for_bounds(bounds: Bounds) -> Option<Self> {
        let short = bounds.width().min(bounds.height());
        if short < 8 {
            return None;
        }
        Some(Self {
            arm: ((short / 13).clamp(4, 42) * 3 / 2).min(short / 2),
            stroke: ((short / 155 + 1).clamp(1, 5) * 3 / 2).max(1),
        })
    }

    fn placement(self, bounds: Bounds, pose: Pose) -> ([(i32, i32); 4], i32) {
        let short = bounds.width().min(bounds.height());
        let base = (short / 120).clamp(1, 8) * SUBPIXELS;
        let inset = (base + pose.offset).min((short - 2 * self.arm) / 2 * SUBPIXELS);
        let whole = inset / SUBPIXELS;
        let r = bounds.inset(whole, whole);
        let size = self.arm + 1;
        (
            [
                (r.0, r.1),
                (r.2 - size, r.1),
                (r.0, r.3 - size),
                (r.2 - size, r.3 - size),
            ],
            inset % SUBPIXELS,
        )
    }

    fn coverage(self, x: i32, y: i32, index: usize) -> u8 {
        let x = if index % 2 == 0 { x } else { self.arm - 1 - x };
        let y = if index < 2 { y } else { self.arm - 1 - y };
        let (arm, stroke) = (self.arm as f32, self.stroke as f32);
        let half = stroke * 0.5;
        let bend = arm * 0.24;
        let tangent = half + bend;
        if x.min(y) as f32 >= tangent {
            return 0;
        }
        let inner = (bend - half).max(0.0).powi(2);
        let outer = (bend + half).powi(2);
        let mut covered = 0;
        for sy in 0..4 {
            for sx in 0..4 {
                let x = x as f32 + (sx as f32 + 0.5) / 4.0;
                let y = y as f32 + (sy as f32 + 0.5) / 4.0;
                // 直线、圆弧共享一条中心线，按距中心线的距离绘制描边及圆形端点。
                let straight = |along: f32, across: f32| {
                    let dx = along - along.clamp(tangent, arm - half);
                    let dy = across - half;
                    dx * dx + dy * dy <= half * half
                };
                let dx = x - tangent;
                let dy = y - tangent;
                let elbow = dx < 0.0 && dy < 0.0 && (inner..=outer).contains(&(dx * dx + dy * dy));
                covered += u16::from(straight(x, y) || straight(y, x) || elbow);
            }
        }
        ((covered * 255 + 8) / 16) as u8
    }
}

pub fn corner_points(bounds: Bounds, pose: Pose) -> [(i32, i32); 4] {
    let shape = Shape::for_bounds(bounds).expect("验证夹具尺寸有效");
    let (origins, _) = shape.placement(bounds, pose);
    std::array::from_fn(|index| {
        let (x, y) = origins[index];
        (
            x + shape.arm / 2,
            y + if index >= 2 {
                shape.arm - shape.stroke / 2
            } else {
                shape.stroke / 2
            },
        )
    })
}

struct Surface {
    size: usize,
    dc: HDC,
    bitmap: HBITMAP,
    previous: HGDIOBJ,
    pixels: *mut [u8; 4],
}

impl Surface {
    fn new(size: usize) -> Result<Self, String> {
        let mut surface = Self {
            size,
            dc: unsafe { CreateCompatibleDC(null_mut()) },
            bitmap: null_mut(),
            previous: null_mut(),
            pixels: null_mut(),
        };
        if surface.dc.is_null() {
            return Err("无法为角线创建绘图上下文".into());
        }
        let mut info = BITMAPINFO::default();
        info.bmiHeader.biSize = size_of::<BITMAPINFOHEADER>() as u32;
        info.bmiHeader.biWidth = size as i32;
        info.bmiHeader.biHeight = -(size as i32);
        info.bmiHeader.biPlanes = 1;
        info.bmiHeader.biBitCount = 32;
        info.bmiHeader.biCompression = BI_RGB;
        let mut pixels = null_mut();
        surface.bitmap = unsafe {
            CreateDIBSection(
                surface.dc,
                &info,
                DIB_RGB_COLORS,
                &mut pixels,
                null_mut(),
                0,
            )
        };
        if surface.bitmap.is_null() || pixels.is_null() {
            return Err("无法为角线分配位图".into());
        }
        surface.previous = unsafe { SelectObject(surface.dc, surface.bitmap) };
        if surface.previous.is_null() {
            return Err("无法选用角线位图".into());
        }
        surface.pixels = pixels.cast();
        Ok(surface)
    }

    fn paint(&mut self, index: usize, mask: &[u8]) {
        let [r, g, b] = accent();
        let size = self.size;
        let pixels = unsafe { std::slice::from_raw_parts_mut(self.pixels, size * size) };
        for (i, pixel) in pixels.iter_mut().enumerate() {
            let (x, y) = (i % size, i / size);
            let x = if index % 2 == 0 { x } else { size - 1 - x };
            let y = if index < 2 { y } else { size - 1 - y };
            let alpha = mask[y * size + x];
            let blend = |value| ((u16::from(value) * u16::from(alpha) + 127) / 255) as u8;
            *pixel = [blend(b), blend(g), blend(r), alpha];
        }
    }

    fn show(&self, hwnd: HWND, x: i32, y: i32, alpha: u8) -> Result<(), String> {
        let target = POINT { x, y };
        let source = POINT::default();
        let size = SIZE {
            cx: self.size as i32,
            cy: self.size as i32,
        };
        let blend = BLENDFUNCTION {
            BlendOp: AC_SRC_OVER as u8,
            BlendFlags: 0,
            SourceConstantAlpha: alpha,
            AlphaFormat: AC_SRC_ALPHA as u8,
        };
        win(
            unsafe {
                UpdateLayeredWindow(
                    hwnd,
                    null_mut(),
                    &target,
                    &size,
                    self.dc,
                    &source,
                    0,
                    &blend,
                    ULW_ALPHA,
                )
            },
            "绘制角线",
        )
    }
}

impl Drop for Surface {
    fn drop(&mut self) {
        unsafe {
            if !self.previous.is_null() {
                SelectObject(self.dc, self.previous);
            }
            if !self.bitmap.is_null() {
                DeleteObject(self.bitmap);
            }
            if !self.dc.is_null() {
                DeleteDC(self.dc);
            }
        }
    }
}

struct Corner {
    window: Window,
    surface: Option<Surface>,
    previous: Option<(i32, i32, u8)>,
}

pub struct Corners {
    parts: [Corner; 4],
    shape: Option<Shape>,
    fraction: i32,
    mask: Vec<u8>,
    shifted: Vec<u8>,
}

impl Corners {
    pub fn new() -> Result<Self, String> {
        let make = || -> Result<Corner, String> {
            Ok(Corner {
                window: Window::create()?,
                surface: None,
                previous: None,
            })
        };
        Ok(Self {
            parts: [make()?, make()?, make()?, make()?],
            shape: None,
            fraction: 0,
            mask: Vec::new(),
            shifted: Vec::new(),
        })
    }

    pub fn affinity(&self, value: u32) -> Result<(), String> {
        for part in &self.parts {
            win(
                unsafe { SetWindowDisplayAffinity(part.window.0, value) },
                "设置角线捕获范围",
            )?;
        }
        Ok(())
    }

    pub fn hide(&mut self) {
        for part in &mut self.parts {
            if part.previous.is_some() {
                part.window.hide();
            }
            part.previous = None;
        }
    }

    pub fn render(&mut self, target: Target, pose: Option<Pose>) -> Result<(), String> {
        let Some((bounds, pose)) = target.bounds().zip(pose) else {
            self.hide();
            return Ok(());
        };
        let Some(shape) = Shape::for_bounds(bounds) else {
            self.hide();
            return Ok(());
        };
        let (origins, fraction) = shape.placement(bounds, pose);
        let size = (shape.arm + 1) as usize;
        let changed_shape = self.shape != Some(shape);
        if changed_shape {
            self.mask.resize(size * size, 0);
            for (i, alpha) in self.mask.iter_mut().enumerate() {
                let (x, y) = ((i % size) as i32, (i / size) as i32);
                *alpha = if x == shape.arm || y == shape.arm {
                    0
                } else {
                    shape.coverage(x, y, 0)
                };
            }
        }
        let redraw = changed_shape || self.fraction != fraction;
        if redraw && fraction != 0 {
            shift_mask(&self.mask, size, fraction, &mut self.shifted);
        }
        self.shape = Some(shape);
        self.fraction = fraction;
        let mask = if fraction == 0 {
            &self.mask
        } else {
            &self.shifted
        };
        let topmost =
            |window| unsafe { GetWindowLongPtrW(window, GWL_EXSTYLE) } as u32 & WS_EX_TOPMOST != 0;
        let order_changed = self.parts.iter().any(|part| part.previous.is_none())
            || match target {
                Target::Screen(_) => false,
                Target::Window { hwnd, .. } | Target::WindowRegion { hwnd, .. } => {
                    let mut next = hwnd;
                    self.parts.iter().rev().any(|part| {
                        let previous = unsafe { GetWindow(next, GW_HWNDPREV) };
                        next = part.window.0;
                        previous != part.window.0
                    })
                }
            };
        let (mut anchor, target_topmost) = match (order_changed, target) {
            (false, _) | (_, Target::Screen(_)) => (HWND_TOPMOST, true),
            (_, Target::Window { hwnd, .. } | Target::WindowRegion { hwnd, .. }) => {
                let mut previous = unsafe { GetWindow(hwnd, GW_HWNDPREV) };
                while self.parts.iter().any(|part| part.window.0 == previous) {
                    previous = unsafe { GetWindow(previous, GW_HWNDPREV) };
                }
                let band = topmost(hwnd);
                let anchor = if previous.is_null() || topmost(previous) != band {
                    if band {
                        HWND_TOPMOST
                    } else {
                        HWND_TOP
                    }
                } else {
                    previous
                };
                (anchor, band)
            }
        };
        let mut moves = [(null_mut(), 0, 0); 4];
        let mut move_count = 0;
        for (index, (part, (x, y))) in self.parts.iter_mut().zip(origins).enumerate() {
            let hwnd = part.window.0;
            if part
                .surface
                .as_ref()
                .is_none_or(|surface| surface.size != size)
            {
                part.surface = Some(Surface::new(size)?);
            }
            let surface = part.surface.as_mut().unwrap();
            if redraw {
                surface.paint(index, mask);
            }
            if redraw
                || part
                    .previous
                    .is_none_or(|(_, _, alpha)| alpha != pose.alpha)
            {
                surface.show(hwnd, x, y, pose.alpha)?;
            } else if part.previous != Some((x, y, pose.alpha)) {
                moves[move_count] = (hwnd, x, y);
                move_count += 1;
            }
            if order_changed {
                if !target_topmost && topmost(hwnd) {
                    win(
                        unsafe {
                            SetWindowPos(
                                hwnd,
                                HWND_NOTOPMOST,
                                0,
                                0,
                                0,
                                0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER,
                            )
                        },
                        "还原普通窗口层级",
                    )?;
                }
                let flags =
                    SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_SHOWWINDOW | SWP_NOMOVE | SWP_NOSIZE;
                win(
                    unsafe { SetWindowPos(hwnd, anchor, 0, 0, 0, 0, flags) },
                    "布置角线",
                )?;
            }
            part.previous = Some((x, y, pose.alpha));
            anchor = hwnd;
        }
        if move_count != 0 {
            let mut batch = unsafe { BeginDeferWindowPos(move_count as i32) };
            for &(hwnd, x, y) in &moves[..move_count] {
                if batch.is_null() {
                    break;
                }
                batch = unsafe {
                    DeferWindowPos(
                        batch,
                        hwnd,
                        null_mut(),
                        x,
                        y,
                        0,
                        0,
                        SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOOWNERZORDER,
                    )
                };
            }
            if batch.is_null() {
                return Err(format!("批量移动角线：{}", std::io::Error::last_os_error()));
            }
            win(unsafe { EndDeferWindowPos(batch) }, "批量移动角线")?;
        }
        Ok(())
    }
}

fn shift_mask(mask: &[u8], size: usize, fraction: i32, shifted: &mut Vec<u8>) {
    // 亚像素位移只重采样透明度，四个角共用同一张已抗锯齿的蒙版。
    shifted.resize(mask.len(), 0);
    let stay = SUBPIXELS - fraction;
    for y in 0..size {
        for x in 0..size {
            let i = y * size + x;
            let left = if x == 0 { 0 } else { i32::from(mask[i - 1]) };
            let above = if y == 0 { 0 } else { i32::from(mask[i - size]) };
            let diagonal = if x == 0 || y == 0 {
                0
            } else {
                i32::from(mask[i - size - 1])
            };
            let weighted = i32::from(mask[i]) * stay * stay
                + (left + above) * stay * fraction
                + diagonal * fraction * fraction;
            shifted[i] = ((weighted + SUBPIXELS * SUBPIXELS / 2) / (SUBPIXELS * SUBPIXELS)) as u8;
        }
    }
}

pub fn reduced_motion() -> bool {
    let mut animations = 1i32;
    unsafe {
        SystemParametersInfoW(
            SPI_GETCLIENTAREAANIMATION,
            0,
            (&mut animations as *mut i32).cast(),
            0,
        )
    };
    animations == 0
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn corner_elbows_and_tips_have_partial_coverage_and_mirror_correctly() {
        let shape = Shape { arm: 32, stroke: 4 };
        assert_eq!(shape.coverage(0, 0, 0), 0);
        assert!((1..255).contains(&shape.coverage(2, 2, 0)));
        assert_eq!(shape.coverage(4, 4, 0), 255);
        assert!((1..255).contains(&shape.coverage(31, 0, 0)));
        assert_eq!(shape.coverage(16, 1, 0), 255);
        assert_eq!(shape.coverage(16, 16, 0), 0);
        assert_eq!(shape.coverage(2, 2, 0), shape.coverage(29, 29, 3));
    }

    #[test]
    fn shot_ends_at_750_ms_and_returns_to_watch_style() {
        let shot = |ms| animation(Some(Duration::from_millis(ms)), None, false);
        assert!(shot(140).unwrap().offset > shot(0).unwrap().offset);
        assert!(shot(500).unwrap().alpha < shot(300).unwrap().alpha);
        assert!(shot(749).is_some());
        assert_eq!(shot(750), None);
        let watch = Some(Duration::from_millis(1500));
        assert_eq!(
            animation(Some(SHOT_DURATION), watch, false),
            animation(None, watch, false)
        );
        assert!(
            animation(None, watch, false).unwrap().alpha
                > animation(None, Some(Duration::ZERO), false).unwrap().alpha
        );
    }

    #[test]
    fn observation_can_move_less_than_a_pixel_without_rounding_it_away() {
        let pose = animation(None, Some(Duration::from_millis(400)), false).unwrap();
        assert!((1..SUBPIXELS).contains(&pose.offset));
        let mut shifted = Vec::new();
        shift_mask(&[255, 0, 0, 0], 2, SUBPIXELS / 2, &mut shifted);
        assert_eq!(shifted, [64; 4]);
    }

    #[test]
    fn reduced_motion_uses_brightness_only_and_smaller_areas_use_thinner_lines() {
        let small = Shape::for_bounds(Bounds(-600, -400, -420, -300)).unwrap();
        let large = Shape::for_bounds(Bounds(-600, -400, 600, 400)).unwrap();
        assert!(small.arm < large.arm && small.stroke < large.stroke);
        assert_eq!(large, Shape { arm: 63, stroke: 7 });
        assert_eq!(
            animation(Some(Duration::from_millis(140)), None, true)
                .unwrap()
                .offset,
            0
        );
        assert_eq!(
            animation(None, Some(Duration::ZERO), true),
            animation(None, Some(Duration::from_secs(1)), true)
        );
    }
}
