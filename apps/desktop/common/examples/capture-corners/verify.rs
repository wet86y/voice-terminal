use super::desktop::*;
use super::voice_desktop_common::native_screen::{self, ObservationFrame};
use std::{io::Cursor, time::Instant};
use windows_sys::Win32::{
    Foundation::{GetLastError, POINT},
    Graphics::{
        Dwm::DwmFlush,
        Gdi::{MonitorFromPoint, MONITOR_DEFAULTTONEAREST},
    },
    UI::WindowsAndMessaging::*,
};

const PROBE_POSE: Pose = Pose {
    alpha: 255,
    offset: 0,
};

pub fn run() -> Result<(), String> {
    run_with_observation(|_, _, _, _, _| Ok(()))
}

pub fn run_with_observation(
    check_observation: impl FnOnce(&mut Corners, Target, &Display, Bounds, Pose) -> Result<(), String>,
) -> Result<(), String> {
    initialize()?;
    let mut cursor = POINT::default();
    win(
        unsafe { GetPhysicalCursorPos(&mut cursor) },
        "读取鼠标所在显示器",
    )?;
    let display = display(unsafe { MonitorFromPoint(cursor, MONITOR_DEFAULTTONEAREST) })?;
    let monitor = display.bounds;
    println!("验证显示器 {}，物理范围 {monitor:?}", display.id);
    let (w, h) = (monitor.width().min(2048), monitor.height().min(2048));
    if w < 640 || h < 440 {
        return Err("实屏验证需要至少 640×440 的桌面像素".into());
    }
    let left = (cursor.x - w / 2).clamp(monitor.0, monitor.2 - w);
    let top = (cursor.y - h / 2).clamp(monitor.1, monitor.3 - h);
    let (x, y) = (left + (w - 520) / 2, top + (h - 320) / 2);
    let bounds = Bounds(x, y, x + 520, y + 320);
    let target = Window::create(WindowKind::Target, bounds)?;
    let anchor = Target::Window {
        hwnd: target.0,
        region: false,
    };
    target.show(false);
    flush()?;

    let points = corner_points(bounds, PROBE_POSE);
    let line = accent();
    let foreground = unsafe { GetForegroundWindow() };
    let baseline = shot()?;
    expect_colors(&baseline, points, [BACKGROUND; 4], "截图基线")?;

    let mut corners = Corners::new()?;
    corners.affinity(WDA_NONE)?;
    corners.render(anchor, Some(PROBE_POSE))?;
    flush()?;
    expect_colors(&shot()?, points, [line; 4], "主题色叠层可见对照")?;
    let (px, py) = points[0];
    if unsafe { WindowFromPoint(POINT { x: px, y: py }) } != target.0
        || unsafe { GetForegroundWindow() } != foreground
    {
        return Err("角线接收了命中测试，或改变了前台窗口".into());
    }
    expect_colors(
        &shot()?,
        points.map(|(x, y)| {
            (
                x,
                if y < bounds.1 + bounds.height() / 2 {
                    y + 8
                } else {
                    y - 8
                },
            )
        }),
        [BACKGROUND; 4],
        "角线内侧透明",
    )?;

    let cover = Window::create(WindowKind::Cover, Bounds(x, y, x + 96, y + 72))?;
    cover.show(false);
    corners.render(anchor, Some(PROBE_POSE))?;
    flush()?;
    expect_colors(
        &shot()?,
        points,
        [COVER, line, line, line],
        "前方窗口只遮住左上角",
    )?;
    cover.hide();

    let moved = Bounds(x + 36, y + 25, x + 502, y + 306);
    win(
        unsafe {
            SetWindowPos(
                target.0,
                std::ptr::null_mut(),
                moved.0,
                moved.1,
                moved.width(),
                moved.height(),
                SWP_NOZORDER | SWP_NOACTIVATE,
            )
        },
        "移动并缩放夹具",
    )?;
    corners.render(anchor, Some(PROBE_POSE))?;
    flush()?;
    let moved_points = corner_points(moved, PROBE_POSE);
    expect_colors(&shot()?, moved_points, [line; 4], "移动缩放后四角跟随")?;
    println!("通过：四角显影、内部透明、鼠标穿透、窗口遮挡、移动缩放");

    corners.affinity(WDA_EXCLUDEFROMCAPTURE)?;
    flush()?;
    let captured = shot()?;
    expect_colors(
        &captured,
        moved_points,
        [BACKGROUND; 4],
        "GDI 双图局部 PNG 排除叠层",
    )?;
    println!(
        "通过：GDI 双图局部 PNG 排除叠层，原像素无角线、无黑块，捕获及双图编码 {} ms",
        captured.elapsed_ms
    );

    let after = native_screen::capture_observation()?;
    if Bounds::from(after.monitor_bounds) == monitor {
        // HALFTONE 下黑边和角线会混合相邻像素。以全部 RGB 的固定色背景对照，
        // 而不是假定细线一定落在某个缩放像素中心。
        corners.affinity(WDA_NONE)?;
        flush()?;
        let with_corners = native_screen::capture_observation()?;
        let (with_lines, _) = observation_pixels(&with_corners, moved, monitor);
        let (excluded_lines, black) = observation_pixels(&after, moved, monitor);
        if with_lines == 0 || excluded_lines != 0 || black != 0 {
            return Err(format!("GDI 观察回退排除失败：对照亮点 {with_lines}，排除后亮点 {excluded_lines}，黑点 {black}"));
        }
        println!("通过：GDI 观察回退排除叠层，对照亮点 {with_lines}，排除后亮点和黑点均为 0");
    } else {
        println!("未验证 GDI 观察回退：鼠标屏和焦点屏不同；将二者移到同屏可复测");
    }

    check_observation(&mut corners, anchor, &display, moved, PROBE_POSE)?;

    unsafe { ShowWindow(target.0, SW_SHOWMINNOACTIVE) };
    corners.render(anchor, Some(PROBE_POSE))?;
    flush()?;
    let removed = shot()?;
    if moved_points
        .into_iter()
        .any(|(x, y)| removed.at(x, y) == Some(line))
    {
        return Err("窗口最小化后有角线残留".into());
    }
    println!("通过：目标最小化后角线隐藏");
    Ok(())
}

