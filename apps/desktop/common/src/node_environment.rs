//! Node environment（DSH 专用脚本环境）：系统复用、私有候选与一致的运行选择。
use crate::{
    dsh,
    resources::{check_cancel, load, Progress},
    workspace::{atomic_json, file_hash, safe_path},
    LaunchContext,
};
use serde_json::{json, Value};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::{atomic::AtomicBool, Arc},
};

pub const PRIVATE_ROOT: &str = "runtimes/node"; // PRIVATE_ROOT（固定私有运行目录）。
const NODE: &str = "node.exe"; // NODE（私有解释器入口）。
const NPM: &str = "node_modules/npm/bin/npm-cli.js"; // NPM（配套包管理器入口）。

fn lock(program: &Path) -> Result<Value, String> {
    let record = load(&program.join("config/dsh/node.lock.json"))?;
    if record["schema"] != 1 || record["platform"] != "win32" || record["arch"] != "x64" {
        return Err("私有 Node.js（脚本运行环境）目标锁无效。".into());
    }
    Ok(record)
}

/// inspect_private（私有环境检查）：普通启动只查必要入口大小；完整维护检查全部内容。
pub fn inspect_private(
    program: &Path,
    root: &Path,
    full: bool,
    cancel: &AtomicBool,
    progress: &mut Progress,
) -> Result<(), String> {
    crate::reject_reparse(root)?;
    let record = load(&safe_path(root, "runtime.json")?)?;
    let expected = lock(program)?;
    if record["schema"] != 1
        || record["kind"] != "node"
        || record["version"] != expected["version"]
        || record["archive_sha256"] != expected["artifact"]["sha256"]
    {
        return Err("私有 Node.js（脚本运行环境）安装记录需要修复或更新。".into());
    }
    let manifest = load(&safe_path(root, "manifest.json")?)?;
    if manifest["kind"] != "node" {
        return Err("私有 Node.js（脚本运行环境）文件清单无效。".into());
    }
    for relative in [NODE, NPM, "runtime.json"] {
        let entry = manifest["files"]
            .as_array()
            .and_then(|rows| rows.iter().find(|row| row["path"] == relative))
            .ok_or("私有 Node.js（脚本运行环境）清单缺少必要入口。")?;
        let path = safe_path(root, relative)?;
        if !path.is_file()
            || path.metadata().map_err(|e| e.to_string())?.len()
                != entry["size"].as_u64().unwrap_or(u64::MAX)
        {
            return Err("私有 Node.js（脚本运行环境）必要入口缺失或大小不符。".into());
        }
    }
    if full {
        crate::workspace::verify_tree_with_progress(root, "manifest.json", cancel, progress)?;
    }
    Ok(())
}

fn binding(node: &Path, private_manifest: Option<&Path>) -> Result<Value, String> {
    let private = private_manifest.is_some();
    Ok(
        json!({"schema":1,"source":if private{"workspace"}else{"system"},
        "path":if private{format!("{PRIVATE_ROOT}/{NODE}")}else{node.to_string_lossy().into_owned()},
        "manifest_sha256":private_manifest.map(file_hash).transpose()?,
        "fields":{"schema":"解释器选择记录格式","source":"系统复用或工作区私有环境","path":"系统绝对路径或工作区相对路径","manifest_sha256":"私有环境完整清单摘要；系统环境为空"}}),
    )
}

