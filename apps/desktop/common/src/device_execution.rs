//! 客户端执行端：服务端决定准入，原生端落实文件范围、普通身份和真实进程结算。
use crate::execution_workspace::ExecutionWorkspace;
use grep_searcher::{sinks::UTF8, SearcherBuilder};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    fs,
    io::{BufRead, BufReader, Read, Write},
    path::{Component, Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::Instant,
};

const MAX_RESULT: usize = 64_000;
const MAX_SPILL: usize = 64 * 1024 * 1024;
#[derive(Clone, Default)]
pub struct DeviceExecutionManager {
    inner: Arc<Mutex<State>>,
}
#[derive(Default)]
struct State {
    workspaces: Vec<ExecutionWorkspace>,
    generation: (u64, u64),
    running: HashMap<String, Arc<AtomicBool>>,
    pwsh: PathBuf,
    cleanup_running: bool,
    pending_cancellation: HashSet<String>,
}
impl DeviceExecutionManager {
    pub fn scope_changed(
        &self,
        workspace_id: &str,
        scope_id: &str,
        connection: u64,
        executor: u64,
    ) -> Result<Option<Value>, String> {
        let mut workspace = {
            let state = self.inner.lock().map_err(|e| e.to_string())?;
            if state.generation != (connection, executor) {
                return Err("执行设备代次已失效。".into());
            }
            state
                .workspaces
                .iter()
                .find(|item| item.workspace_id == workspace_id)
                .ok_or("执行工作区未登记。")?
                .clone()
        };
        let identity = crate::execution_workspace::physical_identity(Path::new(&workspace.path))?;
        if identity == scope_id {
            return Ok(None);
        }
        workspace.scope_id = identity;
        Ok(Some(
            json!({"code":"EXECUTION_CONTEXT_CHANGED","executed":false,"workspace":workspace}),
        ))
    }
    pub fn register(
        &self,
        workspaces: Vec<ExecutionWorkspace>,
        connection: u64,
        executor: u64,
    ) -> Result<(), String> {
        self.register_with_retention(workspaces, connection, executor, || false)
    }
    pub fn register_with_retention(
        &self,
        workspaces: Vec<ExecutionWorkspace>,
        connection: u64,
        executor: u64,
        may_collect: impl FnOnce() -> bool + Send + 'static,
    ) -> Result<(), String> {
        let mut state = self.inner.lock().map_err(|e| e.to_string())?;
        for cancel in state.running.values() {
            cancel.store(true, Ordering::Release);
        }
        state.pending_cancellation.clear();
        state.workspaces = workspaces;
        state.generation = (connection, executor);
        state.pwsh = resolve_pwsh();
        if !state.cleanup_running {
            state.cleanup_running = true;
            let roots = state
                .workspaces
                .iter()
                .map(|workspace| PathBuf::from(&workspace.temporary_path))
                .collect::<Vec<_>>();
            let active = state.running.keys().cloned().collect::<Vec<_>>();
            let inner = self.inner.clone();
            std::thread::spawn(move || {
                // 不把回收加入连接准入。仍有活动执行、未交接回执或日志不可读时保留材料。
                if active.is_empty() && may_collect() {
                    for root in roots {
                        if let Err(error) = prune_temporary(&root, &active) {
                            eprintln!("执行临时材料清理未完成：{error}");
                        }
                    }
                }
                if let Ok(mut state) = inner.lock() {
                    state.cleanup_running = false;
                }
            });
        }
        Ok(())
    }
    pub fn execute(
        &self,
        operation: &str,
        request: &Value,
        connection: u64,
        executor: u64,
    ) -> Result<Value, String> {
        self.execute_with_progress(operation, request, connection, executor, Arc::new(|_| {}))
    }
    pub fn execute_with_progress(
        &self,
        operation: &str,
        request: &Value,
        connection: u64,
        executor: u64,
        progress: Arc<dyn Fn(Value) + Send + Sync>,
    ) -> Result<Value, String> {
        let job = request["job_id"]
            .as_str()
            .ok_or("缺少执行作业编号。")?
            .to_owned();
        let (workspace, cancel, pwsh) = {
            let mut state = self.inner.lock().map_err(|e| e.to_string())?;
            if state.generation != (connection, executor) {
                return Err("执行设备代次已失效。".into());
            }
            if operation == "execution.cancel" {
                if let Some(cancel) = state.running.get(&job) {
                    cancel.store(true, Ordering::Release);
                } else {
                    if state.pending_cancellation.len() >= 128 {
                        return Err("待开始取消登记已达到上限。".into());
                    }
                    state.pending_cancellation.insert(job.clone());
                }
                return Ok(json!({"status":"cancellation_requested","stopped":false}));
            }
            if operation != "execution.run" {
                return Err("执行操作不受支持。".into());
            }
            let mut workspace = state
                .workspaces
                .iter()
                .find(|item| Some(item.workspace_id.as_str()) == request["workspace_id"].as_str())
                .ok_or("执行工作区没有登记。")?
                .clone();
            let identity =
                crate::execution_workspace::physical_identity(Path::new(&workspace.path))?;
            if Some(identity.as_str()) != request["workspace_scope_id"].as_str() {
                workspace.scope_id = identity;
                return Ok(
                    json!({"code":"EXECUTION_CONTEXT_CHANGED","executed":false,"workspace":workspace}),
                );
            }
            if state.running.contains_key(&job) {
                return Err("执行作业已受理，不能重放。".into());
            }
            if state.running.len() >= 16 {
                return Err("设备执行并发已达到上限。".into());
            }
            let cancel = Arc::new(AtomicBool::new(state.pending_cancellation.remove(&job)));
            state.running.insert(job.clone(), cancel.clone());
            (workspace, cancel, state.pwsh.clone())
        };
        progress(json!({"phase":"started","text":"已固定设备工作区，开始执行。"}));
        let result = run(
            Path::new(&workspace.path),
            Path::new(&workspace.temporary_path),
            request,
            &cancel,
            progress,
            &pwsh,
        )
        .and_then(|value| retain_result(value, Path::new(&workspace.temporary_path)));
        self.inner
            .lock()
            .map_err(|e| e.to_string())?
            .running
            .remove(&job);
        result
    }
    pub fn shutdown(&self) {
        if let Ok(state) = self.inner.lock() {
            for cancel in state.running.values() {
                cancel.store(true, Ordering::Release);
            }
        }
    }
}
fn text<'a>(args: &'a Value, key: &str) -> Result<&'a str, String> {
    args[key]
        .as_str()
        .ok_or_else(|| format!("{key} 必须是文本。"))
}
fn path(root: &Path, value: &str) -> Result<PathBuf, String> {
    if value.is_empty() || value.chars().any(|c| c < ' ') {
        return Err("文件路径无效。".into());
    }
    let mut clean = PathBuf::new();
    for part in root.join(value).components() {
        match part {
            Component::CurDir => {}
            Component::ParentDir => {
                if !clean.pop() {
                    return Err("文件路径越界。".into());
                }
            }
            _ => clean.push(part.as_os_str()),
        }
    }
    crate::device_files::reject_reparse_chain(&clean)?;
    Ok(clean)
}
fn within(root: &Path, target: &Path) -> bool {
    #[cfg(windows)]
    {
        let root = root.to_string_lossy().to_lowercase();
        let target = target.to_string_lossy().to_lowercase();
        target == root || target.starts_with(&(root.trim_end_matches('\\').to_owned() + "\\"))
    }
    #[cfg(not(windows))]
    {
        target.starts_with(root)
    }
}
fn run(
    root: &Path,
    temporary: &Path,
    request: &Value,
    cancel: &AtomicBool,
    progress: Arc<dyn Fn(Value) + Send + Sync>,
    pwsh: &Path,
) -> Result<Value, String> {
    let tool = text(request, "tool")?;
    let parameters = request["arguments"].get("_parameters_file");
    let mut temporary_parameters = TemporaryParameters(None);
    let loaded;
    let args = if let Some(parameters) = parameters {
        let source = path(temporary, text(parameters, "path")?)?;
        if !within(temporary, &source)
            || !source
                .file_name()
                .is_some_and(|name| name.to_string_lossy().starts_with("parameters-"))
        {
            return Err("执行参数必须来自本设备受管临时区。".into());
        }
        temporary_parameters.0 = Some(source.clone());
        let mut bytes = Vec::new();
        fs::File::open(&source)
            .map_err(|e| e.to_string())?
            .take(16 * 1024 * 1024 + 1)
            .read_to_end(&mut bytes)
            .map_err(|e| e.to_string())?;
        if bytes.len() > 16 * 1024 * 1024
            || format!("{:x}", Sha256::digest(&bytes)) != text(parameters, "sha256")?
        {
            return Err("执行参数超过预算或与原授权摘要不符。".into());
        }
        loaded = serde_json::from_slice::<Value>(&bytes).map_err(|e| e.to_string())?;
        &loaded
    } else {
        &request["arguments"]
    };
    if cancel.load(Ordering::Acquire) {
        return Err("执行已取消。".into());
    }
    if tool == "pwsh" || tool == "bash" {
        return command(root, temporary, tool, args, request, cancel, progress, pwsh);
    }
    let target = path(
        root,
        args["file_path"]
            .as_str()
            .or_else(|| args["path"].as_str())
            .unwrap_or("."),
    )?;
    let started = Instant::now();
    match tool {
        "read" => {
            let offset = if args.get("offset").is_some() {
                args["offset"].as_u64().ok_or("offset 必须是正整数。")?
            } else {
                1
            } as usize;
            let limit = if args.get("limit").is_some() {
                args["limit"].as_u64().ok_or("limit 必须是正整数。")?
            } else {
                2000
            } as usize;
            if offset == 0 || !(1..=2000).contains(&limit) {
                return Err("读取窗口参数无效。".into());
            }
            let file = fs::File::open(&target).map_err(|e| e.to_string())?;
            let mut reader = BufReader::new(file);
            let mut lines = Vec::new();
            let mut total = 0;
            let mut size = 0;
            let mut truncated = false;
            let mut buffer = Vec::new();
            let mut has_line = false;
            loop {
                if cancel.load(Ordering::Acquire) {
                    return Err("读取已取消。".into());
                }
                let chunk = reader.fill_buf().map_err(|e| e.to_string())?;
                let eof = chunk.is_empty();
                let newline = chunk.iter().position(|byte| *byte == b'\n');
                let end = newline.unwrap_or(chunk.len());
                let keep = end.min(8008usize.saturating_sub(buffer.len()));
                buffer.extend_from_slice(&chunk[..keep]);
                has_line |= end > 0;
                reader.consume(end + usize::from(newline.is_some()));
                if newline.is_some() || eof && has_line {
                    total += 1;
                    if total >= offset && lines.len() < limit && !truncated {
                        let decoded = String::from_utf8_lossy(&buffer);
                        let text = if total == 1 {
                            decoded.trim_start_matches('\u{feff}')
                        } else {
                            &decoded
                        };
                        let text = text.strip_suffix('\r').unwrap_or(text);
                        let units = text.encode_utf16().take(2000).collect::<Vec<_>>();
                        let mut value = String::from_utf16_lossy(&units);
                        if text.encode_utf16().count() > 2000 {
                            value.push_str("... (line truncated to 2000 chars)");
                        }
                        let bytes = value.len() + usize::from(!lines.is_empty());
                        if size + bytes > 50 * 1024 {
                            truncated = true;
                        } else {
                            size += bytes;
                            lines.push(json!({"number":total,"text":value}));
                        }
                    }
                    buffer.clear();
                    has_line = false;
                }
                if eof {
                    break;
                }
            }
            if offset > total && !(total == 0 && offset == 1) && !truncated {
                return Err(format!("offset {offset} 超出文件行范围（{total} 行）。"));
            }
            Ok(
                json!({"path":target,"offset":offset,"lines":lines,"totalLines":total,"truncatedByBytes":truncated}),
            )
        }
        "write" | "edit" => {
            if !within(root, &target) && request["allow_outside_write"] != true {
                return Err("结构化写入超出已授权工作区。".into());
            }
            let before = if tool == "edit" {
                fs::read_to_string(&target).map_err(|e| e.to_string())?
            } else {
                String::new()
            };
            let after = if tool == "write" {
                text(args, "content")?.to_owned()
            } else {
                let old = text(args, "old_string")?;
                let new = text(args, "new_string")?;
                if old.is_empty() || old == new {
                    return Err("替换文本不能为空或与原文本相同。".into());
                }
                let count = before.matches(old).count();
                if count == 0 {
                    return Err("未找到需要替换的文本。".into());
                }
                if args["replace_all"] != true && count != 1 {
                    return Err("文本匹配不唯一，请提供更多上下文或 replace_all。".into());
                }
                before.replace(old, new)
            };
            if cancel.load(Ordering::Acquire) {
                return Err("写入在发布前已取消。".into());
            }
            publish_text(&target, after.as_bytes(), cancel)?;
            Ok(json!({"path":target,"written":true,"bytes":after.len()}))
        }
        "glob" | "grep" => search(root, &target, tool, args, cancel).and_then(|mut result| {
            result["elapsed_ms"] = json!(started.elapsed().as_millis());
            let complete = serde_json::to_vec(&result).map_err(|e| e.to_string())?;
            if complete.len() > MAX_SPILL {
                return Err("搜索输出超过 64 MiB 预算。".into());
            }
            let key = if tool == "glob" { "paths" } else { "matches" };
            let cap = if tool == "glob" { 100 } else { 250 };
            let long_lines = result["matches"].as_array().is_some_and(|rows| {
                rows.iter()
                    .any(|row| row["line"].as_str().is_some_and(|line| line.len() > 2000))
            });
            if complete.len() > MAX_RESULT
                || result[key].as_array().is_some_and(|rows| rows.len() > cap)
                || long_lines
            {
                let spill = temporary.join(format!("search-{}.json", uuid::Uuid::new_v4()));
                crate::workspace::atomic_bytes(&spill, &complete)?;
                if let Some(rows) = result[key].as_array_mut() {
                    rows.truncate(cap);
                }
                if let Some(rows) = result["matches"].as_array_mut() {
                    for row in rows {
                        if let Some(line) = row["line"].as_str().filter(|line| line.len() > 2000) {
                            row["line"] = json!(utf8_preview(line.as_bytes(), 2000));
                        }
                    }
                }
                while serde_json::to_vec(&result)
                    .map_err(|e| e.to_string())?
                    .len()
                    > MAX_RESULT
                {
                    if result[key].as_array_mut().unwrap().pop().is_none() {
                        break;
                    }
                }
                result["spill_path"] = json!(spill);
                result["truncated"] = json!(true);
            }
            Ok(result)
        }),
        _ => Err("执行工具不在已启用清单中。".into()),
    }
}

