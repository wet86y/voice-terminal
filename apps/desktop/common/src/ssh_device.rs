//! SSH device gateway（SSH 设备网关）：从原生桌面进程直连已固定主机。
//!
//! 本模块只提供 SSH 主机验证、一次性密钥认证和到远端回环网关的受限
//! HTTP（超文本传输协议）控制通道。不得回退到命令行 SSH、密码认证或未固定主机。

#[cfg(test)]
use crate::device_file_channel::FILE_TRANSFER_GATEWAY_PATH;
use crate::device_management_contract::{
    RemoteManagementOpenRequest, RemoteManagementOpenResponse, RemoteManagementRequest,
    RemoteManagementResponse, DEVICE_MANAGEMENT_PROTOCOL_VERSION,
};
use crate::device_protocol::{AudioCodec, MEDIA_PROTOCOL_VERSION};
use crate::device_receipts::{DeviceTaskReceiptJournal, PendingDeviceReceipt};
use base64::Engine;
use ed25519_dalek::{Signer, SigningKey};
use russh::keys::ssh_key::LineEnding;
use russh::{
    client::{self, AuthResult},
    keys::{Algorithm, HashAlg, PrivateKey, PrivateKeyWithHashAlg, PublicKeyOrCertificate},
    Disconnect,
};
use serde::{Deserialize, Serialize};
use sha1::{Digest as Sha1Digest, Sha1};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    future::Future,
    io::Read,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::io::{self, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadHalf, WriteHalf};
use zeroize::Zeroizing;
use crate::business_channel::{BusinessChannel, BusinessChannelLease, BusinessChannelPool};

pub const DEFAULT_GATEWAY_PORT: u16 = 18_765; // DEFAULT_GATEWAY_PORT（旧客户端 HTTP 请求地址的兼容端口；服务端按通道标记解析实际监听）。
const CONTROL_BRIDGE_MARKER: &str = "voice-terminal-v1-control"; // CONTROL_BRIDGE_MARKER（受限 SSH 控制桥接标记）。
const MEDIA_BRIDGE_MARKER: &str = "voice-terminal-v1-media"; // MEDIA_BRIDGE_MARKER（受限 SSH 媒体桥接标记）。
const MANAGEMENT_BRIDGE_MARKER: &str = "voice-terminal-v1-management"; // MANAGEMENT_BRIDGE_MARKER（独立 SSH 原生管理桥接标记）。
const FILE_BRIDGE_MARKER: &str = "voice-terminal-v1-file"; // FILE_BRIDGE_MARKER（独立 SSH 大文件通道标记）。
const MAX_REQUEST_BYTES: usize = 1_048_576; // MAX_REQUEST_BYTES（控制请求体上限，字节）。
const MAX_RESPONSE_BYTES: usize = 2_097_152; // MAX_RESPONSE_BYTES（控制回执体上限，字节）。
const MAX_TASK_RECEIPT_BYTES: usize = 256 * 1024; // MAX_TASK_RECEIPT_BYTES（设备任务回执完整请求上限）。
const MAX_HEADER_BYTES: usize = 16_384; // MAX_HEADER_BYTES（HTTP 响应头上限，字节）。
const MAX_MEDIA_MESSAGE_BYTES: usize = 270_336; // MAX_MEDIA_MESSAGE_BYTES（WebSocket 单消息上限，字节）。
const REMOTE_DEVICE_OPERATIONS: &[&str] = &[
    "execution.run", "execution.cancel",
    "windows",
    "apps",
    "snapshot",
    "shot",
    "screen.capture_file",
    "desktop.material",
    "window.capture",
    "observation.control",
    "tree",
    "click",
    "type",
    "scroll",
    "key",
    "move",
    "windowControl",
    "invokePattern",
    "readText",
    "readTable",
    "clipboard",
    "process",
    "displays",
    "cursorPosition",
    "audio",
    "notify",
    "multi_action",
    "terminal.create",
    "terminal.input",
    "terminal.output",
    "terminal.status",
    "terminal.cancel",
    "terminal.close",
    "file.list",
    "file.read",
    "file.stat",
    "file.sftp.upload",
    "file.sftp.download",
]; // 普通设备任务格式白名单；未知操作不予接纳。

/// SshDeviceTarget（SSH 目标）：只含可公开的主机身份与 SSH 登录名。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SshDeviceTarget {
    pub address: String,         // address（主机 DNS 名称或 IP 地址）。
    pub port: u16,               // port（主机 SSH 端口）。
    pub username: String,        // username（受管 SSH 登录账户）。
    pub host_key_sha256: String, // host_key_sha256（用户已确认的 SHA-256 主机指纹）。
    pub gateway_port: u16,       // gateway_port（HTTP 请求地址的兼容端口，不用于选择服务端监听器）。
}

impl SshDeviceTarget {
    /// validate（校验）：拒绝命令分隔符、空白目标和无效主机指纹。
    pub fn validate(&self) -> Result<(), String> {
        let address_ok = !self.address.is_empty()
            && self.address.len() <= 255
            && self.address.trim() == self.address
            && self.address.bytes().all(|byte| {
                byte.is_ascii_alphanumeric()
                    || matches!(byte, b'.' | b'-' | b'_' | b':' | b'[' | b']')
            });
        let username_ok = !self.username.is_empty()
            && self.username.len() <= 128
            && self.username.bytes().all(|byte| {
                byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'-' | b'\\')
            });
        let fingerprint_ok = self
            .host_key_sha256
            .strip_prefix("SHA256:")
            .is_some_and(|encoded| {
                base64::engine::general_purpose::STANDARD_NO_PAD
                    .decode(encoded)
                    .is_ok_and(|digest| digest.len() == 32)
            });
        if !address_ok
            || self.port == 0
            || !username_ok
            || !fingerprint_ok
            || self.gateway_port == 0
        {
            return Err("SSH 主机、端口、登录名或已确认指纹无效。".into());
        }
        Ok(())
    }
}

/// GatewayResponse（网关回执）：已限制大小并解析为 JSON（结构化数据）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GatewayResponse {
    pub status: u16,             // status（HTTP 状态码）。
    pub body: serde_json::Value, // body（JSON 业务回执）。
}

/// SftpTransferReceipt（兼容文件任务回执）：path 使用 transfer:<id>，不含任何服务器路径。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SftpTransferReceipt {
    pub path: String,   // path（文件传输目标路径）。
    pub bytes: u64,     // bytes（实际传输字节数）。
    pub sha256: String, // sha256（原始字节摘要）。
}

/// RemoteDeviceSessionLease（远端设备会话租约）：主机授予的连接与执行器代次。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RemoteDeviceSessionLease {
    pub protocol_version: u32,   // protocol_version（设备任务通道协议版本）。
    pub result: String,          // result（会话注册结果）。
    pub device_id: String,       // device_id（固定远端设备编号）。
    pub core_session_id: String, // core_session_id（当前权威核心运行编号）。
    pub connection_generation: u64, // connection_generation（主机授予的连接代次）。
    pub executor_generation: u64, // executor_generation（主机授予的执行器代次）。
    pub capabilities: Vec<String>, // capabilities（主机登记的设备能力）。
}

/// DshConsoleLease（原生网页授权）：绑定当前 SSH 会话和服务端核心，不占用语音或桌面任务。
#[derive(Clone)]
pub struct DshConsoleLease {
    pub session_id: String, // session_id（仍须设备签名的网页授权编号）。
    pub core_session_id: String, // core_session_id（签发网页授权的核心运行编号）。
    session: Arc<ConnectedDeviceSession>, // session（打开网页时已验证的固定主机会话）。
}

/// RemoteDeviceTask（远端设备任务）：绑定设备、核心及两类代次的有界桌面命令。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RemoteDeviceTask {
    pub request_id: String,           // request_id（核心控制请求编号）。
    pub device_id: String,            // device_id（固定执行设备编号）。
    pub core_session_id: String,      // core_session_id（权威核心运行编号）。
    pub task_id: String,              // task_id（持久任务编号）。
    pub connection_generation: u64,   // connection_generation（设备连接代次）。
    pub executor_generation: u64,     // executor_generation（设备执行器代次）。
    pub sequence: u64,                // sequence（当前连接内的递增任务序号）。
    pub operation: String,            // operation（白名单桌面操作编号）。
    pub arguments: serde_json::Value, // arguments（JSON 桌面任务参数）。
}

/// RemoteDeviceTaskPoll（远端设备任务轮询）：无任务时 task（任务）为空。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RemoteDeviceTaskPoll {
    pub protocol_version: u32,   // protocol_version（设备任务通道协议版本）。
    pub result: String,          // result（轮询结果）。
    pub device_id: String,       // device_id（固定轮询设备编号）。
    pub core_session_id: String, // core_session_id（当前权威核心运行编号）。
    pub connection_generation: u64, // connection_generation（当前连接代次）。
    pub executor_generation: u64, // executor_generation（当前执行器代次）。
    pub task: Option<RemoteDeviceTask>, // task（本轮领取的任务；空值表示暂时无任务）。
}

/// RemoteDeviceTaskResult（远端执行结果）：成功必须有设备证据，失败不推断副作用已结束。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RemoteDeviceTaskResult {
    #[serde(skip)]
    pub material: Option<RemoteTaskMaterial>, // 仅在任务执行器内传递，台账不保存字节或信道句柄。
    pub succeeded: bool,           // succeeded（辅助进程是否明确确认成功）。
    pub result: serde_json::Value, // result（有限 JSON 操作结果或明确错误）。
}
#[derive(Clone, PartialEq)]
pub enum RemoteTaskMaterial {
    Upload(Vec<u8>),
    Download(Arc<crate::business_files::ReceivedFile>),
}
impl std::fmt::Debug for RemoteTaskMaterial {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Upload(bytes) => f.debug_struct("Upload").field("bytes", &bytes.len()).finish(),
            Self::Download(received) => f.debug_tuple("Download").field(received).finish(),
        }
    }
}
impl RemoteDeviceTaskResult {
    pub fn with_material(bytes: Vec<u8>, mut result: serde_json::Value) -> Result<Self, String> {
        use sha2::{Digest, Sha256};
        if bytes.len() as u64 > crate::business_send::DELIVERY_BYTES || !result.is_object()
            || !result["transfer_id"].as_str().is_some_and(valid_dsh_transfer_id) {
            return Err("即时材料超过单次业务交付范围。".into());
        }
        result["bytes"] = serde_json::json!(bytes.len());
        result["sha256"] = serde_json::json!(format!("{:x}", Sha256::digest(&bytes)));
        result["path"] = serde_json::json!(format!("transfer:{}", result["transfer_id"].as_str().unwrap()));
        Ok(Self { material: Some(RemoteTaskMaterial::Upload(bytes)), succeeded: true, result })
    }
}

fn task_completion_payload(
    task: &RemoteDeviceTask,
    succeeded: bool,
    result: &serde_json::Value,
) -> serde_json::Value {
    serde_json::json!({
        "protocol_version":1, "connection_generation":task.connection_generation,
        "executor_generation":task.executor_generation, "task_id":task.task_id,
        "sequence":task.sequence, "core_session_id":task.core_session_id,
        "succeeded":succeeded, "result":result,
    })
}

fn bounded_task_receipt(
    task: &RemoteDeviceTask,
    outcome: RemoteDeviceTaskResult,
) -> Result<RemoteDeviceTaskResult, String> {
    let payload = task_completion_payload(task, outcome.succeeded, &outcome.result);
    if serde_json::to_vec(&payload).map_or(false, |bytes| bytes.len() <= MAX_TASK_RECEIPT_BYTES) {
        return Ok(outcome);
    }
    if matches!(
        task.operation.as_str(),
        "windows" | "apps" | "snapshot" | "tree" | "shot" | "window.capture" | "readText" | "readTable" | "displays"
            | "cursorPosition" | "file.list" | "file.read" | "file.stat"
    ) {
        return Ok(RemoteDeviceTaskResult { material: None,
            succeeded: false,
            result: serde_json::json!({
                "error":"只读设备结果超过单条控制回执容量，请缩小读取范围。",
                "fields":{"error":"设备读取回执未交付的原因"}
            }),
        });
    }
    Err("设备任务回执超过大小限制，操作结果未知。".into())
}

/// SshDeviceIdentity（SSH 设备身份）：私钥由当前项目目录加密维护，界面仅接收公钥。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SshDeviceIdentity {
    pub credential_ref: String, // credential_ref（项目内加密私钥引用）。
    pub public_key: String,     // public_key（供主机接受登记的 OpenSSH 公钥）。
    pub fingerprint: String,    // fingerprint（本设备公钥 SHA-256 指纹）。
}

/// SshTransportIdentity（SSH 登录身份）：登录密钥独立于主机批准的产品设备身份。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SshTransportIdentity {
    pub credential_ref: String, // credential_ref（本机 Windows 凭据引用；仅供 SSH 账户登录）。
    pub public_key: String,     // public_key（需由主机操作系统账户单独准入的 OpenSSH 公钥）。
    pub fingerprint: String,    // fingerprint（登录公钥 SHA-256 指纹）。
}

#[derive(Debug, Clone)]
struct DeviceGatewayAuthHeaders {
    device_id: String,       // device_id（已获主机批准的产品设备编号）。
    core_session_id: String, // core_session_id（本次权威核心运行编号）。
    challenge: String,       // challenge（本次请求的一次性签名挑战）。
    timestamp_ms: u64,       // timestamp_ms（客户端 Unix 时间毫秒）。
    signature: String,       // signature（签名后的 Base64 请求证明）。
}

#[derive(Debug, Deserialize)]
struct DeviceGatewayChallenge {
    protocol_version: u32,   // protocol_version（设备网关协议版本）。
    core_session_id: String, // core_session_id（本次权威核心运行编号）。
    challenge: String,       // challenge（一次性随机挑战）。
    expires_at_ms: u64,      // expires_at_ms（挑战过期 Unix 毫秒）。
}

struct ConnectedDeviceSession {
    connection: SshDeviceConnection, // connection（已固定主机身份的 SSH 通道，只发送控制、媒体与文件标记）。
    management: tokio::sync::Mutex<Option<SshDeviceConnection>>, // management（独立管理连接的专用 SSH 通道，只发送管理标记）：同一连接混用标记会被复用共用的原始命令挤占。
    control: tokio::sync::Mutex<Option<Arc<BusinessChannelPool>>>,
    files: tokio::sync::Mutex<Option<(u64, u64, Arc<BusinessChannelPool>)>>,
    device_id: String,               // device_id（当前远端客户端稳定编号）。
    identity_credential_ref: String, // identity_credential_ref（产品设备签名身份引用）。
    transport_credential_ref: String, // transport_credential_ref（独立文件传输连接复用的凭据引用）。
    target: SshDeviceTarget,          // target（固定主机、指纹及端口，文件传输不可替换）。
    #[cfg(any(test, feature = "ssh-device-test-support"))]
    signing_key_for_test: Option<Zeroizing<String>>, // signing_key_for_test（只在 SSH 集成测试中代替系统凭据库）。
    #[cfg(any(test, feature = "ssh-device-test-support"))]
    transport_key_for_test: Option<Zeroizing<String>>, // transport_key_for_test（只在 SSH 媒体集成测试中代替系统凭据库）。
}

impl ConnectedDeviceSession {
    /// close（关闭）：控制通道与独立管理通道分别结束；管理连接关闭失败不改写控制通道的结论。
    async fn close(&self) -> Result<(), String> {
        if let Ok(mut slot) = self.control.try_lock() { if let Some(lane) = slot.take() { lane.close(); } }
        if let Ok(mut slot) = self.files.try_lock() { if let Some((_, _, lane)) = slot.take() { lane.close(); } }
        let result = self.connection.close().await;
        let management = self.management.try_lock().ok().and_then(|mut slot| slot.take());
        if let Some(management) = management {
            let _ = management.close().await;
        }
        result
    }
}

fn load_session_signing_key(
    manager: &SshDeviceManager,
    session: &ConnectedDeviceSession,
) -> Result<Zeroizing<String>, String> {
    #[cfg(any(test, feature = "ssh-device-test-support"))]
    if let Some(private_key) = &session.signing_key_for_test {
        return Ok(Zeroizing::new(private_key.to_string()));
    }
    manager.load_key(&session.identity_credential_ref)
}

fn load_session_transport_key(
    manager: &SshDeviceManager,
    session: &ConnectedDeviceSession,
) -> Result<Zeroizing<String>, String> {
    #[cfg(any(test, feature = "ssh-device-test-support"))]
    if let Some(private_key) = &session.transport_key_for_test {
        return Ok(Zeroizing::new(private_key.to_string()));
    }
    manager.load_key(&session.transport_credential_ref)
}

trait AsyncDeviceStream: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T> AsyncDeviceStream for T where T: AsyncRead + AsyncWrite + Unpin + Send {}

async fn write_management_line<T: serde::Serialize>(
    stream: &mut dyn AsyncDeviceStream,
    value: &T,
    max_bytes: usize,
) -> Result<(), String> {
    let mut bytes = serde_json::to_vec(value).map_err(|_| "远程管理请求无法编码。".to_string())?;
    if bytes.is_empty() || bytes.len() > max_bytes {
        return Err("远程管理请求超过大小上限。".into());
    }
    bytes.push(b'\n');
    stream
        .write_all(&bytes)
        .await
        .map_err(|_| "SSH 管理请求写入失败。".to_string())?;
    stream
        .flush()
        .await
        .map_err(|_| "SSH 管理请求刷新失败。".to_string())
}

async fn read_management_line<T: serde::de::DeserializeOwned>(
    stream: &mut dyn AsyncDeviceStream,
    max_bytes: usize,
) -> Result<T, String> {
    let mut bytes = Vec::with_capacity(4096);
    let mut byte = [0_u8; 1];
    loop {
        let count = stream
            .read(&mut byte)
            .await
            .map_err(|_| "SSH 管理回执读取失败。".to_string())?;
        if count == 0 {
            return Err("SSH 管理回执在换行终止前关闭。".into());
        }
        if byte[0] == b'\n' {
            break;
        }
        if bytes.len() >= max_bytes {
            return Err("SSH 管理回执超过大小上限。".into());
        }
        if byte[0] != b'\r' {
            bytes.push(byte[0]);
        }
    }
    serde_json::from_slice(&bytes).map_err(|_| "SSH 管理回执不是有效 JSON。".to_string())
}

/// SshMediaMessage（SSH 媒体消息）：服务端控制 JSON 或原始二进制音频帧。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SshMediaMessage {
    Text(String),    // text（服务端 JSON 控制消息）。
    Binary(Vec<u8>), // binary（设备媒体二进制帧）。
    Ping(Vec<u8>),   // ping（服务端 WebSocket 保活探测负载）。
    Pong(Vec<u8>),   // pong（服务端对客户端保活探测的响应）。
    Closed,          // closed（对端正常关闭 WebSocket）。
}

/// SshMediaChannel（SSH 媒体通道）：单独 SSH 连接承载一条已签名 WebSocket 音频流。
pub struct SshMediaChannel {
    websocket: SshWebSocketStream, // websocket（经过主机固定与签名握手的媒体通道）。
    _connection: SshDeviceConnection, // _connection（维持该媒体通道所属的 SSH 会话）。
    pub device_id: String,         // device_id（本机稳定设备编号）。
    pub stream_id: String,         // stream_id（本次连续媒体流编号）。
    pub core_session_id: String,   // core_session_id（主机本次权威核心运行编号）。
    pub connection_generation: u64, // connection_generation（主机授予的连接代次）。
    pub executor_generation: u64,  // executor_generation（设备执行器代次）。
    pub interaction_generation: u64, // interaction_generation（主机授予的语音占用代次）。
    pub uplink_codec: AudioCodec,  // uplink_codec（握手协商的设备上行编码）。
    pub downlink_codec: AudioCodec, // downlink_codec（握手协商的设备下行编码）。
    pub encoder_pre_skip_samples: u32, // encoder_pre_skip_samples（上行 Opus 编码器预延迟样本数）。
    pub downlink_encoder_pre_skip_samples: u32, // downlink_encoder_pre_skip_samples（下行 Opus 编码器预延迟样本数）。
    pub clock_uncertainty_us: Option<u64>, // clock_uncertainty_us（主机返回的设备时钟误差估计，微秒）。
    pub capture_active: bool,              // capture_active（主机当前是否已启动远端采集）。
}

/// 独立观察信道复用已经认证的 SSH 会话；关闭它不关闭主语音或控制会话。
pub struct SshObservationChannel {
    websocket: SshWebSocketStream,
    owner: Arc<ConnectedDeviceSession>,
    pub core_session_id: String,
}
pub struct SshObservationGuard { _owner: Arc<ConnectedDeviceSession> }
impl SshObservationChannel {
    pub fn into_parts(self) -> (SshMediaReader, SshMediaWriter, SshObservationGuard) {
        let (reader,writer)=self.websocket.into_parts();
        (reader,writer,SshObservationGuard{_owner:self.owner})
    }
}

/// media_ready_codecs（就绪回执编码协商）：解析双方已签名约定的编解码参数。
fn media_ready_codecs(
    value: &serde_json::Value,
) -> Result<(AudioCodec, AudioCodec, u32, u32), String> {
    let object = value
        .as_object()
        .ok_or("主机媒体就绪回执必须是 JSON 对象。")?;
    let codec = |name: &str| -> Result<AudioCodec, String> {
        match object.get(name).and_then(serde_json::Value::as_str) {
            Some("pcm") => Ok(AudioCodec::Pcm),
            Some("opus") => Ok(AudioCodec::Opus),
            _ => Err(format!("主机媒体就绪回执字段 {name}（音频编码）无效。")),
        }
    };
    let uplink = codec("uplink_codec")?;
    let downlink = codec("downlink_codec")?;
    let pre_skip = object
        .get("encoder_pre_skip_samples")
        .and_then(serde_json::Value::as_u64)
        .and_then(|value| u32::try_from(value).ok())
        .ok_or("主机媒体就绪回执的 Opus 编码预延迟字段无效。")?;
    let downlink_pre_skip = object.get("downlink_encoder_pre_skip_samples")
        .and_then(serde_json::Value::as_u64)
        .and_then(|value| u32::try_from(value).ok())
        .ok_or("主机媒体就绪回执的下行 Opus 编码预延迟字段无效。")?;
    if pre_skip > 320
        || (uplink == AudioCodec::Pcm && pre_skip != 0)
        || (uplink == AudioCodec::Opus && pre_skip == 0)
        || downlink_pre_skip > 960
        || (downlink == AudioCodec::Pcm && downlink_pre_skip != 0)
        || (downlink == AudioCodec::Opus && downlink_pre_skip == 0)
    {
        return Err("主机媒体就绪回执的编码模式与方向预延迟样本数不匹配。".into());
    }
    Ok((uplink, downlink, pre_skip, downlink_pre_skip))
}

impl SshMediaChannel {
    /// send_text（发送控制消息）：用于时钟测量及有限媒体控制指令。
    pub async fn send_text(&mut self, value: &str) -> Result<(), String> {
        self.websocket.send_frame(0x1, value.as_bytes()).await
    }

    /// send_binary（发送音频帧）：只允许协议帧界定内的原始字节。
    pub async fn send_binary(&mut self, value: &[u8]) -> Result<(), String> {
        if value.is_empty() || value.len() > MAX_MEDIA_MESSAGE_BYTES {
            return Err("SSH 媒体帧为空或超过 WebSocket 单消息上限。".into());
        }
        self.websocket.send_frame(0x2, value).await
    }

    /// send_pcm_frame（发送上行 PCM 帧）：校验固定流身份后使用设备协议二进制封装。
    pub async fn send_pcm_frame(
        &mut self,
        header: &crate::device_protocol::MediaHeader,
        pcm_le_bytes: &[u8],
    ) -> Result<(), String> {
        if header.audio_codec != AudioCodec::Pcm || self.uplink_codec != AudioCodec::Pcm {
            return Err("SSH 媒体通道上行编解码器不是 PCM。".into());
        }
        self.send_media_frame(header, pcm_le_bytes).await
    }

    /// send_media_frame（发送已协商编码帧）：音频模式必须匹配签名握手结果。
    pub async fn send_media_frame(
        &mut self,
        header: &crate::device_protocol::MediaHeader,
        payload: &[u8],
    ) -> Result<(), String> {
        if header.device_id != self.device_id
            || header.core_session_id != self.core_session_id
            || header.stream_id != self.stream_id
            || header.connection_generation != self.connection_generation
            || header.executor_generation != self.executor_generation
            || header.interaction_generation != self.interaction_generation
            || header.audio_codec != self.uplink_codec
            || header.sample_count == 0
            || header.sample_count > 320
        {
            return Err("待发送媒体帧与 SSH 媒体通道身份、代次、模式或采样数不匹配。".into());
        }
        let frame = crate::device_protocol::encode_frame(header, payload)?;
        self.send_binary(&frame).await
    }

    /// receive（读取服务端媒体消息）：自动回应 WebSocket Ping（保活探测）。
    pub async fn receive(&mut self) -> Result<SshMediaMessage, String> {
        self.websocket.receive_message().await
    }

    /// synchronize_clock（同步设备时钟）：首个可信样本后就绪，其余测量在运行期完成。
    pub async fn synchronize_clock<F, Fut>(&mut self, mut clock_now: F) -> Result<(), String>
    where
        F: FnMut() -> Fut,
        Fut: Future<Output = Result<u64, String>>,
    {
        let mut samples = 0;
        let ready = loop {
            let message = match self.receive().await? {
                SshMediaMessage::Text(value) => {
                    serde_json::from_str::<serde_json::Value>(&value)
                        .map_err(|_| "主机时钟同步控制消息不是有效 JSON。".to_string())?
                }
                SshMediaMessage::Closed => return Err("主机在完成时钟同步前关闭媒体通道。".into()),
                SshMediaMessage::Binary(_) => {
                    return Err("主机在时钟同步期间发送了二进制音频。".into())
                }
                SshMediaMessage::Ping(_) | SshMediaMessage::Pong(_) => {
                    return Err("主机时钟同步期间出现未处理的 WebSocket 控制帧。".into());
                }
            };
            let object = message
                .as_object()
                .ok_or("主机时钟同步控制消息必须是 JSON 对象。")?;
            if object.get("type").and_then(serde_json::Value::as_str) == Some("media.ready")
                && samples > 0
            {
                break message;
            }
            if object.get("type").and_then(serde_json::Value::as_str)
                    != Some("clock.sync.request")
                || object
                    .get("protocol_version")
                    .and_then(serde_json::Value::as_u64)
                    != Some(u64::from(MEDIA_PROTOCOL_VERSION))
            {
                return Err("主机时钟同步控制字段或协议版本无效。".into());
            }
            let sync_id = object
                .get("sync_id")
                .and_then(serde_json::Value::as_str)
                .filter(|value| !value.is_empty() && value.len() <= 128)
                .ok_or("主机时钟同步编号无效。")?;
            if !object
                .get("fields")
                .is_some_and(serde_json::Value::is_object)
            {
                return Err("主机时钟同步字段说明无效。".into());
            }
            let device_receive_us = clock_now().await?;
            let device_send_us = clock_now().await?;
            if device_send_us < device_receive_us {
                return Err("设备时钟读取顺序倒退。".into());
            }
            let _ = sync_id;
            self.send_text(&media_clock_response(&message, device_receive_us, device_send_us)?).await?;
            samples += 1;
        };
        let object = ready
            .as_object()
            .ok_or("主机媒体就绪回执必须是 JSON 对象。")?;
        let (ready_uplink_codec, ready_downlink_codec, ready_pre_skip, ready_downlink_pre_skip) =
            media_ready_codecs(&ready)?;
        if object.get("type").and_then(serde_json::Value::as_str) != Some("media.ready")
            || object
                .get("protocol_version")
                .and_then(serde_json::Value::as_u64)
                != Some(u64::from(MEDIA_PROTOCOL_VERSION))
            || object.get("device_id").and_then(serde_json::Value::as_str)
                != Some(self.device_id.as_str())
            || object.get("stream_id").and_then(serde_json::Value::as_str)
                != Some(self.stream_id.as_str())
            || object
                .get("core_session_id")
                .and_then(serde_json::Value::as_str)
                != Some(self.core_session_id.as_str())
            || object
                .get("connection_generation")
                .and_then(serde_json::Value::as_u64)
                != Some(self.connection_generation)
            || object
                .get("executor_generation")
                .and_then(serde_json::Value::as_u64)
                != Some(self.executor_generation)
            || object
                .get("interaction_generation")
                .and_then(serde_json::Value::as_u64)
                != Some(self.interaction_generation)
            || object
                .get("sample_rate")
                .and_then(serde_json::Value::as_u64)
                != Some(16_000)
            || object.get("channels").and_then(serde_json::Value::as_u64) != Some(1)
            || object
                .get("bits_per_sample")
                .and_then(serde_json::Value::as_u64)
                != Some(16)
            || ready_uplink_codec != self.uplink_codec
            || ready_downlink_codec != self.downlink_codec
            || ready_pre_skip != self.encoder_pre_skip_samples
            || ready_downlink_pre_skip != self.downlink_encoder_pre_skip_samples
            || !object
                .get("fields")
                .is_some_and(serde_json::Value::is_object)
        {
            return Err("主机媒体就绪回执与已签名设备租约不匹配。".into());
        }
        self.clock_uncertainty_us = object
            .get("clock_uncertainty_us")
            .and_then(serde_json::Value::as_u64);
        if self.clock_uncertainty_us.is_none() {
            return Err("主机媒体回执缺少设备时钟误差。".into());
        }
        self.capture_active = object
            .get("capture_active")
            .and_then(serde_json::Value::as_bool)
            .ok_or("主机媒体回执缺少采集状态。")?;
        Ok(())
    }

    /// close（关闭媒体通道）：先结束 WebSocket，再断开独立 SSH 会话。
    pub async fn close(mut self) -> Result<(), String> {
        let _ = tokio::time::timeout(Duration::from_millis(250), self.websocket.send_close()).await;
        self._connection.close().await
    }

    /// into_parts（拆分全双工通道）：读写各自独占一半 SSH 流，允许并行送入采集帧。
    pub fn into_parts(self) -> (SshMediaReader, SshMediaWriter, SshMediaSessionGuard) {
        let Self {
            websocket,
            _connection,
            ..
        } = self;
        let (reader, writer) = websocket.into_parts();
        (
            reader,
            writer,
            SshMediaSessionGuard {
                connection: Some(_connection),
            },
        )
    }
}

/// media_clock_response（时钟响应）：初始测量与运行期续测共用格式，不经过音频工作进程排队。
pub fn media_clock_response(request: &serde_json::Value, device_receive_us: u64, device_send_us: u64) -> Result<String, String> {
    if request.get("type").and_then(serde_json::Value::as_str) != Some("clock.sync.request")
        || request.get("protocol_version").and_then(serde_json::Value::as_u64) != Some(u64::from(MEDIA_PROTOCOL_VERSION))
        || device_send_us < device_receive_us {
        return Err("媒体时钟请求版本或设备读数无效。".into());
    }
    let sync_id = request.get("sync_id").and_then(serde_json::Value::as_str)
        .filter(|value| !value.is_empty() && value.len() <= 128).ok_or("媒体时钟测量编号无效。")?;
    let response = serde_json::json!({"type":"clock.sync.response","protocol_version":MEDIA_PROTOCOL_VERSION,
        "sync_id":sync_id,"device_receive_us":device_receive_us,"device_send_us":device_send_us});
    Ok(response.to_string())
}