/// resolve（运行期定位）：已有选择不随系统 PATH（程序搜索路径）顺序变化而切换。
pub fn resolve(
    program: &Path,
    workspace: &Path,
    spec: &Value,
    require_npm: bool,
) -> Result<(PathBuf, Option<PathBuf>), String> {
    let metadata = safe_path(workspace, "runtimes/dsh/runtime.json")?;
    let selected = if metadata.is_file() {
        load(&metadata)?["node_environment"].clone()
    } else {
        Value::Null
    };
    if !selected.is_null() {
        if selected["schema"] != 1 {
            return Err("DSH（代理宿主）脚本环境选择记录无效。".into());
        }
        let path = match selected["source"].as_str() {
            Some("workspace") if selected["path"] == format!("{PRIVATE_ROOT}/{NODE}") => {
                let root = safe_path(workspace, PRIVATE_ROOT)?;
                inspect_private(
                    program,
                    &root,
                    false,
                    &AtomicBool::new(false),
                    &mut |_, _, _| {},
                )?;
                if selected["manifest_sha256"].as_str()
                    != Some(file_hash(&root.join("manifest.json"))?.as_str())
                {
                    return Err("DSH（代理宿主）私有脚本环境绑定不一致，请在组件列表修复。".into());
                }
                safe_path(&root, NODE)?
            }
            Some("system") => {
                let path =
                    PathBuf::from(selected["path"].as_str().ok_or("系统脚本环境路径缺失。")?);
                if !path.is_absolute() {
                    return Err("系统脚本环境必须登记绝对路径。".into());
                }
                path
            }
            _ => return Err("DSH（代理宿主）脚本环境选择记录无效。".into()),
        };
        return dsh::discover_candidates(spec, require_npm, vec![path]).map_err(|error| {
            format!("已选脚本环境不可用，请在 DSH（代理宿主）组件列表修复：{error}")
        });
    }
    // 旧安装不强制迁移；首次修复后才持久化选择。
    dsh::discover(spec, require_npm)
}

/// prepare（组件任务准备）：不改现用环境；私有候选随后与 DSH（代理宿主）一起事务启用。
pub fn prepare(
    context: &LaunchContext,
    candidate: &Path,
    spec: &Value,
    cancel: &Arc<AtomicBool>,
    progress: &mut Progress,
) -> Result<(PathBuf, PathBuf, Value), String> {
    prepare_with_candidates(
        context,
        candidate,
        spec,
        cancel,
        progress,
        dsh::node_candidates(),
    )
}

