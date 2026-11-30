//! FFmpeg runtime（采集运行资源）：只准备环境，不启动屏幕采集或修改系统搜索路径。
use crate::{download::DownloadFile, workspace};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    fs,
    io::{Read, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{atomic::{AtomicBool, Ordering}, Arc, Mutex},
    time::{Duration, Instant},
};

const MAX_PROBE_OUTPUT: u64 = 512 * 1024; // MAX_PROBE_OUTPUT（单次能力检查输出上限）。
const MAX_INSTALLED_BYTES: u64 = 512 * 1024 * 1024; // MAX_INSTALLED_BYTES（运行文件展开上限）。

#[derive(Clone, Debug, Deserialize)]
struct RuntimeFile {
    source: String, // source（归档内文件名；单文件压缩包使用原程序名）。
    path: String, // path（受控安装目录内相对路径）。
    size_bytes: u64, // size_bytes（展开后的精确字节数）。
    sha256: String, // sha256（展开后文件的完整性摘要）。
}

#[derive(Clone, Debug, Deserialize)]
struct RuntimeLock {
    version: String, // version（固定构建版本）。
    archive_format: String, // archive_format（归档格式：zip或gzip）。
    archive: DownloadFile, // archive（固定来源、字节数与完整性摘要）。
    mirrors: Vec<String>, // mirrors（已核验的国内镜像，逐一失败后才访问原站）。
    files: Vec<RuntimeFile>, // files（只安装的必要运行文件）。
}

fn runtime_lock() -> Result<RuntimeLock, String> {
    let lock: RuntimeLock = serde_json::from_str(include_str!("../../../../config/runtime/ffmpeg.lock.json"))
        .map_err(|_| "采集运行资源清单无效")?;
    if lock.version.is_empty() || !lock.version.bytes().all(|c| c.is_ascii_alphanumeric() || b".-_".contains(&c))
        || !matches!(lock.archive_format.as_str(), "zip" | "gzip") || lock.files.is_empty()
        || lock.archive.size == 0 || lock.archive.size > MAX_INSTALLED_BYTES
        || !valid_digest(&lock.archive.sha256) || !lock.archive.url.starts_with("https://")
        || lock.mirrors.iter().any(|url| !url.starts_with("https://"))
    {
        return Err("采集运行资源清单未固定完整版本和摘要".into());
    }
    let mut names = HashSet::new();
    let mut total = 0u64;
    for row in &lock.files {
        workspace::relative_path(&row.path)?;
        workspace::relative_path(&row.source)?;
        total = total.checked_add(row.size_bytes).ok_or("采集运行资源大小溢出")?;
        if row.size_bytes == 0 || total > MAX_INSTALLED_BYTES || !valid_digest(&row.sha256)
            || !names.insert(row.path.to_ascii_lowercase())
        {
            return Err("采集运行文件清单无效".into());
        }
    }
    if !lock.files.iter().any(|row| row.path == "ffmpeg.exe")
        || (lock.archive_format == "gzip" && lock.files.len() != 1)
    {
        return Err("采集运行文件清单缺少明确程序入口".into());
    }
    Ok(lock)
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
}

fn check_cancel(cancel: &AtomicBool) -> Result<(), String> {
    crate::resources::check_cancel(cancel)
}

