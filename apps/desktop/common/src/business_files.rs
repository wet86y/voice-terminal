//! 长期文件通道的正式传输客户端；只核对完整内容，不逐片摘要/停等。
use crate::{
    business_channel::{BusinessChannel, BusinessChannelLease, CHUNK_BYTES},
    ssh_device::SftpTransferReceipt,
};
use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    path::{Path, PathBuf},
    sync::{Arc, atomic::{AtomicBool, Ordering}},
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};

#[derive(Clone, Serialize)]
pub struct Transfer {
    pub transfer_id: String,
    pub parent_request_id: String,
    pub operation: String,
    pub maximum_bytes: u64,
    pub expected_sha256: Option<String>,
}
impl Transfer {
    fn begin(&self) -> Value {
        let mut value = serde_json::to_value(self).expect("typed file metadata serializes");
        value["action"] = json!("begin");
        value
    }
}
async fn call(lane: &BusinessChannel, value: Value) -> Result<Value, String> {
    let response = lane.request(value).await?;
    if response.status != 200 {
        return Err(response.body["detail"]
            .as_str()
            .unwrap_or("文件传输失败，原操作不得重放。")
            .to_owned());
    }
    Ok(response.body)
}
fn verify(value: &Value, transfer: &Transfer, bytes: u64, sha: &str) -> Result<(), String> {
    if value["transfer_id"] != transfer.transfer_id
        || value["bytes"] != bytes
        || value["sha256"] != sha
    {
        return Err("完整文件回执与原票据不匹配。".into());
    }
    Ok(())
}
pub(crate) struct TransferOwner {
    pub lane: Arc<BusinessChannelLease>,
    pub transfer: String,
    pub finished: AtomicBool,
}
impl Drop for TransferOwner {
    fn drop(&mut self) {
        self.lane.finish_transfer(&self.transfer);
        if !self.finished.load(Ordering::Acquire) && !self.lane.is_closed() {
            let lane = self.lane.clone();
            let id = self.transfer.clone();
            // 清理不成为失败请求的新串行等待；仅作用于捕获的原信道及票据。
            tokio::spawn(async move {
                let _ = tokio::time::timeout(
                    std::time::Duration::from_secs(5),
                    lane.request(json!({"action":"cancel","transfer_id":id})),
                )
                .await;
            });
        }
    }
}
async fn upload<R: AsyncRead + Unpin>(
    lane: Arc<BusinessChannelLease>,
    transfer: Transfer,
    source: &mut R,
    expected: u64,
    stamp: Option<(&Path, std::fs::Metadata)>,
) -> Result<SftpTransferReceipt, String> {
    lane.register_prioritized_transfer(&transfer.transfer_id, if expected <= crate::business_channel::SMALL_BYTES {
        crate::business_send::SMALL } else { crate::business_send::BULK })?;
    let owner = TransferOwner {
        lane: lane.clone(),
        transfer: transfer.transfer_id.clone(),
        finished: false.into(),
    };
    let ready = call(&lane, transfer.begin()).await?;
    let offset = ready["next_offset"].as_u64().ok_or("文件接收起点无效。")?;
    let complete = ready["ready"].as_bool().ok_or("文件接收状态无效。")?;
    if ready["total_bytes"] != expected || offset > expected {
        return Err("文件流长度与原票据不匹配。".into());
    }
    let mut hash = Sha256::new();
    let mut read_total = 0;
    let mut buffer = vec![0; CHUNK_BYTES];
    loop {
        let count = source
            .read(&mut buffer)
            .await
            .map_err(|_| "文件源读取中断。")?;
        if count == 0 {
            break;
        }
        if read_total + count as u64 > expected {
            return Err("文件源在传输期间增长。".into());
        }
        hash.update(&buffer[..count]);
        let skipped = offset.saturating_sub(read_total).min(count as u64) as usize;
        if !complete && skipped < count {
            lane.send_file(
                &transfer.transfer_id,
                read_total + skipped as u64,
                buffer[skipped..count].to_vec(),
                expected - read_total - skipped as u64,
            )
            .await?;
        }
        read_total += count as u64;
    }
    if read_total != expected {
        return Err("文件源在传输期间缩短。".into());
    }
    if let Some((path, before)) = stamp {
        let after = std::fs::symlink_metadata(path).map_err(|_| "文件源传输后无法复核。")?;
        if before.len() != after.len() || before.modified().ok() != after.modified().ok() {
            return Err("文件源在传输期间改变。".into());
        }
    }
    let sha = format!("{:x}", hash.finalize());
    let value = call(
        &lane,
        json!({"action":"finish","transfer_id":transfer.transfer_id,"bytes":expected,"sha256":sha}),
    )
    .await?;
    verify(&value, &transfer, expected, &sha)?;
    owner.finished.store(true, Ordering::Release);
    Ok(SftpTransferReceipt {
        path: format!("transfer:{}", transfer.transfer_id),
        bytes: expected,
        sha256: sha,
    })
}
pub struct FileSource {
    pub bytes: u64,
    path: PathBuf,
    before: std::fs::Metadata,
    file: tokio::fs::File,
}
impl FileSource {
    pub async fn into_material(mut self) -> Result<Vec<u8>, String> {
        let mut bytes = Vec::with_capacity(self.bytes as usize);
        (&mut self.file).take(self.bytes + 1).read_to_end(&mut bytes).await.map_err(|_| "文件源读取中断。")?;
        let after = std::fs::symlink_metadata(&self.path).map_err(|_| "文件源传输后无法复核。")?;
        if bytes.len() as u64 != self.bytes || self.before.len() != after.len()
            || self.before.modified().ok() != after.modified().ok() {
            return Err("文件源在读取期间改变。".into());
        }
        Ok(bytes)
    }
}

