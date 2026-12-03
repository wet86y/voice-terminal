//! Device receipts（设备回执）：保留普通任务与媒体控制各自的原身份，不重新执行副作用。

use crate::{
    device_protocol::{MAX_CONTROL_BYTES, MEDIA_PROTOCOL_VERSION},
    ssh_device::{RemoteDeviceTask, RemoteDeviceTaskResult},
    workspace,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{collections::VecDeque, fs, io::Read, path::PathBuf, sync::Mutex};

const RECEIPT_SCHEMA_VERSION: u32 = 1; // RECEIPT_SCHEMA_VERSION（设备任务回执日志格式版本）。
const MAX_PENDING_RECEIPTS: usize = 64; // MAX_PENDING_RECEIPTS（最多保留的未确认回执数）。
const MAX_RESULT_BYTES: usize = 256 * 1024; // MAX_RESULT_BYTES（单项任务结果上限，字节）。
const MAX_RECEIPT_FILE_BYTES: u64 = 17 * 1024 * 1024; // MAX_RECEIPT_FILE_BYTES（日志上限，含字段开销）。

/// PendingDeviceReceipt（待确认设备回执）：不保存任务参数，只留原任务身份与执行结果。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PendingDeviceReceipt {
    pub device_id: String,          // device_id（原执行设备编号）。
    pub task_id: String,            // task_id（原请求及持久任务编号）。
    pub core_session_id: String,    // core_session_id（原权威核心运行编号）。
    pub connection_generation: u64, // connection_generation（原连接代次）。
    pub executor_generation: u64,   // executor_generation（原执行器代次）。
    pub sequence: u64,              // sequence（原连接内任务序号）。
    pub succeeded: bool,            // succeeded（设备是否明确报告成功）。
    pub result: Value,              // result（原任务的有界 JSON 结果）。
}

/// PendingMediaResult（待确认媒体终态）：直接保存媒体信封，不借用通用任务身份。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
struct PendingMediaResult {
    #[serde(rename = "type")]
    result_type: String,
    protocol_version: u32,
    command_id: String,
    device_id: String,
    core_session_id: String,
    connection_generation: u64,
    executor_generation: u64,
    interaction_generation: u64,
    stream_id: String,
    operation: String,
    playback_key: String,
    outcome: String,
    // 快照及操作专用事实由媒体接收边界解释；日志只保留，不再次判断终态语义。
    #[serde(flatten)]
    details: serde_json::Map<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct ReceiptFile {
    schema_version: u32, // schema_version（此日志自己的格式版本，不属于产品设置）。
    receipts: Vec<PendingDeviceReceipt>, // receipts（尚未收到核心结算确认的原任务回执）。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    media_results: Vec<PendingMediaResult>, // media_results（独立的媒体终态；兼容既有 v1 文件）。
}

impl ReceiptFile {
    fn pending_count(&self) -> usize {
        self.receipts.len() + self.media_results.len()
    }
}

/// DeviceTaskReceiptJournal（设备任务回执日志）：原子保存并只删除已确认的回执。
pub struct DeviceTaskReceiptJournal {
    data_root: PathBuf, // data_root（工作区数据根目录；不直接接受任意状态文件路径）。
    io_lock: Mutex<JournalIoState>, // io_lock（同一客户端共用句柄，串行原子落盘及确认）。
}

#[derive(Default)]
struct JournalIoState {
    // ACK 可先于后台落盘；复用同一短锁保留最近 64 项，禁止迟到落盘复活已结算命令。
    // 此表只解决进程内任务先后，不宣称覆盖未落盘即崩溃的结果。
    settled_media_commands: VecDeque<String>,
}

impl DeviceTaskReceiptJournal {
    /// new（创建日志句柄）：不创建目录、不读取或修改任何文件。
    pub fn new(data_root: PathBuf) -> Self {
        Self {
            data_root,
            io_lock: Mutex::new(JournalIoState::default()),
        }
    }

