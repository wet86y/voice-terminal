//! One annotated monitor image for an authorized device-material read.
use super::*;
use windows_sys::Win32::Graphics::Gdi::{SetBkMode, SetTextColor, TextOutW, TRANSPARENT};

const WIDTH: i32 = 1280;
const HEIGHT: i32 = 720;

pub fn capture_cursor_material(
    runtime: &ScreenCaptureRuntime,
) -> Result<(Vec<u8>, serde_json::Value), String> {
    let _dpi = observation_dpi_scope()?;
    require_interactive_desktop()?;
    let point = mouse_position().ok_or("无法取得真实鼠标位置")?;
    let monitor = monitor_info(unsafe { MonitorFromPoint(point, 0) })?;
    let bounds = monitor.bounds;
    let [x, y, right, bottom] = bounds;
    let (w, h) = (right - x, bottom - y);
    let (left, top, dw, dh, cx, cy) = placement(bounds, [point.x, point.y])?;
    let pixels = ScreenPixels::allocate(WIDTH, HEIGHT)?;
    // SAFETY: the selected top-down DIB owns exactly WIDTH * HEIGHT BGRA pixels.
    unsafe {
        std::ptr::write_bytes(
            pixels.address.cast::<u8>(),
            0,
            (WIDTH * HEIGHT * 4) as usize,
        );
        SetStretchBltMode(pixels.memory, HALFTONE);
        SetBrushOrgEx(pixels.memory, 0, 0, null_mut());
        if StretchBlt(
            pixels.memory,
            left,
            top,
            dw,
            dh,
            pixels.display,
            x,
            y,
            w,
            h,
            SRCCOPY | CAPTUREBLT,
        ) == 0
            || GdiFlush() == 0
        {
            return Err("无法采集鼠标所在显示器".into());
        }
    }
    let captured_at = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(|e| e.to_string())?
        .as_secs_f64();
    annotate(
        runtime,
        &pixels,
        monitor,
        [point.x, point.y],
        [left, top, dw, dh, cx, cy],
        captured_at,
    )
}

fn placement(bounds: [i32; 4], point: [i32; 2]) -> Result<(i32, i32, i32, i32, i32, i32), String> {
    let [x, y, right, bottom] = bounds;
    let [px, py] = point;
    if !(x..right).contains(&px) || !(y..bottom).contains(&py) {
        return Err("鼠标不在所选显示器上".into());
    }
    let (w, h) = (right - x, bottom - y);
    let scale = (WIDTH as f64 / w as f64).min(HEIGHT as f64 / h as f64);
    let (dw, dh) = (
        ((w as f64 * scale).round() as i32).max(1),
        ((h as f64 * scale).round() as i32).max(1),
    );
    let (left, top) = ((WIDTH - dw) / 2, (HEIGHT - dh) / 2);
    Ok((
        left,
        top,
        dw,
        dh,
        left + ((px - x) as i64 * dw as i64 / w as i64) as i32,
        top + ((py - y) as i64 * dh as i64 / h as i64) as i32,
    ))
}