struct TemporaryParameters(Option<PathBuf>);
impl Drop for TemporaryParameters {
    fn drop(&mut self) {
        if let Some(path) = &self.0 {
            let _ = fs::remove_file(path);
        }
    }
}

fn retain_result(mut value: Value, temporary: &Path) -> Result<Value, String> {
    let mut bytes = serde_json::to_vec(&value).map_err(|e| e.to_string())?;
    if bytes.len() <= 128 * 1024 {
        return Ok(value);
    }
    if value["kind"] == "foreground" {
        for channel in ["stdout", "stderr"] {
            let text = value[channel]["text"].as_str().unwrap_or("").to_owned();
            if text.len() > 8192 {
                if value[channel].get("spillPath").is_none() {
                    let path =
                        temporary.join(format!("command-{}-{}.txt", uuid::Uuid::new_v4(), channel));
                    crate::workspace::atomic_bytes(&path, text.as_bytes())?;
                    value[channel]["spillPath"] = json!(path);
                }
                value[channel]["text"] = json!(utf8_preview(text.as_bytes(), 8192));
                value[channel]["truncated"] = json!(true);
            }
        }
        bytes = serde_json::to_vec(&value).map_err(|e| e.to_string())?;
        if bytes.len() <= 128 * 1024 {
            return Ok(value);
        }
    }
    if bytes.len() > MAX_SPILL {
        return Err("执行结果超过 64 MiB 预算。".into());
    }
    let spill = temporary.join(format!("result-{}.json", uuid::Uuid::new_v4()));
    crate::workspace::atomic_bytes(&spill, &bytes)?;
    let mut retained = json!({"truncated":true,"spill_path":spill,
        "preview":String::from_utf8_lossy(&bytes).chars().take(8192).collect::<String>()});
    for key in [
        "path",
        "cwd",
        "kind",
        "exitCode",
        "signal",
        "timedOut",
        "aborted",
        "timeoutMs",
        "account_scope",
        "shell_program",
        "total",
        "output_bytes",
        "bytes",
        "written",
    ] {
        if let Some(value) = value.get(key) {
            retained[key] = value.clone();
        }
    }
    Ok(retained)
}