    /// ensure_room（检查是否可安全领取下一项任务）：满额时在新副作用前停止派发。
    pub fn ensure_room(&self) -> Result<(), String> {
        let _guard = self.io_lock.lock().map_err(|_| "设备回执日志锁不可用。")?;
        let state = self.load_unlocked()?;
        if state.pending_count() >= MAX_PENDING_RECEIPTS {
            return Err("未确认设备回执已达到本地上限；先恢复原任务回执后再领取新任务。".into());
        }
        Ok(())
    }

    /// pending_for_device（读取待结算回执）：只返回指定设备的原任务，不创建重派请求。
    pub fn pending_for_device(&self, device_id: &str) -> Result<Vec<PendingDeviceReceipt>, String> {
        if !valid_identifier(device_id) {
            return Err("待查询设备编号无效。".into());
        }
        let _guard = self.io_lock.lock().map_err(|_| "设备回执日志锁不可用。")?;
        Ok(self
            .load_unlocked()?
            .receipts
            .into_iter()
            .filter(|receipt| receipt.device_id == device_id)
            .collect())
    }

    /// record（持久化设备结果）：先落盘再向核心提交，不能因断线丢失已执行结果。
    pub fn record(
        &self,
        task: &RemoteDeviceTask,
        outcome: &RemoteDeviceTaskResult,
    ) -> Result<PendingDeviceReceipt, String> {
        if task.request_id != task.task_id {
            return Err("设备任务请求编号与持久任务编号不一致；结果必须保留为未知。".into());
        }
        let receipt = PendingDeviceReceipt {
            device_id: task.device_id.clone(),
            task_id: task.task_id.clone(),
            core_session_id: task.core_session_id.clone(),
            connection_generation: task.connection_generation,
            executor_generation: task.executor_generation,
            sequence: task.sequence,
            succeeded: outcome.succeeded,
            result: outcome.result.clone(),
        };
        validate_receipt(&receipt)?;
        let encoded_result =
            serde_json::to_vec(&receipt.result).map_err(|_| "设备回执结果无法编码。")?;
        if encoded_result.len() > MAX_RESULT_BYTES {
            return Err("设备回执结果超过 256 KiB 上限，原任务仍须标记为未知。".into());
        }
        let _guard = self.io_lock.lock().map_err(|_| "设备回执日志锁不可用。")?;
        let mut state = self.load_unlocked()?;
        if let Some(previous) = state
            .receipts
            .iter()
            .find(|item| item.device_id == receipt.device_id && item.task_id == receipt.task_id)
        {
            return if previous == &receipt {
                Ok(receipt)
            } else {
                Err("原任务编号已有不同的未确认设备回执。".into())
            };
        }
        if state.pending_count() >= MAX_PENDING_RECEIPTS {
            return Err("未确认设备回执已达到本地上限；保留原结果且不覆盖旧回执。".into());
        }
        state.receipts.push(receipt.clone());
        self.save_unlocked(&state)?;
        Ok(receipt)
    }

    /// record_media_result（后台保存媒体终态）：调用者先执行和发送，不等待此 I/O。
    pub fn record_media_result(&self, result: &Value) -> Result<(), String> {
        // 只在入库边界约束有界身份；媒体动作和真实快照不经通用任务流程。
        let receipt: PendingMediaResult =
            serde_json::from_value(result.clone()).map_err(|_| "媒体终态回执信封格式无效。")?;
        validate_media_result(&receipt)?;
        let guard = self.io_lock.lock().map_err(|_| "设备回执日志锁不可用。")?;
        if guard.settled_media_commands.contains(&receipt.command_id) {
            return Ok(());
        }
        let mut state = self.load_unlocked()?;
        if let Some(previous) = state
            .media_results
            .iter()
            .find(|item| item.command_id == receipt.command_id)
        {
            return if previous == &receipt {
                Ok(())
            } else {
                Err("原媒体命令编号已有不同的未确认终态回执。".into())
            };
        }
        if state.pending_count() >= MAX_PENDING_RECEIPTS {
            return Err("未确认设备回执已达到本地上限；不覆盖旧回执。".into());
        }
        state.media_results.push(receipt);
        self.save_unlocked(&state)
    }

