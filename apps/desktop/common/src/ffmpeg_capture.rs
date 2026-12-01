//! FFmpeg（音视频采集工具）常驻采集：有界原始像素、真实采集墙钟与设备时钟映射。
//! 使用明确的墙钟输入时间戳及逐帧说明，拒绝用帧序号/帧率伪造实际采集时间。
use crate::{
    ffmpeg_runtime::SelectedRuntime,
    observation_client::CaptureSource,
    native_screen::{self, ObservationFrame},
    screen_observation::{OBSERVATION_HEIGHT, OBSERVATION_WIDTH},
};
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    io::{BufRead, BufReader, Read},
    os::windows::{io::AsRawHandle, process::CommandExt},
    path::Path,
    process::{Child, Command, Stdio},
    sync::{mpsc, Arc, Condvar, Mutex},
    thread::JoinHandle,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use windows::{
    core::Interface,
    Win32::{
        Foundation::HMODULE,
        Graphics::{
            Direct3D::D3D_DRIVER_TYPE_HARDWARE,
            Direct3D11::{
                D3D11CreateDevice, ID3D11Device, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                D3D11_SDK_VERSION,
            },
            Dxgi::IDXGIDevice,
        },
    },
};
use windows_sys::Win32::{
    Foundation::{CloseHandle, HANDLE},
    System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    },
};

const FRAME_BYTES: usize = OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 3; // FRAME_BYTES（每帧固定像素字节）。
const FRAME_TIMEOUT: Duration = Duration::from_secs(3); // FRAME_TIMEOUT（采集失活与控制阻塞上限）。