pub fn flush() -> Result<(), String> {
    let status = unsafe { DwmFlush() };
    if status < 0 {
        return Err(format!("桌面合成提交失败：{status:#x} / {}", unsafe {
            GetLastError()
        }));
    }
    Ok(())
}

struct Shot {
    origin: (i32, i32),
    size: (usize, usize),
    channels: usize,
    pixels: Vec<u8>,
    elapsed_ms: u128,
}

impl Shot {
    fn at(&self, x: i32, y: i32) -> Option<[u8; 3]> {
        let dx = usize::try_from(x - self.origin.0).ok()?;
        let dy = usize::try_from(y - self.origin.1).ok()?;
        if dx >= self.size.0 || dy >= self.size.1 {
            return None;
        }
        let start = (dy * self.size.0 + dx) * self.channels;
        self.pixels[start..start + 3].try_into().ok()
    }
}

fn shot() -> Result<Shot, String> {
    let start = Instant::now();
    let (encoded, info) = native_screen::capture_to_memory(1280, (2048, 2048))?;
    let elapsed_ms = start.elapsed().as_millis();
    let split = info["global_bytes"].as_u64().ok_or("双图偏移缺失")? as usize;
    let coord = |key: &str| {
        info[key]
            .as_i64()
            .map(|n| n as i32)
            .ok_or(format!("截图缺少 {key}"))
    };
    let mut decoder = png::Decoder::new(Cursor::new(&encoded[split..]));
    decoder.set_transformations(png::Transformations::normalize_to_color8());
    let mut reader = decoder.read_info().map_err(|error| error.to_string())?;
    let mut pixels = vec![0; reader.output_buffer_size().ok_or("验证图片过大")?];
    let frame = reader
        .next_frame(&mut pixels)
        .map_err(|error| error.to_string())?;
    let channels = match frame.color_type {
        png::ColorType::Rgb => 3,
        png::ColorType::Rgba => 4,
        _ => return Err("截图验证需要 RGB 或 RGBA PNG".into()),
    };
    Ok(Shot {
        origin: (
            coord("monitor_left")? + coord("crop_left")?,
            coord("monitor_top")? + coord("crop_top")?,
        ),
        size: (frame.width as usize, frame.height as usize),
        channels,
        pixels,
        elapsed_ms,
    })
}

fn expect_colors(
    shot: &Shot,
    points: [(i32, i32); 4],
    expected: [[u8; 3]; 4],
    label: &str,
) -> Result<(), String> {
    let actual = points.map(|(x, y)| shot.at(x, y));
    if actual != expected.map(Some) {
        return Err(format!("{label}：预期 {expected:?}，实测 {actual:?}"));
    }
    Ok(())
}

pub fn observation_pixels(
    frame: &ObservationFrame,
    fixture: Bounds,
    source: Bounds,
) -> (usize, usize) {
    let width = native_screen::OBSERVATION_WIDTH;
    let height = native_screen::OBSERVATION_HEIGHT;
    let scale =
        (width as f64 / f64::from(source.width())).min(height as f64 / f64::from(source.height()));
    let scaled_w = (f64::from(source.width()) * scale).floor() as usize;
    let scaled_h = (f64::from(source.height()) * scale).floor() as usize;
    let (left, top) = ((width - scaled_w) / 2, (height - scaled_h) / 2);
    let fx = |x| left + (f64::from(x - source.0) * scale).round() as usize;
    let fy = |y| top + (f64::from(y - source.1) * scale).round() as usize;
    let mut counts = (0, 0);
    for y in fy(fixture.1 + 2)..fy(fixture.3 - 2) {
        for x in fx(fixture.0 + 2)..fx(fixture.2 - 2) {
            let i = (y * width + x) * 3;
            let p = &frame.rgb[i..i + 3];
            counts.0 += usize::from(p[0] > 73);
            counts.1 += usize::from(p[0] < 12 && p[1] < 16 && p[2] < 18);
        }
    }
    counts
}