    /// pending_media_results_for_device（重交原媒体终态）：不得据此再次执行动作。
    pub fn pending_media_results_for_device(&self, device_id: &str) -> Result<Vec<Value>, String> {
        if !valid_identifier(device_id) {
            return Err("待查询设备编号无效。".into());
        }
        let _guard = self.io_lock.lock().map_err(|_| "设备回执日志锁不可用。")?;
        self.load_unlocked()?
            .media_results
            .into_iter()
            .filter(|receipt| receipt.device_id == device_id)
            .map(|receipt| {
                serde_json::to_value(receipt).map_err(|_| "媒体终态回执无法编码。".into())
            })
            .collect()
    }

    /// acknowledge_media_result（随既有媒体状态确认后清理）：重复确认幂等，不产生请求。
    pub fn acknowledge_media_result(&self, command_id: &str) -> Result<(), String> {
        if !valid_identifier(command_id) {
            return Err("媒体回执清除目标无效。".into());
        }
        let mut guard = self.io_lock.lock().map_err(|_| "设备回执日志锁不可用。")?;
        guard
            .settled_media_commands
            .retain(|settled| settled != command_id);
        guard
            .settled_media_commands
            .push_back(command_id.to_string());
        if guard.settled_media_commands.len() > MAX_PENDING_RECEIPTS {
            guard.settled_media_commands.pop_front();
        }
        let mut state = self.load_unlocked()?;
        let old_len = state.media_results.len();
        state
            .media_results
            .retain(|receipt| receipt.command_id != command_id);
        if old_len != state.media_results.len() {
            self.save_unlocked(&state)?;
        }
        Ok(())
    }

    /// remove（确认后清除）：只移除设备和任务编号均匹配的原回执。
    pub fn remove(&self, device_id: &str, task_id: &str) -> Result<bool, String> {
        if !valid_identifier(device_id) || !valid_identifier(task_id) {
            return Err("设备回执清除目标无效。".into());
        }
        let _guard = self.io_lock.lock().map_err(|_| "设备回执日志锁不可用。")?;
        let mut state = self.load_unlocked()?;
        let old_len = state.receipts.len();
        state
            .receipts
            .retain(|receipt| !(receipt.device_id == device_id && receipt.task_id == task_id));
        if state.receipts.len() == old_len {
            return Ok(false);
        }
        self.save_unlocked(&state)?;
        Ok(true)
    }

    fn path(&self) -> Result<PathBuf, String> {
        workspace::safe_path(&self.data_root, "state/device-task-receipts.json")
    }