fn publish_text(target: &Path, bytes: &[u8], cancel: &AtomicBool) -> Result<(), String> {
    let parent = target.parent().ok_or("写入目标缺少父目录。")?;
    fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    let temporary = parent.join(format!(".voice-write-{}.tmp", uuid::Uuid::new_v4()));
    let result = (|| {
        let mut file = fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&temporary)
            .map_err(|e| e.to_string())?;
        file.write_all(bytes)
            .and_then(|_| file.sync_all())
            .map_err(|e| e.to_string())?;
        drop(file);
        if cancel.load(Ordering::Acquire) {
            return Err("写入在原子发布前已取消。".into());
        }
        #[cfg(windows)]
        {
            use std::os::windows::ffi::OsStrExt;
            use windows_sys::Win32::Storage::FileSystem::{
                MoveFileExW, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
            };
            let source: Vec<_> = temporary.as_os_str().encode_wide().chain(Some(0)).collect();
            let destination: Vec<_> = target.as_os_str().encode_wide().chain(Some(0)).collect();
            if unsafe {
                MoveFileExW(
                    source.as_ptr(),
                    destination.as_ptr(),
                    MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
                )
            } == 0
            {
                return Err(std::io::Error::last_os_error().to_string());
            }
        }
        #[cfg(not(windows))]
        fs::rename(&temporary, target).map_err(|e| e.to_string())?;
        Ok(())
    })();
    if temporary.exists() {
        let _ = fs::remove_file(&temporary);
    }
    result
}
fn search(
    root: &Path,
    base: &Path,
    tool: &str,
    args: &Value,
    cancel: &AtomicBool,
) -> Result<Value, String> {
    let pattern = text(args, "pattern")?;
    if pattern.is_empty() || tool == "glob" && pattern.trim().is_empty() {
        return Err("搜索表达式不能为空。".into());
    }
    if args["path"]
        .as_str()
        .is_some_and(|path| path.trim().is_empty())
    {
        return Err("搜索路径不能为空。".into());
    }
    let include = args["include"].as_str().filter(|s| !s.is_empty());
    if let Some(include) = include {
        let mut depth = 0usize;
        if include.trim().is_empty() || include.starts_with('!') {
            return Err("include 必须是一个正向 glob。".into());
        }
        for c in include.chars() {
            match c {
                '{' => depth += 1,
                '}' => depth = depth.saturating_sub(1),
                ',' if depth == 0 => return Err("include 不能是逗号分隔列表。".into()),
                _ => {}
            }
        }
    }
    let mut overrides = ignore::overrides::OverrideBuilder::new(base);
    if tool == "glob" {
        overrides.add(pattern).map_err(|e| e.to_string())?;
    } else if let Some(include) = include {
        overrides.add(include).map_err(|e| e.to_string())?;
    }
    let regex = if tool == "grep" {
        Some(
            grep_regex::RegexMatcherBuilder::new()
                .multi_line(true)
                .build(pattern)
                .map_err(|e| e.to_string())?,
        )
    } else {
        None
    };
    let mut walker = ignore::WalkBuilder::new(base);
    walker
        .follow_links(false)
        .overrides(overrides.build().map_err(|e| e.to_string())?);
    if tool == "glob" {
        walker
            .hidden(false)
            .ignore(false)
            .git_ignore(false)
            .git_global(false)
            .git_exclude(false);
    }
    let mut files = Vec::new();
    let mut matches = Vec::new();
    let mut total = 0usize;
    let mut bytes = 0usize;
    let glob_tool = tool == "glob";
    let deadline = Instant::now() + std::time::Duration::from_secs(30);
    for entry in walker
        .filter_entry(move |entry| {
            !glob_tool
                || !entry.path().components().any(|part| {
                    [".git", ".svn", ".hg", ".bzr", ".jj", ".sl"]
                        .iter()
                        .any(|name| part.as_os_str() == *name)
                })
        })
        .build()
    {
        if cancel.load(Ordering::Acquire) {
            return Err("搜索已取消。".into());
        }
        if Instant::now() >= deadline {
            return Err("搜索超过 30 秒预算。".into());
        }
        let entry = entry.map_err(|e| e.to_string())?;
        if !entry.file_type().is_some_and(|t| t.is_file()) {
            continue;
        }
        crate::device_files::reject_reparse_chain(entry.path())?;
        if tool == "glob" {
            bytes += entry.path().as_os_str().as_encoded_bytes().len() + 1;
            if bytes > 20_000_000 {
                return Err("搜索原始输出超过 20000000 字节预算。".into());
            }
            files.push((
                entry.metadata().ok().and_then(|m| m.modified().ok()),
                entry
                    .path()
                    .strip_prefix(root)
                    .unwrap_or(entry.path())
                    .to_path_buf(),
            ));
            continue;
        }
        SearcherBuilder::new().line_number(true).binary_detection(grep_searcher::BinaryDetection::quit(b'\0')).build()
            .search_reader(regex.as_ref().unwrap(), SearchReader {file:fs::File::open(entry.path()).map_err(|e|e.to_string())?,cancel,deadline}, UTF8(|number, line| {
                if cancel.load(Ordering::Acquire) { return Ok(false); }
                if Instant::now() >= deadline {return Err(std::io::Error::other("搜索超过 30 秒预算。"));}
                let value = json!({"path":entry.path().strip_prefix(root).unwrap_or(entry.path()),"lineNumber":number,"line":line.trim_end_matches(['\r','\n'])});
                total += 1; bytes += serde_json::to_vec(&value)?.len(); if bytes > 20_000_000 { return Err(std::io::Error::other("搜索原始输出超过 20000000 字节预算。")); }
                matches.push(value); Ok(true)
            })).map_err(|e| e.to_string())?;
    }
    if cancel.load(Ordering::Acquire) {
        return Err("搜索已取消。".into());
    }
    if tool == "glob" {
        files.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
        total = files.len();
        return Ok(
            json!({"root":if base == root {Path::new(".")} else {base.strip_prefix(root).unwrap_or(base)},"total":total,"paths":files.into_iter().map(|(_,p)| p).collect::<Vec<_>>()}),
        );
    }
    matches.sort_by_key(|row| {
        (
            row["path"].as_str().unwrap_or("").to_owned(),
            row["lineNumber"].as_u64(),
        )
    });
    Ok(json!({"total":total,"matches":matches}))
}
struct SearchReader<'a> {
    file: fs::File,
    cancel: &'a AtomicBool,
    deadline: Instant,
}
impl Read for SearchReader<'_> {
    fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
        if self.cancel.load(Ordering::Acquire) {
            return Err(std::io::Error::other("搜索已取消。"));
        }
        if Instant::now() >= self.deadline {
            return Err(std::io::Error::other("搜索超过 30 秒预算。"));
        }
        self.file.read(buffer)
    }
}
#[cfg(windows)]
fn command(
    root: &Path,
    temporary: &Path,
    shell: &str,
    args: &Value,
    request: &Value,
    cancel: &AtomicBool,
    progress: Arc<dyn Fn(Value) + Send + Sync>,
    pwsh: &Path,
) -> Result<Value, String> {
    if crate::system_maintenance::elevated()? {
        return Err(
            "客户端以提升身份运行；通用命令要求普通用户身份，请以普通身份重新启动客户端。".into(),
        );
    }
    let cwd = path(root, args["workdir"].as_str().unwrap_or("."))?;
    if !within(root, &cwd) && request["allow_outside_write"] != true {
        return Err("显式命令目录超出授权范围。".into());
    }
    let program = if shell == "pwsh" {
        pwsh
    } else {
        Path::new("bash")
    };
    let mut process = std::process::Command::new(program);
    if shell == "pwsh" {
        process.args(["-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]);
    } else {
        process.arg("-c");
    }
    let command = if shell == "pwsh" {
        format!("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); $OutputEncoding = [System.Text.UTF8Encoding]::new($false); {}", text(args, "command")?)
    } else {
        text(args, "command")?.to_owned()
    };
    process
        .arg(command)
        .current_dir(&cwd)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    let job = crate::windows::Job::new()?;
    let mut child = job.spawn(&mut process)?;
    progress(json!({"phase":"spawned","text":"普通账户命令进程已启动。"}));
    #[derive(Default)]
    struct Output {
        streams: [Vec<u8>; 2],
        total: usize,
    }
    let output = Arc::new(Mutex::new(Output::default()));
    let overflow = Arc::new(AtomicBool::new(false));
    let readers: Vec<_> = [child.stdout.take().map(|s| Box::new(s) as Box<dyn Read + Send>), child.stderr.take().map(|s| Box::new(s) as Box<dyn Read + Send>)]
        .into_iter().enumerate().filter_map(|(channel, stream)| stream.map(|stream| (channel, stream))).map(|(channel, mut stream)| { let output = output.clone(); let overflow = overflow.clone(); let progress = progress.clone(); std::thread::spawn(move || {
            let mut buffer = [0u8; 8192]; while let Ok(count) = stream.read(&mut buffer) { if count == 0 { break; }
                let mut data = output.lock().unwrap_or_else(|e| e.into_inner()); let keep = count.min(MAX_SPILL.saturating_sub(data.total));
                data.streams[channel].extend_from_slice(&buffer[..keep]); data.total += keep;
                if keep != count { overflow.store(true, Ordering::Release); }
                progress(json!({"phase":"output","channel":if channel == 0 {"stdout"} else {"stderr"}, "text":String::from_utf8_lossy(&buffer[..count])}));
            } }) }).collect();
    let start = Instant::now();
    let timeout = request["timeout_ms"].as_u64().unwrap_or(600_000);
    let mut cancelled;
    let mut timed_out;
    let status = loop {
        cancelled = cancel.load(Ordering::Acquire);
        timed_out = timeout > 0 && start.elapsed().as_millis() >= timeout as u128;
        if cancelled || timed_out || overflow.load(Ordering::Acquire) {
            job.terminate();
            let _ = child.kill();
            break child.wait().map_err(|e| e.to_string())?;
        }
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {}
            Err(error) => {
                job.terminate();
                let _ = child.kill();
                let _ = child.wait();
                return Err(error.to_string());
            }
        }
        std::thread::sleep(std::time::Duration::from_millis(25));
    };
    job.terminate();
    for reader in readers {
        let _ = reader.join();
    }
    let data = output.lock().map_err(|e| e.to_string())?;
    let mut streams = Vec::new();
    for (channel, bytes) in data.streams.iter().enumerate() {
        let mut value =
            json!({"text":utf8_preview(bytes, MAX_RESULT),"truncated":bytes.len()>MAX_RESULT});
        if bytes.len() > MAX_RESULT {
            let path = temporary.join(format!("command-{}-{}.txt", uuid::Uuid::new_v4(), channel));
            crate::workspace::atomic_bytes(&path, bytes)?;
            value["spillPath"] = json!(path);
        }
        streams.push(value);
    }
    Ok(
        json!({"cwd":cwd,"kind":"foreground","exitCode":status.code(),"signal":null,"timedOut":timed_out,"aborted":cancelled,
        "timeoutMs":args["timeoutMs"].as_f64().unwrap_or(120_000.0).min(600_000.0),"stdout":streams[0],"stderr":streams[1],
        "overflow":overflow.load(Ordering::Acquire),
        "output_bytes":data.total,"elapsed_ms":start.elapsed().as_millis(),"shell_program":program,"account_scope":"ordinary-user-no-process-sandbox"}),
    )
}
#[cfg(not(windows))]
fn command(
    _: &Path,
    _: &Path,
    _: &str,
    _: &Value,
    _: &Value,
    _: &AtomicBool,
    _: Arc<dyn Fn(Value) + Send + Sync>,
    _: &Path,
) -> Result<Value, String> {
    Err("客户端通用命令目前仅支持 Windows。".into())
}

fn resolve_pwsh() -> PathBuf {
    // 与锁定 DSH 的 Windows 执行器保持同一顺序：标准 7、PATH、系统 5.1。
    let mut candidates = vec![PathBuf::from(
        std::env::var_os("ProgramFiles").unwrap_or_else(|| "C:\\Program Files".into()),
    )
    .join("PowerShell/7/pwsh.exe")];
    if let Some(paths) = std::env::var_os("PATH") {
        candidates.extend(std::env::split_paths(&paths).map(|path| path.join("pwsh.exe")));
    }
    candidates.push(
        PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into()))
            .join("System32/WindowsPowerShell/v1.0/powershell.exe"),
    );
    candidates
        .into_iter()
        .find(|path| {
            fs::symlink_metadata(path)
                .is_ok_and(|info| info.is_file() || info.file_type().is_symlink())
        })
        .unwrap_or_else(|| "pwsh".into())
}