struct KillJob(HANDLE);
impl KillJob {
    fn attach(child: &Child) -> Result<Self, String> {
        let job = Self(unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) });
        if job.0.is_null() {
            return Err("无法建立采集进程回收作用域".into());
        }
        let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if unsafe {
            SetInformationJobObject(
                job.0,
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of_val(&limits) as u32,
            )
        } == 0
            || unsafe { AssignProcessToJobObject(job.0, child.as_raw_handle().cast()) } == 0
        {
            return Err("无法绑定采集进程回收作用域".into());
        }
        Ok(job)
    }
}
// 句柄由本对象唯一持有；跨线程只会移动所有权，关闭前已停止并等待子进程。
unsafe impl Send for KillJob {}
impl Drop for KillJob {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

struct Sample {
    rgb: Vec<u8>, // rgb（拥有唯一所有权的红绿蓝帧）。
    wall_us: u64, // wall_us（采集输入原始纪元微秒）。
}
#[derive(Default)]
struct Latest {
    sample: Option<Sample>, // sample（最多保存一个最新帧，消费慢时替换旧采样）。
    error: Option<String>,  // error（采集结束或帧协议失效）。
    stopped: bool,          // stopped（接收端已停止）。
}
type Slot = Arc<(Mutex<Latest>, Condvar)>; // Slot（有界最新帧邮箱）。

struct Process {
    child: Child,                              // child（本周期持有的采集子进程）。
    job: Option<KillJob>,                      // job（父进程异常退出时回收子进程）。
    readers: Vec<JoinHandle<()>>,              // readers（像素与时间说明读取线程）。
    slot: Slot,                                // slot（有界帧邮箱）。
    diagnostics: Arc<Mutex<VecDeque<String>>>, // diagnostics（有界错误尾部，不保存像素）。
}

fn output_arguments() -> Vec<String> {
    ["-an","-sn","-vf", "scale=1050:600:force_original_aspect_ratio=decrease:flags=area,pad=1050:600:(ow-iw)/2:(oh-ih)/2:color=black,format=rgb24,settb=expr=1/1000000,showinfo=checksum=0",
        "-fps_mode","passthrough","-threads","1","-c:v","rawvideo","-pix_fmt","rgb24","-f","rawvideo","pipe:1"].map(str::to_owned).to_vec()
}

fn command(executable: &Path, input: &[String]) -> Command {
    let mut command = Command::new(executable);
    command
        .args([
            "-hide_banner",
            "-nostdin",
            "-nostats",
            "-loglevel",
            "info",
            "-copyts",
            "-filter_threads",
            "1",
            "-use_wallclock_as_timestamps",
            "1",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
        ])
        .args(input)
        .args(output_arguments())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env_remove("FFREPORT")
        .env_remove("DEEPSEEK_API_KEY")
        .env_remove("MINIMAX_API_KEY")
        .creation_flags(0x08000000); // CREATE_NO_WINDOW（不创建控制台）。
    command
}

fn frame_stamp(line: &str) -> Option<(u64, u64)> {
    if !line.contains("showinfo") {
        return None;
    }
    let number = line
        .split_once(" n:")?
        .1
        .split_whitespace()
        .next()?
        .parse()
        .ok()?;
    // 使用整数 pts（呈现微秒时间戳），避免 pts_time（秒文本）有效位数不足。
    let pts = line
        .split_once(" pts:")?
        .1
        .split_whitespace()
        .next()?
        .parse()
        .ok()?;
    Some((number, pts))
}

fn read_frame(input: &mut impl Read) -> Result<Vec<u8>, String> {
    let mut rgb = vec![0; FRAME_BYTES];
    input
        .read_exact(&mut rgb)
        .map_err(|_| "采集像素流关闭或帧被截断")?;
    Ok(rgb)
}

impl Process {
    fn start(executable: &Path, input: &[String]) -> Result<Self, String> {
        let child = command(executable, input)
            .spawn()
            .map_err(|e| format!("无法启动采集程序：{e}"))?;
        let mut process = Self {
            child,
            job: None,
            readers: Vec::new(),
            slot: Arc::new((Mutex::new(Latest::default()), Condvar::new())),
            diagnostics: Arc::new(Mutex::new(VecDeque::new())),
        };
        process.job = Some(KillJob::attach(&process.child)?);
        let mut pixels = process.child.stdout.take().ok_or("采集程序没有像素输出")?;
        let errors = process
            .child
            .stderr
            .take()
            .ok_or("采集程序没有时间说明输出")?;
        let (send, stamps) = mpsc::sync_channel::<(u64, u64)>(4);
        let diagnostics = process.diagnostics.clone();
        process.readers.push(
            std::thread::Builder::new()
                .name("observation-capture-metadata".into())
                .spawn(move || {
                    let mut input = BufReader::new(errors);
                    loop {
                        let mut line = Vec::new();
                        match input.by_ref().take(16385).read_until(b'\n', &mut line) {
                            Ok(0) | Err(_) => break,
                            Ok(_) if line.len() > 16384 => break,
                            _ => (),
                        }
                        let line = String::from_utf8_lossy(&line);
                        if let Some(stamp) = frame_stamp(&line) {
                            // 与像素接收共同施加背压，不允许丢失某帧时间后错配后来画面。
                            if send.send(stamp).is_err() {
                                break;
                            }
                        } else if !line.contains("showinfo") {
                            let mut tail = diagnostics.lock().unwrap();
                            tail.push_back(line.chars().take(300).collect());
                            if tail.len() > 8 {
                                tail.pop_front();
                            }
                        }
                    }
                })
                .map_err(|e| e.to_string())?,
        );
        let slot = process.slot.clone();
        process.readers.push(
            std::thread::Builder::new()
                .name("observation-capture-pixels".into())
                .spawn(move || {
                    let mut sequence = 0;
                    loop {
                        let result = read_frame(&mut pixels).and_then(|rgb| {
                            let (n, wall_us) = stamps
                                .recv_timeout(FRAME_TIMEOUT)
                                .map_err(|_| "采集帧缺少对应的真实时间戳")?;
                            if n != sequence {
                                return Err("采集帧与时间说明的顺序不一致".into());
                            }
                            sequence += 1;
                            Ok(Sample { rgb, wall_us })
                        });
                        let (lock, wake) = &*slot;
                        let mut latest = lock.lock().unwrap();
                        if latest.stopped {
                            break;
                        }
                        match result {
                            Ok(sample) => latest.sample = Some(sample),
                            Err(error) => latest.error = Some(error),
                        }
                        wake.notify_one();
                        if latest.error.is_some() {
                            break;
                        }
                    }
                })
                .map_err(|e| e.to_string())?,
        );
        Ok(process)
    }