    fn load_unlocked(&self) -> Result<ReceiptFile, String> {
        let path = self.path()?;
        let metadata = match fs::symlink_metadata(&path) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                return Ok(ReceiptFile {
                    schema_version: RECEIPT_SCHEMA_VERSION,
                    receipts: Vec::new(),
                    media_results: Vec::new(),
                })
            }
            Err(error) => return Err(format!("无法读取设备回执日志：{error}")),
        };
        if workspace::metadata_reparse(&metadata)
            || !metadata.is_file()
            || metadata.len() > MAX_RECEIPT_FILE_BYTES
        {
            return Err("设备回执日志类型、链接或大小无效；原件保留且任务领取已停止。".into());
        }
        let mut bytes = Vec::with_capacity(metadata.len() as usize);
        fs::File::open(&path)
            .map_err(|error| format!("无法打开设备回执日志：{error}"))?
            .take(MAX_RECEIPT_FILE_BYTES + 1)
            .read_to_end(&mut bytes)
            .map_err(|error| format!("无法读取设备回执日志：{error}"))?;
        if bytes.len() as u64 > MAX_RECEIPT_FILE_BYTES {
            return Err("设备回执日志读取时超过大小上限；原件保留。".into());
        }
        let state: ReceiptFile = serde_json::from_slice(&bytes).map_err(|_| {
            "设备回执日志格式损坏或版本不受支持；原件保留且任务领取已停止。".to_string()
        })?;
        if state.schema_version != RECEIPT_SCHEMA_VERSION
            || state.pending_count() > MAX_PENDING_RECEIPTS
        {
            return Err("设备回执日志版本或条目数量无效；原件保留且任务领取已停止。".into());
        }
        for (index, receipt) in state.receipts.iter().enumerate() {
            validate_receipt(receipt)?;
            if state.receipts[..index].iter().any(|previous| {
                previous.device_id == receipt.device_id && previous.task_id == receipt.task_id
            }) {
                return Err("设备回执日志包含重复原任务编号；原件保留。".into());
            }
            if serde_json::to_vec(&receipt.result)
                .map_or(true, |value| value.len() > MAX_RESULT_BYTES)
            {
                return Err("设备回执日志包含超限结果；原件保留。".into());
            }
        }
        for (index, receipt) in state.media_results.iter().enumerate() {
            validate_media_result(receipt)?;
            if state.media_results[..index]
                .iter()
                .any(|previous| previous.command_id == receipt.command_id)
            {
                return Err("设备回执日志包含重复媒体命令编号；原件保留。".into());
            }
        }
        Ok(state)
    }

    fn save_unlocked(&self, state: &ReceiptFile) -> Result<(), String> {
        let path = self.path()?;
        let bytes = serde_json::to_vec(state).map_err(|_| "设备回执日志编码失败。")?;
        if bytes.len() as u64 > MAX_RECEIPT_FILE_BYTES {
            return Err("设备回执日志超过文件大小上限；原回执保持未确认。".into());
        }
        workspace::atomic_bytes(&path, &bytes)
            .map_err(|error| format!("原子保存设备回执日志失败：{error}"))
    }
}

fn valid_identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value.trim() == value
        && !value.chars().any(char::is_control)
}

fn validate_receipt(receipt: &PendingDeviceReceipt) -> Result<(), String> {
    if !valid_identifier(&receipt.device_id)
        || receipt.device_id == "local"
        || !valid_identifier(&receipt.task_id)
        || !valid_identifier(&receipt.core_session_id)
        || receipt.connection_generation == 0
        || receipt.executor_generation == 0
        || receipt.sequence == 0
    {
        return Err("设备回执身份或代次无效。".into());
    }
    Ok(())
}