/// SshMediaReader（SSH 媒体读取端）：单独消费服务端 WebSocket 帧。
pub struct SshMediaReader {
    stream: ReadHalf<Box<dyn AsyncDeviceStream>>, // stream（SSH WebSocket 只读半流）。
    closed: bool,                                 // closed（是否已读取对端关闭帧）。
    maximum: usize,
}

impl SshMediaReader {
    /// receive（接收服务端消息）：Ping（保活探测）由调用方提交给配对写端回应。
    pub async fn receive(&mut self) -> Result<SshMediaMessage, String> {
        if self.closed {
            return Ok(SshMediaMessage::Closed);
        }
        let (opcode, payload) = read_server_ws_frame_bounded(&mut self.stream, self.maximum).await?;
        match opcode {
            0x1 => String::from_utf8(payload)
                .map(SshMediaMessage::Text)
                .map_err(|_| "SSH WebSocket 文本控制消息不是 UTF-8。".to_string()),
            0x2 => Ok(SshMediaMessage::Binary(payload)),
            0x8 => {
                self.closed = true;
                Ok(SshMediaMessage::Closed)
            }
            0x9 => Ok(SshMediaMessage::Ping(payload)),
            0xa => Ok(SshMediaMessage::Pong(payload)),
            _ => Err("SSH WebSocket 收到不支持的帧操作码。".into()),
        }
    }
}

/// SshMediaWriter（SSH 媒体写入端）：对设备上行帧进行客户端掩码编码。
pub struct SshMediaWriter {
    stream: WriteHalf<Box<dyn AsyncDeviceStream>>, // stream（SSH WebSocket 只写半流）。
    closed: bool,                                  // closed（是否已写入关闭帧）。
    maximum: usize,
}

impl SshMediaWriter {
    /// send_text（发送控制消息）：用于时钟同步与有限控制指令。
    pub async fn send_text(&mut self, value: &str) -> Result<(), String> {
        if self.closed || value.len() > self.maximum {
            return Err("SSH WebSocket 控制消息状态或长度无效。".into());
        }
        write_client_ws_frame_bounded(&mut self.stream, 0x1, value.as_bytes(), self.maximum).await
    }

    /// send_binary（发送媒体负载）：按 RFC 6455 掩码后写入 SSH 通道。
    pub async fn send_binary(&mut self, value: &[u8]) -> Result<(), String> {
        if self.closed || value.is_empty() || value.len() > self.maximum {
            return Err("SSH 媒体帧为空或超过 WebSocket 单消息上限。".into());
        }
        write_client_ws_frame_bounded(&mut self.stream, 0x2, value, self.maximum).await
    }

    /// send_pong（回应保活探测）：回显主机 Ping 负载，最大 125 字节。
    pub async fn send_pong(&mut self, payload: &[u8]) -> Result<(), String> {
        if self.closed {
            return Err("SSH WebSocket 媒体写入端已关闭。".into());
        }
        write_client_ws_frame(&mut self.stream, 0xa, payload).await
    }

    /// send_close（关闭 WebSocket）：发送一次空负载关闭帧。
    pub async fn send_close(&mut self) -> Result<(), String> {
        if self.closed {
            return Ok(());
        }
        write_client_ws_frame(&mut self.stream, 0x8, &[]).await?;
        self.closed = true;
        Ok(())
    }
}

/// SshMediaSessionGuard（SSH 媒体会话守卫）：读写半流关闭后释放专用 SSH 会话。
pub struct SshMediaSessionGuard {
    connection: Option<SshDeviceConnection>, // connection（仅属于该媒体流的 SSH 连接）。
}

impl SshMediaSessionGuard {
    /// close（关闭 SSH 会话）：明确结束用于实时媒体的独立连接。
    pub async fn close(mut self) -> Result<(), String> {
        match self.connection.take() {
            Some(connection) => connection.close().await,
            None => Ok(()),
        }
    }
}

struct SshWebSocketStream {
    reader: ReadHalf<Box<dyn AsyncDeviceStream>>, // reader（SSH WebSocket 只读半流）。
    writer: WriteHalf<Box<dyn AsyncDeviceStream>>, // writer（SSH WebSocket 只写半流）。
    closed: bool,                                 // closed（是否已发送关闭帧或收到对端关闭）。
}

impl SshWebSocketStream {
    fn new(stream: Box<dyn AsyncDeviceStream>) -> Self {
        let (reader, writer) = io::split(stream);
        Self {
            reader,
            writer,
            closed: false,
        }
    }

    fn into_parts(self) -> (SshMediaReader, SshMediaWriter) {
        (
            SshMediaReader {
                stream: self.reader,
                closed: false,
                maximum: MAX_MEDIA_MESSAGE_BYTES,
            },
            SshMediaWriter {
                stream: self.writer,
                closed: false,
                maximum: MAX_MEDIA_MESSAGE_BYTES,
            },
        )
    }

    async fn send_frame(&mut self, opcode: u8, payload: &[u8]) -> Result<(), String> {
        if self.closed
            || !matches!(opcode, 0x1 | 0x2 | 0x8 | 0x9 | 0xa)
            || payload.len() > MAX_MEDIA_MESSAGE_BYTES
            || (opcode >= 0x8 && payload.len() > 125)
        {
            return Err("WebSocket 客户端帧状态或长度无效。".into());
        }
        write_client_ws_frame(&mut self.writer, opcode, payload).await
    }

    async fn receive_message(&mut self) -> Result<SshMediaMessage, String> {
        loop {
            if self.closed {
                return Ok(SshMediaMessage::Closed);
            }
            let (opcode, payload) = read_server_ws_frame(&mut self.reader).await?;
            match opcode {
                0x1 => {
                    return String::from_utf8(payload)
                        .map(SshMediaMessage::Text)
                        .map_err(|_| "SSH WebSocket 文本控制消息不是 UTF-8。".to_string())
                }
                0x2 => return Ok(SshMediaMessage::Binary(payload)),
                0x8 => {
                    self.closed = true;
                    return Ok(SshMediaMessage::Closed);
                }
                0x9 => self.send_frame(0xa, &payload).await?,
                0xa => continue,
                _ => return Err("SSH WebSocket 收到不支持的帧操作码。".into()),
            }
        }
    }

    async fn send_close(&mut self) -> Result<(), String> {
        if self.closed {
            return Ok(());
        }
        self.send_frame(0x8, &[]).await?;
        self.closed = true;
        Ok(())
    }
}

async fn write_client_ws_frame<W: AsyncWrite + Unpin>(
    stream: &mut W,
    opcode: u8,
    payload: &[u8],
) -> Result<(), String> {
    write_client_ws_frame_bounded(stream, opcode, payload, MAX_MEDIA_MESSAGE_BYTES).await
}

async fn write_client_ws_frame_bounded<W: AsyncWrite + Unpin>(stream: &mut W, opcode: u8, payload: &[u8], maximum: usize) -> Result<(), String> {
    if !matches!(opcode, 0x1 | 0x2 | 0x8 | 0x9 | 0xa)
        || payload.len() > maximum
        || (opcode >= 0x8 && payload.len() > 125)
    {
        return Err("WebSocket 客户端帧操作码或长度无效。".into());
    }
    let mask = rand::random::<[u8; 4]>();
    let mut header = Vec::with_capacity(14 + payload.len());
    header.push(0x80 | opcode); // FIN=1（单片帧），保留位为 0。
    match payload.len() {
        length @ 0..=125 => header.push(0x80 | length as u8),
        length @ 126..=65_535 => {
            header.push(0x80 | 126);
            header.extend_from_slice(&(length as u16).to_be_bytes());
        }
        length => {
            header.push(0x80 | 127);
            header.extend_from_slice(&(length as u64).to_be_bytes());
        }
    }
    header.extend_from_slice(&mask);
    // 帧头与掩码后的内容使用同一次写入，避免为短帧额外生成一笔 SSH 数据包。
    header.extend(
        payload
            .iter()
            .enumerate()
            .map(|(index, byte)| *byte ^ mask[index & 3]),
    );
    stream
        .write_all(&header)
        .await
        .map_err(|_| "SSH WebSocket 帧负载写入失败。".to_string())?;
    stream
        .flush()
        .await
        .map_err(|_| "SSH WebSocket 帧刷新失败。".to_string())
}

async fn read_server_ws_frame<R: AsyncRead + Unpin>(
    stream: &mut R,
) -> Result<(u8, Vec<u8>), String> {
    read_server_ws_frame_bounded(stream, MAX_MEDIA_MESSAGE_BYTES).await
}

async fn read_server_ws_frame_bounded<R: AsyncRead + Unpin>(stream: &mut R, maximum: usize) -> Result<(u8, Vec<u8>), String> {
    let mut prefix = [0_u8; 2];
    stream
        .read_exact(&mut prefix)
        .await
        .map_err(|_| "SSH WebSocket 对端已断开。".to_string())?;
    let fin = prefix[0] & 0x80 != 0;
    let opcode = prefix[0] & 0x0f;
    if !fin
        || prefix[0] & 0x70 != 0
        || prefix[1] & 0x80 != 0
        || !matches!(opcode, 0x1 | 0x2 | 0x8 | 0x9 | 0xa)
    {
        return Err("SSH WebSocket 服务端帧标志或操作码无效。".into());
    }
    let indicator = prefix[1] & 0x7f;
    let length = match indicator {
        value @ 0..=125 => value as u64,
        126 => {
            let value = stream
                .read_u16()
                .await
                .map_err(|_| "SSH WebSocket 长度字段截断。".to_string())?
                as u64;
            if value < 126 {
                return Err("SSH WebSocket 长度编码不是最短形式。".into());
            }
            value
        }
        127 => {
            let value = stream
                .read_u64()
                .await
                .map_err(|_| "SSH WebSocket 长度字段截断。".to_string())?;
            if value <= 65_535 || value >> 63 != 0 {
                return Err("SSH WebSocket 64 位长度编码无效。".into());
            }
            value
        }
        _ => unreachable!(),
    };
    if length > maximum as u64 || (opcode >= 0x8 && length > 125) {
        return Err("SSH WebSocket 服务端帧超过长度上限。".into());
    }
    let mut payload = vec![0_u8; length as usize];
    stream
        .read_exact(&mut payload)
        .await
        .map_err(|_| "SSH WebSocket 帧负载截断。".to_string())?;
    Ok((opcode, payload))
}

fn websocket_accept_value(key: &str) -> String {
    let material = format!("{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11");
    let digest = <Sha1 as Sha1Digest>::digest(material.as_bytes());
    base64::engine::general_purpose::STANDARD.encode(digest)
}

async fn read_http_header_bounded(
    stream: &mut dyn AsyncDeviceStream,
    limit: usize,
    error: &'static str,
) -> Result<Vec<u8>, String> {
    let mut response = Vec::with_capacity(1024);
    loop {
        if response.len() >= limit {
            return Err(error.into());
        }
        let byte = stream.read_u8().await.map_err(|_| error.to_string())?;
        response.push(byte);
        if response.ends_with(b"\r\n\r\n") {
            return Ok(response);
        }
    }
}

fn local_voice_upgrade_key(header: &[u8], token: &str) -> Result<String, String> {
    if token.len() != 64
        || !token
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
    {
        return Err("本机语音 WebSocket 转发票据无效。".into());
    }
    let text = std::str::from_utf8(header)
        .map_err(|_| "本机语音 WebSocket 握手头不是有效 UTF-8。".to_string())?;
    let mut lines = text.split("\r\n");
    let request = lines.next().ok_or("本机语音 WebSocket 握手缺少请求行。")?;
    if request != format!("GET /{token}/ws HTTP/1.1") {
        return Err("本机语音 WebSocket 只允许当前随机票据对应的固定路径。".into());
    }
    let mut upgrade = false;
    let mut connection_upgrade = false;
    let mut websocket_key = None;
    let mut websocket_version = None;
    let mut seen = std::collections::HashSet::new();
    for line in lines {
        if line.is_empty() {
            continue;
        }
        let (name, value) = line
            .split_once(':')
            .ok_or("本机语音 WebSocket 握手头字段格式无效。")?;
        if name.is_empty()
            || !name
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
            || value
                .bytes()
                .any(|byte| byte == b'\r' || byte == b'\n' || byte == 0)
        {
            return Err("本机语音 WebSocket 握手头包含无效字段。".into());
        }
        let lower = name.to_ascii_lowercase();
        let value = value.trim();
        if !seen.insert(lower.clone()) {
            return Err("本机语音 WebSocket 握手头不接受重复字段。".into());
        }
        match lower.as_str() {
            "upgrade" => upgrade = value.eq_ignore_ascii_case("websocket"),
            "connection" => {
                connection_upgrade = value
                    .split(',')
                    .any(|item| item.trim().eq_ignore_ascii_case("upgrade"))
            }
            "sec-websocket-key" => websocket_key = Some(value.to_owned()),
            "sec-websocket-version" => websocket_version = Some(value.to_owned()),
            "content-length" | "transfer-encoding" => {
                return Err("本机语音 WebSocket 握手不能带请求正文。".into())
            }
            _ => {}
        }
    }
    if !upgrade || !connection_upgrade || websocket_version.as_deref() != Some("13") {
        return Err("本机语音 WebSocket 握手升级字段无效。".into());
    }
    let key = websocket_key.ok_or("本机语音 WebSocket 握手缺少客户端随机键。")?;
    let decoded = base64::engine::general_purpose::STANDARD
        .decode(&key)
        .map_err(|_| "本机语音 WebSocket 客户端随机键无效。".to_string())?;
    if decoded.len() != 16 || base64::engine::general_purpose::STANDARD.encode(&decoded) != key {
        return Err("本机语音 WebSocket 客户端随机键长度或编码无效。".into());
    }
    Ok(key)
}

fn validate_voice_upgrade_response(response: &[u8], key: &str) -> Result<(), String> {
    let text = std::str::from_utf8(response)
        .map_err(|_| "服务端语音 WebSocket 响应头不是有效 HTTP。".to_string())?;
    let mut lines = text.split("\r\n");
    let status = lines
        .next()
        .ok_or("服务端语音 WebSocket 响应缺少状态行。")?;
    if status.split_ascii_whitespace().take(2).collect::<Vec<_>>() != ["HTTP/1.1", "101"] {
        return Err("服务端没有接受语音 WebSocket 升级。".into());
    }
    let expected_accept = websocket_accept_value(key);
    let mut accept = None;
    let mut upgrade = false;
    for line in lines {
        if line.is_empty() {
            continue;
        }
        let (name, value) = line
            .split_once(':')
            .ok_or("服务端语音 WebSocket 响应头字段格式无效。")?;
        match name.trim().to_ascii_lowercase().as_str() {
            "sec-websocket-accept" => {
                if accept.is_some() {
                    return Err("服务端语音 WebSocket 重复返回随机键校验值。".into());
                }
                accept = Some(value.trim().to_owned());
            }
            "upgrade" => upgrade = value.trim().eq_ignore_ascii_case("websocket"),
            _ => {}
        }
    }
    if !upgrade || accept.as_deref() != Some(expected_accept.as_str()) {
        return Err("服务端语音 WebSocket 随机键校验失败。".into());
    }
    Ok(())
}

fn encode_websocket_upgrade_request(
    path_and_query: &str,
    auth: &DeviceGatewayAuthHeaders,
    key: &str,
    gateway_port: u16,
) -> Result<Vec<u8>, String> {
    validate_gateway_auth_headers(auth)?;
    if path_and_query.len() > 2048
        || !(path_and_query.starts_with("/v1/media?") || path_and_query.starts_with("/v1/voice?")
            || path_and_query.starts_with("/v1/dsh-console?")
            || path_and_query.starts_with("/v1/observation?")
            || path_and_query.starts_with("/v2/control?") || path_and_query.starts_with("/v2/files?"))
        || !path_and_query.bytes().all(|byte| {
            byte.is_ascii_alphanumeric()
                || matches!(byte, b'/' | b'_' | b'-' | b'.' | b':' | b'?' | b'&' | b'=')
        })
    {
        return Err("SSH WebSocket 媒体路径或查询字段无效。".into());
    }
    let request = format!(
        concat!(
            "GET {} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\n",
            "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {}\r\n",
            "Sec-WebSocket-Version: 13\r\nX-Voice-Terminal-Device-Id: {}\r\n",
            "X-Voice-Terminal-Core-Session-Id: {}\r\nX-Voice-Terminal-Challenge: {}\r\n",
            "X-Voice-Terminal-Timestamp-Ms: {}\r\nX-Voice-Terminal-Signature: {}\r\n\r\n",
        ),
        path_and_query,
        gateway_port,
        key,
        auth.device_id,
        auth.core_session_id,
        auth.challenge,
        auth.timestamp_ms,
        auth.signature,
    );
    if request.len() > MAX_HEADER_BYTES {
        return Err("SSH WebSocket 握手头超过长度上限。".into());
    }
    Ok(request.into_bytes())
}

async fn read_websocket_upgrade_response(
    stream: &mut dyn AsyncDeviceStream,
    key: &str,
) -> Result<(), String> {
    let mut response = Vec::with_capacity(1024);
    loop {
        if response.len() >= MAX_HEADER_BYTES {
            return Err("SSH WebSocket 握手响应头超过长度上限。".into());
        }
        let byte = stream
            .read_u8()
            .await
            .map_err(|_| "SSH WebSocket 握手响应读取失败。".to_string())?;
        response.push(byte);
        if response.ends_with(b"\r\n\r\n") {
            break;
        }
    }
    let text = std::str::from_utf8(&response)
        .map_err(|_| "SSH WebSocket 握手响应不是 ASCII HTTP。".to_string())?;
    let mut lines = text.split("\r\n");
    let status = lines.next().ok_or("SSH WebSocket 握手响应缺少状态行。")?;
    let mut status_parts = status.split_ascii_whitespace();
    if status_parts.next() != Some("HTTP/1.1") || status_parts.next() != Some("101") {
        return Err("主机未接受 SSH WebSocket 媒体升级。".into());
    }
    let mut accept = None;
    let mut upgrade = false;
    let mut connection_upgrade = false;
    for line in lines {
        if line.is_empty() {
            break;
        }
        let Some((name, value)) = line.split_once(':') else {
            return Err("SSH WebSocket 握手响应头格式无效。".into());
        };
        let name = name.trim().to_ascii_lowercase();
        let value = value.trim();
        match name.as_str() {
            "sec-websocket-accept" => {
                if accept.replace(value.to_string()).is_some() {
                    return Err("SSH WebSocket 握手响应包含重复 accept 字段。".into());
                }
            }
            "upgrade" => upgrade = value.eq_ignore_ascii_case("websocket"),
            "connection" => {
                connection_upgrade = value
                    .split(',')
                    .any(|token| token.trim().eq_ignore_ascii_case("upgrade"));
            }
            _ => {}
        }
    }
    if accept.as_deref() != Some(websocket_accept_value(key).as_str())
        || !upgrade
        || !connection_upgrade
    {
        return Err("SSH WebSocket 握手响应校验失败。".into());
    }
    Ok(())
}

/// device_credential_reference（设备凭据引用）：稳定 ID 只以摘要进入凭据名。
pub fn device_credential_reference(device_id: &str) -> Result<String, String> {
    crate::device_config::credential_reference_for_device(device_id)
}

/// create_device_identity（生成设备 SSH 身份）：使用操作系统熵源生成 Ed25519 密钥。
pub fn create_device_identity(device_id: &str) -> Result<SshDeviceIdentity, String> {
    create_device_identity_in(None, device_id)
}

/// create_device_identity_in（项目数据目录内的设备身份操作；None 只用于旧调用兼容）。
pub fn create_device_identity_in(
    data: Option<&Path>,
    device_id: &str,
) -> Result<SshDeviceIdentity, String> {
    let credential_ref = device_credential_reference(device_id)?;
    let mut rng = rand::rng();
    let private_key = PrivateKey::random(&mut rng, Algorithm::Ed25519)
        .map_err(|_| "系统随机数服务无法生成设备 SSH 密钥。".to_string())?;
    let private_openssh = private_key
        .to_openssh(LineEnding::LF)
        .map_err(|_| "设备 SSH 私钥编码失败。".to_string())?;
    let public_key = private_key
        .public_key()
        .to_openssh()
        .map_err(|_| "设备 SSH 公钥编码失败。".to_string())?;
    let fingerprint = private_key
        .public_key()
        .fingerprint(HashAlg::Sha256)
        .to_string();
    crate::credentials::store_device_ssh_key_at(data, &credential_ref, private_openssh.as_str())?;
    Ok(SshDeviceIdentity {
        credential_ref,
        public_key,
        fingerprint,
    })
}

/// device_identity_status（读取本机 SSH 公钥）：不返回私钥，不修改凭据库。
pub fn device_identity_status(device_id: &str) -> Result<Option<SshDeviceIdentity>, String> {
    device_identity_status_in(None, device_id)
}

/// device_identity_status_in（项目数据目录内的设备身份操作；None 只用于旧调用兼容）。
pub fn device_identity_status_in(
    data: Option<&Path>,
    device_id: &str,
) -> Result<Option<SshDeviceIdentity>, String> {
    let credential_ref = device_credential_reference(device_id)?;
    if !crate::credentials::has_device_ssh_key_at(data, &credential_ref)? {
        return Ok(None);
    }
    let private_key = crate::credentials::load_device_ssh_key_at(data, &credential_ref)?;
    let private_key = PrivateKey::from_openssh(private_key.as_str())
        .map_err(|_| "本机存储中的设备 SSH 私钥无法读取。".to_string())?;
    let public_key = private_key
        .public_key()
        .to_openssh()
        .map_err(|_| "设备 SSH 公钥编码失败。".to_string())?;
    let fingerprint = private_key
        .public_key()
        .fingerprint(HashAlg::Sha256)
        .to_string();
    Ok(Some(SshDeviceIdentity {
        credential_ref,
        public_key,
        fingerprint,
    }))
}

/// sign_device_pairing_challenge（签署 OPAQUE 配对挑战）：仅由原生层读取本机设备密钥。
pub fn sign_device_pairing_challenge(device_id: &str, message: &[u8]) -> Result<String, String> {
    sign_device_pairing_challenge_in(None, device_id, message)
}

/// sign_device_pairing_challenge_in（项目数据目录内的设备身份操作；None 只用于旧调用兼容）。
pub fn sign_device_pairing_challenge_in(
    data: Option<&Path>,
    device_id: &str,
    message: &[u8],
) -> Result<String, String> {
    let credential_ref = device_credential_reference(device_id)?;
    let private_key_text = crate::credentials::load_device_ssh_key_at(data, &credential_ref)?;
    let private_key = PrivateKey::from_openssh(private_key_text.as_str())
        .map_err(|_| "本机设备 SSH 私钥无法读取。".to_string())?;
    if private_key.algorithm() != Algorithm::Ed25519 || private_key.is_encrypted() {
        return Err("本机配对身份必须是未加密的 Ed25519 设备密钥。".into());
    }
    let keypair = private_key
        .key_data()
        .ed25519()
        .ok_or_else(|| "本机配对身份不是 Ed25519 密钥。".to_string())?;
    let signing_key = SigningKey::from_bytes(keypair.private.as_ref());
    Ok(base64::engine::general_purpose::STANDARD.encode(signing_key.sign(message).to_bytes()))
}

/// delete_device_identity（撤销本机 SSH 身份）：只移除对应凭据库条目。
pub fn delete_device_identity(device_id: &str) -> Result<(), String> {
    delete_device_identity_in(None, device_id)
}

/// delete_device_identity_in（项目数据目录内的设备身份操作；None 只用于旧调用兼容）。
pub fn delete_device_identity_in(data: Option<&Path>, device_id: &str) -> Result<(), String> {
    let reference = device_credential_reference(device_id)?;
    crate::credentials::delete_device_ssh_key_at(data, &reference)
}

fn parse_transport_private_key(private_key_openssh: &str) -> Result<PrivateKey, String> {
    let private_key = PrivateKey::from_openssh(private_key_openssh)
        .map_err(|_| "SSH 登录密钥无法解析；只接受未加密的 OpenSSH Ed25519 私钥。".to_string())?;
    if private_key.algorithm() != Algorithm::Ed25519 || private_key.is_encrypted() {
        return Err("SSH 登录密钥必须是未加密的 Ed25519 OpenSSH 私钥。".into());
    }
    Ok(private_key)
}

fn transport_credential_reference(fingerprint: &str) -> Result<String, String> {
    let encoded = fingerprint
        .strip_prefix("SHA256:")
        .ok_or_else(|| "SSH 登录密钥指纹格式无效。".to_string())?;
    let digest = base64::engine::general_purpose::STANDARD_NO_PAD
        .decode(encoded)
        .map_err(|_| "SSH 登录密钥指纹格式无效。".to_string())?;
    if digest.len() != 32 {
        return Err("SSH 登录密钥指纹长度无效。".into());
    }
    let suffix = digest
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    Ok(format!("VoiceTerminal/ssh-transport/{suffix}"))
}

#[cfg(windows)]
fn read_transport_key_file(path: &Path) -> Result<Zeroizing<Vec<u8>>, String> {
    use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
    const MAX_PRIVATE_KEY_BYTES: u64 = 64 * 1024; // MAX_PRIVATE_KEY_BYTES（登录私钥文件上限，字节）。
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400; // FILE_ATTRIBUTE_REPARSE_POINT（Windows 链接属性）。
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000; // FILE_FLAG_OPEN_REPARSE_POINT（打开链接本身而非跟随）。

    if !path.is_absolute()
        || path
            .components()
            .any(|part| matches!(part, std::path::Component::ParentDir))
    {
        return Err("SSH 登录密钥路径必须是无父目录跳转的绝对路径。".into());
    }
    let absolute = path.to_path_buf();
    for component in absolute.ancestors() {
        let metadata = fs::symlink_metadata(component)
            .map_err(|_| "SSH 登录密钥路径不存在或不可读取。".to_string())?;
        if crate::workspace::metadata_reparse(&metadata) {
            return Err("SSH 登录密钥路径包含符号链接或重解析点。".into());
        }
    }

    let metadata = fs::symlink_metadata(&absolute)
        .map_err(|_| "SSH 登录密钥文件不存在或不可读取。".to_string())?;
    if crate::workspace::metadata_reparse(&metadata)
        || !metadata.is_file()
        || metadata.len() == 0
        || metadata.len() > MAX_PRIVATE_KEY_BYTES
    {
        return Err("SSH 登录密钥必须是 1 至 65536 字节的普通文件，不能是链接。".into());
    }
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(&absolute)
        .map_err(|_| "无法打开 SSH 登录密钥文件。".to_string())?;
    let opened = file
        .metadata()
        .map_err(|_| "无法检查 SSH 登录密钥文件。".to_string())?;
    if !opened.is_file()
        || opened.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
        || opened.len() == 0
        || opened.len() > MAX_PRIVATE_KEY_BYTES
    {
        return Err("SSH 登录密钥打开后类型、链接或大小无效。".into());
    }
    let mut bytes = Zeroizing::new(Vec::with_capacity(opened.len() as usize));
    file.take(MAX_PRIVATE_KEY_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "读取 SSH 登录密钥文件失败。".to_string())?;
    if bytes.is_empty() || bytes.len() as u64 > MAX_PRIVATE_KEY_BYTES {
        return Err("SSH 登录密钥文件为空或超过 65536 字节。".into());
    }
    Ok(bytes)
}

/// import_transport_identity（导入 SSH 登录身份）：私钥只在原生层读取并保存到当前用户凭据库。
pub fn import_transport_identity(path: &Path) -> Result<SshTransportIdentity, String> {
    import_transport_identity_in(None, path)
}

/// import_transport_identity_in（项目数据目录内的设备身份操作；None 只用于旧调用兼容）。
pub fn import_transport_identity_in(
    data: Option<&Path>,
    path: &Path,
) -> Result<SshTransportIdentity, String> {
    #[cfg(windows)]
    {
        let bytes = read_transport_key_file(path)?;
        let text = std::str::from_utf8(&bytes)
            .map_err(|_| "SSH 登录密钥必须是 UTF-8 编码的 OpenSSH 私钥文件。".to_string())?;
        let private_key = parse_transport_private_key(text)?;
        let public_key = private_key
            .public_key()
            .to_openssh()
            .map_err(|_| "SSH 登录公钥编码失败。".to_string())?;
        let fingerprint = private_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let credential_ref = transport_credential_reference(&fingerprint)?;
        let private_key_openssh = Zeroizing::new(
            private_key
                .to_openssh(LineEnding::LF)
                .map_err(|_| "SSH 登录私钥规范化失败。".to_string())?,
        );
        crate::credentials::store_device_ssh_key_at(
            data,
            &credential_ref,
            private_key_openssh.as_str(),
        )?;
        Ok(SshTransportIdentity {
            credential_ref,
            public_key,
            fingerprint,
        })
    }
    #[cfg(not(windows))]
    {
        let _ = path;
        Err("SSH 登录密钥导入仅支持 Windows 客户端。".into())
    }
}

/// transport_identity_status（读取 SSH 登录公钥）：只回传公钥和指纹，不返回私钥。
pub fn transport_identity_status(
    credential_ref: &str,
) -> Result<Option<SshTransportIdentity>, String> {
    transport_identity_status_in(None, credential_ref)
}

/// transport_identity_status_in（项目数据目录内的设备身份操作；None 只用于旧调用兼容）。
pub fn transport_identity_status_in(
    data: Option<&Path>,
    credential_ref: &str,
) -> Result<Option<SshTransportIdentity>, String> {
    if !credential_ref.starts_with("VoiceTerminal/ssh-transport/") {
        return Err("SSH 登录密钥凭据引用无效。".into());
    }
    if !crate::credentials::has_device_ssh_key_at(data, credential_ref)? {
        return Ok(None);
    }
    let private_key_text = crate::credentials::load_device_ssh_key_at(data, credential_ref)?;
    let private_key = parse_transport_private_key(private_key_text.as_str())?;
    let fingerprint = private_key
        .public_key()
        .fingerprint(HashAlg::Sha256)
        .to_string();
    if transport_credential_reference(&fingerprint)? != credential_ref {
        return Err("SSH 登录凭据与其确定性引用不匹配。".into());
    }
    let public_key = private_key
        .public_key()
        .to_openssh()
        .map_err(|_| "SSH 登录公钥编码失败。".to_string())?;
    Ok(Some(SshTransportIdentity {
        credential_ref: credential_ref.to_string(),
        public_key,
        fingerprint,
    }))
}

/// delete_transport_identity（删除 SSH 登录密钥）：仅删除指定本机凭据条目。
pub fn delete_transport_identity(credential_ref: &str) -> Result<(), String> {
    delete_transport_identity_in(None, credential_ref)
}

/// delete_transport_identity_in（项目数据目录内的设备身份操作；None 只用于旧调用兼容）。
pub fn delete_transport_identity_in(
    data: Option<&Path>,
    credential_ref: &str,
) -> Result<(), String> {
    let suffix = credential_ref.strip_prefix("VoiceTerminal/ssh-transport/");
    if !suffix.is_some_and(|suffix| {
        suffix.len() == 64
            && suffix
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    }) {
        return Err("SSH 登录密钥凭据引用无效。".into());
    }
    crate::credentials::delete_device_ssh_key_at(data, credential_ref)
}

