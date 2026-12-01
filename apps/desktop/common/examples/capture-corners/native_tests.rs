use crate as voice_desktop_common;
use crate::{
    desktop_capture::DesktopCapture,
    native_screen::WindowCaptureRuntime,
    observation_client::{CaptureRegion, CaptureSource},
    window_graphics_capture,
};
use serde_json::json;
use windows_sys::Win32::UI::WindowsAndMessaging::{WDA_EXCLUDEFROMCAPTURE, WDA_NONE};

#[allow(dead_code)]
mod desktop;
#[allow(dead_code)]
mod verify;

#[test]
#[ignore = "需要 Windows 交互桌面和桌面复制后端；只读取颜色，不保存桌面像素"]
fn capture_corners_real_backends() {
    let window_runtime = WindowCaptureRuntime::default();
    verify::run_with_observation(|corners, anchor, display, fixture, pose| {
        let monitor = display.bounds;
        let region: CaptureRegion = serde_json::from_value(json!({
            "x":fixture.0-monitor.0, "y":fixture.1-monitor.1,
            "width":fixture.width(), "height":fixture.height(),
            "reference_width":monitor.width(), "reference_height":monitor.height(),
        }))
        .map_err(|e| e.to_string())?;
        let read = || -> Result<(usize, usize), String> {
            let mut source = DesktopCapture::bind(Some(&display.id), Some(region))?;
            let frame = source.capture()?.ok_or("桌面复制没有返回采样帧")?;
            let backend = source.describe();
            if backend["capture_engine"] != "desktop_duplication" {
                return Err(format!("本机没有使用桌面复制后端：{backend}"));
            }
            if frame.monitor_bounds != [fixture.0, fixture.1, fixture.2, fixture.3] {
                return Err("桌面复制返回的选区和夹具区域不同".into());
            }
            Ok(verify::observation_pixels(&frame, fixture, fixture))
        };
        corners.affinity(WDA_NONE)?;
        corners.render(anchor, Some(pose))?;
        verify::flush()?;
        let (with_lines, _) = read()?;

        // 保持角线可被整屏读取，让指定窗口的捕获范围本身承担隔离。
        let desktop::Target::Window { hwnd, .. } = anchor else {
            return Err("图形捕获夹具缺少窗口".into());
        };
        // 和正式窗口捕获一样，让合成器的多线程组件存活到整个夹具结束。
        window_runtime
            .keep_mta()
            .map_err(|error| format!("WGC 组件运行时不可用：{error:?}"))?;
        let window = window_graphics_capture::capture(
            hwnd as usize,
            [fixture.0, fixture.1, fixture.2, fixture.3],
        )
        .map_err(|error| format!("WGC 窗口采集失败：{error:?}"))?;
        let [r, g, b] = desktop::BACKGROUND;
        if window
            .pixels
            .chunks_exact(4)
            .any(|pixel| pixel[..3] != [b, g, r])
        {
            return Err("WGC 窗口图包含角线、黑块或其他非目标像素".into());
        }
        println!("通过：WGC 指定窗口图保留夹具原色，独立角线窗口未进入成图");

        corners.affinity(WDA_EXCLUDEFROMCAPTURE)?;
        verify::flush()?;
        let (excluded_lines, black) = read()?;
        if with_lines == 0 || excluded_lines != 0 || black != 0 {
            return Err(format!(
                "DXGI 排除失败：对照亮点 {with_lines}，排除后亮点 {excluded_lines}，黑点 {black}"
            ));
        }
        println!("通过：DXGI 桌面复制排除叠层，对照亮点 {with_lines}，排除后亮点和黑点均为 0");
        Ok(())
    })
    .unwrap();
}