fn prepare_with_candidates(
    context: &LaunchContext,
    candidate: &Path,
    spec: &Value,
    cancel: &Arc<AtomicBool>,
    progress: &mut Progress,
    candidates: Vec<PathBuf>,
) -> Result<(PathBuf, PathBuf, Value), String> {
    check_cancel(cancel)?;
    progress("检测系统 Node.js（脚本运行环境）及 npm（包管理器）", 0, 0);
    let stage = candidate.with_extension("node");
    let system = candidates
        .into_iter()
        .filter(|p| {
            !p.starts_with(context.install.join("runtimes"))
                && !p.starts_with(context.install.join("tmp"))
        })
        .collect();
    if let Ok((node, Some(npm))) = dsh::discover_candidates(spec, true, system) {
        if stage.exists() {
            crate::workspace::remove_owned(&stage, &context.install)?;
        }
        progress("复用系统 Node.js（脚本运行环境）及 npm（包管理器）", 1, 1);
        let selected = binding(&node, None)?;
        return Ok((node, npm, selected));
    }
    let program = context.installed_program();
    let installed = safe_path(&context.install, PRIVATE_ROOT)?;
    if installed.exists()
        && !load(&program.join("release.json"))?["components"]
            .as_array()
            .is_some_and(|rows| {
                rows.iter()
                    .any(|row| row["kind"] == "node" && row["path"] == PRIVATE_ROOT)
            })
    {
        return Err("私有 Node.js（脚本运行环境）目录已存在但未登记，保留原内容；请先在组件列表检查或重置 DSH。".into());
    }
    if installed.is_dir() && inspect_private(&program, &installed, true, cancel, progress).is_ok() {
        if let Ok((node, Some(npm))) =
            dsh::discover_candidates(spec, true, vec![installed.join(NODE)])
        {
            if stage.exists() {
                crate::workspace::remove_owned(&stage, &context.install)?;
            }
            let selected = binding(&node, Some(&installed.join("manifest.json")))?;
            progress("复用已验证的私有 Node.js（脚本运行环境）", 1, 1);
            return Ok((node, npm, selected));
        }
    }
    check_cancel(cancel)?;
    if inspect_private(&program, &stage, true, cancel, progress).is_err() {
        check_cancel(cancel)?;
        let expected = lock(&program)?;
        let file: crate::download::DownloadFile =
            serde_json::from_value(expected["artifact"].clone()).map_err(|e| e.to_string())?;
        let cache = safe_path(&context.install, &format!("cache/node/{}", file.path))?;
        fs::create_dir_all(cache.parent().unwrap()).map_err(|e| e.to_string())?;
        progress(
            "下载 DSH 专用 Node.js（脚本运行环境，含包管理器）",
            0,
            file.size,
        );
        crate::download::download_with_progress(&file, &cache, cancel.clone(), progress, 0)?;
        check_cancel(cancel)?;
        let unpack = candidate.with_extension("node-unpack");
        if unpack.exists() {
            crate::workspace::remove_owned(&unpack, &context.install)?;
        }
        crate::resources::unpack_zip(&cache, &unpack, cancel, progress)?;
        let payload = safe_path(
            &unpack,
            expected["archive_root"]
                .as_str()
                .ok_or("脚本环境归档根目录缺失。")?,
        )?;
        dsh::discover_candidates(spec, true, vec![safe_path(&payload, NODE)?])?;
        atomic_json(
            &payload.join("runtime.json"),
            &json!({"schema":1,"kind":"node","version":expected["version"],"archive_sha256":expected["artifact"]["sha256"],
            "fields":{"schema":"私有环境登记格式","kind":"脚本环境类型","version":"实际安装版本","archive_sha256":"已校验官方完整归档摘要"}}),
        )?;
        let manifest = crate::resources::manifest(
            &payload,
            "node",
            expected["version"].as_str().ok_or("脚本环境版本缺失。")?,
        )?;
        atomic_json(&payload.join("manifest.json"), &manifest)?;
        if stage.exists() {
            crate::workspace::remove_owned(&stage, &context.install)?;
        }
        fs::rename(&payload, &stage).map_err(|e| e.to_string())?;
        crate::workspace::remove_owned(&unpack, &context.install)?;
    }
    check_cancel(cancel)?;
    let (node, npm) = dsh::discover_candidates(spec, true, vec![stage.join(NODE)])?;
    let selected = binding(&node, Some(&stage.join("manifest.json")))?;
    Ok((node, npm.ok_or("私有 npm（包管理器）缺失。")?, selected))
}