fn validate_media_result(receipt: &PendingMediaResult) -> Result<(), String> {
    if receipt.result_type != "media.playback.result"
        // Durable v6 facts predate the v7 uplink-only zero-source extension.
        // Preserve them verbatim; this never admits a legacy command or frame.
        || !matches!(receipt.protocol_version, 6 | MEDIA_PROTOCOL_VERSION)
        || !valid_identifier(&receipt.command_id)
        || !valid_identifier(&receipt.device_id)
        || receipt.device_id == "local"
        || !valid_identifier(&receipt.core_session_id)
        || !valid_identifier(&receipt.stream_id)
        || !valid_identifier(&receipt.playback_key)
        || receipt.connection_generation == 0
        || receipt.executor_generation == 0
        || receipt.interaction_generation == 0
        || !matches!(
            receipt.operation.as_str(),
            "stop" | "pause" | "resume" | "replace"
        )
        || !matches!(
            receipt.outcome.as_str(),
            "applied" | "rejected" | "unknown" | "superseded"
        )
    {
        return Err("媒体终态回执身份、代次或类型无效。".into());
    }
    if serde_json::to_vec(receipt).map_or(true, |bytes| bytes.len() > MAX_CONTROL_BYTES) {
        return Err("媒体终态回执超过控制信封大小上限。".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ssh_device::RemoteDeviceTask;

    fn task(id: &str) -> RemoteDeviceTask {
        RemoteDeviceTask {
            request_id: id.into(),
            device_id: "device-a".into(),
            core_session_id: "core-old".into(),
            task_id: id.into(),
            connection_generation: 7,
            executor_generation: 3,
            sequence: 11,
            operation: "notify".into(),
            arguments: serde_json::json!({"title":"Receipt fixture","body":"original task result"}),
        }
    }

    fn root() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../../.local/tmp")
            .join(format!("device-receipts-{}", workspace::new_id()))
    }

    fn media_result(id: &str) -> Value {
        serde_json::json!({
            "type":"media.playback.result", "protocol_version":MEDIA_PROTOCOL_VERSION,
            "command_id":id, "device_id":"device-a", "core_session_id":"core-old",
            "connection_generation":7, "executor_generation":3, "interaction_generation":5,
            "stream_id":"stream-original", "operation":"stop", "playback_key":"speech-a",
            "outcome":"applied", "snapshot":{"playback_key":"speech-a", "played_samples":44583}
        })
    }

    #[test]
    fn media_result_preserves_original_identity_until_acknowledged_after_reopen() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let result = media_result("command-a");
        journal.record_media_result(&result).unwrap();
        let bytes = fs::read(journal.path().unwrap()).unwrap();
        let stored: ReceiptFile = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(bytes, serde_json::to_vec(&stored).unwrap());
        let reopened = DeviceTaskReceiptJournal::new(root.clone());
        assert_eq!(
            reopened
                .pending_media_results_for_device("device-a")
                .unwrap(),
            vec![result]
        );
        assert!(reopened
            .pending_media_results_for_device("device-b")
            .unwrap()
            .is_empty());
        assert!(reopened.pending_for_device("device-a").unwrap().is_empty());
        reopened
            .acknowledge_media_result("unrelated-command")
            .unwrap();
        assert_eq!(
            reopened
                .pending_media_results_for_device("device-a")
                .unwrap()
                .len(),
            1
        );
        reopened.acknowledge_media_result("command-a").unwrap();
        reopened.acknowledge_media_result("command-a").unwrap();
        assert!(DeviceTaskReceiptJournal::new(root.clone())
            .pending_media_results_for_device("device-a")
            .unwrap()
            .is_empty());
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn schema_one_media_six_fact_does_not_block_tasks_or_change_on_read() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let ordinary = journal.record(&task("task-a"), &RemoteDeviceTaskResult { material: None,
            succeeded: true, result: serde_json::json!({"ok": true}),
        }).unwrap();
        let mut old = media_result("old-six-command");
        old["protocol_version"] = 6.into();
        let value = serde_json::json!({"schema_version": 1, "receipts": [ordinary.clone()], "media_results": [old.clone()]});
        let original_bytes = serde_json::to_vec_pretty(&value).unwrap();
        fs::write(journal.path().unwrap(), &original_bytes).unwrap();
        let reopened = DeviceTaskReceiptJournal::new(root.clone());
        assert!(reopened.ensure_room().is_ok());
        assert_eq!(reopened.pending_for_device("device-a").unwrap(), vec![ordinary.clone()]);
        assert_eq!(reopened.pending_media_results_for_device("device-a").unwrap(), vec![old.clone()]);
        assert_eq!(fs::read(reopened.path().unwrap()).unwrap(), original_bytes);
        reopened.acknowledge_media_result("unrelated-command").unwrap();
        assert_eq!(fs::read(reopened.path().unwrap()).unwrap(), original_bytes);
        reopened.acknowledge_media_result("old-six-command").unwrap();
        let acknowledged_bytes = fs::read(reopened.path().unwrap()).unwrap();
        reopened.acknowledge_media_result("old-six-command").unwrap();
        reopened.record_media_result(&old).unwrap();
        assert_eq!(fs::read(reopened.path().unwrap()).unwrap(), acknowledged_bytes);
        assert!(reopened.pending_media_results_for_device("device-a").unwrap().is_empty());
        assert_eq!(reopened.pending_for_device("device-a").unwrap(), vec![ordinary]);
        assert!(reopened.ensure_room().is_ok());
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn unsupported_media_fact_versions_keep_the_existing_journal_unchanged() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        journal.record_media_result(&media_result("current-command")).unwrap();
        let before = fs::read(journal.path().unwrap()).unwrap();
        for version in [5, MEDIA_PROTOCOL_VERSION + 1] {
            let mut unknown = media_result("unsupported-command");
            unknown["protocol_version"] = version.into();
            assert!(journal.record_media_result(&unknown).is_err());
            assert_eq!(fs::read(journal.path().unwrap()).unwrap(), before);
        }
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn media_result_deduplicates_without_overwriting_conflicting_facts_or_owner() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let result = media_result("command-a");
        journal.record_media_result(&result).unwrap();
        journal.record_media_result(&result).unwrap();
        let mut conflicting = result.clone();
        conflicting["snapshot"]["played_samples"] = 44576.into();
        assert!(journal.record_media_result(&conflicting).is_err());
        conflicting = result.clone();
        conflicting["device_id"] = "device-b".into();
        assert!(journal.record_media_result(&conflicting).is_err());
        assert_eq!(
            journal
                .pending_media_results_for_device("device-a")
                .unwrap(),
            vec![result]
        );
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn early_or_repeated_media_ack_prevents_a_late_background_record_from_reviving_it() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        // 设备已发送终态，现有 clock 回执先拿到锁，后台存储任务随后才获调度。
        journal.acknowledge_media_result("command-a").unwrap();
        journal
            .record_media_result(&media_result("command-a"))
            .unwrap();
        assert!(journal
            .pending_media_results_for_device("device-a")
            .unwrap()
            .is_empty());
        // 重连沿用相同日志句柄；对同一 settled ID 的重复确认和迟到记录仍幂等。
        journal.acknowledge_media_result("command-a").unwrap();
        journal
            .record_media_result(&media_result("command-a"))
            .unwrap();
        assert!(journal
            .pending_media_results_for_device("device-a")
            .unwrap()
            .is_empty());
        assert_eq!(
            journal.io_lock.lock().unwrap().settled_media_commands.len(),
            1
        );
        assert!(!journal.path().unwrap().exists());
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn existing_v1_task_file_accepts_media_without_changing_task_identity() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let outcome = RemoteDeviceTaskResult { material: None,
            succeeded: true,
            result: serde_json::json!({"ok":true}),
        };
        let receipt = journal.record(&task("task-a"), &outcome).unwrap();
        let value: Value =
            serde_json::from_slice(&fs::read(journal.path().unwrap()).unwrap()).unwrap();
        assert_eq!(value["schema_version"], 1);
        assert!(value.get("media_results").is_none());
        let reopened = DeviceTaskReceiptJournal::new(root.clone());
        reopened
            .record_media_result(&media_result("command-a"))
            .unwrap();
        assert_eq!(
            reopened.pending_for_device("device-a").unwrap(),
            vec![receipt]
        );
        reopened.acknowledge_media_result("command-a").unwrap();
        assert_eq!(reopened.pending_for_device("device-a").unwrap().len(), 1);
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn media_and_tasks_share_the_existing_pending_budget() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let outcome = RemoteDeviceTaskResult { material: None,
            succeeded: true,
            result: serde_json::json!({"ok":true}),
        };
        journal.record(&task("task-a"), &outcome).unwrap();
        for index in 1..MAX_PENDING_RECEIPTS {
            journal
                .record_media_result(&media_result(&format!("command-{index}")))
                .unwrap();
        }
        assert!(journal.ensure_room().is_err());
        assert!(journal
            .record_media_result(&media_result("overflow"))
            .is_err());
        assert!(journal.record(&task("task-b"), &outcome).is_err());
        journal
            .record_media_result(&media_result("command-1"))
            .unwrap();
        journal.acknowledge_media_result("command-1").unwrap();
        assert!(journal.ensure_room().is_ok());
        assert_eq!(journal.pending_for_device("device-a").unwrap().len(), 1);
        assert_eq!(
            journal
                .pending_media_results_for_device("device-a")
                .unwrap()
                .len(),
            MAX_PENDING_RECEIPTS - 2
        );
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn media_journal_bounds_identity_and_size_without_creating_a_task_receipt() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let mut result = media_result("command-a");
        result["interaction_generation"] = 0.into();
        assert!(journal.record_media_result(&result).is_err());
        result = media_result("command-a");
        result["error"] = "x".repeat(MAX_CONTROL_BYTES).into();
        assert!(journal.record_media_result(&result).is_err());
        assert!(!journal.path().unwrap().exists());
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn receipt_is_durable_until_the_matching_core_acknowledgement() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let outcome = RemoteDeviceTaskResult { material: None,
            succeeded: true,
            result: serde_json::json!({"played_ms":120}),
        };
        journal.record(&task("task-a"), &outcome).unwrap();
        let reopened = DeviceTaskReceiptJournal::new(root.clone());
        let receipts = reopened.pending_for_device("device-a").unwrap();
        assert_eq!(receipts.len(), 1);
        assert_eq!(receipts[0].task_id, "task-a");
        assert_eq!(receipts[0].core_session_id, "core-old");
        assert_eq!(receipts[0].result["played_ms"], 120);
        assert!(reopened.ensure_room().is_ok());
        assert!(reopened.remove("device-a", "task-a").unwrap());
        assert!(reopened.pending_for_device("device-a").unwrap().is_empty());
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn duplicate_task_ids_cannot_overwrite_a_different_result() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        journal
            .record(
                &task("task-a"),
                &RemoteDeviceTaskResult { material: None,
                    succeeded: true,
                    result: serde_json::json!({"played_ms":120}),
                },
            )
            .unwrap();
        assert!(journal
            .record(
                &task("task-a"),
                &RemoteDeviceTaskResult { material: None,
                    succeeded: true,
                    result: serde_json::json!({"played_ms":121}),
                }
            )
            .is_err());
        assert_eq!(
            journal.pending_for_device("device-a").unwrap()[0].result["played_ms"],
            120
        );
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn malformed_receipt_file_is_never_overwritten() {
        let root = root();
        fs::create_dir_all(root.join("state")).unwrap();
        let path = root.join("state/device-task-receipts.json");
        fs::write(&path, b"{broken").unwrap();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        assert!(journal.ensure_room().is_err());
        assert!(journal
            .record(
                &task("task-a"),
                &RemoteDeviceTaskResult { material: None,
                    succeeded: true,
                    result: serde_json::json!({"played_ms":120}),
                }
            )
            .is_err());
        assert_eq!(fs::read(path).unwrap(), b"{broken");
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn full_receipt_journal_stops_admission_without_evicting_unconfirmed_results() {
        let root = root();
        let journal = DeviceTaskReceiptJournal::new(root.clone());
        let outcome = RemoteDeviceTaskResult { material: None,
            succeeded: true,
            result: serde_json::json!({"ok":true}),
        };
        for index in 0..MAX_PENDING_RECEIPTS {
            let id = format!("task-{index}");
            journal.record(&task(&id), &outcome).unwrap();
        }
        assert!(journal.ensure_room().is_err());
        assert_eq!(
            journal.pending_for_device("device-a").unwrap().len(),
            MAX_PENDING_RECEIPTS
        );
        assert!(journal.remove("device-a", "task-0").unwrap());
        assert!(journal.ensure_room().is_ok());
        assert_eq!(
            journal.pending_for_device("device-a").unwrap().len(),
            MAX_PENDING_RECEIPTS - 1
        );
        let _ = fs::remove_dir_all(root);
    }
}
