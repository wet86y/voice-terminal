//! Execution workspaces（设备执行工作区）：独立于 DSH 安装的稳定目录登记。
use serde::{Deserialize, Serialize};
use std::{fs, path::Path};

const REGISTRY: &str = "data/state/execution-workspaces.json";
const DEFAULT_PATH: &str = "data/workspace";

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RegisteredWorkspace {
    pub workspace_id: String,
    pub relative_path: String,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Registry {
    schema_version: u32,
    installation_workspace_id: String,
    workspaces: Vec<RegisteredWorkspace>,
}

/// 连接时交付的物理路径快照；不能在服务端按本机路径解释。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionWorkspace {
    pub workspace_id: String,
    pub path: String,
    pub default: bool,
    pub scope_id: String,
    pub temporary_path: String,
}

fn read(root: &Path, installation_id: &str) -> Result<Registry, String> {
    let path = crate::workspace::safe_path(root, REGISTRY)?;
    let registry: Registry = serde_json::from_slice(&fs::read(path).map_err(|e| e.to_string())?)
        .map_err(|e| format!("执行工作区登记损坏，已保留原件：{e}"))?;
    if registry.schema_version != 1
        || registry.installation_workspace_id != installation_id
        || registry.workspaces.len() != 1
        || registry.workspaces[0].workspace_id != format!("{installation_id}-default")
        || registry.workspaces[0].relative_path != DEFAULT_PATH
    {
        return Err("执行工作区登记版本或安装身份不匹配，已保留原件。".into());
    }
    Ok(registry)
}

/// 安装及兼容初始化复用；不清理文件，不依赖 DSH 或解释器。
pub fn ensure(root: &Path, installation_id: &str) -> Result<(), String> {
    let path = crate::workspace::safe_path(root, REGISTRY)?;
    let registry = if path.exists() {
        read(root, installation_id)?
    } else {
        Registry {
            schema_version: 1,
            installation_workspace_id: installation_id.into(),
            workspaces: vec![RegisteredWorkspace {
                workspace_id: format!("{installation_id}-default"),
                relative_path: DEFAULT_PATH.into(),
            }],
        }
    };
    let directory = crate::workspace::safe_path(root, DEFAULT_PATH)?;
    crate::device_files::reject_reparse_chain(&directory)?;
    fs::create_dir_all(&directory).map_err(|e| e.to_string())?;
    fs::create_dir_all(crate::workspace::safe_path(root, "tmp/execution")?)
        .map_err(|e| e.to_string())?;
    if !path.exists() {
        let value = serde_json::to_value(registry).map_err(|e| e.to_string())?;
        crate::workspace::atomic_json(&path, &value)?;
    }
    Ok(())
}

/// 仅在连接准备时读取；日常工具执行复用已发布快照。
pub fn snapshot(root: &Path, installation_id: &str) -> Result<Vec<ExecutionWorkspace>, String> {
    let registry = read(root, installation_id)?;
    registry
        .workspaces
        .iter()
        .map(|entry| {
            let path = crate::workspace::safe_path(root, &entry.relative_path)?;
            crate::device_files::reject_reparse_chain(&path)?;
            let path = crate::canonical_path(&path)?;
            if !path.is_dir() {
                return Err("执行工作区不是目录。".into());
            }
            Ok(ExecutionWorkspace {
                workspace_id: entry.workspace_id.clone(),
                scope_id: physical_identity(&path)?,
                path: path.to_str().ok_or("执行工作区路径不能表示。")?.into(),
                default: true,
                temporary_path: crate::canonical_path(&root.join("tmp/execution"))?
                    .to_string_lossy()
                    .into_owned(),
            })
        })
        .collect()
}

pub fn physical_identity(path: &Path) -> Result<String, String> {
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        let file = fs::OpenOptions::new()
            .access_mode(0)
            .custom_flags(windows_sys::Win32::Storage::FileSystem::FILE_FLAG_BACKUP_SEMANTICS)
            .open(path)
            .map_err(|e| e.to_string())?;
        file_identity(&file)
    }
    #[cfg(unix)]
    {
        file_identity(&fs::File::open(path).map_err(|e| e.to_string())?)
    }
}

pub fn file_identity(file: &fs::File) -> Result<String, String> {
    #[cfg(windows)]
    {
        use std::{mem::zeroed, os::windows::io::AsRawHandle};
        use windows_sys::Win32::Storage::FileSystem::{
            GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION,
        };
        let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { zeroed() };
        if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0 {
            return Err(std::io::Error::last_os_error().to_string());
        }
        Ok(format!(
            "{:x}:{:x}:{:x}",
            info.dwVolumeSerialNumber, info.nFileIndexHigh, info.nFileIndexLow
        ))
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let info = file.metadata().map_err(|e| e.to_string())?;
        Ok(format!("{}:{}", info.dev(), info.ino()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn execution_workspace_preserves_files_identity_and_unknown_records() {
        let root = std::env::temp_dir().join(format!(
            "voice-execution-workspace-{}",
            uuid::Uuid::new_v4()
        ));
        fs::create_dir_all(root.join("data/state")).unwrap();
        ensure(&root, "installation").unwrap();
        fs::write(root.join(DEFAULT_PATH).join("keep.txt"), "user data").unwrap();
        ensure(&root, "installation").unwrap();
        assert_eq!(
            snapshot(&root, "installation").unwrap()[0].workspace_id,
            "installation-default"
        );
        assert_eq!(
            fs::read_to_string(root.join(DEFAULT_PATH).join("keep.txt")).unwrap(),
            "user data"
        );
        let original = fs::read(root.join(REGISTRY)).unwrap();
        assert!(ensure(&root, "another-installation").is_err());
        assert_eq!(fs::read(root.join(REGISTRY)).unwrap(), original);
        assert!(root
            .canonicalize()
            .unwrap()
            .starts_with(std::env::temp_dir().canonicalize().unwrap()));
        fs::remove_dir_all(root).unwrap();
    }
}