#[cfg(test)]
mod tests {
    use super::*;
    struct Fixture {
        context: LaunchContext,
        owner: PathBuf,
    }
    impl Fixture {
        fn new() -> Self {
            let owner = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../.local/tmp/tasks");
            fs::create_dir_all(&owner).unwrap();
            let owner = crate::canonical_path(&owner).unwrap();
            let root = owner.join(format!("node-environment-{}", crate::workspace::new_id()));
            crate::workspace::initialize(&root).unwrap();
            fs::create_dir_all(root.join("app/config/dsh")).unwrap();
            fs::create_dir_all(root.join("app/scripts")).unwrap();
            fs::write(root.join("app/config/default.yaml"), b"{}").unwrap();
            fs::write(root.join("app/scripts/backend-entry.py"), b"# fixture").unwrap();
            fs::write(
                root.join("app/config/dsh/node.lock.json"),
                include_bytes!("../../../../config/dsh/node.lock.json"),
            )
            .unwrap();
            fs::write(
                root.join("app/config/dsh/runtime.lock.json"),
                include_bytes!("../../../../config/dsh/runtime.lock.json"),
            )
            .unwrap();
            atomic_json(
                &root.join("app/release.json"),
                &json!({"build":"test","components":[]}),
            )
            .unwrap();
            Self {
                context: LaunchContext::portable(&root).unwrap(),
                owner,
            }
        }
        fn private(&self, root: &Path, content: &[u8]) {
            fs::create_dir_all(root.join("node_modules/npm/bin")).unwrap();
            fs::write(root.join(NODE), content).unwrap();
            fs::write(root.join(NPM), b"fixture").unwrap();
            let expected = lock(&self.context.program).unwrap();
            atomic_json(&root.join("runtime.json"), &json!({"schema":1,"kind":"node","version":expected["version"],"archive_sha256":expected["artifact"]["sha256"]})).unwrap();
            atomic_json(
                &root.join("manifest.json"),
                &crate::resources::manifest(root, "node", "fixture").unwrap(),
            )
            .unwrap();
        }
        fn candidate(&self) -> PathBuf {
            let stage = self.context.install.join("tmp/candidate-dsh");
            let node_stage = stage.with_extension("node");
            self.private(&node_stage, b"new");
            fs::create_dir_all(&stage).unwrap();
            let selected = binding(
                &node_stage.join(NODE),
                Some(&node_stage.join("manifest.json")),
            )
            .unwrap();
            atomic_json(
                &stage.join("runtime.json"),
                &json!({"source_kind":"fixture","node_environment":selected}),
            )
            .unwrap();
            atomic_json(
                &stage.join("manifest.json"),
                &crate::resources::manifest(&stage, "dsh", "fixture").unwrap(),
            )
            .unwrap();
            stage
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            crate::workspace::remove_owned(&self.context.install, &self.owner).unwrap();
        }
    }

    #[test]
    fn private_entries_are_lightweight_but_full_check_finds_same_size_damage() {
        let fixture = Fixture::new();
        let root = fixture.context.install.join(PRIVATE_ROOT);
        fixture.private(&root, b"old");
        let cancel = AtomicBool::new(false);
        fs::write(root.join(NODE), b"bad").unwrap();
        assert!(inspect_private(
            &fixture.context.program,
            &root,
            false,
            &cancel,
            &mut |_, _, _| {}
        )
        .is_ok());
        assert!(inspect_private(
            &fixture.context.program,
            &root,
            true,
            &cancel,
            &mut |_, _, _| {}
        )
        .is_err());
        fs::remove_file(root.join(NPM)).unwrap();
        assert!(inspect_private(
            &fixture.context.program,
            &root,
            false,
            &cancel,
            &mut |_, _, _| {}
        )
        .is_err());
    }

    #[test]
    fn node_and_dsh_rollback_together_and_keep_previous_registration() {
        let fixture = Fixture::new();
        let node = fixture.context.install.join(PRIVATE_ROOT);
        fixture.private(&node, b"old");
        let original = fs::read(fixture.context.program.join("release.json")).unwrap();
        let stage = fixture.candidate();
        let mut transaction =
            crate::resources::begin_activation(&fixture.context, &stage, "runtimes/dsh").unwrap();
        assert_eq!(fs::read(node.join(NODE)).unwrap(), b"new");
        crate::resources::rollback_activation(&fixture.context, &mut transaction).unwrap();
        assert_eq!(fs::read(node.join(NODE)).unwrap(), b"old");
        assert_eq!(
            fs::read(fixture.context.program.join("release.json")).unwrap(),
            original
        );
        assert!(!fixture.context.install.join("runtimes/dsh").exists());
    }

    #[test]
    fn interrupted_first_install_removes_both_new_directories() {
        let fixture = Fixture::new();
        let stage = fixture.candidate();
        let _transaction =
            crate::resources::begin_activation(&fixture.context, &stage, "runtimes/dsh").unwrap();
        crate::resources::recover(&fixture.context).unwrap();
        assert!(!fixture.context.install.join(PRIVATE_ROOT).exists());
        assert!(!fixture.context.install.join("runtimes/dsh").exists());
    }