fn inspect_output(executable: &Path, arguments: &[&str], cancel: &AtomicBool) -> Result<String, String> {
    check_cancel(cancel)?;
    let mut command = Command::new(executable);
    command.args(arguments).arg("-nostdin").stdin(Stdio::null())
        .stdout(Stdio::piped()).stderr(Stdio::piped()).env_remove("FFREPORT");
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000); // CREATE_NO_WINDOW（检查不创建控制台窗口）。
    }
    let mut child = command.spawn().map_err(|_| "无法运行候选 FFmpeg（音视频处理工具）")?;
    let stdout = child.stdout.take().ok_or("采集环境检查缺少输出")?;
    let stderr = child.stderr.take().ok_or("采集环境检查缺少错误输出")?;
    let read = |mut stream: Box<dyn Read + Send>| {
        let mut bytes = Vec::new();
        stream.by_ref().take(MAX_PROBE_OUTPUT + 1).read_to_end(&mut bytes).map(|_| bytes)
    };
    let out = std::thread::spawn(move || read(Box::new(stdout)));
    let err = std::thread::spawn(move || read(Box::new(stderr)));
    let deadline = Instant::now() + Duration::from_secs(5);
    let result = loop {
        if cancel.load(Ordering::Acquire) || Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            break Err(if cancel.load(Ordering::Acquire) { "采集环境准备已取消" } else { "采集环境能力检查超时" });
        }
        match child.try_wait() {
            Ok(Some(status)) => break if status.success() { Ok(()) } else { Err("候选采集程序检查失败") },
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                break Err("无法读取采集环境检查结果");
            }
        }
    };
    let stdout = out.join().map_err(|_| "采集检查输出线程异常")?.map_err(|_| "采集检查输出读取失败")?;
    let stderr = err.join().map_err(|_| "采集检查错误线程异常")?.map_err(|_| "采集检查错误读取失败")?;
    result?;
    if stdout.len() as u64 > MAX_PROBE_OUTPUT || stderr.len() as u64 > MAX_PROBE_OUTPUT {
        return Err("采集环境检查输出超出限制".into());
    }
    Ok(format!("{}\n{}", String::from_utf8_lossy(&stdout), String::from_utf8_lossy(&stderr)))
}

fn listed(output: &str, name: &str) -> bool {
    output.lines().any(|line| line.split_whitespace().nth(1) == Some(name))
}

/// probe（功能检测）：只查询版本和能力列表，不访问屏幕、摄像头或网络输入。
pub fn probe(executable: &Path, cancel: &AtomicBool) -> Result<Value, String> {
    let version = inspect_output(executable, &["-hide_banner", "-version"], cancel)?;
    let version = version.lines().find(|line| line.starts_with("ffmpeg version "))
        .ok_or("候选程序不是 FFmpeg（音视频处理工具）")?.to_owned();
    let filters = inspect_output(executable, &["-hide_banner", "-filters"], cancel)?;
    let devices = inspect_output(executable, &["-hide_banner", "-devices"], cancel)?;
    let muxers = inspect_output(executable, &["-hide_banner", "-muxers"], cancel)?;
    let encoders = inspect_output(executable, &["-hide_banner", "-encoders"], cancel)?;
    let dda = listed(&filters, "ddagrab") && listed(&filters, "hwdownload");
    let gdi = listed(&devices, "gdigrab");
    if (!dda && !gdi) || !listed(&devices, "lavfi") || !listed(&muxers, "rawvideo")
        || !listed(&encoders, "rawvideo") || ["scale", "format", "pad", "settb", "showinfo"].iter().any(|name| !listed(&filters, name))
    {
        return Err("现有 FFmpeg（音视频处理工具）缺少桌面采集、缩放或原始像素输出能力".into());
    }
    Ok(json!({"version":version,"desktop_duplication":dda,"gdi_capture":gdi}))
}

fn system_candidates() -> Vec<PathBuf> {
    let mut seen = HashSet::new();
    std::env::var_os("PATH").map(|paths| std::env::split_paths(&paths)
        .filter(|path| path.is_absolute()).map(|path| path.join("ffmpeg.exe"))
        .filter(|path| seen.insert(path.to_string_lossy().to_lowercase())).collect()).unwrap_or_default()
}

fn installed_directory(root: &Path, lock: &RuntimeLock) -> Result<PathBuf, String> {
    workspace::safe_path(root, &format!("runtimes/ffmpeg/{}-{}", lock.version, &lock.archive.sha256[..12]))
}

/// SelectedRuntime（已准备的采集环境）：开始观察时只读取已授权结果，不隐式下载。
pub struct SelectedRuntime {
    pub executable: PathBuf, // executable（已经准备的程序绝对路径）。
    pub desktop_duplication: bool, // desktop_duplication（可使用桌面复制）。
    pub gdi_capture: bool, // gdi_capture（可使用传统图形采集）。
}