    fn next(&mut self) -> Result<Sample, String> {
        let deadline = Instant::now() + FRAME_TIMEOUT;
        let (lock, wake) = &*self.slot;
        let mut latest = lock.lock().map_err(|_| "采集帧邮箱失效")?;
        loop {
            if let Some(sample) = latest.sample.take() {
                return Ok(sample);
            }
            if let Some(error) = &latest.error {
                return Err(self.diagnostic(error));
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(self.diagnostic("采集程序未在限定时间内输出画面"));
            }
            latest = wake
                .wait_timeout(latest, remaining)
                .map_err(|_| "采集等待失效")?
                .0;
        }
    }

    fn diagnostic(&self, error: &str) -> String {
        let tail = self
            .diagnostics
            .lock()
            .unwrap()
            .iter()
            .cloned()
            .collect::<Vec<_>>()
            .join(" ");
        format!("{error}：{}", tail.chars().take(700).collect::<String>())
    }
}

impl Drop for Process {
    fn drop(&mut self) {
        self.slot
            .0
            .lock()
            .unwrap_or_else(|poison| poison.into_inner())
            .stopped = true;
        let _ = self.child.kill();
        self.job.take();
        let _ = self.child.wait();
        for reader in self.readers.drain(..) {
            let _ = reader.join();
        }
    }
}

fn desktop_output(bounds: [i32; 4]) -> Result<u32, String> {
    let _dpi = native_screen::observation_dpi_scope()?;
    // 创建与 FFmpeg（采集工具）相同的默认 D3D11（图形接口）设备，再查询其真实显卡。
    // 其他显卡的显示器使用精确边界的传统采集，不能猜编号而抓到另一屏。
    unsafe {
        let mut device: Option<ID3D11Device> = None;
        D3D11CreateDevice(
            None,
            D3D_DRIVER_TYPE_HARDWARE,
            HMODULE::default(),
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            None,
        )
        .map_err(|e| format!("默认图形设备不可用：{e}"))?;
        let dxgi: IDXGIDevice = device
            .ok_or("默认图形设备缺失")?
            .cast()
            .map_err(|e| format!("默认图形设备无法查询：{e}"))?;
        let adapter = dxgi
            .GetAdapter()
            .map_err(|e| format!("默认图形显卡不可用：{e}"))?;
        let mut found = Vec::new();
        for index in 0..32 {
            let Ok(output) = adapter.EnumOutputs(index) else {
                break;
            };
            let Ok(desc) = output.GetDesc() else {
                continue;
            };
            let r = desc.DesktopCoordinates;
            let rect = [r.left, r.top, r.right, r.bottom];
            found.push((index, rect, desc.AttachedToDesktop.as_bool()));
            if desc.AttachedToDesktop.as_bool() && rect == bounds {
                if desc.Rotation
                    != windows::Win32::Graphics::Dxgi::Common::DXGI_MODE_ROTATION_IDENTITY
                {
                    return Err("旋转显示器需要保持系统方向，改用精确边界采集".into());
                }
                return Ok(index);
            }
        }
        Err(format!(
            "焦点显示器{bounds:?}不属于默认显卡的可用输出：{found:?}"
        ))
    }
}

#[derive(Clone, Copy)]
struct Clock {
    wall_us: u64,   // wall_us（宿主与采集程序共同使用的纪元微秒）。
    device_us: u64, // device_us（同期设备单调时钟）。
}
impl Clock {
    fn now() -> Result<Self, String> {
        let before = crate::wasapi_capture::monotonic_device_time_us()?;
        let wall_us = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| "采集墙钟无效")?
            .as_micros() as u64;
        let after = crate::wasapi_capture::monotonic_device_time_us()?;
        Ok(Self {
            wall_us,
            device_us: before + (after - before) / 2,
        })
    }
    fn map(&self, wall_us: u64) -> Result<u64, String> {
        let value = self.device_us as i128 + wall_us as i128 - self.wall_us as i128;
        u64::try_from(value).map_err(|_| "采集时间戳无法映射到设备时钟".into())
    }
}