#[derive(Clone)]
struct LoopbackHostKeyHandler {
    observed: Arc<Mutex<Option<russh::keys::PublicKey>>>, // observed（本机运行服务在握手中证明持有的公钥）。
}

impl client::Handler for LoopbackHostKeyHandler {
    type Error = russh::Error;
    async fn check_server_key(
        &mut self,
        key: &PublicKeyOrCertificate,
    ) -> Result<bool, Self::Error> {
        if key.public_key().algorithm() != Algorithm::Ed25519 {
            return Ok(false);
        }
        if let Ok(mut observed) = self.observed.lock() {
            *observed = Some(key.public_key().clone());
            Ok(true)
        } else {
            Ok(false)
        }
    }
}

/// probe_loopback_host_public_key（运行中服务公钥）：仅本机回环，固定 Ed25519，不认证或执行命令。
pub async fn probe_loopback_host_public_key(
    port: u16,
    timeout: Duration,
) -> Result<russh::keys::PublicKey, String> {
    if port == 0 || timeout.is_zero() || timeout > Duration::from_secs(10) {
        return Err("本机 SSH 主机身份探测端口或时限无效。".into());
    }
    let observed = Arc::new(Mutex::new(None));
    let handler = LoopbackHostKeyHandler {
        observed: observed.clone(),
    };
    let mut config = client::Config::default();
    config.preferred.key = std::borrow::Cow::Owned(vec![Algorithm::Ed25519]);
    config.preferred.host_key_certificates = std::borrow::Cow::Borrowed(&[]);
    let handle = tokio::time::timeout(
        timeout,
        client::connect(Arc::new(config), ("127.0.0.1", port), handler),
    )
    .await
    .map_err(|_| "读取本机 SSH 主机公钥超时。".to_string())?
    .map_err(|_| {
        "无法从运行中的本机 SSH 服务取得 Ed25519 主机公钥；请检查服务实际监听和算法配置。"
            .to_string()
    })?;
    // disconnect（协议断开）有界等待，密钥交换结束后不进入账户认证。
    let _ = tokio::time::timeout(
        Duration::from_millis(200),
        handle.disconnect(Disconnect::ByApplication, "", ""),
    )
    .await;
    let key = observed
        .lock()
        .map_err(|_| "本机 SSH 主机公钥状态不可用。".to_string())?
        .clone();
    key.ok_or_else(|| "本机 SSH 服务没有提供受支持的主机公钥。".to_string())
}

#[derive(Clone)]
struct ProbeHostKeyHandler {
    observed: Arc<Mutex<Option<String>>>, // observed（未确认主机密钥候选）。
}

impl client::Handler for ProbeHostKeyHandler {
    type Error = russh::Error;

    async fn check_server_key(
        &mut self,
        server_public_key: &PublicKeyOrCertificate,
    ) -> Result<bool, Self::Error> {
        let fingerprint = server_public_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        if let Ok(mut observed) = self.observed.lock() {
            *observed = Some(fingerprint);
            Ok(true)
        } else {
            Ok(false)
        }
    }
}

/// probe_host_key（读取候选主机指纹）：不认证、不执行命令、不自动建立信任。
pub async fn probe_host_key(address: &str, port: u16, timeout: Duration) -> Result<String, String> {
    let address_ok = !address.is_empty()
        && address.len() <= 255
        && address.trim() == address
        && address.bytes().all(|byte| {
            byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'-' | b'_' | b':' | b'[' | b']')
        });
    if !address_ok || port == 0 || timeout.is_zero() || timeout > Duration::from_secs(60) {
        return Err("SSH 主机探测地址、端口或超时无效。".into());
    }
    let observed = Arc::new(Mutex::new(None));
    let handler = ProbeHostKeyHandler {
        observed: observed.clone(),
    };
    let config = Arc::new(client::Config::default());
    let handle = tokio::time::timeout(timeout, client::connect(config, (address, port), handler))
        .await
        .map_err(|_| "SSH 主机指纹探测超时。".to_string())?
        .map_err(|_| "无法读取 SSH 主机候选指纹。".to_string())?;
    let fingerprint = observed
        .lock()
        .map_err(|_| "SSH 主机指纹暂存不可用。".to_string())?
        .clone()
        .ok_or_else(|| "SSH 握手未提供主机指纹。".to_string())?;
    handle
        .disconnect(Disconnect::ByApplication, "host key probe complete", "")
        .await
        .map_err(|_| "SSH 主机指纹探测会话关闭失败。".to_string())?;
    Ok(fingerprint)
}

#[derive(Clone)]
struct PinnedHostHandler {
    expected_fingerprint: String, // expected_fingerprint（已确认的主机指纹）。
    bridge_stderr: Arc<Mutex<Vec<u8>>>, // bridge_stderr（固定桥接的有界错误输出，只保留在当前连接内存）。
    host_key_rejected: Arc<AtomicBool>, // host_key_rejected（主机确实返回了与已配对身份不同的公钥）。
}

impl client::Handler for PinnedHostHandler {
    type Error = russh::Error;

    async fn check_server_key(
        &mut self,
        server_public_key: &PublicKeyOrCertificate,
    ) -> Result<bool, Self::Error> {
        let matches = host_fingerprint_matches(
            server_public_key,
            &self.expected_fingerprint,
        );
        if !matches { self.host_key_rejected.store(true, Ordering::Release); }
        Ok(matches)
    }

    async fn extended_data(
        &mut self,
        _channel: russh::ChannelId,
        ext: u32,
        data: &[u8],
        _session: &mut client::Session,
    ) -> Result<(), Self::Error> {
        if ext == 1 {
            if let Ok(mut error) = self.bridge_stderr.lock() {
                let remaining = 4096_usize.saturating_sub(error.len());
                error.extend_from_slice(&data[..data.len().min(remaining)]);
            }
        }
        Ok(())
    }
}

fn host_fingerprint_matches(server_public_key: &PublicKeyOrCertificate, expected: &str) -> bool {
    server_public_key
        .public_key()
        .fingerprint(HashAlg::Sha256)
        .to_string()
        == expected
}

fn device_ssh_client_config() -> client::Config {
    client::Config {
        nodelay: true, // 小控制帧与截图容量通知直接发送，不等待 TCP 合包计时器。
        keepalive_interval: Some(Duration::from_secs(15)),
        keepalive_max: 3,
        ..Default::default()
    }
}

/// SshDeviceConnection（SSH 设备连接）：持有一个固定主机的已认证 SSH 会话。
pub struct SshDeviceConnection {
    handle: client::Handle<PinnedHostHandler>, // handle（已验证 SSH 会话）。
    target: SshDeviceTarget,                   // target（不可在会话中途替换的主机身份）。
    bridge_stderr: Arc<Mutex<Vec<u8>>>, // bridge_stderr（本条 SSH 连接最多四千字节的固定桥接拒绝原因）。
    management_open: Option<(RemoteManagementOpenRequest, std::time::Instant)>, // management_open（本条 SSH 连接复用的管理租约申请及本机到期时间）。
    management_release: Option<(String, String, String)>, // 现有握手交接的版本、构建与本体实例。
    management_reuse_allowed: bool, // management_reuse_allowed（服务端明确声明连续请求逐次核验信任后才复用通道）。
    management_channel:
        tokio::sync::Mutex<Option<(Box<dyn AsyncDeviceStream>, RemoteManagementOpenResponse)>>, // management_channel（同一租约下持续复用的独立管理通道）。
}

impl SshDeviceConnection {
    async fn open_business_websocket(&self, path: &str, auth: &DeviceGatewayAuthHeaders, timeout: Duration)
        -> Result<SshWebSocketStream, String> {
        let key = base64::engine::general_purpose::STANDARD.encode(rand::random::<[u8;16]>());
        let request = encode_websocket_upgrade_request(path, auth, &key, self.target.gateway_port)?;
        tokio::time::timeout(timeout, async {
            let mut stream = self.open_fixed_bridge(CONTROL_BRIDGE_MARKER).await?;
            stream.write_all(&request).await.map_err(|_| "长期业务握手写入失败。")?;
            stream.flush().await.map_err(|_| "长期业务握手刷新失败。")?;
            read_websocket_upgrade_response(stream.as_mut(), &key).await?;
            Ok(SshWebSocketStream::new(stream))
        }).await.map_err(|_| "长期业务握手超时。".to_string())?
    }
    /// connect（连接）：仅允许已固定主机和 Windows 凭据库返回的密钥。
    pub async fn connect(
        target: SshDeviceTarget,
        private_key_openssh: &str,
        timeout: Duration,
    ) -> Result<Self, String> {
        target.validate()?;
        if timeout.is_zero() || timeout > Duration::from_secs(60) {
            return Err("SSH 连接超时必须在 1 至 60 秒之间。".into());
        }
        if private_key_openssh.is_empty() || private_key_openssh.len() > 64 * 1024 {
            return Err("本机存储中的 SSH 私钥为空或超过大小上限。".into());
        }
        let private_key = PrivateKey::from_openssh(private_key_openssh)
            .map_err(|_| "本机存储中的 SSH 私钥格式无效或需要口令。".to_string())?;
        if private_key.is_encrypted() {
            return Err("SSH 私钥须在写入本机加密存储前完成本机解锁。".into());
        }

        let bridge_stderr = Arc::new(Mutex::new(Vec::new()));
        let host_key_rejected = Arc::new(AtomicBool::new(false));
        let handler = PinnedHostHandler {
            expected_fingerprint: target.host_key_sha256.clone(),
            bridge_stderr: bridge_stderr.clone(),
            host_key_rejected: host_key_rejected.clone(),
        };
        let config = Arc::new(device_ssh_client_config());
        let mut handle = tokio::time::timeout(
            timeout,
            client::connect(config, (target.address.as_str(), target.port), handler),
        )
        .await
        .map_err(|_| "SSH 连接或主机指纹验证超时。".to_string())?
        .map_err(|_| if host_key_rejected.load(Ordering::Acquire) {
            "服务端主机密钥已变化，自动连接已暂停；请使用有效配对码重新配对。".to_string()
        } else { "SSH 连接失败，请检查服务端和网络。".to_string() })?;

        let key = PrivateKeyWithHashAlg::new(Arc::new(private_key), Some(HashAlg::Sha256));
        let auth = tokio::time::timeout(
            timeout,
            handle.authenticate_publickey(target.username.clone(), key),
        )
        .await
        .map_err(|_| "SSH 公钥认证超时。".to_string())?
        .map_err(|_| "SSH 公钥认证失败。".to_string())?;
        if !matches!(auth, AuthResult::Success) {
            let _ = handle
                .disconnect(
                    Disconnect::ByApplication,
                    "device authentication failed",
                    "",
                )
                .await;
            return Err("SSH 公钥未获主机接受。".into());
        }
        Ok(Self {
            handle,
            target,
            bridge_stderr,
            management_open: None,
            management_release: None,
            management_reuse_allowed: false,
            management_channel: tokio::sync::Mutex::new(None),
        })
    }

    /// is_closed（检查认证 SSH 会话是否已被传输层关闭）：复用 russh（Rust SSH 库）连接代次事实。
    pub fn is_closed(&self) -> bool {
        self.handle.is_closed()
    }

    // bridge_failure（专用单通道失败说明）：不把错误输出混入文件或网页协议，也不另写日志。
    fn bridge_failure(&self, fallback: &str) -> String {
        let reason = self.bridge_stderr.lock().ok().map(|bytes| {
            crate::system_text::diagnostic(&bytes).chars()
                .map(|ch| if ch.is_control() { ' ' } else { ch })
                .take(512).collect::<String>().trim().to_owned()
        }).unwrap_or_default();
        if reason.is_empty() { fallback.to_owned() }
        else { format!("SSH（安全远程连接）受限桥接未就绪：{reason}") }
    }

    /// open_fixed_bridge（打开固定桥接）：只允许产品内置的控制、媒体、管理或文件标记。
    async fn open_fixed_bridge(
        &self,
        marker: &'static str,
    ) -> Result<Box<dyn AsyncDeviceStream>, String> {
        if !matches!(
            marker,
            CONTROL_BRIDGE_MARKER
                | MEDIA_BRIDGE_MARKER
                | MANAGEMENT_BRIDGE_MARKER
                | FILE_BRIDGE_MARKER
        ) {
            return Err("SSH 桥接标记不在固定白名单中。".into());
        }
        let channel = self
            .handle
            .channel_open_session()
            .await
            .map_err(|_| "无法打开受限 SSH 桥接会话。".to_string())?;
        channel
            .exec(true, marker.as_bytes())
            .await
            .map_err(|_| "受限 SSH 桥接命令被主机拒绝。".to_string())?;
        Ok(Box::new(channel.into_stream()))
    }

    /// post_json（提交控制请求）：经固定 SSH exec（远程执行）桥接进入主机回环网关。
    pub async fn post_json(
        &self,
        path: &str,
        body: &serde_json::Value,
        timeout: Duration,
    ) -> Result<GatewayResponse, String> {
        self.post_json_with_auth(path, body, None, timeout).await
    }

    async fn post_json_with_auth(
        &self,
        path: &str,
        body: &serde_json::Value,
        auth: Option<&DeviceGatewayAuthHeaders>,
        timeout: Duration,
    ) -> Result<GatewayResponse, String> {
        let request = encode_http_request(path, body, auth)?;
        if timeout.is_zero() || timeout > Duration::from_secs(600) {
            return Err("网关请求超时必须在 1 至 600 秒之间。".into());
        }
        let operation = async {
            let mut stream = self.open_fixed_bridge(CONTROL_BRIDGE_MARKER).await?;
            stream
                .write_all(&request)
                .await
                .map_err(|_| "SSH 业务请求写入失败。".to_string())?;
            // HTTP（超文本传输协议）请求带 Content-Length；客户端不提前发送 SSH EOF，
            // 以免关闭桥接双向流。收到完整响应后由本机网关关闭连接。
            let mut response = Vec::with_capacity(4096);
            let mut chunk = [0_u8; 8192];
            loop {
                let read = stream
                    .read(&mut chunk)
                    .await
                    .map_err(|_| "SSH 业务回执读取失败。".to_string())?;
                if read == 0 {
                    break;
                }
                let limit = MAX_RESPONSE_BYTES + MAX_HEADER_BYTES + 4;
                if response.len().saturating_add(read) > limit {
                    return Err("SSH 业务回执超过大小上限。".into());
                }
                response.extend_from_slice(&chunk[..read]);
            }
            parse_http_response(&response)
        };
        tokio::time::timeout(timeout, operation)
            .await
            .map_err(|_| "SSH 业务请求等待回执超时。".to_string())?
    }

    /// management_exchange（独立管理请求）：一条固定 SSH 会话交换管理租约与单个请求行。
    async fn management_exchange(
        &mut self,
        proposed_open: &RemoteManagementOpenRequest,
        request: &RemoteManagementRequest,
        timeout: Duration,
    ) -> Result<RemoteManagementResponse, String> {
        request.validate()?;
        if timeout.is_zero() || timeout > Duration::from_secs(600) {
            return Err("独立管理请求超时必须在 1 至 600 秒之间。".into());
        }
        let open_request = match &self.management_open {
            Some((request, deadline))
                if *deadline > std::time::Instant::now()
                    && request.target_host_id == proposed_open.target_host_id
                    && request.client_device_id == proposed_open.client_device_id =>
            {
                request.clone()
            }
            _ => proposed_open.clone(),
        };
        let cached = self
            .management_channel
            .get_mut()
            .take()
            .filter(|(_, opened)| opened.request_id == open_request.request_id);
        let operation = async {
            let (mut stream, opened) = if let Some(cached) = cached {
                cached
            } else {
                let mut stream = self.open_fixed_bridge(MANAGEMENT_BRIDGE_MARKER).await?;
                write_management_line(&mut *stream, &open_request, MAX_REQUEST_BYTES).await?;
                let opened: RemoteManagementOpenResponse =
                    read_management_line(&mut *stream, MAX_RESPONSE_BYTES).await?;
                if opened.protocol_version != DEVICE_MANAGEMENT_PROTOCOL_VERSION
                    || opened.request_id != open_request.request_id
                    || opened.target_host_id != open_request.target_host_id
                    || opened.client_device_id != open_request.client_device_id
                    || opened.session_generation == 0
                    || opened.expires_at_ms <= unix_timestamp_ms()?
                    || opened.product_version != env!("CARGO_PKG_VERSION")
                    || opened.build.is_empty() || opened.native_instance_id.is_empty()
                {
                    return Err("服务端管理会话回执与请求身份或时效不匹配。".into());
                }
                self.management_release = Some((opened.product_version.clone(), opened.build.clone(), opened.native_instance_id.clone()));
                // 提前十秒换租约，不在有副作用请求失败后自动重发。
                let remaining_ms = opened.expires_at_ms.saturating_sub(unix_timestamp_ms()?);
                self.management_open = Some((
                    open_request.clone(),
                    std::time::Instant::now()
                        + Duration::from_millis(
                            remaining_ms.min(15 * 60 * 1000).saturating_sub(10_000),
                        ),
                ));
                (stream, opened)
            };
            let mut operation_request = request.clone();
            operation_request.session_generation = opened.session_generation;
            write_management_line(&mut *stream, &operation_request, MAX_REQUEST_BYTES).await?;
            let response: RemoteManagementResponse =
                read_management_line(&mut *stream, MAX_RESPONSE_BYTES).await?;
            if response.protocol_version != DEVICE_MANAGEMENT_PROTOCOL_VERSION
                || response.request_id != request.request_id
                || response.target_host_id != request.target_host_id
                || response.session_generation != opened.session_generation
                || response.operation != request.operation
                || !(100..=599).contains(&response.status)
            {
                return Err("服务端管理回执与请求编号、目标、会话或操作不匹配。".into());
            }
            let notice = crate::device_management_contract::ConnectionNotice::from_response(
                &response, &open_request.target_host_id, &open_request.client_device_id)?;
            if request.operation == "management.status" || notice.is_some() {
                self.management_reuse_allowed =
                    (response.status == 200 || notice.is_some()) && response.body["persistent_management"] == true;
            }
            if self.management_reuse_allowed {
                *self.management_channel.get_mut() = Some((stream, opened));
            }
            Ok(response)
        };
        tokio::time::timeout(timeout, operation)
            .await
            .map_err(|_| "SSH 独立管理请求等待回执超时。".to_string())?
    }

    async fn open_websocket(
        &self,
        path_and_query: &str,
        auth: &DeviceGatewayAuthHeaders,
        timeout: Duration,
    ) -> Result<SshWebSocketStream, String> {
        if timeout.is_zero() || timeout > Duration::from_secs(60) {
            return Err("SSH WebSocket 握手时限必须在 1 至 60 秒之间。".into());
        }
        let target_port = self.target.gateway_port;
        let key = base64::engine::general_purpose::STANDARD.encode(rand::random::<[u8; 16]>());
        let request = encode_websocket_upgrade_request(path_and_query, auth, &key, target_port)?;
        let operation = async {
            let mut stream = self.open_fixed_bridge(MEDIA_BRIDGE_MARKER).await?;
            stream
                .write_all(&request)
                .await
                .map_err(|_| "SSH WebSocket 握手请求写入失败。".to_string())?;
            stream
                .flush()
                .await
                .map_err(|_| "SSH WebSocket 握手请求刷新失败。".to_string())?;
            read_websocket_upgrade_response(stream.as_mut(), &key).await?;
            Ok(SshWebSocketStream::new(stream))
        };
        tokio::time::timeout(timeout, operation)
            .await
            .map_err(|_| "SSH WebSocket 媒体通道建立超时。".to_string())?
    }

    /// close（关闭）：显式关闭 SSH 会话，不迁移或重放未确认任务。
    pub async fn close(&self) -> Result<(), String> {
        self.handle
            .disconnect(Disconnect::ByApplication, "device session closed", "")
            .await
            .map_err(|_| "SSH 会话关闭失败。".into())
    }
}

/// SshDeviceManager（SSH 设备管理器）：串行管理一条当前信任主机连接。
#[derive(Default)]
pub struct SshDeviceManager {
    #[cfg(test)]
    material_timings: std::sync::Mutex<std::collections::BTreeMap<String, [f64; 3]>>,
    key_root: Mutex<Option<PathBuf>>, // key_root（当前工作区的项目私钥目录根；不使用用户目录）。
    connection: tokio::sync::Mutex<Option<Arc<ConnectedDeviceSession>>>, // connection（当前 SSH 与产品设备身份绑定会话）。
    native_release: Mutex<Option<(String, String, String)>>, // 当前已认证本体握手；只做本地读取。
    active_lease: tokio::sync::Mutex<Option<RemoteDeviceSessionLease>>, // active_lease（当前任务通道确认的设备连接与执行器代次）。
    lan_version: tokio::sync::Mutex<Option<(Arc<ConnectedDeviceSession>, Option<(String, String, String)>, crate::lan_update::Response)>>, // lan_version（当前连接与本体实例绑定的版本准入，不按计时器重复探测）。
}

/// LanUpdateChannel（本体同步专用连接）：独立使用 FILE 标记，避免与管理原始命令互相复用。
pub struct LanUpdateChannel<'a> {
    manager: &'a SshDeviceManager, // manager（逐次核对当前连接，主动断开后不得继续提交更新）。
    owner: Arc<ConnectedDeviceSession>, // owner（本次版本同步绑定的已认证连接代次）。
    connection: SshDeviceConnection, // connection（独立且固定主机指纹的安全连接）。
    stream: Box<dyn AsyncDeviceStream>, // stream（稳定版本同步引导字节流）。
    pub host_id: String, // host_id（当前配对目标）。
}
impl LanUpdateChannel<'_> {
    pub async fn exchange(&mut self, operation: crate::lan_update::Operation, cancel: &AtomicBool) -> Result<crate::lan_update::Response, String> {
        let current=self.manager.current_session().await?;
        if !Arc::ptr_eq(&current,&self.owner) { return Err("版本同步所属连接已失效，请重新检查版本。".into()); }
        let response=crate::lan_update::exchange(self.stream.as_mut(),operation,cancel).await
            .map_err(|error| self.connection.bridge_failure(&error))?;
        let current=self.manager.current_session().await?;
        if !Arc::ptr_eq(&current,&self.owner) { return Err("版本同步回执不再属于当前连接。".into()); }
        response.validate(&self.host_id)?;
        Ok(response)
    }
    pub async fn close(self) { let _=self.connection.close().await; }
}

impl SshDeviceManager {
    async fn start_business_channel(
        &self,
        session: &ConnectedDeviceSession,
        pool: &BusinessChannelPool,
        lease: Option<&RemoteDeviceSessionLease>,
        timeout: Duration,
    ) -> Result<Result<Arc<BusinessChannel>, GatewayResponse>, String> {
        let path = if lease.is_some() { "/v2/files" } else { "/v2/control" };
        let mut body = serde_json::json!({"protocol_version":crate::business_channel::VERSION});
        let mut query = format!("{path}?protocol_version={}", crate::business_channel::VERSION);
        if let Some(lease) = lease {
            body["connection_generation"] = serde_json::json!(lease.connection_generation);
            body["executor_generation"] = serde_json::json!(lease.executor_generation);
            query.push_str(&format!("&connection_generation={}&executor_generation={}",
                lease.connection_generation, lease.executor_generation));
        }
        let connection = pool.connection.as_deref().unwrap_or(&session.connection);
        let (challenge, auth) = match self.authorize_gateway(session, connection, "GET", path, &body, timeout).await? {
            Ok(authorized) => authorized,
            Err(response) => return Ok(Err(response)),
        };
        let websocket = connection.open_business_websocket(&query, &auth, timeout).await?;
        let (mut reader, mut writer) = websocket.into_parts();
        reader.maximum = MAX_RESPONSE_BYTES + MAX_HEADER_BYTES;
        writer.maximum = MAX_REQUEST_BYTES + MAX_HEADER_BYTES;
        let ready = tokio::time::timeout(timeout, reader.receive()).await
            .map_err(|_| "长期业务就绪回执超时。")??;
        let SshMediaMessage::Text(ready) = ready else { return Err("长期业务就绪回执无效。".into()); };
        let ready: serde_json::Value = serde_json::from_str(&ready).map_err(|_| "长期业务就绪回执无效。")?;
        if ready["type"] == "rejected" {
            let status = ready["status"].as_u64().filter(|v| (400..=599).contains(v))
                .ok_or("长期业务拒绝状态无效。")? as u16;
            return Ok(Err(GatewayResponse { status, body: ready["body"].clone() }));
        }
        if ready["type"] != "ready" || ready["protocol_version"] != crate::business_channel::VERSION
            || ready["core_session_id"] != challenge.core_session_id
            || lease.is_some() && ready["window_bytes"] != crate::business_channel::WINDOW_BYTES {
            return Err("长期业务信道版本、实例或窗口不匹配。".into());
        }
        Ok(Ok(Arc::new(BusinessChannel::start(reader, writer, pool.connection.clone(), challenge.core_session_id,
            pool.sending.clone()))))
    }

    async fn open_pool_lane(
        &self, session: &Arc<ConnectedDeviceSession>, pool: &BusinessChannelPool,
        index: usize, lease: Option<&RemoteDeviceSessionLease>, timeout: Duration,
    ) -> Result<Result<Arc<BusinessChannel>, GatewayResponse>, String> {
        let mut slot = pool.lanes[index].lock().await;
        if pool.is_closed() { return Err("业务信道池已关闭。".into()); }
        if let Some(lane) = slot.as_ref().filter(|lane| !lane.is_closed()) { return Ok(Ok(lane.clone())); }
        let lane = match self.start_business_channel(session, pool, lease, timeout).await? {
            Ok(lane) => lane, Err(response) => return Ok(Err(response)),
        };
        let current = self.current_session().await?;
        if pool.is_closed() || !Arc::ptr_eq(session, &current) {
            lane.close();
            return Err("业务信道所属 SSH 连接已经更换。".into());
        }
        *slot = Some(lane.clone());
        Ok(Ok(lane))
    }

    async fn control_channel(
        &self, session: &Arc<ConnectedDeviceSession>, path: &str, timeout: Duration,
    ) -> Result<Result<Arc<BusinessChannelLease>, GatewayResponse>, String> {
        let pool = {
            let mut slot = session.control.lock().await;
            if slot.as_ref().is_none_or(|pool| pool.is_closed()) {
                *slot = Some(Arc::new(BusinessChannelPool::new(None, 16)));
            }
            slot.as_ref().unwrap().clone()
        };
        let general = pool.general_order();
        let eligible: &[usize] = match path {
            "/v1/status" | "/v1/session/heartbeat" | "/v1/session/close" | "/v1/interaction/abort" => &[3],
            "/v1/session/complete" | "/v1/session/reconcile" => &[2],
            "/v1/session/event" => &[4],
            _ => &general,
        };
        let (index, permit) = pool.acquire(eligible).await?;
        let lane = match self.open_pool_lane(session, &pool, index, None, timeout).await? {
            Ok(lane) => lane, Err(response) => return Ok(Err(response)),
        };
        Ok(Ok(Arc::new(BusinessChannelLease::new(lane, permit))))
    }