pub async fn open_source(path: &Path, maximum_bytes: u64) -> Result<FileSource, String> {
    let bytes = crate::device_files::validate_transfer_source(path, maximum_bytes)?;
    let before = std::fs::symlink_metadata(path).map_err(|_| "文件源属性无法读取。")?;
    let file = tokio::fs::File::open(path)
        .await
        .map_err(|_| "文件源无法打开。")?;
    Ok(FileSource {
        bytes,
        path: path.to_owned(),
        before,
        file,
    })
}

pub async fn upload_file(
    lane: Arc<BusinessChannelLease>,
    transfer: Transfer,
    mut source: FileSource,
) -> Result<SftpTransferReceipt, String> {
    upload(
        lane,
        transfer,
        &mut source.file,
        source.bytes,
        Some((&source.path, source.before)),
    )
    .await
}
pub async fn upload_bytes(
    lane: Arc<BusinessChannelLease>,
    transfer: Transfer,
    bytes: Vec<u8>,
) -> Result<SftpTransferReceipt, String> {
    let size = bytes.len() as u64;
    let mut source = std::io::Cursor::new(bytes);
    upload(lane, transfer, &mut source, size, None).await
}
struct Temporary {
    path: PathBuf,
    committed: bool,
}
impl Drop for Temporary {
    fn drop(&mut self) {
        if !self.committed {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}
struct DownloadOwner {
    lane: Arc<BusinessChannelLease>,
    transfer: String,
}
impl Drop for DownloadOwner {
    fn drop(&mut self) {
        self.lane.finish_download(&self.transfer);
    }
}
pub async fn download_file(
    lane: Arc<BusinessChannelLease>,
    transfer: Transfer,
    path: &Path,
) -> Result<SftpTransferReceipt, String> {
    let received = receive_file(lane, transfer, path, false).await?;
    Ok(received.receipt.clone())
}

pub struct ReceivedFile { owner: TransferOwner, pub receipt: SftpTransferReceipt }
impl std::fmt::Debug for ReceivedFile {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result { self.receipt.fmt(f) }
}
impl PartialEq for ReceivedFile {
    fn eq(&self, other: &Self) -> bool { self.receipt == other.receipt && self.owner.transfer == other.owner.transfer }
}
impl ReceivedFile {
    pub fn lane(&self) -> &BusinessChannel { &self.owner.lane }
    pub fn confirm(&self) { self.owner.finished.store(true, Ordering::Release); }
}

pub async fn receive_file(lane: Arc<BusinessChannelLease>, transfer: Transfer, path: &Path, deferred: bool)
    -> Result<Arc<ReceivedFile>, String> {
    crate::device_files::validate_transfer_target_parent(path)?;
    if path.exists() {
        return Err("文件目标已存在，拒绝覆盖。".into());
    }
    let name = path
        .file_name()
        .and_then(|v| v.to_str())
        .ok_or("文件目标名称无效。")?;
    let temporary_path = path.with_file_name(format!(".{name}.{}.part", transfer.transfer_id));
    let mut file = tokio::fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&temporary_path)
        .await
        .map_err(|_| "无法独占创建文件目标暂存项。")?;
    let mut temporary = Temporary {
        path: temporary_path,
        committed: false,
    };
    lane.register_transfer(&transfer.transfer_id)?;
    let owner = TransferOwner {
        lane: lane.clone(),
        transfer: transfer.transfer_id.clone(),
        finished: false.into(),
    };
    let mut frames = lane.download(&transfer.transfer_id)?;
    let _download = DownloadOwner {
        lane: lane.clone(),
        transfer: transfer.transfer_id.clone(),
    };
    let result:Result<SftpTransferReceipt,String>=async {
        let mut description = transfer.begin();
        if deferred { description["action"] = json!("receive"); }
        let ready=call(&lane,description).await?;
        let total=ready["total_bytes"].as_u64().filter(|v|*v<=transfer.maximum_bytes).ok_or("文件票据长度无效。")?;
        let expected=transfer.expected_sha256.as_deref().ok_or("下载缺少原内容标识。")?;
        if ready["sha256"]!=expected {return Err("下载票据内容标识不匹配。".into());}
        let mut offset=0;let mut released=0;let mut hash=Sha256::new();
        while offset<total {
            lane.check_transfer(&transfer.transfer_id)?;
            let (start,raw)=frames.recv().await.ok_or("原文件连接已经结束。")??;
            if start!=offset || offset+raw.len() as u64>total {return Err("文件内容偏移或长度不匹配。".into());}
            file.write_all(&raw).await.map_err(|_|"文件目标写入中断。")?;
            hash.update(&raw);offset+=raw.len() as u64;released+=raw.len();
            if released>=crate::business_send::CREDIT_BATCH {lane.release(&transfer.transfer_id,released)?;released=0;}
        }
        lane.release(&transfer.transfer_id,released)?;
        let sha=format!("{:x}",hash.finalize());
        if sha!=expected {return Err("完整文件与获批内容标识不一致。".into());}
        file.flush().await.map_err(|_|"文件目标刷新失败。")?;
        file.sync_all().await.map_err(|_|"文件目标持久化失败。")?;
        if !deferred {
            let result=call(&lane,json!({"action":"finish","transfer_id":transfer.transfer_id,"bytes":total,"sha256":sha})).await?;
            verify(&result,&transfer,total,&sha)?;
        }
        if path.exists(){return Err("文件目标在传输期间被占用。".into());}
        Ok(SftpTransferReceipt{path:format!("transfer:{}",transfer.transfer_id),bytes:total,sha256:sha})
    }.await;
    drop(file);
    let result = result?;
    tokio::fs::rename(&temporary.path, path)
        .await
        .map_err(|_| "文件目标原子提交失败。")?;
    temporary.committed = true;
    if !deferred { owner.finished.store(true, Ordering::Release); }
    Ok(Arc::new(ReceivedFile { owner, receipt: result }))
}