pub(crate) struct FfmpegCapture {
    runtime: SelectedRuntime,           // runtime（已经明确准备的环境）。
    process: Option<Process>,           // process（一个连续采集段复用一个进程）。
    target: Option<([i32; 4], String)>, // target（当前焦点屏幕及几何）。
    clock: Clock,                       // clock（每段重新建立的时钟映射）。
    engine: &'static str,               // engine（实际使用的采集后端）。
    fallback: Option<String>,           // fallback（桌面复制不可用的可见原因）。
}
impl FfmpegCapture {
    fn start_process(&mut self, bounds: [i32; 4], dda: bool) -> Result<(), String> {
        let width = bounds[2]
            .checked_sub(bounds[0])
            .filter(|v| *v > 0)
            .ok_or("采集显示器宽度无效")?;
        let height = bounds[3]
            .checked_sub(bounds[1])
            .filter(|v| *v > 0)
            .ok_or("采集显示器高度无效")?;
        let input = if dda {
            let index = desktop_output(bounds)?;
            vec!["-f".into(),"lavfi".into(),"-i".into(),format!("ddagrab=framerate=12:draw_mouse=0:output_idx={index}:output_fmt=bgra:allow_fallback=1,hwdownload,format=bgra")]
        } else {
            vec![
                "-f".into(),
                "gdigrab".into(),
                "-framerate".into(),
                "12".into(),
                "-draw_mouse".into(),
                "0".into(),
                "-offset_x".into(),
                bounds[0].to_string(),
                "-offset_y".into(),
                bounds[1].to_string(),
                "-video_size".into(),
                format!("{width}x{height}"),
                "-i".into(),
                "desktop".into(),
            ]
        };
        self.clock = Clock::now()?;
        self.process = Some(Process::start(&self.runtime.executable, &input)?);
        self.engine = if dda { "desktop_duplication" } else { "gdi" };
        Ok(())
    }
}