    #[test]
    fn committed_private_runtime_is_registered_and_preserved() {
        let fixture = Fixture::new();
        let stage = fixture.candidate();
        crate::resources::activate(&fixture.context, &stage, "runtimes/dsh").unwrap();
        let release = load(&fixture.context.program.join("release.json")).unwrap();
        assert!(release["components"]
            .as_array()
            .unwrap()
            .iter()
            .any(|row| row["kind"] == "node" && row["path"] == PRIVATE_ROOT));
        assert!(!fixture
            .context
            .install
            .join("tmp/native-install.json")
            .exists());
        assert!(fixture.context.install.join(PRIVATE_ROOT).is_dir());
    }

    #[test]
    fn mismatched_node_candidate_never_changes_current_runtime() {
        let fixture = Fixture::new();
        let stage = fixture.candidate();
        let path = stage.join("runtime.json");
        let mut metadata = load(&path).unwrap();
        metadata["node_environment"]["manifest_sha256"] = json!("wrong");
        atomic_json(&path, &metadata).unwrap();
        assert!(
            crate::resources::begin_activation(&fixture.context, &stage, "runtimes/dsh").is_err()
        );
        assert!(!fixture.context.install.join(PRIVATE_ROOT).exists());
    }

    #[test]
    fn cancelled_configuration_creates_no_download_or_runtime() {
        let fixture = Fixture::new();
        let spec = dsh::target(&fixture.context.program).unwrap();
        let result = prepare_with_candidates(
            &fixture.context,
            &fixture.context.install.join("tmp/candidate"),
            &spec,
            &Arc::new(AtomicBool::new(true)),
            &mut |_, _, _| {},
            vec![],
        );
        assert!(result.unwrap_err().contains("取消"));
        assert!(!fixture.context.install.join("cache/node").exists());
    }

    #[test]
    fn switching_to_system_retires_registered_private_node_transactionally() {
        let fixture = Fixture::new();
        let node = fixture.context.install.join(PRIVATE_ROOT);
        fixture.private(&node, b"old");
        crate::resources::bind_component(&fixture.context, "node", PRIVATE_ROOT, &node).unwrap();
        let stage = fixture.candidate();
        crate::workspace::remove_owned(&stage.with_extension("node"), &fixture.context.install)
            .unwrap();
        atomic_json(&stage.join("runtime.json"),&json!({"source_kind":"fixture","node_environment":{"schema":1,"source":"system","path":"C:/system/node.exe"}})).unwrap();
        let mut transaction =
            crate::resources::begin_activation(&fixture.context, &stage, "runtimes/dsh").unwrap();
        assert!(!node.exists());
        crate::resources::rollback_activation(&fixture.context, &mut transaction).unwrap();
        assert_eq!(fs::read(node.join(NODE)).unwrap(), b"old");
        let stage = fixture.candidate();
        crate::workspace::remove_owned(&stage.with_extension("node"), &fixture.context.install)
            .unwrap();
        atomic_json(&stage.join("runtime.json"),&json!({"source_kind":"fixture","node_environment":{"schema":1,"source":"system","path":"C:/system/node.exe"}})).unwrap();
        crate::resources::activate(&fixture.context, &stage, "runtimes/dsh").unwrap();
        assert!(!node.exists());
        assert!(
            !load(&fixture.context.program.join("release.json")).unwrap()["components"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["kind"] == "node")
        );
    }

    #[test]
    fn unregistered_private_directory_is_preserved_during_configuration() {
        let fixture = Fixture::new();
        let node = fixture.context.install.join(PRIVATE_ROOT);
        fs::create_dir_all(&node).unwrap();
        fs::write(node.join("keep.txt"), b"user").unwrap();
        let result = prepare_with_candidates(
            &fixture.context,
            &fixture.context.install.join("tmp/candidate"),
            &dsh::target(&fixture.context.program).unwrap(),
            &Arc::new(AtomicBool::new(false)),
            &mut |_, _, _| {},
            vec![],
        );
        assert!(result.unwrap_err().contains("未登记"));
        assert_eq!(fs::read(node.join("keep.txt")).unwrap(), b"user");
    }