    async fn file_channel(
        &self, session: &Arc<ConnectedDeviceSession>, lease: &RemoteDeviceSessionLease,
        urgent: bool, timeout: Duration,
    ) -> Result<Arc<BusinessChannelLease>, String> {
        let pool = {
            let mut slot = session.files.lock().await;
            if let Some((connection, executor, pool)) = slot.as_ref() {
                if *connection != lease.connection_generation || *executor != lease.executor_generation || pool.is_closed() {
                    pool.close();
                    *slot = None;
                }
            }
            if slot.is_none() {
                let key = load_session_transport_key(self, session)?;
                let connection = SshDeviceConnection::connect(session.target.clone(), key.as_str(),
                    timeout.min(Duration::from_secs(60))).await?;
                *slot = Some((lease.connection_generation, lease.executor_generation,
                    Arc::new(BusinessChannelPool::new(Some(Arc::new(connection)), 1))));
            }
            slot.as_ref().unwrap().2.clone()
        };
        // 三路普通文件 + 一路保留；小文件可借空闲普通槽，bulk 不能占用保留槽。
        let eligible: &[usize] = if urgent { &[3, 0, 1, 2] } else { &[0, 1, 2] };
        let (index, permit) = pool.acquire(eligible).await?;
        let lane = self.open_pool_lane(session, &pool, index, Some(lease), timeout).await?
            .map_err(|response| response.body["detail"].as_str().unwrap_or("文件信道授权被拒绝。").to_owned())?;
        if lane.core_session_id != lease.core_session_id {
            lane.close();
            return Err("文件信道与原任务核心实例不匹配。".into());
        }
        Ok(Arc::new(BusinessChannelLease::new(lane, permit)))
    }
    pub async fn open_observation_channel(&self, cycle:&str, generations:(u64,u64), timeout:Duration)
        -> Result<SshObservationChannel,String> {
        if cycle.is_empty() || cycle.len()>128 || !cycle.bytes().all(|b|b.is_ascii_alphanumeric()||b==b'-'||b==b'_')
            || generations.0==0 || generations.1==0 {return Err("观察通道作用域无效".into());}
        let session=self.current_session().await?;
        let lease=self.active_lease.lock().await;
        if !lease.as_ref().is_some_and(|v|v.connection_generation==generations.0 && v.executor_generation==generations.1) {
            return Err("观察通道不属于当前认证执行器".into());
        }
        drop(lease);
        let body=serde_json::json!({"protocol_version":1,"cycle_id":cycle,
            "connection_generation":generations.0,"executor_generation":generations.1});
        let (challenge,auth)=self.authorize_gateway(&session,&session.connection,"GET","/v1/observation",&body,timeout)
            .await?.map_err(|_|"主机拒绝观察通道认证".to_owned())?;
        let path=format!("/v1/observation?protocol_version=1&cycle_id={cycle}&connection_generation={}&executor_generation={}",generations.0,generations.1);
        let websocket=session.connection.open_websocket(&path,&auth,timeout).await?;
        let current=self.current_session().await?;
        if !Arc::ptr_eq(&session,&current){return Err("观察通道所属连接已更换".into());}
        Ok(SshObservationChannel{websocket,owner:session,core_session_id:challenge.core_session_id})
    }
    /// open_lan_update（打开版本同步）：不申请业务管理、任务、媒体租约。
    pub async fn open_lan_update(&self, host_id: &str) -> Result<LanUpdateChannel<'_>,String> {
        if !crate::device_management_contract::valid_host_id(host_id) { return Err("版本同步目标编号无效。".into()); }
        let session=self.current_session().await?;
        let key=load_session_transport_key(self,&session)?;
        let connection=SshDeviceConnection::connect(session.target.clone(),key.as_str(),Duration::from_secs(10)).await?;
        let stream=tokio::time::timeout(Duration::from_secs(10),connection.open_fixed_bridge(FILE_BRIDGE_MARKER)).await.map_err(|_| "版本同步文件桥接超时。")??;
        if !self.connection.lock().await.as_ref().is_some_and(|current| Arc::ptr_eq(current,&session)) { return Err("配对连接在版本同步期间发生变化。".into()); }
        Ok(LanUpdateChannel { manager:self, owner:session, connection, stream, host_id:host_id.into() })
    }
    /// 显式版本检查始终读取对端真实状态，不使用业务准入缓存。
    pub async fn lan_version_status(&self, host_id:&str, version:&str) -> Result<crate::lan_update::Response,String> {
        let session=self.current_session().await?;
        let mut channel=self.open_lan_update(host_id).await?;
        let response=channel.exchange(crate::lan_update::Operation::Status {version:version.into()},&AtomicBool::new(false)).await;
        channel.close().await;
        let response=response?;
        if response.state!="status" { return Err("服务端未提供版本检查状态。".into()); }
        if !self.connection.lock().await.as_ref().is_some_and(|current| Arc::ptr_eq(current,&session)) { return Err("版本检查回执已不属于当前连接。".into()); }
        let native = self.native_release.lock().map_err(|_| "本体版本准入状态不可用。")?.clone();
        *self.lan_version.lock().await=Some((session,native,response.clone()));
        Ok(response)
    }
    pub async fn admitted_lan_version_status(&self, host_id:&str, version:&str) -> Result<crate::lan_update::Response,String> {
        let session=self.current_session().await?;
        let native=self.native_release.lock().map_err(|_| "本体版本准入状态不可用。")?.clone();
        {
            let mut cache=self.lan_version.lock().await;
            if let Some((owner,bound,response))=cache.as_mut() {
                if Arc::ptr_eq(owner,&session) && response.host_id==host_id && !session.connection.is_closed()
                    && (bound.as_ref()==native.as_ref() || bound.is_none() && native.as_ref().is_some_and(|n| n.0==response.version)) {
                    *bound=native;
                    return Ok(response.clone());
                }
            }
        }
        self.lan_version_status(host_id,version).await
    }
    pub async fn invalidate_lan_version(&self) {
        *self.lan_version.lock().await=None;
        if let Ok(mut native)=self.native_release.lock() { *native=None; }
    }
    async fn current_session(&self) -> Result<Arc<ConnectedDeviceSession>, String> {
        self.connection.lock().await.clone()
            .ok_or_else(|| "当前没有已认证的 SSH 主机连接。".to_string())
    }

    pub fn set_key_root(&self, data: &Path) -> Result<(), String> {
        *self
            .key_root
            .lock()
            .map_err(|_| "项目密钥目录状态不可用。")? = Some(data.to_path_buf());
        Ok(())
    }

    fn load_key(&self, reference: &str) -> Result<Zeroizing<String>, String> {
        let root = self
            .key_root
            .lock()
            .map_err(|_| "项目密钥目录状态不可用。")?
            .clone();
        crate::credentials::load_device_ssh_key_at(root.as_deref(), reference)
    }

    /// connect（连接）：私钥从当前项目的加密记录加载，不经过前端参数或日志。
    pub async fn connect(
        &self,
        identity_credential_ref: &str,
        transport_credential_ref: Option<&str>,
        device_id: &str,
        target: SshDeviceTarget,
        timeout: Duration,
    ) -> Result<(), String> {
        let expected_identity_ref = device_credential_reference(device_id)?;
        if identity_credential_ref != expected_identity_ref {
            return Err("产品设备身份凭据引用与当前设备编号不匹配。".into());
        }
        {
            let signing_private_key = self.load_key(identity_credential_ref)?;
            let signing_private_key = PrivateKey::from_openssh(signing_private_key.as_str())
                .map_err(|_| "本机存储中的产品设备签名身份无法读取。".to_string())?;
            if signing_private_key.algorithm() != Algorithm::Ed25519
                || signing_private_key.is_encrypted()
            {
                return Err("产品设备身份必须是未加密的 Ed25519 私钥。".into());
            }
        }
        let login_credential_ref = transport_credential_ref.unwrap_or(identity_credential_ref);
        if login_credential_ref != identity_credential_ref
            && !login_credential_ref.starts_with("VoiceTerminal/ssh-transport/")
        {
            return Err("SSH 登录凭据必须引用本机产品身份或已导入的传输密钥。".into());
        }
        let login_private_key = self.load_key(login_credential_ref)?;
        let connection =
            SshDeviceConnection::connect(target.clone(), login_private_key.as_str(), timeout)
                .await?;
        let session = ConnectedDeviceSession {
            connection,
            management: tokio::sync::Mutex::new(None),
            control: tokio::sync::Mutex::new(None),
            files: tokio::sync::Mutex::new(None),
            device_id: device_id.to_string(),
            identity_credential_ref: identity_credential_ref.to_string(),
            transport_credential_ref: login_credential_ref.to_string(),
            target,
            #[cfg(any(test, feature = "ssh-device-test-support"))]
            signing_key_for_test: None,
            #[cfg(any(test, feature = "ssh-device-test-support"))]
            transport_key_for_test: None,
        };
        let old = {
            let mut slot = self.connection.lock().await;
            slot.replace(Arc::new(session))
        };
        if let Some(old) = old {
            let _ = old.close().await;
        }
        *self.active_lease.lock().await = None;
        self.invalidate_lan_version().await;
        Ok(())
    }

    /// connect_with_test_credentials（集成测试专用连接）：绕过系统凭据库，但仍验证真实 SSH 主机指纹。
    #[cfg(any(test, feature = "ssh-device-test-support"))]
    pub async fn connect_with_test_credentials(
        &self,
        device_id: &str,
        target: SshDeviceTarget,
        signing_private_key: &str,
        transport_private_key: &str,
        timeout: Duration,
    ) -> Result<(), String> {
        let identity_credential_ref = device_credential_reference(device_id)?;
        target.validate()?;
        let signing_key = PrivateKey::from_openssh(signing_private_key)
            .map_err(|_| "测试产品设备私钥格式无效。".to_string())?;
        if signing_key.algorithm() != Algorithm::Ed25519 || signing_key.is_encrypted() {
            return Err("测试产品设备身份必须是未加密的 Ed25519 私钥。".into());
        }
        let connection =
            SshDeviceConnection::connect(target.clone(), transport_private_key, timeout).await?;
        let session = ConnectedDeviceSession {
            connection,
            management: tokio::sync::Mutex::new(None),
            control: tokio::sync::Mutex::new(None),
            files: tokio::sync::Mutex::new(None),
            device_id: device_id.to_owned(),
            identity_credential_ref,
            transport_credential_ref: "test-only-transport-identity".into(),
            target,
            signing_key_for_test: Some(Zeroizing::new(signing_private_key.to_owned())),
            transport_key_for_test: Some(Zeroizing::new(transport_private_key.to_owned())),
        };
        let old = self.connection.lock().await.replace(Arc::new(session));
        if let Some(old) = old {
            let _ = old.close().await;
        }
        *self.active_lease.lock().await = None;
        self.invalidate_lan_version().await;
        Ok(())
    }

    /// management_request（独立管理操作）：不读取任务/媒体租约，直接打开受限管理 SSH 标记。
    pub async fn management_request(
        &self,
        request_id: &str,
        target_host_id: &str,
        operation: &str,
        arguments: serde_json::Value,
        timeout: Duration,
    ) -> Result<RemoteManagementResponse, String> {
        if !crate::device_management_contract::valid_request_id(request_id)
            || !crate::device_management_contract::valid_host_id(target_host_id)
        {
            return Err("远程管理请求编号或服务端目标编号无效。".into());
        }
        let session = self.current_session().await?;
        let open_request = RemoteManagementOpenRequest {
            protocol_version: DEVICE_MANAGEMENT_PROTOCOL_VERSION,
            request_id: random_hex_id(),
            target_host_id: target_host_id.to_owned(),
            client_device_id: session.device_id.clone(),
            fields: BTreeMap::from([
                ("protocol_version".into(), "独立远程管理协议版本".into()),
                ("request_id".into(), "本次管理会话申请的幂等编号".into()),
                ("target_host_id".into(), "已配对服务端稳定编号".into()),
                (
                    "client_device_id".into(),
                    "当前 SSH 认证客户端设备编号".into(),
                ),
            ]),
        };
        let request = RemoteManagementRequest {
            protocol_version: DEVICE_MANAGEMENT_PROTOCOL_VERSION,
            request_id: request_id.to_owned(),
            target_host_id: target_host_id.to_owned(),
            // management_exchange（管理会话交换）先使用非零占位值，再换成服务端回执的独立代次。
            session_generation: 1,
            operation: operation.to_owned(),
            arguments,
            fields: BTreeMap::from([
                ("protocol_version".into(), "独立远程管理协议版本".into()),
                ("request_id".into(), "一次业务请求的稳定编号".into()),
                ("target_host_id".into(), "已配对服务端稳定编号".into()),
                ("session_generation".into(), "管理服务授予的会话代次".into()),
                ("operation".into(), "服务端固定操作名称".into()),
                ("arguments".into(), "与固定操作对应的 JSON 对象参数".into()),
            ]),
        };
        // 独立管理连接：微软 Win32 OpenSSH 可能在同一条连接上沿用首个 SSH_ORIGINAL_COMMAND
        // （原始命令标记）；与管理租约共用连接会让后续控制通道被送进管理 JSON 解析器。
        // 这里只更换承载连接，管理租约、通道复用与逐次信任核验都保留在管理通道内。
        let login_private_key = load_session_transport_key(self, &session)?;
        let target = session.target.clone();
        let mut slot = session.management.lock().await;
        if slot.as_ref().is_none_or(SshDeviceConnection::is_closed) {
            *slot = Some(SshDeviceConnection::connect(target, login_private_key.as_str(), timeout).await?);
        }
        let management = slot.as_mut().ok_or("独立管理 SSH 连接不可用。")?;
        let result = management.management_exchange(&open_request, &request, timeout).await;
        if let Ok(mut native) = self.native_release.lock() {
            *native = if result.is_ok() { management.management_release.clone() } else { None };
        }
        if result.is_err() { *self.lan_version.lock().await = None; }
        if management.is_closed() {
            *slot = None;
        }
        result
    }

    /// relay_voice_websocket（转发产品语音 WebSocket）：仅接受本机随机票据路径，并经固定 control（控制）强制桥接。
    pub async fn relay_voice_websocket(
        &self,
        mut local_stream: tokio::net::TcpStream,
        token: &str,
        mut stop: tokio::sync::watch::Receiver<bool>,
    ) -> Result<(), String> {
        if !local_stream
            .peer_addr()
            .map_err(|_| "本机语音 WebSocket 缺少回环对端地址。".to_string())?
            .ip()
            .is_loopback()
            || token.len() != 64
            || !token
                .bytes()
                .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
        {
            return Err("本机语音 WebSocket 转发对端或随机票据无效。".into());
        }
        local_stream
            .set_nodelay(true)
            .map_err(|_| "无法配置本机语音 WebSocket 套接字。".to_string())?;
        let relay = async {
            let local_header = read_http_header_bounded(
                &mut local_stream,
                MAX_HEADER_BYTES,
                "本机语音 WebSocket 握手头缺失或超过限制。",
            )
            .await?;
            let key = local_voice_upgrade_key(&local_header, token)?;
            let session = self.current_session().await?;
            let lease = self.active_lease.lock().await.clone().ok_or("设备任务会话尚未就绪。")?;
            if lease.device_id != session.device_id {
                return Err("语音控制连接与任务设备不匹配。".into());
            }
            let transport_key = load_session_transport_key(self, &session)?;
            let connection = SshDeviceConnection::connect(
                session.target.clone(), transport_key.as_str(), Duration::from_secs(8),
            ).await?;
            let path = "/v1/voice";
            let body = serde_json::json!({
                "protocol_version": 1,
                "connection_generation": lease.connection_generation,
                "executor_generation": lease.executor_generation,
            });
            let (challenge, auth) = self.authorize_gateway(
                &session, &connection, "GET", path, &body, Duration::from_secs(5),
            ).await?.map_err(|_| "主机未签发语音实时连接挑战。".to_string())?;
            if challenge.core_session_id != lease.core_session_id {
                return Err("服务端语音核心已重启，正在等待新的任务会话。".into());
            }
            let request = encode_websocket_upgrade_request(
                &format!("{path}?connection_generation={}&executor_generation={}",
                    lease.connection_generation, lease.executor_generation),
                &auth, &key, session.target.gateway_port,
            )?;
            let mut upstream = connection.open_fixed_bridge(CONTROL_BRIDGE_MARKER).await?;
            if request.len() > MAX_HEADER_BYTES {
                return Err("固定服务端语音 WebSocket 握手超过长度上限。".into());
            }
            upstream
                .write_all(&request)
                .await
                .map_err(|_| "SSH 语音 WebSocket 握手请求写入失败。".to_string())?;
            upstream
                .flush()
                .await
                .map_err(|_| "SSH 语音 WebSocket 握手刷新失败。".to_string())?;
            let response = read_http_header_bounded(
                upstream.as_mut(),
                MAX_HEADER_BYTES,
                "服务端语音 WebSocket 握手响应缺失或超过限制。",
            )
            .await?;
            validate_voice_upgrade_response(&response, &key)?;
            local_stream
                .write_all(&response)
                .await
                .map_err(|_| "本机语音 WebSocket 升级回执写入失败。".to_string())?;
            local_stream
                .flush()
                .await
                .map_err(|_| "本机语音 WebSocket 升级回执刷新失败。".to_string())?;
            let copied = tokio::io::copy_bidirectional(&mut local_stream, upstream.as_mut())
                .await
                .map_err(|_| "SSH 语音 WebSocket 双向数据通道中断。".to_string());
            drop(upstream);
            let close = connection.close().await;
            match (copied, close) {
                (Err(error), _) => Err(error),
                (Ok(_), Ok(())) => Ok(()),
                (Ok(_), Err(error)) => Err(format!("语音消息已转发，但 SSH 连接收尾失败：{error}")),
            }
        };
        tokio::select! {
            _ = async {
                if *stop.borrow() { return; }
                let _ = stop.changed().await;
            } => Ok(()),
            result = relay => result,
        }
    }

    /// upload_remote_import（上传客户端所选资源来源）：另建固定 FILE（文件）SSH 连接，避免阻塞管理或媒体通道。
    #[cfg(feature = "ssh-device")]
    pub async fn upload_remote_import<F>(
        &self,
        source_id: &str,
        request_id: &str,
        local_sources: &[PathBuf],
        cancel: &AtomicBool,
        on_progress: F,
    ) -> Result<crate::device_file_channel::UploadReceipt, String>
    where
        F: FnMut(crate::device_file_channel::UploadProgress) + Send,
    {
        let (target, transport_credential_ref) = {
            let slot = self.connection.lock().await;
            let session = slot
                .as_ref()
                .ok_or_else(|| "当前没有已认证的 SSH 主机连接。".to_string())?;
            (
                session.target.clone(),
                session.transport_credential_ref.clone(),
            )
        };
        let private_key = self.load_key(&transport_credential_ref)?;
        let connection =
            SshDeviceConnection::connect(target, private_key.as_str(), Duration::from_secs(20))
                .await?;
        let transfer = async {
            let mut stream = connection.open_fixed_bridge(FILE_BRIDGE_MARKER).await?;
            crate::device_file_channel::upload_manifested_files(
                &mut stream,
                source_id,
                request_id,
                local_sources,
                cancel,
                on_progress,
            )
            .await
        }
        .await;
        let close = connection.close().await;
        match (transfer, close) {
            (Ok(receipt), Ok(())) => Ok(receipt),
            (Ok(_), Err(error)) => Err(format!("文件已提交，但 SSH 文件会话关闭失败：{error}")),
            (Err(error), _) => Err(error),
        }
    }

    pub async fn report_execution_event(&self, task: &RemoteDeviceTask, event: serde_json::Value) -> Result<(), String> {
        let result = self.post_json("/v1/session/event", &serde_json::json!({
            "protocol_version": 1, "task_id": task.task_id, "core_session_id": task.core_session_id,
            "connection_generation": task.connection_generation, "executor_generation": task.executor_generation,
            "sequence": task.sequence, "event": event,
        }), Duration::from_secs(10)).await?;
        if result.status != 200 || result.body["result"] != "accepted" { return Err("原执行事件未被接纳。".into()); }
        Ok(())
    }

    /// post_json（设备控制）：并发调用在各自既有控制槽位上结算。
    pub async fn post_json(
        &self,
        path: &str,
        body: &serde_json::Value,
        timeout: Duration,
    ) -> Result<GatewayResponse, String> {
        if !matches!(
            path,
            "/v1/status"
                | "/v1/devices"
                | "/v1/management"
                | "/v1/session/open"
                | "/v1/session/poll"
                | "/v1/session/complete"
                | "/v1/session/event"
                | "/v1/session/reconcile"
                | "/v1/session/heartbeat"
                | "/v1/session/close"
                | "/v1/interaction/prepare"
                | "/v1/interaction/abort"
        ) {
            return Err("当前 SSH 客户端只开放已登记的设备状态和任务通道接口。".into());
        }
        let session = self.current_session().await?;
        tokio::time::timeout(timeout, async {
            let lane=match self.control_channel(&session,path,timeout).await? {
                Ok(lane)=>lane, Err(response)=>return Ok(response),
            };
            lane.request(serde_json::json!({"path":path,"body":body})).await
        }).await
            .map_err(|_|"长期控制请求等待回执超时；原操作不得重放。".to_string())?
    }

    /// open_dsh_console（申请原生网页授权）：只允许服务端固定 DSH 目标和客户端回环来源。
    pub async fn open_dsh_console(&self, origin: &str) -> Result<DshConsoleLease, String> {
        let session = self.current_session().await?;
        let body = serde_json::json!({"protocol_version":1,"action":"open","browser_origin":origin});
        let (core_session_id, response) = self.console_request(&session, &body).await?;
        let session_id = response.get("console_session_id").and_then(serde_json::Value::as_str)
            .filter(|value| value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)))
            .ok_or("服务端控制台会话编号无效。")?.to_owned();
        if response["protocol_version"] != 1 || response["state"] != "ready" {
            return Err("控制台协议版本与客户端不一致，请同步升级服务端和客户端。".into());
        }
        let lease = DshConsoleLease { session_id, core_session_id, session };
        if !self.dsh_console_current(&lease).await { return Err("打开控制台期间共享主机连接已变化。".into()); }
        Ok(lease)
    }

    async fn console_request(&self, session: &ConnectedDeviceSession, body: &serde_json::Value)
        -> Result<(String, serde_json::Value), String> {
        let path = "/v1/dsh-console";
        let timeout = Duration::from_secs(15);
        let (challenge, auth) = self.authorize_gateway(session, &session.connection, "POST", path, body, timeout)
            .await?.map_err(|_| "服务端未授权远程 DSH 网页访问。".to_string())?;
        let response = session.connection.post_json_with_auth(path, body, Some(&auth), timeout).await?;
        if response.status != 200 {
            return Err("远程 DSH 控制台不可用；请确认服务端版本、设备授权及 DSH 就绪状态。".into());
        }
        Ok((challenge.core_session_id, response.body))
    }

    /// dsh_console_current（网页目标检查）：旧连接不能在切换或重新配对后借用新目标。
    pub async fn dsh_console_current(&self, lease: &DshConsoleLease) -> bool {
        self.connection.lock().await.as_ref().is_some_and(|current|
            Arc::ptr_eq(current, &lease.session) && !current.connection.is_closed())
    }

    /// dsh_console_status（网页授权查询）：不自动重新签发失效授权。
    pub async fn dsh_console_status(&self, lease: &DshConsoleLease) -> Result<(), String> {
        if !self.dsh_console_current(lease).await { return Err("共享主机连接已变化。".into()); }
        let (core, body) = self.console_request(&lease.session, &serde_json::json!({
            "protocol_version":1,"action":"status","console_session_id":lease.session_id,
        })).await?;
        if core != lease.core_session_id || body["state"] != "ready" {
            return Err("远程控制台授权已失效。".into());
        }
        Ok(())
    }

    /// close_dsh_console（撤销本次网页授权）：不关闭服务端 DSH 或影响其他设备。
    pub async fn close_dsh_console(&self, lease: &DshConsoleLease) {
        if self.dsh_console_current(lease).await {
            let _ = tokio::time::timeout(Duration::from_secs(3), self.console_request(&lease.session,
                &serde_json::json!({"protocol_version":1,"action":"close","console_session_id":lease.session_id}))).await;
        }
    }

    /// dsh_console_tunnel（固定网页隧道）：专用 SSH 控制连接承载有界 WebSocket 二进制块。
    pub async fn dsh_console_tunnel(&self, lease: &DshConsoleLease)
        -> Result<crate::dsh_console::ConsoleTunnel, String> {
        if !self.dsh_console_current(lease).await { return Err("共享主机连接已变化。".into()); }
        let key = load_session_transport_key(self, &lease.session)?;
        let connection = SshDeviceConnection::connect(lease.session.target.clone(), key.as_str(), Duration::from_secs(8)).await?;
        let opened = async {
            let path = "/v1/dsh-console";
            let body = serde_json::json!({"protocol_version":1,"console_session_id":lease.session_id});
            let (challenge, auth) = self.authorize_gateway(&lease.session, &connection, "GET", path, &body, Duration::from_secs(5))
                .await?.map_err(|_| "主机未授权控制台隧道。".to_string())?;
            if challenge.core_session_id != lease.core_session_id || !self.dsh_console_current(lease).await {
                return Err("控制台签发实例或已配对连接已变化。".to_string());
            }
            let key = base64::engine::general_purpose::STANDARD.encode(rand::random::<[u8;16]>());
            let request = encode_websocket_upgrade_request(&format!("{path}?console_session_id={}", lease.session_id),
                &auth, &key, lease.session.target.gateway_port)?;
            let mut stream = connection.open_fixed_bridge(CONTROL_BRIDGE_MARKER).await?;
            stream.write_all(&request).await.map_err(|_| "控制台隧道握手写入失败。".to_string())?;
            stream.flush().await.map_err(|_| "控制台隧道握手刷新失败。".to_string())?;
            read_websocket_upgrade_response(stream.as_mut(), &key).await?;
            Ok(stream)
        };
        let stream = match tokio::time::timeout(Duration::from_secs(12), opened).await {
            Ok(Ok(stream)) => stream,
            _ => { let _ = connection.close().await; return Err("远程控制台隧道建立失败或授权已失效。".into()); }
        };
        Ok(crate::dsh_console::ConsoleTunnel::new(stream, connection).await)
    }

    async fn authorize_gateway(
        &self, session: &ConnectedDeviceSession, connection: &SshDeviceConnection,
        method: &str, path: &str, body: &serde_json::Value, timeout: Duration,
    ) -> Result<Result<(DeviceGatewayChallenge, DeviceGatewayAuthHeaders), GatewayResponse>, String> {
        let challenge_body = serde_json::json!({
            "protocol_version": 1,
            "device_id": session.device_id,
            "method": method,
            "path": path,
        });
        let response = connection.post_json("/v1/challenge", &challenge_body, timeout).await?;
        if response.status != 200 {
            return Ok(Err(response));
        }
        let challenge: DeviceGatewayChallenge = serde_json::from_value(response.body)
            .map_err(|_| "主机设备签名挑战格式无效。".to_string())?;
        if challenge.protocol_version != 1 || challenge.expires_at_ms == 0 {
            return Err("主机设备签名挑战版本或时效无效。".into());
        }
        let key = load_session_signing_key(self, session)?;
        let key = PrivateKey::from_openssh(key.as_str())
            .map_err(|_| "本机存储中的设备签名身份无法读取。".to_string())?;
        let auth = sign_device_gateway_request_for_method(
            &key, method, &session.device_id, path, body, &challenge, unix_timestamp_ms()?,
        )?;
        Ok(Ok((challenge, auth)))
    }

    /// open_media_channel（开启 PCM 媒体通道）：新建独立固定主机 SSH 连接并签名升级 WebSocket。
    pub async fn open_media_channel(
        &self,
        stream_id: &str,
        connection_generation: u64,
        executor_generation: u64,
        interaction_generation: u64,
        timeout: Duration,
    ) -> Result<SshMediaChannel, String> {
        self.open_media_channel_with_codecs(
            stream_id,
            connection_generation,
            executor_generation,
            interaction_generation,
            AudioCodec::Pcm,
            AudioCodec::Pcm,
            0,
            0,
            timeout,
        )
        .await
    }

    /// open_media_channel_with_codecs（分别协商上/下行编码及各自预延迟）：签名主体绑定两个方向的完整参数。
    pub async fn open_media_channel_with_codecs(
        &self,
        stream_id: &str,
        connection_generation: u64,
        executor_generation: u64,
        interaction_generation: u64,
        uplink_codec: AudioCodec,
        downlink_codec: AudioCodec,
        encoder_pre_skip_samples: u32,
        downlink_encoder_pre_skip_samples: u32,
        timeout: Duration,
    ) -> Result<SshMediaChannel, String> {
        let valid_stream_id = !stream_id.is_empty()
            && stream_id.len() <= 128
            && stream_id.bytes().all(|byte| {
                byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-')
            });
        let max_generation = (1_u64 << 53) - 1;
        if !valid_stream_id
            || [
                connection_generation,
                executor_generation,
                interaction_generation,
            ]
            .iter()
            .any(|value| *value == 0 || *value > max_generation)
            || encoder_pre_skip_samples > 320
            || (uplink_codec == AudioCodec::Pcm && encoder_pre_skip_samples != 0)
            || (uplink_codec == AudioCodec::Opus && encoder_pre_skip_samples == 0)
            || downlink_encoder_pre_skip_samples > 960
            || (downlink_codec == AudioCodec::Pcm && downlink_encoder_pre_skip_samples != 0)
            || (downlink_codec == AudioCodec::Opus && downlink_encoder_pre_skip_samples == 0)
            || timeout.is_zero()
            || timeout > Duration::from_secs(60)
        {
            return Err("SSH 媒体流编号、设备代次或握手时限无效。".into());
        }
        let handshake = {
            let session = self.current_session().await?;
            let device_id = session.device_id.clone();
            let target = session.target.clone();
            let transport_private_key = load_session_transport_key(self, &session)?;
            let mut body = serde_json::json!({
                "protocol_version": MEDIA_PROTOCOL_VERSION,
                "stream_id": stream_id,
                "connection_generation": connection_generation,
                "executor_generation": executor_generation,
                "interaction_generation": interaction_generation,
            });
            if uplink_codec != AudioCodec::Pcm
                || downlink_codec != AudioCodec::Pcm
                || encoder_pre_skip_samples != 0
                || downlink_encoder_pre_skip_samples != 0
            {
                body["uplink_codec"] = serde_json::json!(uplink_codec.as_str());
                body["downlink_codec"] = serde_json::json!(downlink_codec.as_str());
                body["encoder_pre_skip_samples"] = serde_json::json!(encoder_pre_skip_samples);
                body["downlink_encoder_pre_skip_samples"] =
                    serde_json::json!(downlink_encoder_pre_skip_samples);
            }
            let (challenge, auth) = self.authorize_gateway(
                &session, &session.connection, "GET", "/v1/media", &body, timeout,
            ).await?.map_err(|_| "主机未签发 SSH 媒体通道挑战。".to_string())?;
            (
                device_id,
                target,
                transport_private_key,
                challenge.core_session_id,
                body,
                auth,
                uplink_codec,
                downlink_codec,
                encoder_pre_skip_samples,
                downlink_encoder_pre_skip_samples,
            )
        };
        let (
            device_id,
            target,
            login_private_key,
            core_session_id,
            body,
            auth,
            uplink_codec,
            downlink_codec,
            encoder_pre_skip_samples,
            downlink_encoder_pre_skip_samples,
        ) = handshake;
        let connection =
            SshDeviceConnection::connect(target.clone(), login_private_key.as_str(), timeout)
                .await?;
        let mut path_and_query = format!(
            "/v1/media?protocol_version={}&stream_id={}&connection_generation={}&executor_generation={}&interaction_generation={}",
            MEDIA_PROTOCOL_VERSION,
            body["stream_id"].as_str().ok_or("设备媒体流编号丢失。")?,
            connection_generation, executor_generation, interaction_generation,
        );
        if body.get("uplink_codec").is_some() {
            path_and_query.push_str(&format!(
                "&uplink_codec={}&downlink_codec={}&encoder_pre_skip_samples={}",
                uplink_codec.as_str(),
                downlink_codec.as_str(),
                encoder_pre_skip_samples,
            ));
            if let Some(pre_skip) = body.get("downlink_encoder_pre_skip_samples") {
                let pre_skip = pre_skip.as_u64().ok_or("下行 Opus 预延迟字段丢失。")?;
                path_and_query.push_str(&format!("&downlink_encoder_pre_skip_samples={pre_skip}"));
            }
        }
        let websocket = match connection
            .open_websocket(&path_and_query, &auth, timeout)
            .await
        {
            Ok(stream) => stream,
            Err(error) => {
                let _ = connection.close().await;
                return Err(error);
            }
        };
        Ok(SshMediaChannel {
            websocket,
            _connection: connection,
            device_id,
            stream_id: stream_id.to_string(),
            core_session_id,
            connection_generation,
            executor_generation,
            interaction_generation,
            uplink_codec,
            downlink_codec,
            encoder_pre_skip_samples,
            downlink_encoder_pre_skip_samples,
            clock_uncertainty_us: None,
            capture_active: false,
        })
    }

    /// 原业务票据通过长期文件信道连续传输，连接清理不改变已完成的结果。
    pub async fn device_file_upload(&self, local_path:&Path, transfer_id:&str, parent_request_id:&str,
        connection_generation:u64, executor_generation:u64, maximum_bytes:u64, timeout:Duration)->Result<SftpTransferReceipt,String>{
        tokio::time::timeout(timeout,async {
            let source=crate::business_files::open_source(local_path,maximum_bytes).await?;
            let urgent=source.bytes<=crate::business_channel::SMALL_BYTES;
            let (lane,transfer)=self.prepare_device_file_transfer("file.sftp.upload",transfer_id,parent_request_id,
                connection_generation,executor_generation,maximum_bytes,None,urgent,timeout).await?;
            crate::business_files::upload_file(lane,transfer,source).await
        }).await
            .map_err(|_|"文件上传超时，原任务结果应按原编号查询。".to_string())?
    }

    pub async fn device_file_upload_bytes(&self, bytes:Vec<u8>, transfer_id:&str, parent_request_id:&str,
        connection_generation:u64, executor_generation:u64, timeout:Duration)->Result<SftpTransferReceipt,String>{
        tokio::time::timeout(timeout,async {
            let (lane,transfer)=self.prepare_device_file_transfer("file.sftp.upload",transfer_id,parent_request_id,
                connection_generation,executor_generation,bytes.len() as u64,None,true,timeout).await?;
            crate::business_files::upload_bytes(lane,transfer,bytes).await
        }).await
            .map_err(|_|"截图材料交付超时，原任务结果应按原编号查询。".to_string())?
    }

    /// 小文件把正文与原任务结果一起交付；大文件保留流式读源与最终磁盘提交。
    pub async fn execute_file_upload_task(&self, task: &RemoteDeviceTask, path: &Path,
        transfer_id: &str, parent: &str, maximum_bytes: u64, timeout: Duration)
        -> Result<RemoteDeviceTaskResult, String> {
        let source = crate::business_files::open_source(path, maximum_bytes).await?;
        if source.bytes <= crate::business_send::DELIVERY_BYTES {
            return RemoteDeviceTaskResult::with_material(source.into_material().await?,
                serde_json::json!({"transfer_id":transfer_id}));
        }
        let (lane, transfer) = self.prepare_device_file_transfer("file.sftp.upload", transfer_id, parent,
            task.connection_generation, task.executor_generation, maximum_bytes, None, false, timeout).await?;
        let receipt = tokio::time::timeout(timeout, crate::business_files::upload_file(lane, transfer, source))
            .await.map_err(|_| "文件上传超时，原任务不得重放。")??;
        Ok(RemoteDeviceTaskResult { material: None, succeeded: true, result: serde_json::json!({
            "transfer_id":transfer_id,"path":receipt.path,"bytes":receipt.bytes,"sha256":receipt.sha256}) })
    }

    pub async fn device_file_download(&self, local_path:&Path, transfer_id:&str, parent_request_id:&str,
        connection_generation:u64, executor_generation:u64, expected_sha256:&str, maximum_bytes:u64,
        timeout:Duration)->Result<SftpTransferReceipt,String>{
        tokio::time::timeout(timeout,async {
            let urgent=maximum_bytes<=crate::business_channel::SMALL_BYTES;
            let (lane,transfer)=self.prepare_device_file_transfer("file.sftp.download",transfer_id,parent_request_id,
                connection_generation,executor_generation,maximum_bytes,Some(expected_sha256),urgent,timeout).await?;
            crate::business_files::download_file(lane,transfer,local_path).await
        }).await
            .map_err(|_|"文件下载超时，原任务结果应按原编号查询。".to_string())?
    }

    pub async fn execute_file_download_task(&self, task: &RemoteDeviceTask, local_path: &Path,
        transfer_id: &str, parent: &str, expected_sha256: &str, maximum_bytes: u64, timeout: Duration)
        -> Result<RemoteDeviceTaskResult, String> {
        tokio::time::timeout(timeout, async {
            let (lane, transfer) = self.prepare_device_file_transfer("file.sftp.download", transfer_id, parent,
                task.connection_generation, task.executor_generation, maximum_bytes, Some(expected_sha256),
                maximum_bytes <= crate::business_channel::SMALL_BYTES, timeout).await?;
            let deferred = maximum_bytes <= crate::business_send::DELIVERY_BYTES;
            let received = crate::business_files::receive_file(lane, transfer, local_path, deferred).await?;
            Ok(RemoteDeviceTaskResult { succeeded: true, result: serde_json::json!({
                "transfer_id":transfer_id,"path":received.receipt.path,"bytes":received.receipt.bytes,
                "sha256":received.receipt.sha256}),
                material: if deferred { Some(RemoteTaskMaterial::Download(received)) } else { None } })
        }).await.map_err(|_| "文件下载超时，原任务不得重放。".to_owned())?
    }

    async fn prepare_device_file_transfer(&self, operation:&str, transfer_id:&str, parent_request_id:&str,
        connection_generation:u64, executor_generation:u64, maximum_bytes:u64, expected_sha256:Option<&str>, urgent:bool, timeout:Duration)
        ->Result<(Arc<BusinessChannelLease>,crate::business_files::Transfer),String>{
        if !matches!(operation,"file.sftp.upload"|"file.sftp.download") || !valid_dsh_transfer_id(transfer_id)
            || !valid_dsh_request_id(parent_request_id) || connection_generation==0 || executor_generation==0
            || connection_generation>(1_u64<<53)-1 || executor_generation>(1_u64<<53)-1
            || maximum_bytes==0 || maximum_bytes>4*1024*1024*1024 || timeout.is_zero() || timeout>Duration::from_secs(600)
            || operation=="file.sftp.download" && !expected_sha256.is_some_and(|v|validate_sha256(v).is_ok())
            || operation=="file.sftp.upload" && expected_sha256.is_some(){return Err("文件票据、代次或传输范围无效。".into());}
        let lease=self.active_lease.lock().await.clone().ok_or("没有活动设备任务租约。")?;
        if lease.connection_generation!=connection_generation || lease.executor_generation!=executor_generation {
            return Err("文件任务不属于原设备执行器。".into());
        }
        let session=self.current_session().await?;
        if session.device_id!=lease.device_id || session.connection.is_closed(){return Err("原文件设备已断开。".into());}
        let lane=self.file_channel(&session,&lease,urgent,timeout).await?;
        Ok((lane,crate::business_files::Transfer{transfer_id:transfer_id.into(),parent_request_id:parent_request_id.into(),
            operation:operation.into(),maximum_bytes,expected_sha256:expected_sha256.map(str::to_owned)}))
    }

    /// open_remote_device_session（建立受信任务通道）：不授予远端语音交互租约。
    pub async fn open_remote_device_session(
        &self,
        timeout: Duration,
    ) -> Result<RemoteDeviceSessionLease, String> {
        self.open_remote_device_session_with_capabilities(
            vec![
                "desktop_control".into(),
                "file_transfer".into(),
                "terminal_control".into(),
            ],
            timeout,
        )
        .await
    }

    /// open_remote_device_session_with_capabilities（按已就绪能力开通）：不授予语音交互租约。
    pub async fn open_remote_device_session_with_capabilities(
        &self,
        capabilities: Vec<String>,
        timeout: Duration,
    ) -> Result<RemoteDeviceSessionLease, String> {
        self.open_remote_device_session_with_workspaces(capabilities, Vec::new(), timeout).await
    }

    pub async fn open_remote_device_session_with_workspaces(
        &self,
        capabilities: Vec<String>,
        workspaces: Vec<crate::execution_workspace::ExecutionWorkspace>,
        timeout: Duration,
    ) -> Result<RemoteDeviceSessionLease, String> {
        let valid_capabilities = !capabilities.is_empty()
            && capabilities.len() <= 8
            && capabilities.windows(2).all(|pair| pair[0] < pair[1])
            && capabilities.iter().all(|value| {
                matches!(
                    value.as_str(),
                    "audio_stream"
                        | "client_tts"
                        | "desktop_control" | "desktop_materials"
                        | "file_transfer"
                        | "screen_capture"
                        | "terminal_control"
                        | "execution_v1"
                )
            });
        if !valid_capabilities {
            return Err("远端设备能力列表必须是固定清单中的排序子集。".into());
        }
        let mut registration = serde_json::json!({"protocol_version":1,"capabilities":capabilities});
        if capabilities.iter().any(|value| value == "execution_v1") {
            registration["workspaces"] = serde_json::to_value(workspaces).map_err(|e| e.to_string())?;
        }
        let mut response = self
            .post_json(
                "/v1/session/open",
                &registration,
                timeout,
            )
            .await?;
        // Older cores reject an unknown capability before creating a session.
        if response.status == 422 && response.body["detail"] == "远端设备能力或编号无效。"
            && capabilities.iter().any(|c| c == "desktop_materials") {
            let compatible: Vec<_> = capabilities.iter().filter(|c| c.as_str() != "desktop_materials").collect();
            response = self.post_json("/v1/session/open",
                &serde_json::json!({"protocol_version":1,"capabilities":compatible}), timeout).await?;
        }
        if response.status != 200 {
            return Err(format!(
                "主机拒绝远端设备会话注册，HTTP 状态码 {}。",
                response.status
            ));
        }
        let lease: RemoteDeviceSessionLease = serde_json::from_value(response.body)
            .map_err(|_| "主机远端设备会话租约格式无效。".to_string())?;
        validate_remote_session_lease(&lease)?;
        let slot = self.connection.lock().await;
        let session = slot.as_ref().ok_or("当前没有已认证的 SSH 主机连接。")?;
        if lease.device_id != session.device_id {
            return Err("主机返回的会话租约属于其他设备。".into());
        }
        drop(slot);
        *self.active_lease.lock().await = Some(lease.clone());
        Ok(lease)
    }

    /// poll_remote_device_task（拉取普通设备任务）：不创建旧播放专用轮询。
    pub async fn poll_remote_device_task(
        &self,
        lease: &RemoteDeviceSessionLease,
        wait_ms: u32,
        timeout: Duration,
    ) -> Result<Option<RemoteDeviceTask>, String> {
        validate_remote_session_lease(lease)?;
        if wait_ms > 5_000 || timeout.is_zero() || timeout > Duration::from_secs(15) {
            return Err("远端设备轮询等待或超时时限无效。".into());
        }
        let payload = serde_json::json!({
            "protocol_version":1,
            "connection_generation":lease.connection_generation,
            "executor_generation":lease.executor_generation,
            "wait_ms":wait_ms,
        });

        let response = self.post_json("/v1/session/poll", &payload, timeout).await?;
        if response.status != 200 {
            return Err(format!(
                "远端设备任务轮询失败，HTTP 状态码 {}。",
                response.status
            ));
        }
        let poll: RemoteDeviceTaskPoll = serde_json::from_value(response.body)
            .map_err(|_| "远端设备任务轮询回执格式无效。".to_string())?;
        if poll.protocol_version != 1
            || poll.result != "accepted"
            || poll.device_id != lease.device_id
            || poll.core_session_id != lease.core_session_id
            || poll.connection_generation != lease.connection_generation
            || poll.executor_generation != lease.executor_generation
        {
            return Err("远端设备任务轮询回执与当前设备租约不匹配。".into());
        }
        if let Some(task) = &poll.task {
            validate_remote_device_task(task, lease)?;

        }
        Ok(poll.task)
    }

    /// complete_remote_device_task（提交原任务回执）：失败或断线时不自动重做。
    pub async fn complete_remote_device_task(
        &self,
        lease: &RemoteDeviceSessionLease,
        task: &RemoteDeviceTask,
        succeeded: bool,
        result: serde_json::Value,
        timeout: Duration,
    ) -> Result<String, String> {
        validate_remote_device_task(task, lease)?;
        if timeout.is_zero() || timeout > Duration::from_secs(600) {
            return Err("远端设备回执超时时限无效。".into());
        }
        let payload = task_completion_payload(task, succeeded, &result);
        if serde_json::to_vec(&payload).map_or(true, |encoded| encoded.len() > MAX_TASK_RECEIPT_BYTES) {
            return Err("远端设备操作结果超过大小限制。".into());
        }
        let response = self
            .post_json(
                "/v1/session/complete",
                &payload,
                timeout,
            )
            .await?;
        if response.status != 200 {
            return Err(format!(
                "主机未接受远端设备任务回执，HTTP 状态码 {}。",
                response.status
            ));
        }
        let receipt = response
            .body
            .get("result")
            .and_then(serde_json::Value::as_str)
            .ok_or("主机远端设备回执格式无效。")?;
        if !matches!(receipt, "accepted" | "already_completed") {
            return Err("主机返回了未知的远端设备回执状态。".into());
        }
        Ok(receipt.to_string())
    }

    /// reconcile_remote_device_receipt（跨连接结算旧回执）：只结算原任务，不派发副作用。
    pub async fn reconcile_remote_device_receipt(
        &self,
        lease: &RemoteDeviceSessionLease,
        receipt: &PendingDeviceReceipt,
        timeout: Duration,
    ) -> Result<String, String> {
        validate_remote_session_lease(lease)?;
        if receipt.device_id != lease.device_id
            || receipt.task_id.is_empty()
            || receipt.task_id.len() > 128
            || receipt.task_id.trim() != receipt.task_id
            || receipt.core_session_id.is_empty()
            || receipt.core_session_id.len() > 128
            || receipt.core_session_id.trim() != receipt.core_session_id
            || receipt.connection_generation == 0
            || receipt.executor_generation == 0
            || receipt.sequence == 0
            || timeout.is_zero()
            || timeout > Duration::from_secs(30)
            || serde_json::to_vec(&receipt.result).map_or(true, |bytes| bytes.len() > 256 * 1024)
        {
            return Err("待恢复设备回执与当前设备或原代次不匹配，或超过大小时限。".into());
        }
        let response = self
            .post_json(
                "/v1/session/reconcile",
                &serde_json::json!({
                    "protocol_version":1,
                    "task_id":receipt.task_id,
                    "core_session_id":receipt.core_session_id,
                    "connection_generation":receipt.connection_generation,
                    "executor_generation":receipt.executor_generation,
                    "sequence":receipt.sequence,
                    "succeeded":receipt.succeeded,
                    "result":receipt.result,
                }),
                timeout,
            )
            .await?;
        if response.status != 200 {
            let detail = response
                .body
                .get("detail")
                .and_then(serde_json::Value::as_str)
                .map(|value| value.chars().take(160).collect::<String>())
                .unwrap_or_default();
            return Err(format!(
                "核心未接受原任务回执恢复，HTTP 状态码 {}；{}；本地回执保留。",
                response.status, detail
            ));
        }
        if response
            .body
            .get("protocol_version")
            .and_then(serde_json::Value::as_u64)
            != Some(1)
            || response
                .body
                .get("task_id")
                .and_then(serde_json::Value::as_str)
                != Some(receipt.task_id.as_str())
        {
            return Err("原任务回执恢复响应与本地任务编号不匹配；本地回执保留。".into());
        }
        match response
            .body
            .get("result")
            .and_then(serde_json::Value::as_str)
        {
            Some(value @ ("reconciled" | "already_completed" | "pending" | "unknown")) => {
                Ok(value.to_owned())
            }
            _ => Err("核心返回了未知的原任务回执恢复状态；本地回执保留。".into()),
        }
    }

    /// close_remote_device_session（关闭远端任务通道）：不迁移或重放在途任务。
    /// heartbeat_remote_device_session（续接长任务租约）：只续租当前会话，不领取新任务。
    pub async fn heartbeat_remote_device_session(
        &self,
        lease: &RemoteDeviceSessionLease,
        timeout: Duration,
    ) -> Result<(), String> {
        validate_remote_session_lease(lease)?;
        if timeout.is_zero() || timeout > Duration::from_secs(15) {
            return Err("远端设备续租超时时限无效。".into());
        }
        let response = self
            .post_json(
                "/v1/session/heartbeat",
                &serde_json::json!({
                    "protocol_version":1,
                    "connection_generation":lease.connection_generation,
                    "executor_generation":lease.executor_generation,
                }),
                timeout,
            )
            .await?;
        if response.status != 200
            || response
                .body
                .get("result")
                .and_then(serde_json::Value::as_str)
                != Some("accepted")
            || response
                .body
                .get("device_id")
                .and_then(serde_json::Value::as_str)
                != Some(lease.device_id.as_str())
            || response
                .body
                .get("connection_generation")
                .and_then(serde_json::Value::as_u64)
                != Some(lease.connection_generation)
            || response
                .body
                .get("executor_generation")
                .and_then(serde_json::Value::as_u64)
                != Some(lease.executor_generation)
        {
            return Err(format!(
                "主机未确认当前远端设备租约续接，HTTP 状态码 {}。",
                response.status
            ));
        }
        Ok(())
    }

    pub async fn close_remote_device_session(
        &self,
        lease: &RemoteDeviceSessionLease,
        timeout: Duration,
    ) -> Result<bool, String> {
        validate_remote_session_lease(lease)?;
        {
            let mut active = self.active_lease.lock().await;
            if active.as_ref().is_some_and(|current| {
                current.device_id == lease.device_id
                    && current.connection_generation == lease.connection_generation
                    && current.executor_generation == lease.executor_generation
            }) {
                *active = None;
            }
        }
        let response = self
            .post_json(
                "/v1/session/close",
                &serde_json::json!({
                    "protocol_version":1,
                    "connection_generation":lease.connection_generation,
                    "executor_generation":lease.executor_generation,
                }),
                timeout,
            )
            .await?;
        if response.status != 200 {
            return Err(format!(
                "主机未接受远端设备会话关闭，HTTP 状态码 {}。",
                response.status
            ));
        }
        Ok(matches!(
            response
                .body
                .get("result")
                .and_then(serde_json::Value::as_str),
            Some("closed")
        ))
    }

    /// run_remote_device_task_channel（运行受管设备任务通道）：错误或断线时不重放原操作。
    pub async fn run_remote_device_task_channel<F, Fut>(
        &self,
        stop: Arc<AtomicBool>,
        execute: F,
    ) -> Result<(), String>
    where
        F: FnMut(RemoteDeviceTask) -> Fut,
        Fut: Future<Output = Result<RemoteDeviceTaskResult, String>>,
    {
        let lease = self
            .open_remote_device_session(Duration::from_secs(10))
            .await?;
        self.run_remote_device_task_channel_for_lease(lease, stop, execute)
            .await
    }

    /// run_remote_device_task_channel_for_lease（运行指定租约）：重连后不得复用旧代次。
    pub async fn run_remote_device_task_channel_for_lease<F, Fut>(
        &self,
        lease: RemoteDeviceSessionLease,
        stop: Arc<AtomicBool>,
        execute: F,
    ) -> Result<(), String>
    where
        F: FnMut(RemoteDeviceTask) -> Fut,
        Fut: Future<Output = Result<RemoteDeviceTaskResult, String>>,
    {
        self.run_remote_device_task_channel_inner(lease, stop, None, execute)
            .await
    }

    /// run_remote_device_task_channel_for_lease_with_receipts（带本地回执日志的任务通道）。
    pub async fn run_remote_device_task_channel_for_lease_with_receipts<F, Fut>(
        &self,
        lease: RemoteDeviceSessionLease,
        stop: Arc<AtomicBool>,
        journal: &DeviceTaskReceiptJournal,
        execute: F,
    ) -> Result<(), String>
    where
        F: FnMut(RemoteDeviceTask) -> Fut,
        Fut: Future<Output = Result<RemoteDeviceTaskResult, String>>,
    {
        self.run_remote_device_task_channel_inner(lease, stop, Some(journal), execute)
            .await
    }

    async fn run_remote_device_task_channel_inner<F, Fut>(
        &self,
        lease: RemoteDeviceSessionLease,
        stop: Arc<AtomicBool>,
        journal: Option<&DeviceTaskReceiptJournal>,
        execute: F,
    ) -> Result<(), String>
    where
        F: FnMut(RemoteDeviceTask) -> Fut,
        Fut: Future<Output = Result<RemoteDeviceTaskResult, String>>,
    {
        validate_remote_session_lease(&lease)?;
        *self.active_lease.lock().await = Some(lease.clone());
        let result = async {
            if let Some(journal) = journal {
                for receipt in journal.pending_for_device(&lease.device_id)? {
                    let state = self
                        .reconcile_remote_device_receipt(&lease, &receipt, Duration::from_secs(10))
                        .await?;
                    if matches!(state.as_str(), "reconciled" | "already_completed") {
                        journal.remove(&receipt.device_id, &receipt.task_id)?;
                    }
                }
            }
            let execute = tokio::sync::Mutex::new(execute);
            let work=self.run_remote_device_tasks(&lease,&stop,journal,&execute);
            if lease.capabilities.iter().any(|capability|capability=="file_transfer") {
                let session=self.current_session().await?;
                let warm=self.warm_business_channels(&session,&lease);
                tokio::pin!(warm,work);
            tokio::select! { result=&mut work=>result, _=&mut warm=>work.await }
            } else {
                work.await
            }
        };
        let result = result.await;
        let close_result = self
            .close_remote_device_session(&lease, Duration::from_secs(5))
            .await;
        match (result, close_result) {
            (Err(error), _) => Err(error),
            (Ok(()), Ok(_) | Err(_)) => Ok(()),
        }
    }

    async fn warm_business_channels(&self, session:&Arc<ConnectedDeviceSession>, lease:&RemoteDeviceSessionLease) {
        // 后台准备全部既有预算，包括首次截图后的完成回执；不等待预热才领取任务。
        let _=tokio::join!(
            self.file_channel(session,lease,false,Duration::from_secs(10)),
            self.file_channel(session,lease,false,Duration::from_secs(10)),
            self.file_channel(session,lease,false,Duration::from_secs(10)),
            self.file_channel(session,lease,true,Duration::from_secs(10)),
            self.control_channel(session,"/v1/session/poll",Duration::from_secs(10)),
            self.control_channel(session,"/v1/session/poll",Duration::from_secs(10)),
            self.control_channel(session,"/v1/session/complete",Duration::from_secs(10)),
            self.control_channel(session,"/v1/session/heartbeat",Duration::from_secs(10))
        );
    }

    async fn run_remote_device_tasks<F, Fut>(&self, lease:&RemoteDeviceSessionLease, stop:&AtomicBool,
        journal:Option<&DeviceTaskReceiptJournal>, execute:&tokio::sync::Mutex<F>)->Result<(),String>
    where F:FnMut(RemoteDeviceTask)->Fut, Fut:Future<Output=Result<RemoteDeviceTaskResult,String>> {
        use futures_util::{stream::FuturesUnordered, StreamExt};
        let desktop=tokio::sync::Mutex::new(());
        let mut running=FuturesUnordered::new();
        let mut poll=None;
        let mut renewal: Option<futures_util::future::BoxFuture<'_, Result<(), String>>>=None;
        let mut heartbeat=tokio::time::interval(Duration::from_secs(20));
        heartbeat.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        heartbeat.tick().await;
        loop {
            if stop.load(Ordering::Acquire) && running.is_empty() && poll.is_none(){return Ok(());}
            if !stop.load(Ordering::Acquire) && running.len()<16 && poll.is_none(){
                if let Some(journal)=journal {journal.ensure_room()?;}
                poll=Some(Box::pin(self.poll_remote_device_task(lease,1000,Duration::from_secs(8))));
            }
            tokio::select! {
                Some(result)=running.next(),if !running.is_empty()=>result?,
                result=async{match poll.as_mut(){Some(poll)=>poll.as_mut().await,None=>std::future::pending().await}}=>{
                    poll=None;
                    let Some(task)=result? else{continue;};
                    let independent=matches!(task.operation.as_str(),"screen.capture_file"|"window.capture"|"desktop.material")
                        || task.operation.starts_with("file.")
                        || task.operation.starts_with("execution.")
                        || task.operation.starts_with("terminal.");
                    let future=(execute.lock().await)(task.clone());
                    let desktop=&desktop;
                    running.push(async move{
                        let guard=if independent{None}else{Some(desktop.lock().await)};
                        let result=future.await;
                        drop(guard);
                        self.complete_remote_task_execution(lease,journal,&task,result).await
                    });
                },
                result=async{match renewal.as_mut(){Some(renewal)=>renewal.as_mut().await,None=>std::future::pending().await}}=>{
                    renewal=None;
                    result?;
                },
                _=heartbeat.tick(),if renewal.is_none()=>{
                    renewal=Some(Box::pin(self.heartbeat_remote_device_session(lease,Duration::from_secs(8))));
                }
            }
        }
    }

    async fn complete_remote_task_execution(
        &self,
        lease: &RemoteDeviceSessionLease,
        journal: Option<&DeviceTaskReceiptJournal>,
        task: &RemoteDeviceTask,
        execution: Result<RemoteDeviceTaskResult, String>,
    ) -> Result<(), String> {
        // Reference samples are read-only and live only in the current voice session.
        let journal = journal.filter(|_| task.operation != "desktop.material");
        let mut outcome = bounded_task_receipt(task, execution?)?;
        #[cfg(test)]
        let measured = std::time::Instant::now();
        #[cfg(test)]
        let is_material = outcome.material.is_some();
        if let Some(journal) = journal {
            journal.record(task, &outcome)?;
        }
        #[cfg(test)]
        let journal_ms = measured.elapsed().as_secs_f64() * 1000.0;
        if let Some(material) = outcome.material.take() {
            match material {
                RemoteTaskMaterial::Upload(bytes) => self.deliver_task_material(lease, task, &outcome, &bytes).await?,
                RemoteTaskMaterial::Download(received) => {
                    validate_remote_device_task(task, lease)?;
                    let response = tokio::time::timeout(Duration::from_secs(10), received.lane().request(serde_json::json!({
                        "action":"received", "transfer_id":outcome.result["transfer_id"],
                        "completion":task_completion_payload(task, outcome.succeeded, &outcome.result),
                    }))).await.map_err(|_| "文件完成确认超时，原任务不得重放。")??;
                    if response.status != 200 || response.body["task_id"] != task.task_id
                        || response.body["transfer_id"] != outcome.result["transfer_id"]
                        || response.body["bytes"] != received.receipt.bytes
                        || response.body["sha256"] != received.receipt.sha256
                        || !matches!(response.body["result"].as_str(), Some("accepted" | "already_completed")) {
                        return Err("文件与原任务未取得统一完成确认。".into());
                    }
                    received.confirm();
                },
            }
        } else {
            self.complete_remote_device_task(
                lease, task, outcome.succeeded, outcome.result, Duration::from_secs(10),
            ).await?;
        }
        #[cfg(test)]
        let confirmed_ms = measured.elapsed().as_secs_f64() * 1000.0;
        if let Some(journal) = journal {
            journal.remove(&task.device_id, &task.task_id)?;
        }
        #[cfg(test)]
        if is_material {
            let mut timings = self.material_timings.lock().unwrap();
            timings.insert(task.task_id.clone(), [journal_ms, confirmed_ms - journal_ms,
                measured.elapsed().as_secs_f64() * 1000.0 - confirmed_ms]);
            while timings.len() > 256 { timings.pop_first(); }
        }
        Ok(())
    }

    async fn deliver_task_material(&self, lease: &RemoteDeviceSessionLease, task: &RemoteDeviceTask,
        outcome: &RemoteDeviceTaskResult, bytes: &[u8]) -> Result<(), String> {
        validate_remote_device_task(task, lease)?;
        let transfer = outcome.result["transfer_id"].as_str().ok_or("材料缺少原传输编号。")?;
        let parent = task.arguments["parent_request_id"].as_str().unwrap_or(&task.task_id);
        let session = self.current_session().await?;
        let lane = self.file_channel(&session, lease, task.operation == "screen.capture_file"
            || bytes.len() as u64 <= crate::business_channel::SMALL_BYTES, Duration::from_secs(15)).await?;
        let priority = if task.operation == "screen.capture_file" { crate::business_send::SCREEN }
            else if bytes.len() as u64 <= crate::business_channel::SMALL_BYTES { crate::business_send::SMALL }
            else { crate::business_send::BULK };
        lane.register_prioritized_transfer(transfer, priority)?;
        let owner = crate::business_files::TransferOwner { lane: lane.clone(),
            transfer: transfer.to_owned(), finished: false.into() };
        let delivery = tokio::time::timeout(Duration::from_secs(30), lane.deliver(serde_json::json!({
            "action":"deliver", "transfer_id":transfer, "parent_request_id":parent,
            "completion":task_completion_payload(task, outcome.succeeded, &outcome.result),
        }), transfer, bytes)).await;
        let response = delivery.map_err(|_| "材料交付超时，原任务不得重放。")??;
        if response.status != 200 || response.body["task_id"] != task.task_id
            || response.body["transfer_id"] != transfer || response.body["bytes"] != bytes.len()
            || response.body["sha256"] != outcome.result["sha256"]
            || !matches!(response.body["result"].as_str(), Some("accepted" | "already_completed")) {
            return Err("材料与原任务未取得统一完成确认。".into());
        }
        owner.finished.store(true, Ordering::Release);
        Ok(())
    }

    /// submit_pairing_request（签名配对申请）：私钥只从当前项目加密记录读取，不经界面传输。
    pub async fn submit_pairing_request(
        &self,
        device_id: &str,
        pairing_code: &str,
        timeout: Duration,
    ) -> Result<GatewayResponse, String> {
        if pairing_code.len() != 6 || !pairing_code.bytes().all(|byte| byte.is_ascii_digit()) {
            return Err("配对码必须是 6 位数字。".into());
        }
        let session = self.current_session().await?;
        if session.device_id != device_id {
            return Err("配对请求设备编号与当前 SSH 客户端身份不匹配。".into());
        }
        let private_key_text = load_session_signing_key(self, &session)?;
        if private_key_text.is_empty() || private_key_text.len() > 64 * 1024 {
            return Err("本机存储中的设备私钥为空或超过大小上限。".into());
        }
        let private_key = PrivateKey::from_openssh(private_key_text.as_str())
            .map_err(|_| "本机存储中的设备私钥无法读取。".to_string())?;
        let body = signed_pairing_request(&private_key, device_id, pairing_code)?;
        session
            .connection
            .post_json("/v1/pairing/request", &body, timeout)
            .await
    }

    /// disconnect（断开）：只关闭连接，不重试未结算业务任务。
    pub async fn disconnect(&self) -> Result<bool, String> {
        self.invalidate_lan_version().await;
        *self.active_lease.lock().await = None;
        let connection = self.connection.lock().await.take();
        match connection {
            Some(connection) => {
                connection.close().await?;
                Ok(true)
            }
            None => Ok(false),
        }
    }

    /// connected（连接状态）：只报告本机连接对象，不访问远端或续租。
    pub async fn connected(&self) -> bool {
        self.connection
            .lock()
            .await
            .as_ref()
            .is_some_and(|session| !session.connection.is_closed())
    }
}