pub fn selected(root: &Path) -> Result<SelectedRuntime, String> {
    crate::reject_reparse(root)?;
    let root = crate::canonical_path(root)?;
    let receipt = workspace::safe_path(&root, "runtimes/ffmpeg/selection.json")?;
    let record: Value = serde_json::from_slice(&fs::read(receipt)
        .map_err(|_| "采集环境尚未准备，请在持续屏幕观察设置中准备环境")?)
        .map_err(|_| "采集环境选择记录无效，请重新准备环境")?;
    let path = PathBuf::from(record["executable"].as_str().ok_or("采集环境没有程序路径")?);
    if !path.is_absolute() || !path.is_file() { return Err("采集程序已移动或缺失，请重新准备环境".into()); }
    let executable = crate::canonical_path(&path)?;
    match record["source"].as_str() {
        Some("system") => (), // 系统程序只读复用已经明确授权；不修改其所在目录。
        Some("managed") => {
            let parent = executable.parent().ok_or("受控采集程序路径无效")?;
            let lock = runtime_lock()?;
            if parent.parent() != installed_directory(&root, &lock)?.parent() {
                return Err("受控采集环境不属于当前工作区".into());
            }
            verify_files(parent, &lock, &AtomicBool::new(false))?;
        }
        _ => return Err("采集环境来源无效，请重新准备环境".into()),
    }
    let desktop_duplication = record["identity"]["desktop_duplication"] == true;
    let gdi_capture = record["identity"]["gdi_capture"] == true;
    if !desktop_duplication && !gdi_capture { return Err("采集环境缺少桌面捕获能力".into()); }
    Ok(SelectedRuntime { executable, desktop_duplication, gdi_capture })
}

fn save_selection(path: &Path, selected: &Value) -> Result<(), String> {
    let mut record = selected.clone();
    record["fields"] = json!({"source":"system为复用电脑环境，managed为项目受控环境",
        "executable":"已通过功能检查的程序绝对路径","identity":"实际版本及采集能力",
        "version":"程序版本说明","desktop_duplication":"具有桌面复制采集能力",
        "gdi_capture":"具有传统图形接口采集能力","archive_sha256":"本次固定归档的完整性摘要",
        "fields":"字段中文说明"});
    workspace::atomic_json(path, &record)
}

fn verify_files(directory: &Path, lock: &RuntimeLock, cancel: &AtomicBool) -> Result<(), String> {
    crate::reject_reparse(directory)?;
    for row in &lock.files {
        check_cancel(cancel)?;
        let path = workspace::safe_path(directory, &row.path)?;
        if fs::metadata(&path).map_err(|_| "采集运行文件缺失")?.len() != row.size_bytes
            || workspace::file_hash(&path)? != row.sha256
        {
            return Err("采集运行文件校验失败".into());
        }
    }
    Ok(())
}