    #[test]
    fn malformed_retirement_record_does_not_remove_existing_node() {
        let fixture = Fixture::new();
        let node = fixture.context.install.join(PRIVATE_ROOT);
        fixture.private(&node, b"old");
        atomic_json(&fixture.context.install.join("tmp/native-install.json"),&json!({"target":"runtimes/dsh","state":"swapped","original":false,"companions":[{"path":PRIVATE_ROOT,"copied":false,"original":false,"replacement":false}]})).unwrap();
        assert!(crate::resources::recover(&fixture.context).is_err());
        assert_eq!(fs::read(node.join(NODE)).unwrap(), b"old");
    }

    #[test]
    fn system_reconfiguration_clears_registration_after_interrupted_integrity_cleanup() {
        let fixture = Fixture::new();
        atomic_json(
            &fixture.context.program.join("release.json"),
            &json!({"components":[{"kind":"node","path":PRIVATE_ROOT,"manifest_sha256":"stale"}]}),
        )
        .unwrap();
        let stage = fixture.candidate();
        crate::workspace::remove_owned(&stage.with_extension("node"), &fixture.context.install)
            .unwrap();
        atomic_json(&stage.join("runtime.json"),&json!({"source_kind":"fixture","node_environment":{"schema":1,"source":"system","path":"C:/system/node.exe"}})).unwrap();
        crate::resources::activate(&fixture.context, &stage, "runtimes/dsh").unwrap();
        assert!(
            !load(&fixture.context.program.join("release.json")).unwrap()["components"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["kind"] == "node")
        );
    }

    #[test]
    fn source_debug_registers_node_in_installed_program_only() {
        let fixture = Fixture::new();
        let node = fixture.context.install.join(PRIVATE_ROOT);
        fixture.private(&node, b"old");
        let mut debug = fixture.context.clone();
        debug.program = fixture.context.install.join("source");
        fs::create_dir_all(&debug.program).unwrap();
        fs::write(debug.program.join("release.json"), b"user source").unwrap();
        crate::resources::bind_component(&debug, "node", PRIVATE_ROOT, &node).unwrap();
        assert_eq!(
            fs::read(debug.program.join("release.json")).unwrap(),
            b"user source"
        );
        assert!(
            load(&fixture.context.program.join("release.json")).unwrap()["components"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["kind"] == "node")
        );
    }

    #[test]
    #[ignore = "联网隔离验证：下载官方固定压缩包，只在受管测试目录验证，不安装现用组件"]
    fn official_bootstrap_without_system_node_and_offline_candidate_reuse() {
        let fixture = Fixture::new();
        let spec = dsh::target(&fixture.context.program).unwrap();
        let candidate = fixture.context.install.join("tmp/candidate");
        let cancel = Arc::new(AtomicBool::new(false));
        let mut sources = vec![];
        let (node, npm, selected) = prepare_with_candidates(
            &fixture.context,
            &candidate,
            &spec,
            &cancel,
            &mut |phase, _, _| {
                if phase.starts_with("下载来源：") {
                    sources.push(phase.to_string());
                }
            },
            vec![],
        )
        .unwrap();
        assert!(node.is_file() && npm.is_file());
        assert_eq!(selected["source"], "workspace");
        assert_eq!(
            sources.first().map(String::as_str),
            Some("下载来源：npmmirror.com")
        );
        let archive = fixture
            .context
            .install
            .join("cache/node/node-v24.22.3-win-x64.zip");
        fs::remove_file(archive).unwrap();
        assert_eq!(
            prepare_with_candidates(
                &fixture.context,
                &candidate,
                &spec,
                &cancel,
                &mut |_, _, _| {},
                vec![]
            )
            .unwrap()
            .2,
            selected
        );
        assert!(!fixture.context.install.join(PRIVATE_ROOT).exists());
    }
}