fn pairing_proof_message(
    device_id: &str,
    fingerprint: &str,
    pairing_code: &str,
    client_nonce: &[u8; 24],
) -> Result<Vec<u8>, String> {
    if device_id.is_empty()
        || device_id.len() > 128
        || device_id.trim() != device_id
        || !device_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'))
        || !fingerprint.starts_with("SHA256:")
        || pairing_code.len() != 6
        || !pairing_code.bytes().all(|byte| byte.is_ascii_digit())
    {
        return Err("设备配对证明字段无效。".into());
    }
    let fields = [
        device_id.as_bytes(),
        fingerprint.as_bytes(),
        pairing_code.as_bytes(),
        client_nonce.as_slice(),
    ];
    let mut message = b"voice-terminal-device-pairing-v1\0".to_vec();
    for field in fields {
        let length = u32::try_from(field.len()).map_err(|_| "配对证明字段超过长度上限。")?;
        message.extend_from_slice(&length.to_be_bytes());
        message.extend_from_slice(field);
    }
    Ok(message)
}

fn signed_pairing_request(
    private_key: &PrivateKey,
    device_id: &str,
    pairing_code: &str,
) -> Result<serde_json::Value, String> {
    if private_key.algorithm() != Algorithm::Ed25519 || private_key.is_encrypted() {
        return Err("配对申请只支持未加密的本机 Ed25519 设备身份。".into());
    }
    let keypair = private_key
        .key_data()
        .ed25519()
        .ok_or_else(|| "系统凭据不是 Ed25519 设备身份。".to_string())?;
    let public_key = private_key
        .public_key()
        .to_openssh()
        .map_err(|_| "设备公钥编码失败。".to_string())?;
    let fingerprint = private_key
        .public_key()
        .fingerprint(HashAlg::Sha256)
        .to_string();
    let client_nonce = rand::random::<[u8; 24]>();
    let proof = pairing_proof_message(device_id, &fingerprint, pairing_code, &client_nonce)?;
    let signing_key = SigningKey::from_bytes(keypair.private.as_ref());
    let signature = signing_key.sign(&proof).to_bytes();
    Ok(serde_json::json!({
        "protocol_version": 1,
        "device_id": device_id,
        "public_key": public_key,
        "pairing_code": pairing_code,
        "client_nonce": base64::engine::general_purpose::STANDARD.encode(client_nonce),
        "signature": base64::engine::general_purpose::STANDARD.encode(signature),
    }))
}

fn random_hex_id() -> String {
    rand::random::<[u8; 16]>()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn unix_timestamp_ms() -> Result<u64, String> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|value| value.as_millis().min(u128::from(u64::MAX)) as u64)
        .map_err(|_| "系统时间早于 Unix epoch，无法签署设备请求。".to_string())
}

