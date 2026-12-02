//! 本机插件集成夹具。只接受测试进程的窗口和本轮文件目录，通过标准管道接到真实设备实现。
#[cfg(windows)]
mod local {
    use serde::Deserialize;
    use serde_json::{json, Value};
    use std::io::{self, BufRead, Write};
    use std::path::{Path, PathBuf};
    use std::time::Duration;
    use voice_desktop_common::{
        device_files::DeviceFileManager, device_helper::DeviceHelper,
        device_terminal::DeviceTerminalManager, native_screen,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId;

    #[derive(Deserialize)]
    struct Request {
        id: String,
        op: String,
        args: Value,
        connection: u64,
        executor: u64,
    }

    fn execute(
        req: &Request,
        capture: &native_screen::WindowCaptureRuntime,
        helper: &mut DeviceHelper,
        terminal: &DeviceTerminalManager,
        scratch: &Path,
        inputs: &Path,
        owner: u32,
    ) -> Result<Value, String> {
        let args = &req.args;
        let result = match req.op.as_str() {
            "terminal.create" | "terminal.input" | "terminal.output" | "terminal.status"
            | "terminal.cancel" | "terminal.close" => {
                if req.op == "terminal.input" && args["command_id"] != "hostname" {
                    return Err("仅测试主机名命令".into());
                }
                terminal.execute(&req.op, args, req.connection, req.executor)?
            }
            "file.list" | "file.read" | "file.stat" => {
                let path = Path::new(args["path"].as_str().ok_or("缺少文件路径")?)
                    .canonicalize()
                    .map_err(|e| e.to_string())?;
                if !path.starts_with(inputs) {
                    return Err("文件不属于本轮测试".into());
                }
                DeviceFileManager.execute(&req.op, args, req.connection, req.executor)?
            }
            "material.cursor" => {
                use base64::Engine as _;
                let (raw, facts) = native_screen::capture_cursor_material(&native_screen::ScreenCaptureRuntime::default())?;
                json!({"facts":facts,"jpeg":base64::engine::general_purpose::STANDARD.encode(raw)})
            }
            "material.metadata" => {
                if args["section"] == "audio_outputs" {
                    return helper.call(&req.id, &req.op, args, Duration::from_secs(30));
                }
                if !matches!(args["section"].as_str(), Some("overview" | "processes")) {
                    return Err("剪贴板仅在隔离窗口站中读取".into());
                }
                let mut result = helper.call(&req.id, &req.op, args, Duration::from_secs(30))?;
                let data = &mut result["result"];
                let field = if args["section"] == "overview" { "windows" } else { "items" };
                if let Some(items) = data[field].as_array_mut() {
                    items.retain(|r| r["processId"] == owner || r["pid"] == owner);
                }
                return Ok(result);
            }
            "windows" | "apps" | "process" | "displays" | "cursorPosition" => {
                let kill_pid = std::env::var("VOICE_FIXTURE_KILL_PID").ok()
                    .and_then(|value| value.parse::<u32>().ok());
                if req.op == "process" && args["action"] != "list"
                    && !(args["action"] == "kill" && kill_pid.is_some_and(|pid| args["pid"].as_u64() == Some(u64::from(pid)))) {
                    return Err("仅允许查询或终止本轮登记的子进程".into());
                }
                let mut response = helper.call(&req.id, &req.op, args, Duration::from_secs(30))?;
                let data = &mut response["result"];
                let list = match req.op.as_str() {
                    "windows" => data.as_array_mut(),
                    "apps" => data["apps"].as_array_mut(),
                    "process" => data["processes"].as_array_mut(),
                    _ => None,
                };
                if let Some(items) = list {
                    items.retain(|r| r["processId"] == owner || r["pid"] == owner
                        || r["pid"].as_u64().is_some_and(|pid| Some(pid) == kill_pid.map(u64::from)));
                }
                return Ok(response);
            }
            "notify" => {
                if args["title"] != "Desktop merge fixture" || args["message"] != "Controlled notification acceptance" {
                    return Err("仅允许本轮固定测试通知".into());
                }
                return helper.call(&req.id, &req.op, args, Duration::from_secs(30));
            }
            "window.capture" | "tree" | "readText" | "readTable" | "click" | "type" | "scroll"
            | "key" | "move" | "windowControl" | "invokePattern" => {
                let hwnd = [
                    &args["window_id"],
                    &args["windowId"],
                    &args["target"]["windowId"],
                    &args["request"]["windowId"],
                ]
                .iter()
                .find_map(|v| v.as_i64())
                .ok_or("缺少测试窗口")?;
                let mut pid = 0;
                unsafe {
                    GetWindowThreadProcessId(hwnd as _, &mut pid);
                }
                if pid != owner || owner == 0 {
                    return Err("窗口不属于本轮测试进程".into());
                }
                if req.op == "window.capture" {
                    native_screen::capture_window(capture, scratch, args)?
                } else {
                    return helper.call(&req.id, &req.op, args, Duration::from_secs(30));
                }
            }
            _ => return Err("本机夹具未开放此操作".into()),
        };
        Ok(json!({"protocol_version":1,"request_id":req.id,"ok":true,"result":result}))
    }

    #[cfg(feature="ssh-device-test-support")]
    fn synthetic_samples() -> Result<(),Box<dyn std::error::Error>> {
        use base64::Engine as _;
        let runtime = native_screen::ScreenCaptureRuntime::default();
        runtime.prepare()?;
        let mut output = io::stdout().lock();
        for line in io::stdin().lock().lines().take(24) {
            let portrait = match line?.as_str() {
                "portrait" => true, "landscape" => false, "finish" => break,
                _ => return Err("未知合成画布方向".into()),
            };
            let start=std::time::Instant::now();
            let (raw,facts)=native_screen::synthetic_cursor_material(&runtime,portrait)?;
            serde_json::to_writer(&mut output,&json!({"facts":facts, "bytes":raw.len(),
                "render_ms":start.elapsed().as_secs_f64()*1000., "jpeg":base64::engine::general_purpose::STANDARD.encode(raw)}))?;
            writeln!(output)?;
            output.flush()?;
        }
        Ok(())
    }

    pub fn run() -> Result<(), Box<dyn std::error::Error>> {
        let args: Vec<_> = std::env::args_os().skip(1).collect();
        #[cfg(feature="ssh-device-test-support")]
        if args.len() == 1 && args[0] == "--synthetic-cursor" { return synthetic_samples(); }
        if args.len() != 3 {
            return Err("需要打包辅助脚本、独立临时目录、测试窗口进程号".into());
        }
        let scratch = PathBuf::from(&args[1]).canonicalize()?;
        let inputs = scratch.join("files").canonicalize()?;
        let owner = args[2].to_str().ok_or("无效进程号")?.parse::<u32>()?;
        let workspace_tmp = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../.local/tmp")
            .canonicalize()?;
        if scratch.parent() != Some(&workspace_tmp)
            || !scratch
                .file_name()
                .and_then(|s| s.to_str())
                .is_some_and(|s| s.starts_with("computer-local-"))
            || inputs.parent() != Some(&scratch)
            || std::fs::read_to_string(scratch.join("ready"))?
                .trim()
                .parse::<u32>()?
                != owner
        {
            return Err("工作目录或窗口进程身份不属于本轮夹具".into());
        }
        let mut helper = DeviceHelper::start(Path::new(&args[0]))?;
        let terminal = DeviceTerminalManager::default();
        let capture = Default::default();
        let mut output = io::stdout().lock();
        for line in io::stdin().lock().lines() {
            let req: Request = serde_json::from_str(&line?)?;
            let response = execute(&req, &capture, &mut helper, &terminal, &scratch, &inputs, owner)
                .unwrap_or_else(|e| json!({"protocol_version":1,"request_id":req.id,"ok":false,"error":{"message":e}}));
            serde_json::to_writer(&mut output, &response)?;
            writeln!(output)?;
            output.flush()?;
        }
        terminal.shutdown();
        Ok(())
    }
}

#[cfg(windows)]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    if let Some(result) = voice_desktop_common::observation_client::dispatch() {
        return Ok(result?);
    }
    local::run()
}
#[cfg(not(windows))]
fn main() {
    eprintln!("此夹具需要交互式 Windows（视窗系统）会话。");
    std::process::exit(1);
}