fn annotate(
    runtime: &ScreenCaptureRuntime,
    pixels: &ScreenPixels,
    monitor: Monitor,
    point: [i32; 2],
    placement: [i32; 6],
    captured_at: f64,
) -> Result<(Vec<u8>, serde_json::Value), String> {
    let [left, top, dw, dh, cx, cy] = placement;
    let [x, y, right, bottom] = monitor.bounds;
    let (w, h) = (right - x, bottom - y);
    let bgra = unsafe {
        std::slice::from_raw_parts_mut(pixels.address.cast::<u8>(), (WIDTH * HEIGHT * 4) as usize)
    };
    for iy in top..top + dh {
        for ix in left..left + dw {
            let pos = 4 * (iy * WIDTH + ix) as usize;
            let (dx, dy) = ((ix - cx).abs(), (iy - cy).abs());
            if (dx <= 2 && dy <= 10) || (dy <= 2 && dx <= 10) {
                bgra[pos..pos + 3].copy_from_slice(if dx == 0 || dy == 0 {
                    &[0, 48, 255]
                } else {
                    &[255, 255, 255]
                });
            } else if (ix - left) % 100 == 0 || (iy - top) % 100 == 0 {
                for c in &mut bgra[pos..pos + 3] {
                    *c = (*c as u16 / 2 + 90) as u8;
                }
            }
        }
    }
    let label = |lx, ly, value: i32| {
        let chars: Vec<u16> = value.to_string().encode_utf16().collect();
        unsafe {
            SetBkMode(pixels.memory, TRANSPARENT as i32);
            SetTextColor(pixels.memory, 0);
            TextOutW(
                pixels.memory,
                lx + 1,
                ly + 1,
                chars.as_ptr(),
                chars.len() as i32,
            );
            SetTextColor(pixels.memory, 0x00ffffff);
            TextOutW(pixels.memory, lx, ly, chars.as_ptr(), chars.len() as i32);
        }
    };
    for ix in (0..dw).step_by(100) {
        label(
            left + ix + 2,
            top,
            x + (ix as i64 * w as i64 / dw as i64) as i32,
        );
    }
    for iy in (100..dh).step_by(100) {
        label(
            left + 2,
            top + iy,
            y + (iy as i64 * h as i64 / dh as i64) as i32,
        );
    }
    unsafe {
        GdiFlush();
    }
    let _graphics = runtime.graphics()?;
    let frame = Bitmap::from_pixels(WIDTH, HEIGHT, pixels.address.cast())?;
    let data = frame.encode(&JPEG, None)?;
    Ok((
        data,
        serde_json::json!({"captured_at":captured_at, "monitor_id":monitor.name,
        "monitor_bounds": monitor.bounds, "content_rect":[left,top,dw,dh], "center_point":point,
        "image_point":[cx,cy], "width":WIDTH,"height":HEIGHT}),
    ))
}

/// Test-only raster fixture. It draws generated pixels into a memory DIB and never acquires desktop pixels.
#[cfg(any(test, feature = "ssh-device-test-support"))]
pub fn synthetic_cursor_material(
    runtime: &ScreenCaptureRuntime,
    portrait: bool,
) -> Result<(Vec<u8>, serde_json::Value), String> {
    let (bounds, point) = if portrait {
        ([-1080, -120, 0, 1800], [-613, 930])
    } else {
        ([-2560, 0, 0, 1440], [-111, 539])
    };
    let (left, top, w, h, cx, cy) = placement(bounds, point)?;
    let canvas = ScreenPixels::allocate_canvas(WIDTH, HEIGHT, false)?;
    let data = unsafe {
        std::slice::from_raw_parts_mut(canvas.address.cast::<u8>(), (WIDTH * HEIGHT * 4) as usize)
    };
    data.fill(0);
    for y in top..top + h {
        for x in left..left + w {
            let i = 4 * (y * WIDTH + x) as usize;
            data[i..i + 3].copy_from_slice(&[
                (x % 193) as u8,
                (y % 151) as u8,
                ((x / 9 + y / 7) % 181) as u8,
            ]);
        }
    }
    let at = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(|e| e.to_string())?
        .as_secs_f64();
    annotate(
        runtime,
        &canvas,
        Monitor {
            bounds,
            name: "fixture".into(),
            primary: false,
        },
        point,
        [left, top, w, h, cx, cy],
        at,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cursor_material_maps_negative_and_portrait_monitors_and_encodes_one_jpeg() {
        let runtime = ScreenCaptureRuntime::default();
        for portrait in [false, true] {
            let (image, facts) = synthetic_cursor_material(&runtime, portrait).unwrap();
            assert!(image.starts_with(&[255, 216]) && image.ends_with(&[255, 217]));
            assert_eq!(facts["width"], 1280);
            assert_eq!(facts["height"], 720);
            let expected = if portrait {
                serde_json::json!([612, 393])
            } else {
                serde_json::json!([1224, 269])
            };
            assert_eq!(facts["image_point"], expected);
        }
        assert!(placement([0, 0, 100, 100], [100, 99]).is_err());
    }
}