fn append_canonical_json(value: &serde_json::Value, output: &mut Vec<u8>) -> Result<(), String> {
    use serde_json::Value;
    match value {
        Value::Null => output.extend_from_slice(b"null"),
        Value::Bool(true) => output.extend_from_slice(b"true"),
        Value::Bool(false) => output.extend_from_slice(b"false"),
        Value::Number(value) => output.extend_from_slice(value.to_string().as_bytes()),
        Value::String(value) => output.extend_from_slice(
            &serde_json::to_vec(value).map_err(|_| "设备请求 JSON 字符串编码失败。")?,
        ),
        Value::Array(values) => {
            output.push(b'[');
            for (index, item) in values.iter().enumerate() {
                if index > 0 {
                    output.push(b',');
                }
                append_canonical_json(item, output)?;
            }
            output.push(b']');
        }
        Value::Object(values) => {
            output.push(b'{');
            let mut keys = values.keys().collect::<Vec<_>>();
            keys.sort();
            for (index, key) in keys.iter().enumerate() {
                if index > 0 {
                    output.push(b',');
                }
                output.extend_from_slice(
                    &serde_json::to_vec(key).map_err(|_| "设备请求 JSON 字段编码失败。")?,
                );
                output.push(b':');
                let child = values.get(*key).ok_or("设备请求 JSON 字段丢失。")?;
                append_canonical_json(child, output)?;
            }
            output.push(b'}');
        }
    }
    Ok(())
}

#[cfg(test)]
fn device_request_proof_message(
    device_id: &str,
    path: &str,
    core_session_id: &str,
    challenge: &str,
    timestamp_ms: u64,
    body: &serde_json::Value,
) -> Result<Vec<u8>, String> {
    device_request_proof_message_for_method(
        "POST",
        device_id,
        path,
        core_session_id,
        challenge,
        timestamp_ms,
        body,
    )
}

fn device_request_proof_message_for_method(
    method: &str,
    device_id: &str,
    path: &str,
    core_session_id: &str,
    challenge: &str,
    timestamp_ms: u64,
    body: &serde_json::Value,
) -> Result<Vec<u8>, String> {
    let device_id_ok = !device_id.is_empty()
        && device_id.len() <= 128
        && device_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'));
    let session_ok = core_session_id.len() == 32
        && core_session_id
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase());
    let challenge_ok = (32..=128).contains(&challenge.len())
        && challenge
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'));
    let target_ok = (method == "POST"
        && matches!(
            path,
            "/v1/status"
                | "/v1/devices"
                | "/v1/session/open"
                | "/v1/session/poll"
                | "/v1/session/complete"
                | "/v1/session/event"
                | "/v1/session/reconcile"
                | "/v1/session/heartbeat"
                | "/v1/session/close"
                | "/v1/interaction/prepare"
                | "/v1/interaction/abort"
                | "/v1/management"
                | "/v1/file-transfer"
                | "/v1/dsh-console"
        ))
        || (method == "GET" && matches!(path, "/v1/media" | "/v1/voice" | "/v1/dsh-console" | "/v1/observation" | "/v2/control" | "/v2/files"));
    if !device_id_ok || !target_ok || !session_ok || !challenge_ok {
        return Err("设备业务请求签名字段无效。".into());
    }
    let mut canonical_body = Vec::new();
    append_canonical_json(body, &mut canonical_body)?;
    let body_digest = Sha256::digest(canonical_body);
    let timestamp = timestamp_ms.to_string();
    let fields: [&[u8]; 7] = [
        method.as_bytes(),
        path.as_bytes(),
        device_id.as_bytes(),
        core_session_id.as_bytes(),
        challenge.as_bytes(),
        timestamp.as_bytes(),
        body_digest.as_slice(),
    ];
    let mut message = b"voice-terminal-device-request-v1\0".to_vec();
    for field in fields {
        let length = u32::try_from(field.len()).map_err(|_| "设备请求签名字段超过长度上限。")?;
        message.extend_from_slice(&length.to_be_bytes());
        message.extend_from_slice(field);
    }
    Ok(message)
}

fn valid_dsh_transfer_id(value: &str) -> bool {
    value.len() == 32
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn valid_dsh_request_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'))
}

fn validate_sha256(value: &str) -> Result<(), String> {
    if value.len() != 64
        || !value
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
    {
        return Err("固定文件通道摘要必须是小写 SHA-256。".into());
    }
    Ok(())
}

fn validate_remote_session_lease(lease: &RemoteDeviceSessionLease) -> Result<(), String> {
    let device_id_ok = !lease.device_id.is_empty()
        && lease.device_id.len() <= 128
        && lease.device_id != "local"
        && lease
            .device_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'));
    let core_session_ok = lease.core_session_id.len() == 32
        && lease
            .core_session_id
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte));
    let capabilities_valid = !lease.capabilities.is_empty()
        && lease.capabilities.len() <= 8
        && lease.capabilities.windows(2).all(|pair| pair[0] < pair[1])
        && lease.capabilities.iter().all(|value| {
            matches!(
                value.as_str(),
                "audio_stream"
                    | "client_tts"
                    | "desktop_control" | "desktop_materials"
                    | "file_transfer"
                    | "screen_capture"
                    | "terminal_control"
                    | "execution_v1"
            )
        });
    if lease.protocol_version != 1
        || lease.result != "accepted"
        || !device_id_ok
        || !core_session_ok
        || lease.connection_generation == 0
        || lease.executor_generation == 0
        || !capabilities_valid
    {
        return Err("远端设备会话租约字段或能力无效。".into());
    }
    Ok(())
}

fn validate_remote_device_task(
    task: &RemoteDeviceTask,
    lease: &RemoteDeviceSessionLease,
) -> Result<(), String> {
    let request_id_ok = !task.request_id.is_empty()
        && task.request_id.len() <= 128
        && task
            .request_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'));
    if !request_id_ok
        || task.task_id != task.request_id
        || task.device_id != lease.device_id
        || task.core_session_id != lease.core_session_id
        || task.connection_generation != lease.connection_generation
        || task.executor_generation != lease.executor_generation
        || task.sequence == 0
        || !REMOTE_DEVICE_OPERATIONS.contains(&task.operation.as_str())
        || !task.arguments.is_object()
        || serde_json::to_vec(&task.arguments).map_or(true, |encoded| encoded.len() > 256 * 1024)
    {
        return Err("远端桌面任务与固定设备、代次或操作白名单不匹配。".into());
    }
    Ok(())
}

fn sign_device_gateway_request_for_method(
    private_key: &PrivateKey,
    method: &str,
    device_id: &str,
    path: &str,
    body: &serde_json::Value,
    challenge: &DeviceGatewayChallenge,
    timestamp_ms: u64,
) -> Result<DeviceGatewayAuthHeaders, String> {
    if private_key.algorithm() != Algorithm::Ed25519 || private_key.is_encrypted() {
        return Err("设备业务签名只支持未加密的本机 Ed25519 身份。".into());
    }
    let keypair = private_key
        .key_data()
        .ed25519()
        .ok_or_else(|| "系统凭据不是 Ed25519 设备身份。".to_string())?;
    let message = device_request_proof_message_for_method(
        method,
        device_id,
        path,
        &challenge.core_session_id,
        &challenge.challenge,
        timestamp_ms,
        body,
    )?;
    let signing_key = SigningKey::from_bytes(keypair.private.as_ref());
    let signature = signing_key.sign(&message).to_bytes();
    Ok(DeviceGatewayAuthHeaders {
        device_id: device_id.to_string(),
        core_session_id: challenge.core_session_id.clone(),
        challenge: challenge.challenge.clone(),
        timestamp_ms,
        signature: base64::engine::general_purpose::STANDARD.encode(signature),
    })
}

fn validate_gateway_auth_headers(auth: &DeviceGatewayAuthHeaders) -> Result<(), String> {
    let device_id_ok = !auth.device_id.is_empty()
        && auth.device_id.len() <= 128
        && auth
            .device_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'));
    let session_ok = auth.core_session_id.len() == 32
        && auth
            .core_session_id
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase());
    let challenge_ok = (32..=128).contains(&auth.challenge.len())
        && auth
            .challenge
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'));
    let signature_ok = base64::engine::general_purpose::STANDARD
        .decode(auth.signature.as_bytes())
        .is_ok_and(|value| value.len() == 64);
    if !device_id_ok || !session_ok || !challenge_ok || !signature_ok {
        return Err("设备请求授权头字段无效。".into());
    }
    Ok(())
}

fn encode_http_request(
    path: &str,
    body: &serde_json::Value,
    auth: Option<&DeviceGatewayAuthHeaders>,
) -> Result<Vec<u8>, String> {
    if path.len() > 512
        || !path.starts_with("/v1/")
        || !path
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'/' | b'_' | b'-' | b'.'))
    {
        return Err("SSH 业务网关只接受固定版本路径。".into());
    }
    let payload = serde_json::to_vec(body).map_err(|_| "SSH 业务请求不是有效 JSON。")?;
    if payload.len() > MAX_REQUEST_BYTES {
        return Err("SSH 业务请求超过大小上限。".into());
    }
    let authorization_headers = if let Some(auth) = auth {
        validate_gateway_auth_headers(auth)?;
        format!(
            "X-Voice-Terminal-Device-ID: {}\r\nX-Voice-Terminal-Core-Session-ID: {}\r\nX-Voice-Terminal-Challenge: {}\r\nX-Voice-Terminal-Timestamp-Ms: {}\r\nX-Voice-Terminal-Signature: {}\r\n",
            auth.device_id, auth.core_session_id, auth.challenge, auth.timestamp_ms, auth.signature,
        )
    } else {
        String::new()
    };
    let head = format!(
        "POST {path} HTTP/1.1\r\nHost: voice-terminal-device-gateway\r\nAccept: application/json\r\nContent-Type: application/json\r\n{authorization_headers}Connection: close\r\nContent-Length: {}\r\n\r\n",
        payload.len()
    );
    let mut request = Vec::with_capacity(head.len() + payload.len());
    request.extend_from_slice(head.as_bytes());
    request.extend_from_slice(&payload);
    Ok(request)
}

fn parse_http_response(response: &[u8]) -> Result<GatewayResponse, String> {
    let header_end = response
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .ok_or_else(|| {
            format!(
                "SSH 业务回执缺少完整 HTTP 响应头（已收到 {} 字节）。",
                response.len(),
            )
        })?;
    if header_end > MAX_HEADER_BYTES || response.len() > MAX_HEADER_BYTES + MAX_RESPONSE_BYTES + 4 {
        return Err("SSH 业务回执超过大小上限。".into());
    }
    let header = std::str::from_utf8(&response[..header_end])
        .map_err(|_| "SSH 业务回执 HTTP 响应头编码无效。".to_string())?;
    let mut lines = header.split("\r\n");
    let status_line = lines
        .next()
        .ok_or_else(|| "SSH 业务回执缺少 HTTP 状态行。".to_string())?;
    let mut status_parts = status_line.split_ascii_whitespace();
    let version = status_parts.next().unwrap_or_default();
    let status = status_parts
        .next()
        .and_then(|value| value.parse::<u16>().ok())
        .filter(|value| (100..=599).contains(value))
        .ok_or_else(|| "SSH 业务回执 HTTP 状态码无效。".to_string())?;
    if !matches!(version, "HTTP/1.0" | "HTTP/1.1") || status_parts.next().is_none() {
        return Err("SSH 业务回执 HTTP 状态行格式无效。".into());
    }
    let mut content_length = None;
    let mut content_type = None;
    for line in lines {
        let (name, value) = line
            .split_once(':')
            .ok_or_else(|| "SSH 业务回执 HTTP 响应头格式无效。".to_string())?;
        let value = value.trim();
        if name.eq_ignore_ascii_case("content-length") {
            if content_length.is_some() {
                return Err("SSH 业务回执重复声明 HTTP 内容长度。".into());
            }
            content_length = Some(
                value
                    .parse::<usize>()
                    .map_err(|_| "SSH 业务回执 HTTP 内容长度无效。".to_string())?,
            );
        } else if name.eq_ignore_ascii_case("transfer-encoding") {
            return Err("SSH 业务回执不接受分块 HTTP 编码。".into());
        } else if name.eq_ignore_ascii_case("content-encoding")
            && !value.eq_ignore_ascii_case("identity")
        {
            return Err("SSH 业务回执不接受压缩 HTTP 内容。".into());
        } else if name.eq_ignore_ascii_case("content-type") {
            if content_type.is_some() {
                return Err("SSH 业务回执重复声明媒体类型。".into());
            }
            content_type = Some(value.to_ascii_lowercase());
        }
    }
    let expected =
        content_length.ok_or_else(|| "SSH 业务回执未声明 HTTP 内容长度。".to_string())?;
    if expected > MAX_RESPONSE_BYTES {
        return Err("SSH 业务回执超过大小上限。".into());
    }
    let body_start = header_end + 4;
    let payload = response
        .get(body_start..)
        .filter(|payload| payload.len() == expected)
        .ok_or_else(|| "SSH 业务回执 HTTP 内容长度不匹配。".to_string())?;
    if !content_type
        .as_deref()
        .is_some_and(|value| value.starts_with("application/json"))
    {
        return Err("SSH 业务回执媒体类型不是 application/json。".into());
    }
    let body = if payload.is_empty() {
        serde_json::Value::Null
    } else {
        serde_json::from_slice(payload).map_err(|_| "SSH 业务回执 JSON 内容无效。".to_string())?
    };
    Ok(GatewayResponse { status, body })
}

#[cfg(test)]
mod tests {
    include!("ssh_latency_simulation.rs");
    use super::*;

    #[test]
    fn task_material_bytes_stay_out_of_control_receipts_and_diagnostics() {
        let outcome = RemoteDeviceTaskResult::with_material(vec![33; 256], serde_json::json!({
            "transfer_id":"00000000000000000000000000000000"})).unwrap();
        let encoded = serde_json::to_value(&outcome).unwrap();
        assert!(encoded.get("material").is_none());
        assert_eq!(encoded["result"]["bytes"], 256);
        let restored: RemoteDeviceTaskResult = serde_json::from_value(encoded).unwrap();
        assert!(restored.material.is_none());
        assert_eq!(restored.result, outcome.result);
        assert!(!format!("{outcome:?}").contains("[33, 33"));
    }

    static PYTHON_GATEWAY_TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

    #[tokio::test]
    async fn management_reuses_a_pinned_ssh_channel_and_rotates_only_after_lease_expiry() {
        assert_management_reuse(true, false).await;
    }

    #[tokio::test]
    async fn legacy_management_keeps_lease_identity_but_revalidates_each_new_channel() {
        assert_management_reuse(false, false).await;
    }

    #[tokio::test]
    async fn connection_notice_keeps_the_authenticated_management_channel_for_acknowledgement() {
        assert_management_reuse(true, true).await;
    }