impl CaptureSource for FfmpegCapture {
    fn capture(&mut self) -> Result<Option<ObservationFrame>, String> {
        let target = match native_screen::observation_target() {
            Ok(t) => t,
            Err(e) => {
                self.suspend();
                return Err(e);
            }
        };
        let changed = self.target.as_ref() != Some(&target);
        if changed {
            self.suspend();
            self.fallback = None;
        }
        let mut sample = if let Some(process) = &mut self.process {
            process.next()
        } else {
            let result = if self.runtime.desktop_duplication {
                self.start_process(target.0, true)
                    .and_then(|_| self.process.as_mut().unwrap().next())
            } else {
                Err("当前采集环境没有桌面复制能力".into())
            };
            match result {
                Ok(sample) => Ok(sample),
                Err(error) if self.runtime.gdi_capture => {
                    self.process.take();
                    self.fallback = Some(error);
                    self.start_process(target.0, false)
                        .and_then(|_| self.process.as_mut().unwrap().next())
                }
                Err(error) => Err(error),
            }
        };
        if sample.is_err() && self.engine == "desktop_duplication" && self.runtime.gdi_capture {
            self.process.take();
            self.fallback = sample.err();
            sample = self
                .start_process(target.0, false)
                .and_then(|_| self.process.as_mut().unwrap().next());
        }
        let sample = match sample {
            Ok(s) => s,
            Err(e) => {
                self.suspend();
                return Err(e);
            }
        };
        let after = match native_screen::observation_target() {
            Ok(value) => value,
            Err(error) => {
                self.suspend();
                return Err(error);
            }
        };
        if after != target {
            self.suspend();
            return Err("采集期间焦点显示器发生变化".into());
        }
        let now = Clock::now()?;
        let device_time_us = self.clock.map(sample.wall_us)?;
        if device_time_us > now.device_us.saturating_add(100_000)
            || now.device_us.saturating_sub(device_time_us) > 2_000_000
            || self.clock.map(now.wall_us)?.abs_diff(now.device_us) > 100_000
        {
            self.suspend();
            return Err("采集时钟发生跳变或画面过期，已重建采集段".into());
        }
        self.target = Some(target.clone());
        Ok(Some(ObservationFrame {
            rgb: sample.rgb,
            captured_at: sample.wall_us as f64 / 1e6,
            device_time_us,
            monitor_key: format!("{}:{}", target.1, self.engine),
            monitor_bounds: target.0,
        }))
    }
    fn suspend(&mut self) {
        self.process.take();
        self.target = None;
    }
    fn describe(&self) -> Value {
        json!({"capture_engine":self.engine,"ffmpeg_path":self.runtime.executable,"capture_fallback_reason":self.fallback,
        "capture_time_source":"ffmpeg_wallclock","fields":{"algorithm":"筛帧与封图实现语言","capture_engine":"实际采集后端","ffmpeg_path":"采集程序绝对路径",
        "capture_fallback_reason":"桌面复制不可用的回退原因","capture_time_source":"采集输入时间戳来源"}})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timestamps_are_integer_wallclock_and_truncated_pixels_are_rejected() {
        assert_eq!(
            frame_stamp("[Parsed_showinfo_4 @ x] n:   17 pts:1764000123456789 pts_time:1.764e+09"),
            Some((17, 1764000123456789))
        );
        assert_eq!(
            frame_stamp("[Parsed_showinfo_4 @ x] config in time_base: 1/1000000"),
            None
        );
        assert_eq!(frame_stamp("n: 0 pts:2"), None);
        let clock = Clock {
            wall_us: 1764000000000000,
            device_us: 200000000,
        };
        assert_eq!(clock.map(1764000000123456).unwrap(), 200123456);
        assert_eq!(clock.map(1763999999999999).unwrap(), 199999999);
        assert!(read_frame(&mut &vec![0; FRAME_BYTES - 1][..]).is_err());
    }

    fn executable() -> PathBuf {
        PathBuf::from(
            std::env::var_os("VOXLOCK_TEST_FFMPEG")
                .expect("显式采集集成测试需要 VOXLOCK_TEST_FFMPEG（测试采集程序绝对路径）"),
        )
    }
    use std::path::PathBuf;

    #[test]
    #[ignore = "采集进程异常退出专项：验证父进程立即结束时作业对象回收采集子进程"]
    fn hard_exit_reaps_ffmpeg_capture_process_without_rust_destructors() {
        const CHILD_ROOT: &str = "VOXLOCK_TEST_CAPTURE_CRASH_ROOT";
        if let Some(root) = std::env::var_os(CHILD_ROOT) {
            let input = vec![
                "-t".into(),
                "5".into(),
                "-f".into(),
                "lavfi".into(),
                "-i".into(),
                "color=size=320x240:rate=12,realtime,settb=expr=1/1000000".into(),
            ];
            let mut process = Process::start(&executable(), &input).unwrap();
            process.next().unwrap();
            std::fs::write(
                PathBuf::from(root).join("pid.txt"),
                process.child.id().to_string(),
            )
            .unwrap();
            std::process::exit(0);
        }
        let root = crate::canonical_path(
            &PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../.local/tmp"),
        )
        .unwrap()
        .join(format!("capture-crash-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&root).unwrap();
        let output=Command::new(std::env::current_exe().unwrap()).args(["--exact","ffmpeg_capture::tests::hard_exit_reaps_ffmpeg_capture_process_without_rust_destructors","--ignored"])
            .env(CHILD_ROOT,&root).creation_flags(0x08000000).output().unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let pid = std::fs::read_to_string(root.join("pid.txt"))
            .unwrap()
            .parse()
            .unwrap();
        use windows_sys::Win32::System::Threading::{
            GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
        };
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if !handle.is_null() {
            let deadline = Instant::now() + Duration::from_secs(3);
            let mut code = 259;
            while unsafe { GetExitCodeProcess(handle, &mut code) } != 0
                && code == 259
                && Instant::now() < deadline
            {
                std::thread::sleep(Duration::from_millis(20));
            }
            unsafe {
                CloseHandle(handle);
            }
            assert_ne!(code, 259, "父进程异常退出后采集程序仍在运行");
        }
        std::fs::remove_file(root.join("pid.txt")).unwrap();
        std::fs::remove_dir(root).unwrap();
    }

    #[test]
    #[ignore = "常驻采集压力专项：合成全高清输入、三轮进程重建及原生筛帧封图；不读取真实屏幕"]
    fn stress_ffmpeg_native_pipeline_with_slow_consumer_and_restarts() {
        use crate::screen_observation::{Frame, NativeWorker};
        use sha2::{Digest, Sha256};
        let root = crate::canonical_path(
            &PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../.local/tmp"),
        )
        .unwrap()
        .join(format!("observation-pipeline-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&root).unwrap();
        let mut worker = NativeWorker::start(&root, "pipeline-stress").unwrap();
        let started = Instant::now();
        let mut last_wall = 0u64;
        let mut max_age = 0u64;
        let mut deliveries = 0;
        let input = vec![
            "-f".into(),
            "lavfi".into(),
            "-i".into(),
            "testsrc2=size=1920x1080:rate=12,realtime,settb=expr=1/1000000".into(),
        ];
        for round in 0..3 {
            let clock = Clock::now().unwrap();
            let mut process = Process::start(&executable(), &input).unwrap();
            worker.request(json!({"operation":"segment"}), &[]).unwrap();
            let mut origin = None;
            for n in 0..120 {
                let sample = process.next().unwrap();
                assert!(sample.wall_us > last_wall);
                last_wall = sample.wall_us;
                let now = Clock::now().unwrap();
                let age = now.wall_us.saturating_sub(sample.wall_us);
                max_age = max_age.max(age);
                assert!(age < 750_000, "常驻采集积压超过限定时间");
                let device = clock.map(sample.wall_us).unwrap();
                let first = *origin.get_or_insert(device);
                let packets = worker
                    .push_frame(Frame {
                        rgb: sample.rgb,
                        t: (device - first) as f64 / 1e6,
                        captured_at: sample.wall_us as f64 / 1e6,
                        device_time_us: device,
                        monitor_bounds: json!([0, 0, 1920, 1080]),
                    })
                    .unwrap();
                assert_eq!(packets.last().unwrap().header["status"]["state"], "running");
                if n % 23 == 22 || n == 119 {
                    let id = format!("pipe-{round}-{n}");
                    let command = json!({"operation":"freeze","request_id":id});
                    let batch = worker.request(command.clone(), &[]).unwrap();
                    let retry = worker.request(command, &[]).unwrap();
                    for (a, b) in batch.iter().zip(&retry) {
                        assert_eq!(a.header, b.header);
                        assert!(Arc::ptr_eq(&a.data, &b.data) || a.data.is_empty());
                        if a.header["event"] == "asset" {
                            assert_eq!(
                                a.header["asset"]["sha256"],
                                format!("{:x}", Sha256::digest(&a.data))
                            );
                            deliveries += 1;
                        }
                    }
                    worker
                        .request(json!({"operation":"acknowledge","request_id":id}), &[])
                        .unwrap();
                }
                if n % 31 == 30 {
                    std::thread::sleep(Duration::from_millis(150));
                }
            }
            drop(process);
        }
        let state = worker
            .request(json!({"operation":"status"}), &[])
            .unwrap()
            .pop()
            .unwrap()
            .header["status"]
            .clone();
        assert_eq!(state["pending"], 0);
        assert_eq!(state["frozen"], 0);
        assert_eq!(state["bytes"], 0);
        assert!(deliveries >= 3);
        drop(worker);
        std::fs::remove_dir(root).unwrap();
        println!("常驻采集压力：合成全高清输入、360张标准画布、三轮进程重建，交付{deliveries}张拼图，最大采样年龄{max_age}微秒，用时{:.3}秒",started.elapsed().as_secs_f64());
    }

    #[test]
    #[ignore = "需要明确的 FFmpeg（采集程序）路径；只运行合成输入，不读取真实屏幕"]
    fn synthetic_ffmpeg_stream_preserves_pixels_clock_backpressure_and_process_cleanup() {
        let input = vec![
            "-f".into(),
            "lavfi".into(),
            "-i".into(),
            "color=c=red:size=320x240:rate=12,realtime,settb=expr=1/1000000".into(),
        ];
        let mut process = Process::start(&executable(), &input).unwrap();
        let pid = process.child.id();
        let first = process.next().unwrap();
        let wall = Clock::now().unwrap().wall_us;
        assert!(wall.abs_diff(first.wall_us) < 2_000_000);
        assert_eq!(first.rgb.len(), FRAME_BYTES);
        // 4:3 输入等比放入标准画布：左右填黑，中间保持红色。
        assert_eq!(&first.rgb[..3], &[0, 0, 0]);
        let center = (300 * OBSERVATION_WIDTH + 525) * 3;
        assert!(
            first.rgb[center] > 240 && first.rgb[center + 1] < 10 && first.rgb[center + 2] < 10
        );
        std::thread::sleep(Duration::from_millis(650));
        let latest = process.next().unwrap();
        assert!(
            latest.wall_us > first.wall_us + 300_000,
            "慢消费不能累积旧帧队列：首帧{}、末帧{}；{}",
            first.wall_us,
            latest.wall_us,
            process.diagnostic("采集诊断")
        );
        let (lock, _) = &*process.slot;
        assert!(lock.lock().unwrap().error.is_none());
        drop(process);
        // 系统查询确认不遗留采集进程，无需启动另一个脚本解释器。
        use windows_sys::Win32::System::Threading::{
            GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
        };
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if !handle.is_null() {
            let mut code = 259;
            assert_ne!(unsafe { GetExitCodeProcess(handle, &mut code) }, 0);
            unsafe {
                CloseHandle(handle);
            }
            assert_ne!(code, 259, "采集进程仍在运行");
        }
    }

    #[test]
    #[ignore = "真实桌面采集专项；显式运行才读取屏幕，不保存图像或调用模型"]
    fn real_desktop_capture_uses_focus_monitor_and_recovers_after_suspend() {
        let runtime = SelectedRuntime {
            executable: executable(),
            desktop_duplication: true,
            gdi_capture: true,
        };
        let mut source = FfmpegCapture {
            runtime,
            process: None,
            target: None,
            clock: Clock::now().unwrap(),
            engine: "pending",
            fallback: None,
        };
        let a = source.capture().unwrap().unwrap();
        assert_eq!(a.rgb.len(), FRAME_BYTES);
        assert_eq!(
            a.monitor_bounds,
            native_screen::observation_target().unwrap().0
        );
        let b = source.capture().unwrap().unwrap();
        assert!(b.device_time_us > a.device_time_us);
        assert!(b.captured_at > a.captured_at);
        let first_id = source.process.as_ref().unwrap().child.id();
        // 显卡归属或会话限制允许受控回退；实际后端与原因必须可观测。
        assert!(
            source.engine == "desktop_duplication"
                || (source.engine == "gdi" && source.fallback.is_some())
        );
        source.suspend();
        assert!(source.process.is_none());
        let c = source.capture().unwrap().unwrap();
        assert!(c.device_time_us > b.device_time_us);
        assert_ne!(first_id, source.process.as_ref().unwrap().child.id());
        println!(
            "采集后端={}；范围={:?}；回退原因={:?}；暂停后重新采集成功",
            source.engine, c.monitor_bounds, source.fallback
        );
    }
}