fn utf8_preview(bytes: &[u8], limit: usize) -> String {
    let mut end = bytes.len().min(limit);
    if end < bytes.len() {
        while end > 0 && bytes[end] & 0xc0 == 0x80 {
            end -= 1;
        }
    }
    String::from_utf8_lossy(&bytes[..end]).into_owned()
}

fn prune_temporary(root: &Path, active: &[String]) -> Result<(), String> {
    crate::device_files::reject_reparse_chain(root)?;
    for entry in fs::read_dir(root).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let name = entry.file_name().to_string_lossy().into_owned();
        if ![
            "parameters-",
            "command-",
            "search-",
            "result-",
            "voice-output-",
        ]
        .iter()
        .any(|prefix| name.starts_with(prefix))
            || active.iter().any(|id| name.contains(id))
        {
            continue;
        }
        let metadata = fs::symlink_metadata(entry.path()).map_err(|e| e.to_string())?;
        if !metadata.is_file() || crate::workspace::metadata_reparse(&metadata) {
            continue;
        }
        if metadata
            .modified()
            .ok()
            .and_then(|time| time.elapsed().ok())
            .is_some_and(|age| age >= std::time::Duration::from_secs(24 * 60 * 60))
        {
            fs::remove_file(entry.path()).map_err(|e| e.to_string())?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn execution_temporary_retention_preserves_pending_receipt_materials() {
        for collect in [false, true] {
            let root =
                std::env::temp_dir().join(format!("voice-retention-{}", uuid::Uuid::new_v4()));
            crate::execution_workspace::ensure(&root, "retention").unwrap();
            let workspace = crate::execution_workspace::snapshot(&root, "retention")
                .unwrap()
                .remove(0);
            let managed = Path::new(&workspace.temporary_path).join("result-expired.json");
            let unrelated = Path::new(&workspace.temporary_path).join("user-file.txt");
            for path in [&managed, &unrelated] {
                let file = fs::File::create(path).unwrap();
                file.set_modified(
                    std::time::SystemTime::now() - std::time::Duration::from_secs(25 * 3600),
                )
                .unwrap();
            }
            let manager = DeviceExecutionManager::default();
            manager
                .register_with_retention(vec![workspace], 1, 1, move || collect)
                .unwrap();
            let deadline = Instant::now() + std::time::Duration::from_secs(2);
            while manager.inner.lock().unwrap().cleanup_running {
                assert!(Instant::now() < deadline);
                std::thread::sleep(std::time::Duration::from_millis(2));
            }
            assert_eq!(managed.exists(), !collect);
            assert!(unrelated.exists());
            assert!(root
                .canonicalize()
                .unwrap()
                .starts_with(std::env::temp_dir().canonicalize().unwrap()));
            fs::remove_dir_all(root).unwrap();
        }
    }
    #[test]
    fn execution_files_search_and_physical_scope_are_isolated() {
        let root =
            std::env::temp_dir().join(format!("voice-execution-test-{}", uuid::Uuid::new_v4()));
        crate::execution_workspace::ensure(&root, "test").unwrap();
        let workspace = crate::execution_workspace::snapshot(&root, "test")
            .unwrap()
            .remove(0);
        let manager = DeviceExecutionManager::default();
        manager.register(vec![workspace.clone()], 1, 1).unwrap();
        let call = |tool: &str, args: Value, allow: bool| {
            manager.execute("execution.run", &json!({"workspace_id":workspace.workspace_id,
            "workspace_scope_id":workspace.scope_id,"job_id":uuid::Uuid::new_v4().to_string(),"tool":tool,"arguments":args,"allow_outside_write":allow}), 1, 1)
        };
        call(
            "write",
            json!({"file_path":"test.txt","content":"repeat repeat\nsecond"}),
            false,
        )
        .unwrap();
        assert!(call(
            "edit",
            json!({"file_path":"test.txt","old_string":"repeat","new_string":"done"}),
            false
        )
        .is_err());
        call("edit", json!({"file_path":"test.txt","old_string":"repeat","new_string":"done","replace_all":true}), false).unwrap();
        let read = call(
            "read",
            json!({"file_path":"test.txt","offset":2,"limit":1}),
            false,
        )
        .unwrap();
        assert_eq!(read["lines"][0]["text"], "second");
        assert!(call(
            "write",
            json!({"file_path":"../outside.txt","content":"blocked"}),
            false
        )
        .is_err());
        assert!(!root.join("data/outside.txt").exists());
        fs::write(Path::new(&workspace.path).join(".ignore"), "hidden.txt\n").unwrap();
        fs::write(Path::new(&workspace.path).join("hidden.txt"), "done").unwrap();
        let grep = call("grep", json!({"pattern":"done"}), false).unwrap();
        assert_eq!(grep["total"], 1);
        let glob = call("glob", json!({"pattern":"*.txt"}), false).unwrap();
        assert_eq!(glob["total"], 2);
        manager
            .execute(
                "execution.cancel",
                &json!({"job_id":"cancel-before-start"}),
                1,
                1,
            )
            .unwrap();
        assert!(manager.execute("execution.run", &json!({"workspace_id":workspace.workspace_id,"workspace_scope_id":workspace.scope_id,
            "job_id":"cancel-before-start","tool":"write","arguments":{"file_path":"cancelled.txt","content":"must not run"}}),1,1).is_err());
        assert!(!Path::new(&workspace.path).join("cancelled.txt").exists());
        let changed = manager.execute("execution.run", &json!({"workspace_id":workspace.workspace_id,"workspace_scope_id":"old-directory",
            "job_id":"replacement","tool":"write","arguments":{"file_path":"unsafe.txt","content":"no"}}), 1, 1).unwrap();
        assert_eq!(changed["executed"], false);
        assert!(!Path::new(&workspace.path).join("unsafe.txt").exists());
        assert!(manager
            .execute("execution.run", &json!({"job_id":"stale"}), 2, 1)
            .is_err());
        assert!(root
            .canonicalize()
            .unwrap()
            .starts_with(std::env::temp_dir().canonicalize().unwrap()));
        fs::remove_dir_all(root).unwrap();
    }
}

/// 正式客户端与无界面验收共同使用的执行／文件任务分发入口。
#[cfg(feature = "ssh-device")]
pub async fn execute_remote_task(
    executor: DeviceExecutionManager,
    client: Arc<crate::ssh_device::SshDeviceManager>,
    mut task: crate::ssh_device::RemoteDeviceTask,
) -> Result<crate::ssh_device::RemoteDeviceTaskResult, String> {
    if task.operation.starts_with("file.") {
        if let Some(guard) = task
            .arguments
            .as_object_mut()
            .and_then(|args| args.remove("_execution_context"))
        {
            if let Some(changed) = executor.scope_changed(
                text(&guard, "workspace_id")?,
                text(&guard, "scope_id")?,
                task.connection_generation,
                task.executor_generation,
            )? {
                return Ok(crate::ssh_device::RemoteDeviceTaskResult {
                    material: None,
                    succeeded: true,
                    result: changed,
                });
            }
        }
    }
    if task.operation.starts_with("execution.") {
        let (progress, mut events) = tokio::sync::mpsc::channel::<serde_json::Value>(32);
        let event_client = client.clone();
        let event_task = task.clone();
        // 有界实时预览走独立既有控制池槽位；不等待其排空后才结算真实终态。
        tokio::task::spawn(async move {
            while let Some(event) = events.recv().await {
                if event_client
                    .report_execution_event(&event_task, event)
                    .await
                    .is_err()
                {
                    break;
                }
            }
        });
        let outcome = tokio::task::spawn_blocking(move || {
            executor.execute_with_progress(
                &task.operation,
                &task.arguments,
                task.connection_generation,
                task.executor_generation,
                Arc::new(move |event| {
                    let _ = progress.try_send(event);
                }),
            )
        })
        .await
        .map_err(|error| error.to_string())?;
        return Ok(crate::ssh_device::RemoteDeviceTaskResult {
            material: None,
            succeeded: outcome.is_ok(),
            result: outcome.unwrap_or_else(|error| serde_json::json!({"error":error})),
        });
    }
    if task.operation.starts_with("file.") {
        if task.operation == "file.sftp.upload" || task.operation == "file.sftp.download" {
            let arguments = task
                .arguments
                .as_object()
                .ok_or("固定文件通道任务参数必须是对象。")?;
            let read_string = |key: &str| {
                arguments
                    .get(key)
                    .and_then(serde_json::Value::as_str)
                    .filter(|value| {
                        !value.is_empty()
                            && value.len() <= 4096
                            && !value.chars().any(char::is_control)
                    })
                    .ok_or_else(|| format!("固定文件通道任务的 {key} 字段无效。"))
            };
            let transfer_id = read_string("transfer_id")?;
            let parent_request_id = read_string("parent_request_id")?;
            let maximum_bytes = arguments
                .get("maximum_bytes")
                .and_then(serde_json::Value::as_u64)
                .filter(|value| (1..=4 * 1024 * 1024 * 1024).contains(value))
                .ok_or("固定文件通道任务大小上限无效。")?;
            if task.operation == "file.sftp.upload" {
                if arguments.len() != 4 || !arguments.contains_key("local_path") {
                    return Err("固定文件通道上传任务字段无效。".into());
                }
                let local_path = std::path::PathBuf::from(read_string("local_path")?);
                return client
                    .execute_file_upload_task(
                        &task,
                        &local_path,
                        transfer_id,
                        parent_request_id,
                        maximum_bytes,
                        std::time::Duration::from_secs(480),
                    )
                    .await;
            } else {
                if arguments.len() != 5
                    || !arguments.contains_key("local_path")
                    || !arguments.contains_key("sha256")
                {
                    return Err("固定文件通道下载任务字段无效。".into());
                }
                let local_path = std::path::PathBuf::from(read_string("local_path")?);
                let sha256 = read_string("sha256")?;
                return client
                    .execute_file_download_task(
                        &task,
                        &local_path,
                        transfer_id,
                        parent_request_id,
                        sha256,
                        maximum_bytes,
                        std::time::Duration::from_secs(480),
                    )
                    .await;
            }
        }
        let outcome = tokio::task::spawn_blocking(move || {
            crate::device_files::DeviceFileManager.execute(
                &task.operation,
                &task.arguments,
                task.connection_generation,
                task.executor_generation,
            )
        })
        .await
        .map_err(|error| error.to_string())?;
        return Ok(crate::ssh_device::RemoteDeviceTaskResult {
            material: None,
            succeeded: outcome.is_ok(),
            result: match outcome {
                Ok(value) => value,
                Err(error) => {
                    serde_json::json!({"error":error,"fields":{"error":"受限文件任务拒绝或失败原因"}})
                }
            },
        });
    }
    Err("任务不属于设备执行或文件工具。".into())
}