    async fn assert_management_reuse(persistent: bool, connection_notice: bool) {
        use tokio::io::{AsyncBufReadExt, BufReader};
        use tokio::net::TcpListener;
        let gateway = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let gateway_address = gateway.local_addr().unwrap();
        let served = tokio::spawn(async move {
            let generations = if persistent {
                vec![7, 8]
            } else {
                vec![7, 7, 8]
            };
            let mut first_open = None;
            for generation in generations {
                let (stream, _) = gateway.accept().await.unwrap();
                let mut stream = BufReader::new(stream);
                let mut line = String::new();
                stream.read_line(&mut line).await.unwrap();
                let open: RemoteManagementOpenRequest = serde_json::from_str(&line).unwrap();
                if let Some(first) = &first_open {
                    assert_eq!(open.request_id == *first, generation == 7);
                } else {
                    first_open = Some(open.request_id.clone());
                }
                let opened = RemoteManagementOpenResponse {
                    protocol_version: 1,
                    request_id: open.request_id,
                    target_host_id: open.target_host_id,
                    client_device_id: open.client_device_id,
                    session_generation: generation,
                    expires_at_ms: unix_timestamp_ms().unwrap() + 900_000,
                    product_version: env!("CARGO_PKG_VERSION").into(), build: "fixture-build".into(), native_instance_id: "native-fixture".into(),
                    fields: BTreeMap::new(),
                };
                write_management_line(stream.get_mut(), &opened, MAX_RESPONSE_BYTES)
                    .await
                    .unwrap();
                // 前两次请求必须共用同一通道和同一代次；第三次在过期后使用新通道。
                for _ in 0..if persistent && generation == 7 { 2 } else { 1 } {
                    line.clear();
                    stream.read_line(&mut line).await.unwrap();
                    let request: RemoteManagementRequest = serde_json::from_str(&line).unwrap();
                    assert_eq!(request.session_generation, generation);
                    let notify = connection_notice && request.request_id == format!("{:032x}", 1);
                    let acknowledge = connection_notice && request.request_id == format!("{:032x}", 2);
                    if acknowledge { assert_eq!(request.operation, "management.connection.ack"); }
                    let body = if notify { serde_json::json!({"persistent_management":true,"connection_notice":{
                        "control_id":"b".repeat(32),"host_id":"server-a","client_device_id":"test-device","action":"disconnect"}}) }
                        else if acknowledge { serde_json::json!({"acknowledged":true}) }
                        else { serde_json::json!({"core_state":"ready","persistent_management":persistent}) };
                    let response = RemoteManagementResponse {
                        protocol_version: 1,
                        request_id: request.request_id,
                        target_host_id: request.target_host_id,
                        session_generation: generation,
                        operation: request.operation,
                        status: if notify { 409 } else { 200 },
                        body,
                        fields: BTreeMap::new(),
                    };
                    write_management_line(stream.get_mut(), &response, MAX_RESPONSE_BYTES)
                        .await
                        .unwrap();
                }
            }
        });
        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let fingerprint = host_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let host_config = Arc::new(russh::server::Config {
            keys: vec![host_key],
            ..Default::default()
        });
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        let ssh_server = tokio::spawn(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let mut server = LoopbackForwardSshServer {
                gateway: gateway_address,
            };
            let running = russh::server::Server::run_on_socket(&mut server, host_config, &listener);
            ready_tx.send((address, running.handle())).ok();
            running.await
        });
        let (address, handle) = ready_rx.await.unwrap();
        let key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519)
            .unwrap()
            .to_openssh(LineEnding::LF)
            .unwrap();
        let manager = SshDeviceManager::default();
        manager
            .connect_with_test_credentials(
                "test-device",
                SshDeviceTarget {
                    address: "127.0.0.1".into(),
                    port: address.port(),
                    username: "test-device".into(),
                    host_key_sha256: fingerprint,
                    gateway_port: DEFAULT_GATEWAY_PORT,
                },
                key.as_str(),
                key.as_str(),
                Duration::from_secs(5),
            )
            .await
            .unwrap();
        for id in 1..=3 {
            if id == 3 {
                manager
                    .connection
                    .lock()
                    .await
                    .as_mut()
                    .unwrap()
                    .management
                    .lock().await
                    .as_mut()
                    .unwrap()
                    .management_open
                    .as_mut()
                    .unwrap()
                    .1 = std::time::Instant::now();
            }
            let result = manager
                .management_request(
                    &format!("{id:032x}"),
                    "server-a",
                    if connection_notice && id == 2 { "management.connection.ack" } else { "management.status" },
                    if connection_notice && id == 2 { serde_json::json!({"control_id":"b".repeat(32),"host_id":"server-a","client_device_id":"test-device","action":"disconnect"}) } else { serde_json::json!({}) },
                    Duration::from_secs(5),
                )
                .await
                .unwrap();
            assert_eq!(result.session_generation, if id == 3 { 8 } else { 7 });
            if connection_notice && id == 2 { assert_eq!(result.body["acknowledged"], true); }
        }
        served.await.unwrap();
        manager.disconnect().await.unwrap();
        handle.shutdown("management reuse test completed".into());
        ssh_server.await.unwrap().unwrap();
    }

    /// 回归：微软 Win32 OpenSSH 已报告同一连接上的后续命令可能沿用首个 SSH_ORIGINAL_COMMAND
    /// （原始命令标记）。管理与控制必须各用一条 SSH 连接，否则控制请求会被送进管理 JSON 解析。
    #[tokio::test]
    async fn control_requests_keep_their_lane_when_the_server_replays_the_first_command() {
        use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
        use tokio::net::TcpListener;

        const MANAGEMENT_MARKER_BYTES: &[u8] = b"voice-terminal-v1-management";
        const CORE_STATE_JSON: &[u8] = br#"{"core_state":"ready"}"#;

        // 控制网关：一次连接服务一个 HTTP（超文本传输协议）请求，回执后立即结束，与真实桥接收尾一致。
        let control = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let control_address = control.local_addr().unwrap();
        let control_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let control_task = {
            let hits = control_hits.clone();
            tokio::spawn(async move {
                while let Ok((mut stream, _)) = control.accept().await {
                    hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    let mut request = Vec::new();
                    let mut chunk = [0_u8; 1024];
                    while !request.windows(4).any(|window| window == b"\r\n\r\n") {
                        match stream.read(&mut chunk).await {
                            Ok(0) | Err(_) => break,
                            Ok(read) => request.extend_from_slice(&chunk[..read]),
                        }
                    }
                    let header = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
                        CORE_STATE_JSON.len()
                    );
                    let _ = stream.write_all(header.as_bytes()).await;
                    let _ = stream.write_all(CORE_STATE_JSON).await;
                    let _ = stream.flush().await;
                }
            })
        };

        // 管理服务：一次连接先交换会话申请，再接收一个请求行；复用通道期间保持连接。
        let management = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let management_address = management.local_addr().unwrap();
        let management_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let management_task = {
            let hits = management_hits.clone();
            tokio::spawn(async move {
                while let Ok((stream, _)) = management.accept().await {
                    hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    tokio::spawn(async move {
                        let mut stream = BufReader::new(stream);
                        let mut line = String::new();
                        if stream.read_line(&mut line).await.is_err() {
                            return;
                        }
                        let Ok(open) = serde_json::from_str::<serde_json::Value>(&line) else {
                            return;
                        };
                        let opened = serde_json::json!({
                            "protocol_version": 1,
                            "request_id": open["request_id"].clone(),
                            "target_host_id": open["target_host_id"].clone(),
                            "client_device_id": open["client_device_id"].clone(),
                            "session_generation": 7,
                            "expires_at_ms": unix_timestamp_ms().unwrap() + 900_000,
                            "product_version": env!("CARGO_PKG_VERSION"), "build":"fixture-build", "native_instance_id":"native-fixture",
                            "fields": {},
                        });
                        let mut bytes = serde_json::to_vec(&opened).unwrap();
                        bytes.push(b'\n');
                        if stream.get_mut().write_all(&bytes).await.is_err() {
                            return;
                        }
                        line.clear();
                        if stream.read_line(&mut line).await.is_err() {
                            return;
                        }
                        let Ok(request) = serde_json::from_str::<serde_json::Value>(&line) else {
                            return;
                        };
                        let response = serde_json::json!({
                            "protocol_version": 1,
                            "request_id": request["request_id"].clone(),
                            "target_host_id": request["target_host_id"].clone(),
                            "session_generation": 7,
                            "operation": request["operation"].clone(),
                            "status": 200,
                            "body": {"core_state": "ready", "persistent_management": true},
                            "fields": {},
                        });
                        let mut bytes = serde_json::to_vec(&response).unwrap();
                        bytes.push(b'\n');
                        if stream.get_mut().write_all(&bytes).await.is_err() {
                            return;
                        }
                        // 保持复用通道直到对端结束，避免服务端提前关闭。
                        let mut sink = [0_u8; 256];
                        let _ = stream.read(&mut sink).await;
                    });
                }
            })
        };

        /// ReplayedMarkerSshServer（沿用首个标记的测试 SSH 服务）：按连接记录首个 exec 命令并重复使用。
        struct ReplayedMarkerSshServer {
            control: std::net::SocketAddr, // control（控制网关回环地址）。
            management: std::net::SocketAddr, // management（管理服务回环地址）。
            channels: Arc<
                tokio::sync::Mutex<
                    std::collections::HashMap<russh::ChannelId, russh::Channel<russh::server::Msg>>,
                >,
            >, // channels（本连接已接受的会话通道）。
            first_marker: Option<Vec<u8>>, // first_marker（本连接首个 exec 命令，后续沿用）。
        }

        impl russh::server::Server for ReplayedMarkerSshServer {
            type Handler = Self;

            fn new_client(&mut self, _peer: Option<std::net::SocketAddr>) -> Self::Handler {
                ReplayedMarkerSshServer {
                    control: self.control,
                    management: self.management,
                    channels: Arc::new(tokio::sync::Mutex::new(std::collections::HashMap::new())),
                    first_marker: None,
                }
            }
        }

        impl russh::server::Handler for ReplayedMarkerSshServer {
            type Error = russh::Error;

            async fn auth_publickey(
                &mut self,
                _user: &str,
                _key: russh::server::VerifiedPublicKey<'_>,
            ) -> Result<russh::server::Auth, Self::Error> {
                Ok(russh::server::Auth::Accept)
            }

            async fn channel_open_session(
                &mut self,
                channel: russh::Channel<russh::server::Msg>,
                reply: russh::server::ChannelOpenHandle,
                _session: &mut russh::server::Session,
            ) -> Result<(), Self::Error> {
                let channel_id = channel.id();
                self.channels.lock().await.insert(channel_id, channel);
                reply.accept().await;
                Ok(())
            }

            async fn exec_request(
                &mut self,
                channel_id: russh::ChannelId,
                command: &[u8],
                session: &mut russh::server::Session,
            ) -> Result<(), Self::Error> {
                if self.first_marker.is_none() {
                    self.first_marker = Some(command.to_vec());
                }
                let effective = self.first_marker.clone().unwrap_or_default();
                let target = if effective == MANAGEMENT_MARKER_BYTES {
                    self.management
                } else {
                    self.control
                };
                let Some(channel) = self.channels.lock().await.remove(&channel_id) else {
                    let _ = session.channel_failure(channel_id);
                    return Ok(());
                };
                let Ok(upstream) = tokio::net::TcpStream::connect(target).await else {
                    let _ = session.channel_failure(channel_id);
                    return Ok(());
                };
                let _ = session.channel_success(channel_id);
                tokio::spawn(async move {
                    let mut channel = channel.into_stream();
                    let mut upstream = upstream;
                    let _ = tokio::io::copy_bidirectional(&mut channel, &mut upstream).await;
                });
                Ok(())
            }
        }

        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let fingerprint = host_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let host_config = Arc::new(russh::server::Config {
            keys: vec![host_key],
            ..Default::default()
        });
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        let ssh_server = tokio::spawn(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let mut server = ReplayedMarkerSshServer {
                control: control_address,
                management: management_address,
                channels: Arc::new(tokio::sync::Mutex::new(std::collections::HashMap::new())),
                first_marker: None,
            };
            let running = russh::server::Server::run_on_socket(&mut server, host_config, &listener);
            ready_tx.send((address, running.handle())).ok();
            running.await
        });
        let (address, handle) = ready_rx.await.unwrap();
        let key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519)
            .unwrap()
            .to_openssh(LineEnding::LF)
            .unwrap();
        let manager = SshDeviceManager::default();
        manager
            .connect_with_test_credentials(
                "test-device",
                SshDeviceTarget {
                    address: "127.0.0.1".into(),
                    port: address.port(),
                    username: "test-device".into(),
                    host_key_sha256: fingerprint,
                    gateway_port: DEFAULT_GATEWAY_PORT,
                },
                key.as_str(),
                key.as_str(),
                Duration::from_secs(5),
            )
            .await
            .unwrap();
        // 与现场一致：先建立管理通道，再在同一设备会话上发起核心控制请求。
        let management_result = manager
            .management_request(
                &format!("{:032x}", 1),
                "server-a",
                "management.status",
                serde_json::json!({}),
                Duration::from_secs(5),
            )
            .await
            .unwrap();
        assert_eq!(management_result.status, 200);
        assert_eq!(management_result.session_generation, 7);
        let control_result = {
            let mut slot = manager.connection.lock().await;
            slot.as_mut()
                .unwrap()
                .connection
                .post_json(
                    "/v1/status",
                    &serde_json::json!({}),
                    Duration::from_secs(5),
                )
                .await
                .unwrap()
        };
        assert_eq!(control_result.status, 200);
        assert_eq!(control_result.body["core_state"], "ready");
        assert_eq!(
            control_hits.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "控制请求必须到达控制网关"
        );
        assert_eq!(
            management_hits.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "管理标记不得被复用到控制通道"
        );
        manager.disconnect().await.unwrap();
        handle.shutdown("replayed marker test completed".into());
        ssh_server.await.unwrap().unwrap();
        control_task.abort();
        management_task.abort();
    }

    #[test]
    fn device_ssh_client_uses_bounded_keepalive_to_detect_lost_sessions() {
        let config = device_ssh_client_config();
        assert!(config.nodelay);
        assert_eq!(config.keepalive_interval, Some(Duration::from_secs(15)));
        assert_eq!(config.keepalive_max, 3);
    }

    #[tokio::test]
    async fn manager_stops_reporting_connected_after_the_authenticated_transport_closes() {
        use tokio::net::TcpListener;

        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let host_fingerprint = host_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let host_config = Arc::new(russh::server::Config {
            keys: vec![host_key],
            ..Default::default()
        });
        let (address_tx, address_rx) = tokio::sync::oneshot::channel();
        let gateway = std::net::SocketAddr::from(([127, 0, 0, 1], DEFAULT_GATEWAY_PORT));
        let server_task = tokio::spawn(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await?;
            let address = listener.local_addr()?;
            let mut server = LoopbackForwardSshServer { gateway };
            let running = russh::server::Server::run_on_socket(&mut server, host_config, &listener);
            let handle = running.handle();
            let _ = address_tx.send((address, handle));
            running.await
        });
        let (address, ssh_handle) = address_rx.await.unwrap();

        let login_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let login_key_text = login_key.to_openssh(LineEnding::LF).unwrap().to_string();
        let target = SshDeviceTarget {
            address: "127.0.0.1".into(),
            port: address.port(),
            username: "test-device".into(),
            host_key_sha256: host_fingerprint,
            gateway_port: DEFAULT_GATEWAY_PORT,
        };
        let connection = SshDeviceConnection::connect(
            target.clone(),
            login_key_text.as_str(),
            Duration::from_secs(10),
        )
        .await
        .unwrap();
        let manager = SshDeviceManager::default();
        *manager.connection.lock().await = Some(Arc::new(ConnectedDeviceSession {
            connection,
            management: tokio::sync::Mutex::new(None),
            control: tokio::sync::Mutex::new(None),
            files: tokio::sync::Mutex::new(None),
            device_id: "test-device".into(),
            identity_credential_ref: "test-only-device-key".into(),
            transport_credential_ref: "test-only-login-key".into(),
            target,
            signing_key_for_test: Some(Zeroizing::new(login_key_text.clone())),
            transport_key_for_test: Some(Zeroizing::new(login_key_text)),
        }));
        assert!(manager.connected().await);

        ssh_handle.shutdown("connection liveness test completed".into());
        server_task.await.unwrap().unwrap();
        for _ in 0..100 {
            if !manager.connected().await {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert!(!manager.connected().await);
    }

    #[test]
    fn media_ready_requires_complete_typed_codec_state() {
        assert!(media_ready_codecs(&serde_json::json!({"type":"media.ready"})).is_err());
        assert_eq!(
            media_ready_codecs(&serde_json::json!({
                "uplink_codec":"opus", "downlink_codec":"pcm", "encoder_pre_skip_samples":104,
                "downlink_encoder_pre_skip_samples":0,
            }))
            .unwrap(),
            (AudioCodec::Opus, AudioCodec::Pcm, 104, 0),
        );
        assert_eq!(
            media_ready_codecs(&serde_json::json!({
                "uplink_codec":"opus", "downlink_codec":"opus",
                "encoder_pre_skip_samples":104,"downlink_encoder_pre_skip_samples":312,
            }))
            .unwrap(),
            (AudioCodec::Opus, AudioCodec::Opus, 104, 312),
        );
        assert!(media_ready_codecs(&serde_json::json!({
            "uplink_codec":"pcm", "downlink_codec":"pcm",
        }))
        .is_err());
        assert!(media_ready_codecs(&serde_json::json!({
            "uplink_codec":7, "downlink_codec":"pcm", "encoder_pre_skip_samples":0,
            "downlink_encoder_pre_skip_samples":0,
        }))
        .is_err());
        assert!(media_ready_codecs(&serde_json::json!({
            "uplink_codec":"opus", "downlink_codec":"pcm", "encoder_pre_skip_samples":0,
            "downlink_encoder_pre_skip_samples":0,
        }))
        .is_err());
        assert!(media_ready_codecs(&serde_json::json!({
            "uplink_codec":"opus", "downlink_codec":"opus",
            "encoder_pre_skip_samples":104,"downlink_encoder_pre_skip_samples":0,
        }))
        .is_err());
    }

    struct PythonGatewayProcess(std::process::Child); // child（本地短时测试服务进程）。

    impl Drop for PythonGatewayProcess {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    async fn start_python_gateway_test_server(public_key: &str) -> PythonGatewayProcess {
        start_python_gateway_test_server_with_diagnostics(public_key, None).await
    }

    async fn start_python_gateway_test_server_with_diagnostics(public_key: &str, diagnostic: Option<&Path>) -> PythonGatewayProcess {
        use std::process::{Command, Stdio};
        use tokio::net::TcpStream;
        const TEST_CONTROL_PORT: u16 = 18_766; // TEST_CONTROL_PORT（仅限本机集成测试控制端口）。

        let repository = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../..")
            .canonicalize()
            .unwrap();
        let python = repository.join(".local/runtimes/python/python.exe");
        let fixture = repository.join("tests/fixtures/device-gateway-ssh-task-e2e-server.py");
        let mut child = Command::new(python)
            .args(["-B", "-X", "utf8"])
            .arg(fixture)
            .env("TMP", repository.join(".local/tmp"))
            .env("TEMP", repository.join(".local/tmp"))
            .current_dir(repository)
            .env("VOICE_DEVICE_E2E_ID", "test-device")
            .env("VOICE_DEVICE_E2E_PUBLIC_KEY", public_key)
            .stdout(Stdio::null())
            .stderr(match diagnostic { Some(path) => Stdio::from(fs::File::create(path).unwrap()), None => Stdio::null() })
            .spawn()
            .expect("本机 Python 设备网关测试服务应能启动");
        for _ in 0..200 {
            if let Some(status) = child.try_wait().expect("读取测试服务状态失败") {
                panic!("Python 设备网关测试服务提前退出：{status}");
            }
            let gateway_ready = TcpStream::connect(("127.0.0.1", DEFAULT_GATEWAY_PORT))
                .await
                .is_ok();
            let control_ready = TcpStream::connect(("127.0.0.1", TEST_CONTROL_PORT))
                .await
                .is_ok();
            if gateway_ready && control_ready {
                return PythonGatewayProcess(child);
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _ = child.kill();
        let _ = child.wait();
        panic!("Python 设备网关测试服务未在限定时间内监听回环端口");
    }

    async fn call_python_gateway_test_route(method: &str, path: &str) -> GatewayResponse {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpStream;
        const TEST_CONTROL_PORT: u16 = 18_766; // TEST_CONTROL_PORT（仅限本机集成测试控制端口）。

        let mut stream = TcpStream::connect(("127.0.0.1", TEST_CONTROL_PORT))
            .await
            .unwrap();
        let request = format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{TEST_CONTROL_PORT}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
        stream.write_all(request.as_bytes()).await.unwrap();
        let mut response = Vec::new();
        tokio::time::timeout(Duration::from_secs(15), stream.read_to_end(&mut response))
            .await
            .expect("Python 测试网关控制接口应返回")
            .expect("读取 Python 测试网关回执失败");
        parse_http_response(&response).unwrap()
    }
    #[tokio::test]
    #[ignore = "需要显式指定已配对客户端安装目录，在该设备当前账户下只读验收"]
    async fn paired_client_version_precheck_uses_the_saved_pinned_identity() {
        let root = std::env::var_os("VOICE_TEST_PAIRED_CLIENT_ROOT") // VOICE_TEST_PAIRED_CLIENT_ROOT（明确选择的真实客户端安装目录）。
            .map(PathBuf::from).expect("必须显式选择真实客户端安装目录");
        let data = root.join("data");
        let config = match crate::device_config::load_from_root(&data) {
            crate::device_config::LoadResult::Valid(config) => config,
            _ => panic!("真实客户端设备配置无效"),
        };
        assert_eq!(config.mode, crate::device_config::RunMode::Remote);
        let host = config.host.expect("真实客户端尚未配对");
        let host_id = host.host_id.expect("配对目标缺少设备编号");
        let manager = SshDeviceManager::default();
        manager.set_key_root(&data).unwrap();
        manager.connect(&host.credential_ref, host.transport_credential_ref.as_deref(),
            &config.device_id, SshDeviceTarget { address: host.address, port: host.port,
                username: host.username, host_key_sha256: host.host_key_sha256,
                gateway_port: DEFAULT_GATEWAY_PORT }, Duration::from_secs(10)).await.unwrap();
        let result = manager.lan_version_status(&host_id, env!("CARGO_PKG_VERSION")).await;
        manager.disconnect().await.unwrap();
        let response = result.unwrap_or_else(|error| panic!("真实固定桥接版本预检失败：{error}"));
        assert_eq!(response.version, env!("CARGO_PKG_VERSION"));
        println!("真实配对客户端版本预检通过：{}", response.version);
    }

    #[tokio::test]
    async fn fixed_bridge_rejection_reports_bounded_stderr_without_treating_it_as_protocol_data() {
        struct RejectingBridge {
            channel: Option<russh::Channel<russh::server::Msg>>, // channel（保留到固定命令处理完成的测试通道）。
        }
        impl russh::server::Server for RejectingBridge {
            type Handler = Self;
            fn new_client(&mut self, _peer: Option<std::net::SocketAddr>) -> Self {
                Self { channel: None }
            }
        }
        impl russh::server::Handler for RejectingBridge {
            type Error = russh::Error;
            async fn auth_publickey(&mut self, _user: &str, _key: russh::server::VerifiedPublicKey<'_>)
                -> Result<russh::server::Auth, Self::Error> {
                Ok(russh::server::Auth::Accept)
            }
            async fn channel_open_session(&mut self, channel: russh::Channel<russh::server::Msg>,
                reply: russh::server::ChannelOpenHandle, _session: &mut russh::server::Session)
                -> Result<(), Self::Error> {
                reply.accept().await;
                self.channel = Some(channel);
                Ok(())
            }
            async fn exec_request(&mut self, channel: russh::ChannelId, command: &[u8],
                session: &mut russh::server::Session) -> Result<(), Self::Error> {
                assert_eq!(command, FILE_BRIDGE_MARKER.as_bytes());
                session.channel_success(channel)?;
                let message = format!("固定桥接身份已失效。{}", "x".repeat(8192));
                session.extended_data(channel, 1, message.into_bytes())?;
                session.exit_status_request(channel, 1)?;
                session.eof(channel)?;
                session.close(channel)?;
                Ok(())
            }
        }
        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let fingerprint = host_key.public_key().fingerprint(HashAlg::Sha256).to_string();
        let config = Arc::new(russh::server::Config { keys: vec![host_key],
            auth_rejection_time: Duration::ZERO, auth_rejection_time_initial: Some(Duration::ZERO),
            ..Default::default() });
        let (ready, address) = tokio::sync::oneshot::channel();
        let server = tokio::spawn(async move {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let mut handler = RejectingBridge { channel: None };
            let running = russh::server::Server::run_on_socket(&mut handler, config, &listener);
            let _ = ready.send((listener.local_addr().unwrap(), running.handle()));
            running.await
        });
        let (address, shutdown) = address.await.unwrap();
        let key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap()
            .to_openssh(LineEnding::LF).unwrap();
        let manager = SshDeviceManager::default();
        manager.connect_with_test_credentials("test-device", SshDeviceTarget {
            address: "127.0.0.1".into(), port: address.port(), username: "test-device".into(),
            host_key_sha256: fingerprint, gateway_port: DEFAULT_GATEWAY_PORT,
        }, &key, &key, Duration::from_secs(5)).await.unwrap();
        let error = manager.lan_version_status("test-host", "1.0.0").await.err().unwrap();
        assert!(error.contains("固定桥接身份已失效。"), "{error}");
        assert!(error.len() < 1700, "错误说明必须有界");
        manager.disconnect().await.unwrap();
        shutdown.shutdown("bridge diagnostic completed".into());
        server.await.unwrap().unwrap();
    }

    #[derive(Clone)]
    struct LoopbackForwardSshServer {
        gateway: std::net::SocketAddr, // gateway（仅测试用的回环网关地址）。
    }

    impl russh::server::Server for LoopbackForwardSshServer {
        type Handler = Self;

        fn new_client(&mut self, _peer: Option<std::net::SocketAddr>) -> Self::Handler {
            self.clone()
        }
    }

    impl russh::server::Handler for LoopbackForwardSshServer {
        type Error = russh::Error;

        async fn auth_publickey(
            &mut self,
            _user: &str,
            _key: russh::server::VerifiedPublicKey<'_>,
        ) -> Result<russh::server::Auth, Self::Error> {
            Ok(russh::server::Auth::Accept)
        }

        async fn channel_open_session(
            &mut self,
            channel: russh::Channel<russh::server::Msg>,
            reply: russh::server::ChannelOpenHandle,
            _session: &mut russh::server::Session,
        ) -> Result<(), Self::Error> {
            let gateway = self.gateway;
            reply.accept().await;
            tokio::spawn(async move {
                let Ok(mut target) = tokio::net::TcpStream::connect(gateway).await else {
                    return;
                };
                // 与正式 device_bridge 的本机转发一致，避免模拟额外引入 Nagle／延迟确认。
                target.set_nodelay(true).unwrap();
                let mut channel = channel.into_stream();
                let _ = tokio::io::copy_bidirectional(&mut channel, &mut target).await;
            });
            Ok(())
        }
    }

    #[tokio::test]
    async fn pairing_approval_and_revocation_round_trip_over_a_pinned_local_ssh_tunnel() {
        use tokio::net::TcpListener;
        use tokio::sync::oneshot;

        let _gateway_lock = PYTHON_GATEWAY_TEST_LOCK.lock().await;
        let product_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let product_key_text = product_key.to_openssh(LineEnding::LF).unwrap();
        let public_key = product_key.public_key().to_openssh().unwrap();
        let mut gateway = start_python_gateway_test_server(&public_key).await;
        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let fingerprint = host_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let config = Arc::new(russh::server::Config {
            keys: vec![host_key],
            inactivity_timeout: Some(Duration::from_secs(30)),
            auth_rejection_time: Duration::ZERO,
            auth_rejection_time_initial: Some(Duration::ZERO),
            ..Default::default()
        });
        let (address_tx, address_rx) = oneshot::channel();
        let ssh_task = tokio::spawn(async move {
            let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
            let address = listener.local_addr()?;
            let mut server = LoopbackForwardSshServer {
                gateway: ([127, 0, 0, 1], DEFAULT_GATEWAY_PORT).into(),
            };
            let running = russh::server::Server::run_on_socket(&mut server, config, &listener);
            let _ = address_tx.send((address, running.handle()));
            running.await
        });
        let (address, ssh_handle) = address_rx.await.unwrap();
        let target = SshDeviceTarget {
            address: "127.0.0.1".into(),
            port: address.port(),
            username: "test-device".into(),
            host_key_sha256: fingerprint,
            gateway_port: DEFAULT_GATEWAY_PORT,
        };
        let login_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let login_key_text = login_key.to_openssh(LineEnding::LF).unwrap();
        let mut wrong_target = target.clone();
        wrong_target.host_key_sha256 = format!("SHA256:{}", "A".repeat(43));
        let rejected = SshDeviceConnection::connect(
            wrong_target,
            &login_key_text,
            Duration::from_secs(5)
        )
        .await
        .err().expect("wrong pinned host key must be rejected");
        assert!(rejected.starts_with("服务端主机密钥已变化"));

        let manager = SshDeviceManager::default();
        manager
            .connect_with_test_credentials(
                "test-device",
                target,
                &product_key_text,
                &login_key_text,
                Duration::from_secs(10),
            )
            .await
            .unwrap();
        let opened = call_python_gateway_test_route("POST", "/__test__/pairing-open").await;
        assert_eq!(opened.status, 200);
        let code = opened.body["pairing_code"].as_str().unwrap();
        let status_body = serde_json::json!({"protocol_version": 1});
        let denied = manager
            .post_json("/v1/status", &status_body, Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(denied.status, 401, "SSH 登录不应自动取得产品信任");
        let wrong_code = if code == "000000" { "000001" } else { "000000" };
        let refused = manager
            .submit_pairing_request("test-device", wrong_code, Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(refused.status, 403);
        let submitted = manager
            .submit_pairing_request("test-device", code, Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(submitted.status, 202);
        assert_eq!(submitted.body["device_id"], "test-device");
        assert!(submitted.body.get("public_key").is_none());
        assert!(submitted.body.get("pairing_code").is_none());
        let pending = manager
            .post_json("/v1/status", &status_body, Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(pending.status, 401, "申请成功后仍须主机明确批准");
        let approved = call_python_gateway_test_route("POST", "/__test__/pairing-approve").await;
        assert_eq!(approved.status, 200);
        let trusted = manager
            .post_json("/v1/status", &status_body, Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(trusted.status, 200);
        assert_eq!(trusted.body["ready"], true);
        let lease = manager
            .open_remote_device_session_with_capabilities(
                vec!["file_transfer".into()],
                Duration::from_secs(5),
            )
            .await
            .unwrap();
        assert_eq!(lease.device_id, "test-device");
        assert!(manager
            .close_remote_device_session(&lease, Duration::from_secs(5))
            .await
            .unwrap());
        let revoked = call_python_gateway_test_route("POST", "/__test__/pairing-revoke").await;
        assert_eq!(revoked.status, 200);
        let denied = manager
            .post_json("/v1/status", &status_body, Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(denied.status, 401, "撤销后不得继续使用产品接口");
        manager.disconnect().await.unwrap();
        ssh_handle.shutdown("local pairing acceptance complete".into());
        tokio::time::timeout(Duration::from_secs(10), ssh_task)
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(
            call_python_gateway_test_route("POST", "/__test__/shutdown")
                .await
                .status,
            200
        );
        for _ in 0..100 {
            if gateway.0.try_wait().unwrap().is_some() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert!(
            gateway.0.try_wait().unwrap().is_some(),
            "本地配对测试网关须正常退出"
        );
    }

    #[tokio::test]
    async fn desktop_task_channel_polls_executes_and_completes_over_a_pinned_ssh_tunnel() {
        use tokio::net::TcpListener;
        use tokio::sync::oneshot;

        let _gateway_lock = PYTHON_GATEWAY_TEST_LOCK.lock().await;
        let gateway_probe = TcpListener::bind(("127.0.0.1", DEFAULT_GATEWAY_PORT))
            .await
            .expect("本机测试网关默认端口必须空闲");
        drop(gateway_probe);
        let control_probe = TcpListener::bind(("127.0.0.1", 18_766))
            .await
            .expect("本机测试控制端口必须空闲");
        drop(control_probe);

        let product_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let product_key_text = product_key.to_openssh(LineEnding::LF).unwrap();
        let public_key = product_key.public_key().to_openssh().unwrap();
        let mut python_gateway = start_python_gateway_test_server(&public_key).await;
        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let host_fingerprint = host_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let host_config = Arc::new(russh::server::Config {
            keys: vec![host_key],
            inactivity_timeout: Some(Duration::from_secs(30)),
            auth_rejection_time: Duration::ZERO,
            auth_rejection_time_initial: Some(Duration::ZERO),
            ..Default::default()
        });
        let (address_tx, address_rx) = oneshot::channel();
        let ssh_gateway = std::net::SocketAddr::from(([127, 0, 0, 1], DEFAULT_GATEWAY_PORT));
        let ssh_task = tokio::spawn(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await?;
            let address = listener.local_addr()?;
            let mut server = LoopbackForwardSshServer {
                gateway: ssh_gateway,
            };
            let running = russh::server::Server::run_on_socket(&mut server, host_config, &listener);
            let handle = running.handle();
            let _ = address_tx.send((address, handle));
            running.await
        });
        let (ssh_address, ssh_handle) = address_rx.await.unwrap();
        let target = SshDeviceTarget {
            address: "127.0.0.1".into(),
            port: ssh_address.port(),
            username: "test-device".into(),
            host_key_sha256: host_fingerprint,
            gateway_port: DEFAULT_GATEWAY_PORT,
        };
        let login_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let login_key_text = login_key.to_openssh(LineEnding::LF).unwrap();
        let connection = SshDeviceConnection::connect(
            target.clone(),
            login_key_text.as_str(),
            Duration::from_secs(10),
        )
        .await
        .unwrap();
        let manager = SshDeviceManager::default();
        *manager.connection.lock().await = Some(Arc::new(ConnectedDeviceSession {
            connection,
            management: tokio::sync::Mutex::new(None),
            control: tokio::sync::Mutex::new(None),
            files: tokio::sync::Mutex::new(None),
            device_id: "test-device".into(),
            identity_credential_ref: "test-only-device-key".into(),
            transport_credential_ref: "test-only-login-key".into(),
            target,
            signing_key_for_test: Some(Zeroizing::new(product_key_text.to_string())),
            transport_key_for_test: Some(Zeroizing::new(login_key_text.to_string())),
        }));

        let lease = manager
            .open_remote_device_session_with_capabilities(
                vec!["desktop_control".into(), "file_transfer".into()],
                Duration::from_secs(10),
            )
            .await
            .unwrap();
        assert_eq!(lease.device_id, "test-device");
        assert_eq!(lease.capabilities, ["desktop_control", "file_transfer"]);
        assert_eq!(lease.connection_generation, 1);
        assert_eq!(lease.executor_generation, 1);
        let prepared = call_python_gateway_test_route("POST", "/__test__/stream-files-prepare").await;
        assert_eq!(prepared.status, 200, "{prepared:?}");
        let source = PathBuf::from(prepared.body["source"].as_str().unwrap());
        let target = PathBuf::from(prepared.body["target"].as_str().unwrap());
        let ids = &prepared.body["ids"];
        let session = manager.current_session().await.unwrap();
        let initial = manager.file_channel(&session, &lease, false, Duration::from_secs(10)).await.unwrap();
        let lane = initial.channel.clone();
        drop(initial);
        let status_body = serde_json::json!({"protocol_version":1});
        let (uploaded, downloaded, status) = tokio::join!(
            manager.device_file_upload(&source, ids["stream-upload"].as_str().unwrap(), "stream-upload",
                lease.connection_generation, lease.executor_generation, 2 * 1024 * 1024 + 7, Duration::from_secs(15)),
            manager.device_file_download(&target, ids["stream-download"].as_str().unwrap(), "stream-download",
                lease.connection_generation, lease.executor_generation, prepared.body["download_sha256"].as_str().unwrap(),
                2 * 1024 * 1024 + 17, Duration::from_secs(15)),
            manager.post_json("/v1/status", &status_body, Duration::from_secs(5))
        );
        assert_eq!(uploaded.unwrap().bytes, 2 * 1024 * 1024 + 7);
        assert_eq!(downloaded.unwrap().bytes, 2 * 1024 * 1024 + 17);
        assert_eq!(fs::read(&target).unwrap(), vec![b'd'; 2 * 1024 * 1024 + 17]);
        assert_eq!(status.unwrap().status, 200);
        let bulk_a = manager.file_channel(&session, &lease, false, Duration::from_secs(10)).await.unwrap();
        let bulk_b = manager.file_channel(&session, &lease, false, Duration::from_secs(10)).await.unwrap();
        let bulk_c = manager.file_channel(&session, &lease, false, Duration::from_secs(10)).await.unwrap();
        assert!(Arc::ptr_eq(&lane, &bulk_a.channel));
        assert!(!Arc::ptr_eq(&bulk_a.channel, &bulk_b.channel));
        let urgent = manager.file_channel(&session, &lease, true, Duration::from_secs(10)).await.unwrap();
        let urgent_lane = urgent.channel.clone();
        assert!(!Arc::ptr_eq(&urgent_lane, &bulk_a.channel));
        drop(urgent);
        let screen = manager.device_file_upload_bytes(vec![b's'; 8192], ids["stream-screen"].as_str().unwrap(),
            "stream-screen", lease.connection_generation, lease.executor_generation, Duration::from_secs(10)).await.unwrap();
        assert_eq!(screen.bytes, 8192);
        assert!(Arc::ptr_eq(&urgent_lane, &manager.file_channel(&session, &lease, true, Duration::from_secs(5)).await.unwrap().channel));
        drop((bulk_a, bulk_b, bulk_c));
        let pool = session.control.lock().await.as_ref().unwrap().clone();
        let mut ordinary = Vec::new();
        for _ in 0..32 { ordinary.push(pool.acquire(&[0, 1]).await.unwrap().1); }
        assert_eq!(manager.post_json("/v1/status", &status_body, Duration::from_secs(5)).await.unwrap().status, 200);
        let receipt_lane = manager.control_channel(&session, "/v1/session/complete", Duration::from_secs(5)).await.unwrap();
        assert!(receipt_lane.is_ok());
        drop((ordinary, receipt_lane));
        let verified = call_python_gateway_test_route("GET", "/__test__/stream-files-verify").await;
        assert_eq!(verified.status, 200, "{verified:?}");
        assert_eq!(verified.body["upload_ready"], true);
        assert_eq!(verified.body["screen_bytes"], 8192);
        let dispatch = call_python_gateway_test_route("POST", "/__test__/dispatch-task").await;
        assert_eq!(dispatch.status, 200, "{dispatch:?}");

        let stop = Arc::new(AtomicBool::new(false));
        let stop_after_execute = stop.clone();
        let execute_count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let execute_count_ref = execute_count.clone();
        let independent_finished = Arc::new(tokio::sync::Notify::new());
        let desktop_started = Arc::new(tokio::sync::Notify::new());
        manager
            .run_remote_device_task_channel_for_lease(lease, stop, move |task| {
                let stop = stop_after_execute.clone();
                let execute_count = execute_count_ref.clone();
                let independent_finished = independent_finished.clone();
                let desktop_started = desktop_started.clone();
                async move {
                    if task.operation == "file.stat" {
                        if execute_count.load(Ordering::Acquire) == 0 {
                            tokio::time::timeout(Duration::from_secs(5), desktop_started.notified()).await
                                .expect("并行调度允许文件查询先启动，但桌面任务仍须独立启动");
                        }
                        assert_eq!(execute_count.load(Ordering::Acquire), 1);
                        independent_finished.notify_one();
                        stop.store(true, Ordering::Release);
                        return Ok(RemoteDeviceTaskResult { material: None, succeeded:true, result:serde_json::json!({"parallel_file_query":true}) });
                    }
                    assert_eq!(task.operation,"notify");
                    assert_eq!(task.arguments["title"],"Native task fixture");
                    assert_eq!(task.arguments["body"],"ordered task channel");
                    assert_eq!(task.connection_generation, 1);
                    assert_eq!(task.executor_generation, 1);
                    execute_count.fetch_add(1, Ordering::AcqRel);
                    desktop_started.notify_one();
                    tokio::time::timeout(Duration::from_secs(5), independent_finished.notified()).await
                        .expect("桌面任务等待时，独立文件查询仍须执行");
                    Ok(RemoteDeviceTaskResult { material: None,
                        succeeded: true,
                        result: serde_json::json!({"delivered":true,"marker":"task-channel-e2e"}),
                    })
                }
            })
            .await
            .unwrap();

        assert_eq!(execute_count.load(Ordering::Acquire), 1);
        manager.disconnect().await.unwrap();
        ssh_handle.shutdown("integration test completed".into());
        ssh_task.await.unwrap().unwrap();

        let status = loop {
            let response = call_python_gateway_test_route("GET", "/__test__/task-status").await;
            if response.status != 202 {
                break response;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        };
        assert_eq!(status.status, 200, "{status:?}");
        assert_eq!(status.body["state"], "succeeded");
        assert_eq!(status.body["result"]["delivered"],true);
        assert_eq!(status.body["result"]["marker"],"task-channel-e2e");
        let stopped = call_python_gateway_test_route("POST", "/__test__/shutdown").await;
        assert_eq!(stopped.status, 200);
        for _ in 0..100 {
            if python_gateway.0.try_wait().unwrap().is_some() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert!(
            python_gateway.0.try_wait().unwrap().is_some(),
            "Python 设备网关应已退出"
        );
    }

    #[tokio::test]
    async fn durable_client_receipt_reconciles_the_original_unknown_task_after_reconnect() {
        use crate::device_receipts::DeviceTaskReceiptJournal;
        use tokio::net::TcpListener;
        use tokio::sync::oneshot;

        let _gateway_lock = PYTHON_GATEWAY_TEST_LOCK.lock().await;
        let gateway_probe = TcpListener::bind(("127.0.0.1", DEFAULT_GATEWAY_PORT))
            .await
            .unwrap();
        drop(gateway_probe);
        let control_probe = TcpListener::bind(("127.0.0.1", 18_766)).await.unwrap();
        drop(control_probe);

        let product_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let product_key_text = product_key.to_openssh(LineEnding::LF).unwrap();
        let public_key = product_key.public_key().to_openssh().unwrap();
        let mut python_gateway = start_python_gateway_test_server(&public_key).await;
        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let host_fingerprint = host_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let host_config = Arc::new(russh::server::Config {
            keys: vec![host_key],
            inactivity_timeout: Some(Duration::from_secs(30)),
            auth_rejection_time: Duration::ZERO,
            auth_rejection_time_initial: Some(Duration::ZERO),
            ..Default::default()
        });
        let (address_tx, address_rx) = oneshot::channel();
        let ssh_gateway = std::net::SocketAddr::from(([127, 0, 0, 1], DEFAULT_GATEWAY_PORT));
        let ssh_task = tokio::spawn(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await?;
            let address = listener.local_addr()?;
            let mut server = LoopbackForwardSshServer {
                gateway: ssh_gateway,
            };
            let running = russh::server::Server::run_on_socket(&mut server, host_config, &listener);
            let handle = running.handle();
            let _ = address_tx.send((address, handle));
            running.await
        });
        let (ssh_address, ssh_handle) = address_rx.await.unwrap();
        let target = SshDeviceTarget {
            address: "127.0.0.1".into(),
            port: ssh_address.port(),
            username: "test-device".into(),
            host_key_sha256: host_fingerprint,
            gateway_port: DEFAULT_GATEWAY_PORT,
        };
        let login_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let login_key_text = login_key.to_openssh(LineEnding::LF).unwrap();
        let connection = SshDeviceConnection::connect(
            target.clone(),
            login_key_text.as_str(),
            Duration::from_secs(10),
        )
        .await
        .unwrap();
        let manager = SshDeviceManager::default();
        *manager.connection.lock().await = Some(Arc::new(ConnectedDeviceSession {
            connection,
            management: tokio::sync::Mutex::new(None),
            control: tokio::sync::Mutex::new(None),
            files: tokio::sync::Mutex::new(None),
            device_id: "test-device".into(),
            identity_credential_ref: "test-only-device-key".into(),
            transport_credential_ref: "test-only-login-key".into(),
            target,
            signing_key_for_test: Some(Zeroizing::new(product_key_text.to_string())),
            transport_key_for_test: Some(Zeroizing::new(login_key_text.to_string())),
        }));
        let first_lease = manager
            .open_remote_device_session_with_capabilities(
                vec!["audio_stream".into()],
                Duration::from_secs(10),
            )
            .await
            .unwrap();
        let dispatch =
            call_python_gateway_test_route("POST", "/__test__/dispatch-receipt-reconciliation")
                .await;
        assert_eq!(dispatch.status, 200, "{dispatch:?}");
        let task = loop {
            if let Some(task) = manager
                .poll_remote_device_task(&first_lease, 1000, Duration::from_secs(8))
                .await
                .unwrap()
            {
                break task;
            }
        };
        assert_eq!(task.task_id, "receipt-reconcile-e2e");
        assert_eq!(
            task.connection_generation,
            first_lease.connection_generation
        );
        let original_result = RemoteDeviceTaskResult { material: None,
            succeeded: true,
            result: serde_json::json!({"delivered":true,"marker":"receipt-reconcile-e2e"}),
        };
        let journal_root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../../.local/tmp")
            .join(format!("receipt-reconcile-{}", crate::workspace::new_id()));
        let receipt_journal = DeviceTaskReceiptJournal::new(journal_root.clone());
        let persisted_receipt = receipt_journal.record(&task, &original_result).unwrap();
        let mut stale_generation_receipt = persisted_receipt.clone();
        stale_generation_receipt.sequence += 1;
        assert!(manager
            .reconcile_remote_device_receipt(
                &first_lease,
                &stale_generation_receipt,
                Duration::from_secs(10),
            )
            .await
            .is_err());
        assert_eq!(
            receipt_journal
                .pending_for_device("test-device")
                .unwrap()
                .len(),
            1
        );
        assert!(manager
            .close_remote_device_session(&first_lease, Duration::from_secs(5))
            .await
            .unwrap());

        let unknown = loop {
            let response =
                call_python_gateway_test_route("GET", "/__test__/receipt-reconciliation-status")
                    .await;
            if response.status == 200 && response.body["state"] == "unknown" {
                break response;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        };
        assert_eq!(unknown.body["task_id"], task.task_id);
        assert_eq!(unknown.body["run_id"], first_lease.core_session_id);

        let second_lease = manager
            .open_remote_device_session_with_capabilities(
                vec!["audio_stream".into()],
                Duration::from_secs(10),
            )
            .await
            .unwrap();
        assert_ne!(
            second_lease.connection_generation,
            first_lease.connection_generation
        );
        let stop = Arc::new(AtomicBool::new(true));
        manager
            .run_remote_device_task_channel_for_lease_with_receipts(
                second_lease.clone(),
                stop,
                &receipt_journal,
                move |_task| async move {
                    Err::<RemoteDeviceTaskResult, String>("恢复流程不应领取或重放新副作用".into())
                },
            )
            .await
            .unwrap();
        assert!(receipt_journal
            .pending_for_device("test-device")
            .unwrap()
            .is_empty());
        assert_eq!(
            manager
                .reconcile_remote_device_receipt(
                    &second_lease,
                    &persisted_receipt,
                    Duration::from_secs(10),
                )
                .await
                .unwrap(),
            "already_completed"
        );
        manager.disconnect().await.unwrap();
        ssh_handle.shutdown("receipt reconciliation test completed".into());
        ssh_task.await.unwrap().unwrap();

        let settled =
            call_python_gateway_test_route("GET", "/__test__/receipt-reconciliation-status").await;
        assert_eq!(settled.status, 200, "{settled:?}");
        assert_eq!(settled.body["state"], "succeeded");
        assert_eq!(settled.body["result"]["delivered"],true);
        assert_eq!(settled.body["result"]["marker"],"receipt-reconcile-e2e");
        assert_eq!(
            call_python_gateway_test_route("POST", "/__test__/shutdown")
                .await
                .status,
            200
        );
        for _ in 0..100 {
            if python_gateway.0.try_wait().unwrap().is_some() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert!(
            python_gateway.0.try_wait().unwrap().is_some(),
            "Python 设备网关应已退出"
        );
        let _ = std::fs::remove_dir_all(journal_root);
    }

    #[tokio::test]
    async fn tts_pcm_reaches_the_python_gateway_over_the_signed_ssh_media_websocket() {
        use tokio::net::TcpListener;
        use tokio::sync::oneshot;

        let _gateway_lock = PYTHON_GATEWAY_TEST_LOCK.lock().await;
        let gateway_probe = TcpListener::bind(("127.0.0.1", DEFAULT_GATEWAY_PORT))
            .await
            .expect("本机测试网关默认端口必须空闲");
        drop(gateway_probe);
        let control_probe = TcpListener::bind(("127.0.0.1", 18_766))
            .await
            .expect("本机测试控制端口必须空闲");
        drop(control_probe);

        let product_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let product_key_text = product_key.to_openssh(LineEnding::LF).unwrap();
        let public_key = product_key.public_key().to_openssh().unwrap();
        let mut python_gateway = start_python_gateway_test_server(&public_key).await;
        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let host_fingerprint = host_key
            .public_key()
            .fingerprint(HashAlg::Sha256)
            .to_string();
        let host_config = Arc::new(russh::server::Config {
            keys: vec![host_key],
            inactivity_timeout: Some(Duration::from_secs(30)),
            auth_rejection_time: Duration::ZERO,
            auth_rejection_time_initial: Some(Duration::ZERO),
            ..Default::default()
        });
        let (address_tx, address_rx) = oneshot::channel();
        let gateway = std::net::SocketAddr::from(([127, 0, 0, 1], DEFAULT_GATEWAY_PORT));
        let ssh_task = tokio::spawn(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await?;
            let address = listener.local_addr()?;
            let mut server = LoopbackForwardSshServer { gateway };
            let running = russh::server::Server::run_on_socket(&mut server, host_config, &listener);
            let handle = running.handle();
            let _ = address_tx.send((address, handle));
            running.await
        });
        let (ssh_address, ssh_handle) = address_rx.await.unwrap();
        let target = SshDeviceTarget {
            address: "127.0.0.1".into(),
            port: ssh_address.port(),
            username: "test-device".into(),
            host_key_sha256: host_fingerprint,
            gateway_port: DEFAULT_GATEWAY_PORT,
        };
        let login_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let login_key_text = login_key.to_openssh(LineEnding::LF).unwrap();
        let connection = SshDeviceConnection::connect(
            target.clone(),
            login_key_text.as_str(),
            Duration::from_secs(10),
        )
        .await
        .unwrap();
        let manager = SshDeviceManager::default();
        *manager.connection.lock().await = Some(Arc::new(ConnectedDeviceSession {
            connection,
            management: tokio::sync::Mutex::new(None),
            control: tokio::sync::Mutex::new(None),
            files: tokio::sync::Mutex::new(None),
            device_id: "test-device".into(),
            identity_credential_ref: "test-only-device-key".into(),
            transport_credential_ref: "test-only-login-key".into(),
            target,
            signing_key_for_test: Some(Zeroizing::new(product_key_text.to_string())),
            transport_key_for_test: Some(Zeroizing::new(login_key_text.to_string())),
        }));
        let lease = manager
            .open_remote_device_session_with_capabilities(
                vec!["audio_stream".into()],
                Duration::from_secs(10),
            )
            .await
            .unwrap();

        let prepared = manager
            .post_json(
                "/v1/interaction/prepare",
                &serde_json::json!({
                    "protocol_version":1,
                    "connection_generation":lease.connection_generation,
                }),
                Duration::from_secs(10),
            )
            .await
            .unwrap();
        assert_eq!(prepared.status, 200, "{prepared:?}");
        assert_eq!(prepared.body["result"], "pending_media");
        let interaction_generation = prepared.body["interaction_generation"].as_u64().unwrap();

        let mut encoder = crate::native_opus::OpusEncoder::new(16_000, None).unwrap();
        let uplink_pre_skip_samples = encoder.lookahead_samples();
        let mut media = manager
            .open_media_channel_with_codecs(
                "ssh-media-tts-e2e",
                lease.connection_generation,
                lease.executor_generation,
                interaction_generation,
                AudioCodec::Opus,
                AudioCodec::Pcm,
                uplink_pre_skip_samples,
                0,
                Duration::from_secs(10),
            )
            .await
            .unwrap();
        assert_eq!(media.device_id, "test-device");
        assert_eq!(media.stream_id, "ssh-media-tts-e2e");
        assert_eq!(media.uplink_codec, AudioCodec::Opus);
        assert_eq!(media.encoder_pre_skip_samples, uplink_pre_skip_samples);
        assert_eq!(media.downlink_encoder_pre_skip_samples, 0);
        let device_clock_us = Arc::new(std::sync::atomic::AtomicU64::new(0));
        let clock_sync = device_clock_us.clone();
        media
            .synchronize_clock(move || {
                let sample = clock_sync.fetch_add(10_000, Ordering::AcqRel) + 10_000;
                async move { Ok(sample) }
            })
            .await
            .unwrap();
        assert!(media.clock_uncertainty_us.is_some());
        assert!(media.capture_active);

        for sequence in 0..2_u64 {
            let samples = (0..320_u64)
                .map(|index| {
                    (6_000.0_f64
                        * (2.0 * std::f64::consts::PI * 440.0 * (sequence * 320 + index) as f64
                            / 16_000.0)
                            .sin()) as i16
                })
                .collect::<Vec<_>>();
            let packet = encoder.encode(&samples).unwrap();
            let device_time_us = device_clock_us.fetch_add(20_000, Ordering::AcqRel) + 20_000;
            let header = crate::device_protocol::MediaHeader {
                protocol_version: MEDIA_PROTOCOL_VERSION,
                device_id: media.device_id.clone(),
                core_session_id: media.core_session_id.clone(),
                connection_generation: media.connection_generation,
                executor_generation: media.executor_generation,
                interaction_generation: media.interaction_generation,
                stream_id: media.stream_id.clone(),
                sequence,
                start_sample: sequence * 320,
                sample_count: 320,
                device_time_us,
                audio_codec: AudioCodec::Opus,
                source_pcm_all_zero: false,
                discontinuity_before: false,
                audio_processing: crate::device_protocol::AudioProcessingMetadata {
                    state: crate::device_protocol::AudioProcessingHealth::Ready,
                    near_end_voice: crate::device_protocol::NullableMetadata(Some(false)),
                    protected_interruption_available: false,
                    reverse_generation: 0,
                    error: crate::device_protocol::NullableMetadata(None),
                    fields: BTreeMap::from([
                        ("error".into(), "设备前处理故障摘要".into()),
                        ("near_end_voice".into(), "近端语音结论".into()),
                        (
                            "protected_interruption_available".into(),
                            "受保护打断资格".into(),
                        ),
                        ("reverse_generation".into(), "反向参考代次".into()),
                        ("state".into(), "前处理健康状态".into()),
                    ]),
                },
            };
            media.send_media_frame(&header, &packet).await.unwrap();
        }
        let mut decoded_capture = None;
        for _ in 0..100 {
            let status =
                call_python_gateway_test_route("GET", "/__test__/media-capture-status").await;
            assert_eq!(status.status, 200, "{status:?}");
            if status.body["frames"].as_u64() == Some(1) {
                decoded_capture = Some(status.body);
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let decoded_capture = decoded_capture.expect("网关应将两个 Opus 包解码为一个 20 ms PCM 帧");
        assert_eq!(decoded_capture["sample_bytes"], 640);

        let started = call_python_gateway_test_route("POST", "/__test__/tts-enqueue").await;
        assert_eq!(started.status, 200, "{started:?}");
        let binary = loop {
            let message = tokio::time::timeout(Duration::from_secs(10), media.receive())
                .await
                .expect("客户端应在期限内收到 TTS 播放帧")
                .unwrap();
            match message {
                SshMediaMessage::Binary(bytes) => break bytes,
                SshMediaMessage::Ping(_) => continue,
                SshMediaMessage::Text(text) => panic!("下行播放帧前出现意外控制消息：{text}"),
                SshMediaMessage::Pong(_) => {}
                SshMediaMessage::Closed => panic!("服务端在发送 TTS 播放帧前关闭媒体通道"),
            }
        };
        let (header, payload) = crate::device_protocol::decode_playback_frame(&binary).unwrap();
        assert_eq!(header.device_id, "test-device");
        assert_eq!(header.delivery_device_id, "test-device");
        assert_eq!(header.core_session_id, media.core_session_id);
        assert_eq!(header.connection_generation, lease.connection_generation);
        assert_eq!(header.executor_generation, lease.executor_generation);
        assert_eq!(header.interaction_generation, interaction_generation);
        assert_eq!(header.playback_key, "ssh-media-tts-e2e");
        assert_eq!(header.sequence, 0);
        assert_eq!(header.start_sample, 0);
        assert_eq!(header.sample_count, 320);
        assert_eq!(header.sample_rate, 16_000);
        assert_eq!(payload, b"\x2a\x00".repeat(320));

        let progress_time = device_clock_us.fetch_add(1, Ordering::AcqRel) / 2 + 1;
        let sample_fact = |device_time_us:u64, finished:bool| serde_json::json!({
            "playback_key":header.playback_key,"source_sample_rate":header.sample_rate,
            "accepted_samples":header.start_sample+header.sample_count,
            "played_samples":header.start_sample+header.sample_count,
            "rendered_frames":(header.start_sample+header.sample_count)*48_000/u64::from(header.sample_rate),
            "output_frames":(header.start_sample+header.sample_count)*48_000/u64::from(header.sample_rate),
            "output_sample_rate":48_000,"output_generation":1,
            "input_finished":finished,"output_complete":finished,"device_time_us":device_time_us,
            "terminal_reason":if finished {Some("completed")} else {None},
        });
        media
            .send_text(
                &serde_json::json!({
                    "type":"playback.accepted", "protocol_version":MEDIA_PROTOCOL_VERSION,
                    "device_id":media.device_id, "delivery_device_id":media.device_id,
                    "core_session_id":media.core_session_id,
                    "connection_generation":media.connection_generation,
                    "executor_generation":media.executor_generation,
                    "interaction_generation":media.interaction_generation,
                    "stream_id":media.stream_id, "sequence":header.sequence,
                    "fields":{"type":"控制消息类型","sequence":"已加入模拟设备播放队列的帧序号"},
                })
                .to_string(),
            )
            .await
            .unwrap();
        media
            .send_text(
                &serde_json::json!({
                    "type":"playback.progress", "protocol_version":MEDIA_PROTOCOL_VERSION,
                    "device_id":media.device_id, "delivery_device_id":media.device_id,
                    "core_session_id":media.core_session_id,
                    "connection_generation":media.connection_generation,
                    "executor_generation":media.executor_generation,
                    "interaction_generation":media.interaction_generation,
                    "stream_id":media.stream_id, "playback_key":header.playback_key,
                    "receipt_sequence":1, "sequence":header.sequence,
                    "enqueued_ms":20, "played_ms":20, "buffered_ms":0,
                    "output_estimated_ms":20, "started":true, "input_finished":false,
                    "device_time_us":progress_time,"samples":sample_fact(progress_time,false),
                    "precision":"device_time",
                })
                .to_string(),
            )
            .await
            .unwrap();

        let pending = call_python_gateway_test_route("GET", "/__test__/tts-status").await;
        assert_eq!(pending.status, 202, "EOF 前的空缓冲不能结算整轮输出：{pending:?}");
        let stream_end = loop {
            let message = tokio::time::timeout(Duration::from_secs(10), media.receive())
                .await
                .expect("客户端应在音频后收到同一播放事务的输入结束消息")
                .unwrap();
            match message {
                SshMediaMessage::Text(text) => {
                    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
                    assert_eq!(value["type"], "media.playback.finish", "{value}");
                    break value;
                }
                SshMediaMessage::Ping(_) | SshMediaMessage::Pong(_) => continue,
                SshMediaMessage::Binary(_) => panic!("唯一 PCM 播放帧之后不应追加音频"),
                SshMediaMessage::Closed => panic!("服务端在整轮输入结束前关闭媒体通道"),
            }
        };
        assert_eq!(stream_end["protocol_version"], MEDIA_PROTOCOL_VERSION);
        assert_eq!(stream_end["device_id"], media.device_id);
        assert_eq!(stream_end["delivery_device_id"], media.device_id);
        assert_eq!(stream_end["core_session_id"], media.core_session_id);
        assert_eq!(stream_end["connection_generation"], media.connection_generation);
        assert_eq!(stream_end["executor_generation"], media.executor_generation);
        assert_eq!(stream_end["interaction_generation"], media.interaction_generation);
        assert_eq!(stream_end["stream_id"], media.stream_id);
        assert_eq!(stream_end["playback_key"], header.playback_key);
        assert_eq!(stream_end["end_sample"], header.start_sample + header.sample_count);
        assert_eq!(stream_end["sample_rate"], header.sample_rate);
        assert!(stream_end.get("fields").is_none(), "media v6 must not repeat field labels");
        // 模拟设备在收到并处理本 key 的真实 EOF 后，沿原进度通道确认输入已结束。
        let finished_time = device_clock_us.fetch_add(2, Ordering::AcqRel) / 2 + 2;
        media
            .send_text(
                &serde_json::json!({
                    "type":"playback.progress", "protocol_version":MEDIA_PROTOCOL_VERSION,
                    "device_id":media.device_id, "delivery_device_id":media.device_id,
                    "core_session_id":media.core_session_id,
                    "connection_generation":media.connection_generation,
                    "executor_generation":media.executor_generation,
                    "interaction_generation":media.interaction_generation,
                    "stream_id":media.stream_id, "playback_key":stream_end["playback_key"],
                    "receipt_sequence":2, "sequence":header.sequence,
                    "enqueued_ms":20, "played_ms":20, "buffered_ms":0,
                    "output_estimated_ms":20, "started":true, "input_finished":true,
                    "device_time_us":finished_time,"samples":sample_fact(finished_time,true),
                    "precision":"device_time",
                })
                .to_string(),
            )
            .await
            .unwrap();

        let status = loop {
            let response = call_python_gateway_test_route("GET", "/__test__/tts-status").await;
            if response.status != 202 {
                break response;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        };
        assert_eq!(status.status, 200, "{status:?}");
        assert_eq!(status.body["state"], "succeeded");
        assert_eq!(status.body["progress"]["enqueued_ms"], 20);
        assert_eq!(status.body["progress"]["played_ms"], 20);
        assert_eq!(status.body["progress"]["buffered_ms"], 0);
        media.close().await.unwrap();
        assert!(manager
            .close_remote_device_session(&lease, Duration::from_secs(5))
            .await
            .unwrap());
        manager.disconnect().await.unwrap();
        ssh_handle.shutdown("media integration test completed".into());
        ssh_task.await.unwrap().unwrap();
        let stopped = call_python_gateway_test_route("POST", "/__test__/shutdown").await;
        assert_eq!(stopped.status, 200);
        for _ in 0..100 {
            if python_gateway.0.try_wait().unwrap().is_some() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert!(
            python_gateway.0.try_wait().unwrap().is_some(),
            "Python 设备网关应已退出"
        );
    }

    fn target() -> SshDeviceTarget {
        SshDeviceTarget {
            address: "voice-host.local".into(),
            port: 22,
            username: "voice_terminal".into(),
            host_key_sha256: "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA".into(),
            gateway_port: DEFAULT_GATEWAY_PORT,
        }
    }

    #[test]
    fn target_requires_valid_user_host_port_and_sha256_pin() {
        let mut value = target();
        assert!(value.validate().is_ok());
        value.address = "host\r\ncommand".into();
        assert!(value.validate().is_err());
        value = target();
        value.username = "user;command".into();
        assert!(value.validate().is_err());
        value = target();
        value.host_key_sha256 = "SHA256:short".into();
        assert!(value.validate().is_err());
        value = target();
        value.gateway_port = 0;
        assert!(value.validate().is_err());
    }

    #[test]
    fn runtime_clock_response_uses_current_media_protocol() {
        let mut request = serde_json::json!({"type":"clock.sync.request","protocol_version":MEDIA_PROTOCOL_VERSION,
            "sync_id":"sample-a","fields":{"sync_id":"测量编号"}});
        let refreshed: serde_json::Value = serde_json::from_str(&media_clock_response(&request, 200, 201).unwrap()).unwrap();
        assert_eq!(refreshed["sync_id"], "sample-a");
        assert!(media_clock_response(&request, 201, 200).is_err());
        request["protocol_version"] = serde_json::json!(99);
        assert!(media_clock_response(&request, 200, 201).is_err());
    }

    #[test]
    fn dsh_file_transfer_binds_strict_ticket_id_and_request_without_remote_paths() {
        assert!(valid_dsh_transfer_id("0123456789abcdef0123456789abcdef"));
        assert!(!valid_dsh_transfer_id("transfer-123"));
        assert!(valid_dsh_request_id("remote-large-read-1"));
        assert!(!valid_dsh_request_id("../outside"));
        assert!(validate_sha256(&"a".repeat(64)).is_ok());
        assert!(validate_sha256(&"A".repeat(64)).is_err());
    }

    #[test]
    fn host_key_handler_requires_the_exact_sha256_fingerprint() {
        let key: russh::keys::PublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILM+rvN+ot98qgEN796jTiQfZfG1KaT0PtFDJ/XFSqti user@example.com"
            .parse()
            .unwrap();
        let host_key = PublicKeyOrCertificate::from(key.clone());
        let fingerprint = key.fingerprint(HashAlg::Sha256).to_string();
        assert!(host_fingerprint_matches(&host_key, &fingerprint));
        assert!(!host_fingerprint_matches(
            &host_key,
            "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        ));
    }

    #[test]
    fn device_private_key_reference_does_not_disclose_device_id() {
        let first = device_credential_reference("desktop-device-a").unwrap();
        let second = device_credential_reference("desktop-device-a").unwrap();
        let other = device_credential_reference("desktop-device-b").unwrap();
        assert_eq!(first, second);
        assert_ne!(first, other);
        assert!(!first.contains("desktop-device-a"));
    }

    #[test]
    fn imported_transport_identity_is_distinct_and_uses_fingerprint_reference() {
        let mut rng = rand::rng();
        let private_key = PrivateKey::random(&mut rng, Algorithm::Ed25519).unwrap();
        let openssh = private_key.to_openssh(LineEnding::LF).unwrap();
        let parsed = parse_transport_private_key(openssh.as_str()).unwrap();
        let fingerprint = parsed.public_key().fingerprint(HashAlg::Sha256).to_string();
        let reference = transport_credential_reference(&fingerprint).unwrap();
        let public_key = parsed.public_key().to_openssh().unwrap();
        assert!(reference.starts_with("VoiceTerminal/ssh-transport/"));
        assert_eq!(reference.len(), "VoiceTerminal/ssh-transport/".len() + 64);
        assert!(!reference.starts_with("VoiceTerminal/device/"));
        assert!(public_key.starts_with("ssh-ed25519 "));
        assert_eq!(
            transport_credential_reference(&fingerprint).unwrap(),
            reference
        );
        assert!(parse_transport_private_key("not an OpenSSH key").is_err());
        let public_only = serde_json::to_value(SshTransportIdentity {
            credential_ref: reference,
            public_key,
            fingerprint,
        })
        .unwrap();
        assert!(public_only.get("private_key").is_none());
    }

    #[test]
    fn pairing_proof_matches_the_versioned_length_delimited_protocol() {
        let nonce = [7_u8; 24];
        let message = pairing_proof_message(
            "desk-a",
            "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            "001234",
            &nonce,
        )
        .unwrap();
        let mut expected = b"voice-terminal-device-pairing-v1\0".to_vec();
        for field in [
            &b"desk-a"[..],
            &b"SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"[..],
            &b"001234"[..],
            &nonce[..],
        ] {
            expected.extend_from_slice(&(field.len() as u32).to_be_bytes());
            expected.extend_from_slice(field);
        }
        assert_eq!(message, expected);
        assert!(pairing_proof_message("desk-a\n", "SHA256:bad", "001234", &nonce).is_err());
    }

    #[test]
    fn pairing_request_signature_verifies_against_its_open_ssh_public_key() {
        let mut rng = rand::rng();
        let private_key = PrivateKey::random(&mut rng, Algorithm::Ed25519).unwrap();
        let request = signed_pairing_request(&private_key, "client-a", "384729").unwrap();
        let public_key: russh::keys::PublicKey =
            request["public_key"].as_str().unwrap().parse().unwrap();
        let public_bytes: [u8; 32] = *public_key.key_data().ed25519().unwrap().as_ref();
        let verifying_key = ed25519_dalek::VerifyingKey::from_bytes(&public_bytes).unwrap();
        let nonce: [u8; 24] = base64::engine::general_purpose::STANDARD
            .decode(request["client_nonce"].as_str().unwrap())
            .unwrap()
            .try_into()
            .unwrap();
        let signature_bytes: [u8; 64] = base64::engine::general_purpose::STANDARD
            .decode(request["signature"].as_str().unwrap())
            .unwrap()
            .try_into()
            .unwrap();
        let proof = pairing_proof_message(
            "client-a",
            &public_key.fingerprint(HashAlg::Sha256).to_string(),
            "384729",
            &nonce,
        )
        .unwrap();
        verifying_key
            .verify_strict(
                &proof,
                &ed25519_dalek::Signature::from_bytes(&signature_bytes),
            )
            .unwrap();
        let mut tampered = proof.clone();
        tampered.extend_from_slice(b"tampered");
        assert!(verifying_key
            .verify_strict(
                &tampered,
                &ed25519_dalek::Signature::from_bytes(&signature_bytes)
            )
            .is_err());
        assert_eq!(request["protocol_version"], 1);
    }

    #[test]
    fn control_request_rejects_path_injection_and_oversized_body() {
        assert!(
            encode_http_request("/v1/status\r\nHost:evil", &serde_json::json!({}), None).is_err()
        );
        let too_large = serde_json::json!({"data":"x".repeat(MAX_REQUEST_BYTES)});
        assert!(encode_http_request("/v1/status", &too_large, None).is_err());
        assert!(
            encode_http_request("/v1/status", &serde_json::json!({"device_id":"A"}), None).is_ok()
        );
    }

    #[test]
    fn device_request_proof_matches_the_python_gateway_vector() {
        let body = serde_json::json!({"protocol_version": 1});
        let challenge = "a".repeat(43);
        let message = device_request_proof_message(
            "client-a",
            "/v1/devices",
            "0123456789abcdef0123456789abcdef",
            &challenge,
            1_700_000_000_123,
            &body,
        )
        .unwrap();
        let actual = message
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>();
        assert_eq!(actual,
            "766f6963652d7465726d696e616c2d6465766963652d726571756573742d76310000000004504f53540000000b2f76312f6465766963657300000008636c69656e742d610000002030313233343536373839616263646566303132333435363738396162636465660000002b616161616161616161616161616161616161616161616161616161616161616161616161616161616161610000000d313730303030303030303132330000002000aa4c2c857995eb8e19cb0fade07e4b49aac774e37a99c37a0c9f549204d9de");
    }

    #[test]
    fn media_request_signing_only_allows_signed_get_on_the_media_path() {
        let body = serde_json::json!({"protocol_version":1,"stream_id":"stream-a",
            "connection_generation":2,"executor_generation":3,"interaction_generation":4});
        let challenge = "a".repeat(43);
        assert!(device_request_proof_message_for_method(
            "GET",
            "client-a",
            "/v1/media",
            "0123456789abcdef0123456789abcdef",
            &challenge,
            1_700_000_000_123,
            &body,
        )
        .is_ok());
        assert!(device_request_proof_message_for_method(
            "POST",
            "client-a",
            "/v1/media",
            "0123456789abcdef0123456789abcdef",
            &challenge,
            1_700_000_000_123,
            &body,
        )
        .is_err());
        assert!(device_request_proof_message_for_method(
            "GET",
            "client-a",
            "/v1/status",
            "0123456789abcdef0123456789abcdef",
            &challenge,
            1_700_000_000_123,
            &body,
        )
        .is_err());
        assert!(device_request_proof_message_for_method(
            "POST",
            "client-a",
            FILE_TRANSFER_GATEWAY_PATH,
            "0123456789abcdef0123456789abcdef",
            &challenge,
            1_700_000_000_123,
            &serde_json::json!({
                "protocol_version":1,"action":"begin","transfer_id":"a".repeat(32)
            }),
        )
        .is_ok());
        assert!(device_request_proof_message_for_method(
            "POST",
            "client-a",
            "/v1/file-transfer/other",
            "0123456789abcdef0123456789abcdef",
            &challenge,
            1_700_000_000_123,
            &body,
        )
        .is_err());
    }

    #[test]
    fn websocket_accept_matches_the_rfc6455_example() {
        assert_eq!(
            websocket_accept_value("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        );
    }

    #[test]
    fn remote_voice_forwarder_accepts_only_the_random_loopback_path_and_valid_upgrade() {
        let token = "a".repeat(64);
        let key = base64::engine::general_purpose::STANDARD.encode([9_u8; 16]);
        let request = format!(
            "GET /{token}/ws HTTP/1.1\r\nHost: 127.0.0.1:40000\r\nUpgrade: websocket\r\nConnection: keep-alive, Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n",
        );
        assert_eq!(
            local_voice_upgrade_key(request.as_bytes(), &token).unwrap(),
            key
        );

        let wrong_path = request.replace(&format!("/{token}/ws"), "/ws");
        assert!(local_voice_upgrade_key(wrong_path.as_bytes(), &token).is_err());
        let duplicate_key = request.replace(
            "Sec-WebSocket-Version: 13\r\n",
            &format!("Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"),
        );
        assert!(local_voice_upgrade_key(duplicate_key.as_bytes(), &token).is_err());
        let with_body = request.replace("\r\n\r\n", "\r\nContent-Length: 1\r\n\r\n");
        assert!(local_voice_upgrade_key(with_body.as_bytes(), &token).is_err());

        let response = format!(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {}\r\n\r\n",
            websocket_accept_value(&key),
        );
        assert!(validate_voice_upgrade_response(response.as_bytes(), &key).is_ok());
        assert!(
            validate_voice_upgrade_response(response.as_bytes(), "dGhlIHNhbXBsZSBub25jZQ==")
                .is_err()
        );
    }

    #[test]
    fn websocket_client_frames_are_masked_and_server_text_is_bounded() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        runtime.block_on(async {
            let (client, mut server) = tokio::io::duplex(1024);
            let mut websocket = SshWebSocketStream::new(Box::new(client));
            websocket.send_frame(0x1, b"ping").await.unwrap();
            let mut prefix = [0_u8; 2];
            server.read_exact(&mut prefix).await.unwrap();
            assert_eq!(prefix[0], 0x81);
            assert_ne!(prefix[1] & 0x80, 0);
            assert_eq!(prefix[1] & 0x7f, 4);
            let mut mask = [0_u8; 4];
            server.read_exact(&mut mask).await.unwrap();
            let mut payload = [0_u8; 4];
            server.read_exact(&mut payload).await.unwrap();
            for index in 0..payload.len() {
                payload[index] ^= mask[index & 3];
            }
            assert_eq!(&payload, b"ping");

            server
                .write_all(&[0x81, 3, b'o', b'k', b'!'])
                .await
                .unwrap();
            assert_eq!(
                websocket.receive_message().await.unwrap(),
                SshMediaMessage::Text("ok!".into())
            );
        });
    }

    #[test]
    fn remote_session_signing_paths_and_task_targets_are_bounded() {
        let body = serde_json::json!({"protocol_version":1,"connection_generation":1});
        let challenge = "a".repeat(43);
        for path in [
            "/v1/session/open",
            "/v1/session/poll",
            "/v1/session/complete",
            "/v1/session/reconcile",
            "/v1/session/close",
            "/v1/interaction/prepare",
            "/v1/interaction/abort",
            "/v1/management",
        ] {
            assert!(device_request_proof_message(
                "client-a",
                path,
                "0123456789abcdef0123456789abcdef",
                &challenge,
                1_700_000_000_123,
                &body
            )
            .is_ok());
        }
        let lease = RemoteDeviceSessionLease {
            protocol_version: 1,
            result: "accepted".into(),
            device_id: "client-a".into(),
            core_session_id: "0123456789abcdef0123456789abcdef".into(),
            connection_generation: 2,
            executor_generation: 3,
            capabilities: vec!["desktop_control".into()],
        };
        validate_remote_session_lease(&lease).unwrap();
        let task = RemoteDeviceTask {
            request_id: "task-1".into(),
            device_id: lease.device_id.clone(),
            core_session_id: lease.core_session_id.clone(),
            task_id: "task-1".into(),
            connection_generation: lease.connection_generation,
            executor_generation: lease.executor_generation,
            sequence: 1,
            operation: "tree".into(),
            arguments: serde_json::json!({"target":{"windowId":7}}),
        };
        validate_remote_device_task(&task, &lease).unwrap();
        let mut injected = task.clone();
        injected.operation = "powershell".into();
        assert!(validate_remote_device_task(&injected, &lease).is_err());
        let mut old_generation = task;
        old_generation.connection_generation += 1;
        assert!(validate_remote_device_task(&old_generation, &lease).is_err());
    }

    #[test]
    fn authenticated_gateway_request_carries_only_validated_signature_headers() {
        let auth = DeviceGatewayAuthHeaders {
            device_id: "client-a".into(),
            core_session_id: "0123456789abcdef0123456789abcdef".into(),
            challenge: "a".repeat(43),
            timestamp_ms: 1_700_000_000_123,
            signature: base64::engine::general_purpose::STANDARD.encode([7_u8; 64]),
        };
        let request = encode_http_request(
            "/v1/status",
            &serde_json::json!({"protocol_version":1}),
            Some(&auth),
        )
        .unwrap();
        let request = String::from_utf8(request).unwrap();
        assert!(request.contains("X-Voice-Terminal-Device-ID: client-a\r\n"));
        assert!(request
            .contains("X-Voice-Terminal-Core-Session-ID: 0123456789abcdef0123456789abcdef\r\n"));
        assert!(request.contains("X-Voice-Terminal-Timestamp-Ms: 1700000000123\r\n"));
        assert!(encode_http_request(
            "/v1/status",
            &serde_json::json!({}),
            Some(&DeviceGatewayAuthHeaders {
                signature: "bad".into(),
                ..auth
            })
        )
        .is_err());
    }

    #[test]
    fn response_requires_bounded_json_with_exact_content_length() {
        let bytes = b"HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: 14\r\n\r\n{\"ready\":true}";
        let parsed = parse_http_response(bytes).unwrap();
        assert_eq!(parsed.status, 200);
        assert_eq!(parsed.body["ready"], true);
        let truncated =
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 14\r\n\r\n{}";
        assert!(parse_http_response(truncated).is_err());
    }

    #[test]
    fn response_rejects_chunked_compressed_duplicate_or_non_json_payloads() {
        for bytes in [
            &b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 0\r\nContent-Type: application/json\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\ncontent-length: 0\r\nContent-Type: application/json\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: text/plain\r\n\r\n{}"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Type: application/json\r\nContent-Encoding: gzip\r\n\r\nx"[..],
        ] {
            assert!(parse_http_response(bytes).is_err());
        }
    }
}