fn unpack(archive: &Path, target: &Path, lock: &RuntimeLock, cancel: &AtomicBool) -> Result<(), String> {
    fn copy(source: &mut dyn Read, target: &Path, size: u64, cancel: &AtomicBool) -> Result<(), String> {
        fs::create_dir_all(target.parent().ok_or("采集运行文件没有父目录")?).map_err(|e| e.to_string())?;
        let mut output = fs::OpenOptions::new().write(true).create_new(true).open(target).map_err(|e| e.to_string())?;
        let mut buffer = [0; 65536];
        let mut total = 0u64;
        loop {
            check_cancel(cancel)?;
            let count = source.read(&mut buffer).map_err(|e| e.to_string())?;
            if count == 0 { break; }
            total += count as u64;
            if total > size { return Err("采集归档展开超过固定大小".into()); }
            output.write_all(&buffer[..count]).map_err(|e| e.to_string())?;
        }
        if total != size { return Err("采集归档展开长度与清单不符".into()); }
        output.sync_all().map_err(|e| e.to_string())
    }
    fs::create_dir(target).map_err(|e| e.to_string())?;
    if lock.archive_format == "gzip" {
        let row = &lock.files[0];
        let file = fs::File::open(archive).map_err(|e| e.to_string())?;
        copy(&mut flate2::read::GzDecoder::new(file), &workspace::safe_path(target, &row.path)?, row.size_bytes, cancel)?;
    } else {
        let mut archive = zip::ZipArchive::new(fs::File::open(archive).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
        let mut names = HashSet::new();
        for index in 0..archive.len() {
            let entry = archive.by_index(index).map_err(|e| e.to_string())?;
            workspace::relative_path(entry.name().trim_end_matches('/'))?;
            if !names.insert(entry.name().to_ascii_lowercase()) || entry.unix_mode().is_some_and(|mode| mode & 0o170000 == 0o120000) {
                return Err("采集归档包含链接或重复路径".into());
            }
        }
        for row in &lock.files {
            let mut entry = archive.by_name(&row.source).map_err(|_| "采集归档缺少必要文件")?;
            if entry.size() != row.size_bytes { return Err("采集归档文件长度不符".into()); }
            copy(&mut entry, &workspace::safe_path(target, &row.path)?, row.size_bytes, cancel)?;
        }
    }
    verify_files(target, lock, cancel)
}

fn prepare_with(
    root: &Path, lock: &RuntimeLock, candidates: Vec<PathBuf>, cancel: Arc<AtomicBool>,
    inspect: &mut dyn FnMut(&Path, &AtomicBool) -> Result<Value, String>,
    download: &mut dyn FnMut(&DownloadFile, &Path, Arc<AtomicBool>, &mut crate::resources::Progress) -> Result<(), String>,
    progress: &mut crate::resources::Progress,
) -> Result<Value, String> {
    crate::reject_reparse(root)?;
    let root = crate::canonical_path(root)?;
    let receipt = workspace::safe_path(&root, "runtimes/ffmpeg/selection.json")?;
    for candidate in candidates {
        check_cancel(&cancel)?;
        if !candidate.is_file() { continue; }
        progress("正在检查电脑已有的采集环境", 0, 0);
        if let Ok(identity) = inspect(&candidate, &cancel) {
            check_cancel(&cancel)?;
            let selected = json!({"source":"system","executable":crate::canonical_path(&candidate)?,"identity":identity});
            save_selection(&receipt, &selected)?;
            return Ok(selected);
        }
    }
    let installed = installed_directory(&root, lock)?;
    progress("正在校验本程序已有的采集环境", 0, 0);
    let previous = fs::read(&receipt).ok().and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
        .filter(|row| row["source"] == "managed")
        .and_then(|row| row["executable"].as_str().map(PathBuf::from))
        .and_then(|path| path.parent().map(Path::to_path_buf))
        .filter(|path| path.parent() == installed.parent());
    for directory in previous.into_iter().chain(std::iter::once(installed.clone())) {
        if verify_files(&directory, lock, &cancel).is_err() { continue; }
        let executable = workspace::safe_path(&directory, "ffmpeg.exe")?;
        if let Ok(identity) = inspect(&executable, &cancel) {
            check_cancel(&cancel)?;
            let selected = json!({"source":"managed","executable":executable,"identity":identity});
            save_selection(&receipt, &selected)?;
            return Ok(selected);
        }
    }
    check_cancel(&cancel)?;
    let cache = workspace::safe_path(&root, &format!("cache/ffmpeg/{}-{}.{}", lock.version, &lock.archive.sha256[..12], lock.archive_format))?;
    fs::create_dir_all(cache.parent().unwrap()).map_err(|e| e.to_string())?;
    download(&lock.archive, &cache, Arc::clone(&cancel), progress)?;
    check_cancel(&cancel)?;
    if fs::metadata(&cache).map_err(|e| e.to_string())?.len() != lock.archive.size
        || workspace::file_hash(&cache)? != lock.archive.sha256
    { return Err("采集资源归档校验失败，未执行其中程序".into()); }
    let staging = workspace::safe_path(&root, &format!("tmp/ffmpeg-{}", workspace::new_id()))?;
    fs::create_dir_all(staging.parent().unwrap()).map_err(|e| e.to_string())?;
    progress("正在解包并校验采集环境", 0, 0);
    unpack(&cache, &staging, lock, &cancel)?;
    let executable = workspace::safe_path(&staging, "ffmpeg.exe")?;
    let identity = inspect(&executable, &cancel)?;
    check_cancel(&cancel)?;
    // 不删除或覆盖用途不明、可能正在运行的旧目录；异常候选保持独立，便于诊断。
    let destination = if installed.exists() {
        workspace::safe_path(&root, &format!("runtimes/ffmpeg/{}-{}-{}", lock.version, &lock.archive.sha256[..12], workspace::new_id()))?
    } else { installed };
    fs::create_dir_all(destination.parent().unwrap()).map_err(|e| e.to_string())?;
    fs::rename(&staging, &destination).map_err(|e| e.to_string())?;
    let selected = json!({"source":"managed","executable":workspace::safe_path(&destination, "ffmpeg.exe")?,
        "identity":identity,"archive_sha256":lock.archive.sha256});
    save_selection(&destination.join("runtime.json"), &selected)?;
    save_selection(&receipt, &selected)?;
    Ok(selected)
}

/// Preparation（环境准备任务）：只在开关明确开启时调用，状态读取不下载、不探测屏幕。
pub struct Preparation {
    state: Mutex<Value>,
    cancel: Mutex<Option<Arc<AtomicBool>>>,
}

impl Default for Preparation {
    fn default() -> Self {
        Self { state: Mutex::new(json!({"state":"unchecked","phase":"尚未检查采集环境","done_bytes":0,"total_bytes":0})), cancel: Mutex::new(None) }
    }
}

impl Preparation {
    pub fn snapshot(&self) -> Value {
        let mut value = self.state.lock().unwrap().clone();
        value["fields"] = json!({"state":"环境准备状态","phase":"当前准备阶段","job_id":"准备任务编号",
            "done_bytes":"当前阶段完成字节数","total_bytes":"当前阶段总字节数","error":"错误说明",
            "source":"system为复用电脑环境，managed为项目受控环境","executable":"已检测的程序绝对路径",
            "identity":"实际版本与采集能力","version":"实际版本说明","desktop_duplication":"具有桌面复制采集能力",
            "gdi_capture":"具有传统图形接口采集能力"});
        value
    }

    pub fn start(self: &Arc<Self>, root: PathBuf) -> Result<Value, String> {
        let mut slot = self.cancel.lock().unwrap();
        if slot.is_some() { return Ok(self.snapshot()); }
        let cancel = Arc::new(AtomicBool::new(false));
        let job_id = workspace::new_id();
        *self.state.lock().unwrap() = json!({"state":"checking","phase":"正在检查采集环境","job_id":job_id,"done_bytes":0,"total_bytes":0});
        *slot = Some(Arc::clone(&cancel));
        let owner = Arc::clone(self);
        std::thread::Builder::new().name("ffmpeg-preparation".into()).spawn(move || {
            let result = runtime_lock().and_then(|lock| {
                let sources = lock.mirrors.iter().cloned().chain(std::iter::once(lock.archive.url.clone())).collect::<Vec<_>>();
                prepare_with(&root, &lock, system_candidates(), Arc::clone(&cancel), &mut probe,
                &mut |file, path, cancel, progress| crate::download::download_with_candidates(file, path, cancel, progress, &sources).map(|_| ()),
                &mut |phase, done, total| {
                    let mut state = owner.state.lock().unwrap();
                    state["state"] = json!(if phase.contains("下载") || phase.contains("来源") { "downloading" } else { "checking" });
                    state["phase"] = json!(phase); state["done_bytes"] = json!(done); state["total_bytes"] = json!(total);
                })
            });
            let mut slot = owner.cancel.lock().unwrap();
            let mut state = owner.state.lock().unwrap();
            if cancel.load(Ordering::Acquire) {
                state["state"] = json!("cancelled"); state["phase"] = json!("采集环境准备已取消");
            } else {
                match result {
                    Ok(selected) => {
                        state["state"] = json!("ready"); state["phase"] = json!("采集环境已就绪");
                        for key in ["source", "executable", "identity"] { state[key] = selected[key].clone(); }
                    }
                    Err(error) => { state["state"] = json!("failed"); state["phase"] = json!("采集环境准备失败"); state["error"] = json!(error); }
                }
            }
            *slot = None;
        }).map_err(|error| {
            *slot = None;
            *self.state.lock().unwrap() = json!({"state":"failed","phase":"无法启动采集环境准备任务","error":error.to_string()});
            error.to_string()
        })?;
        drop(slot);
        Ok(self.snapshot())
    }

    pub fn cancel(&self, job_id: &str) -> Result<Value, String> {
        let slot = self.cancel.lock().unwrap();
        if self.state.lock().unwrap()["job_id"] != job_id { return Err("环境准备任务编号已变化".into()); }
        if let Some(cancel) = slot.as_ref() { cancel.store(true, Ordering::Release); }
        drop(slot);
        Ok(self.snapshot())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{write::GzEncoder, Compression};
    use sha2::{Digest, Sha256};
    use std::cell::Cell;

    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let root = std::env::temp_dir().join(format!("voxlock-ffmpeg-{}", workspace::new_id()));
            fs::create_dir(&root).unwrap();
            Self(crate::canonical_path(&root).unwrap())
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            // 只回收本测试新建的独立目录；夹具中不建立目录链接。
            assert!(self.0.file_name().unwrap().to_string_lossy().starts_with("voxlock-ffmpeg-"));
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    fn sha(bytes: &[u8]) -> String { format!("{:x}", Sha256::digest(bytes)) }
    fn identity() -> Value { json!({"version":"ffmpeg version fixture","desktop_duplication":true,"gdi_capture":true}) }
    fn fixture_lock() -> (RuntimeLock, Vec<u8>) {
        let executable = b"isolated fixture, never executed";
        let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
        encoder.write_all(executable).unwrap();
        let archive = encoder.finish().unwrap();
        (RuntimeLock { version:"test-1".into(), archive_format:"gzip".into(), mirrors:vec![],
            archive: DownloadFile { url:"https://origin.invalid/ffmpeg.gz".into(), size:archive.len() as u64,
                sha256:sha(&archive), sha512:String::new(), path:"ffmpeg.gz".into(), download_variants:vec![] },
            files:vec![RuntimeFile { source:"ffmpeg.exe".into(), path:"ffmpeg.exe".into(),
                size_bytes:executable.len() as u64, sha256:sha(executable) }] }, archive)
    }
    fn flag() -> Arc<AtomicBool> { Arc::new(AtomicBool::new(false)) }

    #[test]
    fn capture_selection_requires_preparation_and_keeps_explicit_system_reuse_read_only() {
        let root=Fixture::new();
        assert!(selected(&root.0).err().unwrap().contains("尚未准备"));
        let external=Fixture::new();
        let executable=external.0.join("ffmpeg.exe");
        fs::write(&executable,b"fixture, never execute").unwrap();
        let receipt=root.0.join("runtimes/ffmpeg/selection.json");
        fs::create_dir_all(receipt.parent().unwrap()).unwrap();
        save_selection(&receipt,&json!({"source":"system","executable":executable,"identity":identity()})).unwrap();
        let runtime=selected(&root.0).unwrap();
        assert_eq!(runtime.executable,crate::canonical_path(&executable).unwrap());
        assert!(runtime.desktop_duplication && runtime.gdi_capture);
        assert_eq!(fs::read(&executable).unwrap(),b"fixture, never execute");
        save_selection(&receipt,&json!({"source":"managed","executable":executable,"identity":identity()})).unwrap();
        assert!(selected(&root.0).err().unwrap().contains("不属于当前工作区"));
    }

    #[test]
    fn usable_system_path_is_reused_without_downloading_or_copying() {
        let root = Fixture::new();
        let external = Fixture::new();
        let executable = external.0.join("ffmpeg.exe");
        fs::write(&executable, b"system fixture").unwrap();
        let (lock, _) = fixture_lock();
        let result = prepare_with(&root.0, &lock, vec![executable.clone()], flag(),
            &mut |path, _| { assert_eq!(path, executable); Ok(identity()) },
            &mut |_, _, _, _| panic!("不能下载"), &mut |_, _, _| {}).unwrap();
        assert_eq!(result["source"], "system");
        assert_eq!(result["executable"], json!(crate::canonical_path(&executable).unwrap()));
        assert!(!installed_directory(&root.0, &lock).unwrap().exists());
        assert_eq!(fs::read(executable).unwrap(), b"system fixture");
    }

    #[test]
    fn incompatible_system_program_is_skipped_and_verified_managed_resource_is_reused() {
        let root = Fixture::new();
        let bad = root.0.join("bad.exe");
        fs::write(&bad, b"incompatible").unwrap();
        let (lock, archive) = fixture_lock();
        let inspected = Cell::new(0);
        let result = prepare_with(&root.0, &lock, vec![bad.clone()], flag(),
            &mut |path, _| { inspected.set(inspected.get() + 1); if path == bad { Err("缺少采集能力".into()) } else { Ok(identity()) } },
            &mut |file, path, _, _| { assert_eq!(file.sha256, sha(&archive)); fs::write(path, &archive).map_err(|e| e.to_string()) },
            &mut |_, _, _| {}).unwrap();
        assert_eq!(inspected.get(), 2);
        assert_eq!(result["source"], "managed");
        let again = prepare_with(&root.0, &lock, vec![], flag(), &mut |_, _| Ok(identity()),
            &mut |_, _, _, _| panic!("受控资源已通过摘要校验，不能再次下载"), &mut |_, _, _| {}).unwrap();
        assert_eq!(again["executable"], result["executable"]);
    }

    #[test]
    fn corrupt_download_is_never_executed_or_enabled() {
        let root = Fixture::new();
        let (lock, mut archive) = fixture_lock();
        archive[0] ^= 1;
        let result = prepare_with(&root.0, &lock, vec![], flag(), &mut |_, _| panic!("损坏归档不能执行"),
            &mut |_, path, _, _| fs::write(path, &archive).map_err(|e| e.to_string()), &mut |_, _, _| {});
        assert!(result.unwrap_err().contains("归档校验失败"));
        assert!(!root.0.join("runtimes/ffmpeg/selection.json").exists());
    }

    #[test]
    fn unpacked_program_digest_is_checked_before_any_probe() {
        let root = Fixture::new();
        let (mut lock, archive) = fixture_lock();
        lock.files[0].sha256 = "0".repeat(64);
        let result = prepare_with(&root.0, &lock, vec![], flag(), &mut |_, _| panic!("未经校验的程序不能执行"),
            &mut |_, path, _, _| fs::write(path, &archive).map_err(|e| e.to_string()), &mut |_, _, _| {});
        assert!(result.unwrap_err().contains("校验失败"));
        assert!(!root.0.join("runtimes/ffmpeg/selection.json").exists());
    }

    #[test]
    fn cancellation_after_probe_does_not_publish_environment_selection() {
        let root = Fixture::new();
        let executable = root.0.join("ffmpeg.exe");
        fs::write(&executable, b"fixture").unwrap();
        let (lock, _) = fixture_lock();
        let result = prepare_with(&root.0, &lock, vec![executable], flag(),
            &mut |_, cancel| { cancel.store(true, Ordering::Release); Ok(identity()) },
            &mut |_, _, _, _| panic!("取消后不能下载"), &mut |_, _, _| {});
        assert!(result.unwrap_err().contains("取消"));
        assert!(!root.0.join("runtimes/ffmpeg/selection.json").exists());
    }

    #[test]
    fn repair_preserves_existing_directory_and_reuses_new_verified_selection() {
        let root = Fixture::new();
        let (lock, archive) = fixture_lock();
        let old = installed_directory(&root.0, &lock).unwrap();
        fs::create_dir_all(&old).unwrap();
        fs::write(old.join("ffmpeg.exe"), b"unknown existing data").unwrap();
        let selected = prepare_with(&root.0, &lock, vec![], flag(), &mut |_, _| Ok(identity()),
            &mut |_, path, _, _| fs::write(path, &archive).map_err(|e| e.to_string()), &mut |_, _, _| {}).unwrap();
        assert_eq!(fs::read(old.join("ffmpeg.exe")).unwrap(), b"unknown existing data");
        let again = prepare_with(&root.0, &lock, vec![], flag(), &mut |_, _| Ok(identity()),
            &mut |_, _, _, _| panic!("应复用新候选"), &mut |_, _, _| {}).unwrap();
        assert_eq!(selected["executable"], again["executable"]);
    }

    #[test]
    fn zip_traversal_is_rejected_even_when_not_selected_for_extraction() {
        let root = Fixture::new();
        let (mut lock, _) = fixture_lock();
        lock.archive_format = "zip".into();
        let mut writer = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
        writer.start_file("../outside.exe", zip::write::SimpleFileOptions::default()).unwrap();
        writer.write_all(b"outside").unwrap();
        let bytes = writer.finish().unwrap().into_inner();
        let path = root.0.join("archive.zip");
        fs::write(&path, bytes).unwrap();
        assert!(unpack(&path, &root.0.join("candidate"), &lock, &flag()).is_err());
        assert!(!root.0.join("outside.exe").exists());
    }

    #[test]
    fn capabilities_require_exact_names_and_status_read_does_not_prepare() {
        assert!(listed(" ... scale V->V resize\n", "scale"));
        assert!(!listed(" ... scale2ref VV->VV resize\n", "scale"));
        let manager = Preparation::default();
        assert_eq!(manager.snapshot()["state"], "unchecked");
        assert!(manager.cancel("unknown").is_err());
    }

    #[test]
    fn bundled_lock_is_valid_and_has_no_local_binary_payload() {
        let lock = runtime_lock().unwrap();
        assert!(lock.archive.url.starts_with("https://"));
        assert!(valid_digest(&lock.archive.sha256));
        assert!(lock.files.iter().all(|row| valid_digest(&row.sha256)));
    }
}