#[test]
#[ignore = "需要交互桌面，验证正式采集入口的原生动效和本机短进程交接"]
fn capture_indicator_product_routes() {
    use crate::{capture_indicator, native_screen, observation_client::ObservationManager};
    use std::{
        path::Path,
        time::{Duration, Instant},
    };
    use windows_sys::Win32::{
        Foundation::{HWND, LPARAM, RECT},
        UI::WindowsAndMessaging::*,
    };

    // 子进程复用正式双图入口，退出后动画继续由父进程的原生线程播放。
    if std::env::var_os("VOICE_INDICATOR_TEST_CHILD").is_some() {
        let started = Instant::now();
        let (bytes, metadata) = native_screen::capture_to_memory(1280, (256, 256)).unwrap();
        assert!(!bytes.is_empty() && metadata["global_bytes"].as_u64().unwrap() > 0);
        println!("短进程双图读取与编码 {} ms", started.elapsed().as_millis());
        return;
    }

    unsafe extern "system" fn collect(hwnd: HWND, data: LPARAM) -> i32 {
        let rows = unsafe { &mut *(data as *mut Vec<[i32; 4]>) };
        let mut pid = 0;
        unsafe {
            GetWindowThreadProcessId(hwnd, &mut pid);
        }
        let mut class = [0u16; 128];
        let len = unsafe { GetClassNameW(hwnd, class.as_mut_ptr(), 128) };
        if pid == std::process::id()
            && unsafe { IsWindowVisible(hwnd) } != 0
            && String::from_utf16_lossy(&class[..len as usize]) == "VoiceTerminalCaptureCorner"
        {
            let mut rect = RECT::default();
            assert_ne!(unsafe { GetWindowRect(hwnd, &mut rect) }, 0);
            let mut affinity = 0;
            assert_ne!(unsafe { GetWindowDisplayAffinity(hwnd, &mut affinity) }, 0);
            assert_eq!(affinity, WDA_EXCLUDEFROMCAPTURE);
            rows.push([rect.left, rect.top, rect.right, rect.bottom]);
        }
        1
    }
    fn rectangles() -> Vec<[i32; 4]> {
        let mut rows = Vec::new();
        unsafe {
            EnumWindows(Some(collect), &mut rows as *mut _ as LPARAM);
        }
        rows
    }
    fn wait_for(check: impl Fn(&[[i32; 4]]) -> bool) -> Vec<[i32; 4]> {
        let started = Instant::now();
        loop {
            let rows = rectangles();
            if check(&rows) {
                return rows;
            }
            assert!(
                started.elapsed() < Duration::from_secs(3),
                "动效状态未达到预期，窗口 {rows:?}"
            );
            std::thread::sleep(Duration::from_millis(5));
        }
    }
    let _dpi = native_screen::observation_dpi_scope().unwrap();
    capture_indicator::prepare();
    // 这里只等待测试夹具就绪，正式入口没有等待动效窗口。
    let title: Vec<u16> = std::env::current_exe()
        .unwrap()
        .to_string_lossy()
        .to_lowercase()
        .encode_utf16()
        .chain([0])
        .collect();
    let class: Vec<u16> = "VoiceTerminalCaptureIndicator"
        .encode_utf16()
        .chain([0])
        .collect();
    let started = Instant::now();
    while unsafe { FindWindowW(class.as_ptr(), title.as_ptr()) }.is_null() {
        assert!(started.elapsed() < Duration::from_secs(3));
        std::thread::sleep(Duration::from_millis(5));
    }
    let mut child = std::process::Command::new(std::env::current_exe().unwrap());
    use std::os::windows::process::CommandExt;
    child.creation_flags(0x08000000);
    let output = child
        .args([
            "--exact",
            "capture_corners_probe::capture_indicator_product_routes",
            "--ignored",
            "--nocapture",
        ])
        .env("VOICE_INDICATOR_TEST_CHILD", "1")
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    print!("{}", String::from_utf8_lossy(&output.stdout));
    wait_for(|rows| rows.len() == 8);
    wait_for(|rows| rows.is_empty());
    println!("通过：本机双图短进程已返回，常驻原生客户端继续播放并回收八个角线窗口");

    let monitor = native_screen::bound_monitor(None).unwrap();
    let [x, y, _, _] = monitor.0;
    struct Fixture(HWND, Option<std::thread::JoinHandle<()>>);
    impl Drop for Fixture {
        fn drop(&mut self) {
            unsafe {
                PostMessageW(self.0, WM_QUIT, 0, 0);
            }
            self.1.take().unwrap().join().unwrap();
        }
    }
    let (ready, opened) = std::sync::mpsc::sync_channel(1);
    let ui = std::thread::spawn(move || {
        desktop::initialize().unwrap();
        let window = desktop::Window::create(
            desktop::WindowKind::Target,
            desktop::Bounds(x + 80, y + 80, x + 600, y + 400),
        )
        .unwrap();
        window.show(false);
        ready.send(window.0 as usize).unwrap();
        let mut message = MSG::default();
        while unsafe { GetMessageW(&mut message, std::ptr::null_mut(), 0, 0) } > 0 {
            unsafe {
                TranslateMessage(&message);
                DispatchMessageW(&message);
            }
        }
    });
    let fixture = Fixture(
        opened.recv_timeout(Duration::from_secs(3)).unwrap() as HWND,
        Some(ui),
    );
    verify::flush().unwrap();
    let runtime = WindowCaptureRuntime::default();
    let started = Instant::now();
    native_screen::capture_window(
        &runtime,
        Path::new("unused"),
        &json!({"window_id":fixture.0 as usize,"include_image":false}),
    )
    .unwrap();
    println!("正式窗口截图入口 {} ms", started.elapsed().as_millis());
    wait_for(|rows| rows.len() == 4);
    wait_for(|rows| rows.is_empty());

    let manager = ObservationManager::default();
    manager.activate_generation((1, 1));
    let identity = native_screen::window_identity(fixture.0).unwrap();
    let window = json!({"window_id":fixture.0 as usize,"process_id":identity["processId"],"class_name":identity["className"]});
    let control = |operation| {
        manager
            .execute(
                Path::new(""),
                (1, 1),
                json!({"operation":operation,"cycle_id":"indicator-window","window":window}),
            )
            .unwrap()
    };
    control("open_window");
    let before = wait_for(|rows| rows.len() == 4);
    native_screen::capture_window(
        &runtime,
        Path::new("unused"),
        &json!({"window_id":fixture.0 as usize,"include_image":false}),
    )
    .unwrap();
    assert_eq!(rectangles().len(), 4, "截图应重用观察中的四角窗口");
    // 静态夹具超过旧两秒取帧期限仍保留原窗口会话及采集提示。
    std::thread::sleep(Duration::from_millis(2500));
    assert_eq!(rectangles().len(), 4);
    let idle = control("status");
    assert_eq!(idle["state"], "running");
    assert!(idle["error"].is_null(), "静态窗口不应报取帧超时：{idle}");
    let left = before.iter().map(|r| r[0]).min().unwrap();
    let top = before.iter().map(|r| r[1]).min().unwrap();
    assert_ne!(
        unsafe {
            SetWindowPos(
                fixture.0,
                std::ptr::null_mut(),
                x + 128,
                y + 112,
                520,
                320,
                SWP_NOACTIVATE | SWP_NOZORDER,
            )
        },
        0
    );
    wait_for(|rows| {
        rows.len() == 4
            && rows.iter().map(|r| r[0]).min().unwrap().abs_diff(left + 48) <= 2
            && rows.iter().map(|r| r[1]).min().unwrap().abs_diff(top + 32) <= 2
    });
    control("pause");
    wait_for(|rows| rows.is_empty());
    control("resume");
    wait_for(|rows| rows.len() == 4);
    control("stop");
    wait_for(|rows| rows.is_empty());
    println!("通过：正式观察控制入口的窗口跟随、持续显示、暂停、恢复和停止");

    manager.execute(Path::new(""),(1,1),json!({"operation":"open_region","cycle_id":"indicator-window-region","window":window,
        "region":{"x":130,"y":80,"width":260,"height":160,"reference_width":520,"reference_height":320}})).unwrap();
    let before = wait_for(|rows| rows.len() == 4);
    let left = before.iter().map(|r| r[0]).min().unwrap();
    let top = before.iter().map(|r| r[1]).min().unwrap();
    let right = before.iter().map(|r| r[2]).max().unwrap();
    let bottom = before.iter().map(|r| r[3]).max().unwrap();
    assert_ne!(
        unsafe {
            SetWindowPos(
                fixture.0,
                std::ptr::null_mut(),
                x + 128,
                y + 112,
                720,
                480,
                SWP_NOACTIVATE | SWP_NOZORDER,
            )
        },
        0
    );
    wait_for(|rows| {
        rows.len() == 4
            && rows.iter().map(|r| r[0]).min().unwrap().abs_diff(left + 50) <= 3
            && rows.iter().map(|r| r[1]).min().unwrap().abs_diff(top + 40) <= 3
            && rows
                .iter()
                .map(|r| r[2])
                .max()
                .unwrap()
                .abs_diff(right + 150)
                <= 3
            && rows
                .iter()
                .map(|r| r[3])
                .max()
                .unwrap()
                .abs_diff(bottom + 120)
                <= 3
    });
    manager
        .execute(
            Path::new(""),
            (1, 1),
            json!({"operation":"stop","cycle_id":"indicator-window-region"}),
        )
        .unwrap();
    wait_for(|rows| rows.is_empty());
    println!("通过：窗口参考图选区按目标缩放重新定位四角");

    manager.execute(Path::new(""),(1,1),json!({"operation":"open_region","cycle_id":"indicator-region","monitor_id":monitor.1,
        "region":{"x":80,"y":80,"width":520,"height":320,"reference_width":monitor.0[2]-x,"reference_height":monitor.0[3]-y}})).unwrap();
    wait_for(|rows| rows.len() == 4);
    manager.shutdown_generation((1, 1));
    wait_for(|rows| rows.is_empty());
    println!("通过：正式桌面选区观察和连接代次结束回收，全部角线保持截屏排除");
}
