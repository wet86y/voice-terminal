//! 长期业务信道：单写入所有者、按请求号回包、小文件优先的有界连续发送。
use crate::ssh_device::{
    GatewayResponse, SshDeviceConnection, SshMediaMessage, SshMediaReader, SshMediaWriter,
};
use serde_json::{json, Value};
use crate::business_send::{SendBudget, PriorityLease, Flight, BULK, SMALL};
use std::{
    collections::{BTreeMap, VecDeque},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
};
use tokio::sync::{mpsc, oneshot, Mutex as AsyncMutex, Notify, OwnedSemaphorePermit, Semaphore};

pub const VERSION: u64 = 2;
pub const CHUNK_BYTES: usize = 64 * 1024;
pub const WINDOW_BYTES: usize = 1024 * 1024;
pub const SMALL_BYTES: u64 = 4 * CHUNK_BYTES as u64;
pub const DELIVERY_BYTES: u64 = crate::business_send::DELIVERY_BYTES;
pub const POOL_LANES: usize = 5; // 第五槽只在执行输出到达时打开，避免占用心跳和终态回执槽。

/// 一个 SSH 连接内的有界逻辑信道池。调用方列出的通道预算决定是否能借用保留槽。
pub struct BusinessChannelPool {
    pub connection: Option<Arc<SshDeviceConnection>>,
    pub lanes: [AsyncMutex<Option<Arc<BusinessChannel>>>; POOL_LANES],
    permits: [Arc<Semaphore>; POOL_LANES],
    closed: AtomicBool,
    pub(crate) sending: Arc<SendBudget>,
}

impl BusinessChannelPool {
    pub fn new(connection: Option<Arc<SshDeviceConnection>>, requests_per_lane: usize) -> Self {
        Self {
            connection,
            lanes: std::array::from_fn(|_| AsyncMutex::new(None)),
            permits: std::array::from_fn(|_| Arc::new(Semaphore::new(requests_per_lane))),
            closed: AtomicBool::new(false),
            sending: Arc::new(SendBudget::default()),
        }
    }

    pub fn is_closed(&self) -> bool {
        self.closed.load(Ordering::Acquire)
            || self
                .connection
                .as_ref()
                .is_some_and(|connection| connection.is_closed())
    }

    pub async fn acquire(
        &self,
        eligible: &[usize],
    ) -> Result<(usize, OwnedSemaphorePermit), String> {
        use futures_util::{stream::FuturesUnordered, StreamExt};
        if self.is_closed() {
            return Err("业务信道池已关闭。".into());
        }
        for &index in eligible {
            if let Ok(permit) = self.permits[index].clone().try_acquire_owned() {
                return Ok((index, permit));
            }
        }
        // 只等本类任务可使用的预算，不轮询，也不借用禁止 bulk 使用的保留信道。
        let mut waiting = FuturesUnordered::new();
        for &index in eligible {
            let gate = self.permits[index].clone();
            waiting.push(async move { (index, gate.acquire_owned().await) });
        }
        let (index, permit) = waiting.next().await.ok_or("没有登记可用的业务信道。")?;
        Ok((index, permit.map_err(|_| "业务信道池已关闭。")?))
    }

    pub fn general_order(&self) -> [usize; 2] {
        if self.permits[0].available_permits() >= self.permits[1].available_permits() {
            [0, 1]
        } else {
            [1, 0]
        }
    }

    pub fn close(&self) {
        self.closed.store(true, Ordering::Release);
        for (gate, slot) in self.permits.iter().zip(&self.lanes) {
            gate.close();
            if let Ok(mut slot) = slot.try_lock() {
                if let Some(channel) = slot.take() {
                    channel.close();
                }
            }
        }
    }
}

impl Drop for BusinessChannelPool {
    fn drop(&mut self) {
        self.close();
    }
}

/// 一份文件独占逻辑信道至完成/取消清理；控制请求也按所属预算持有请求槽。
pub struct BusinessChannelLease {
    pub channel: Arc<BusinessChannel>,
    _permit: OwnedSemaphorePermit,
}
impl BusinessChannelLease {
    pub fn new(channel: Arc<BusinessChannel>, permit: OwnedSemaphorePermit) -> Self {
        Self {
            channel,
            _permit: permit,
        }
    }
}
impl std::ops::Deref for BusinessChannelLease {
    type Target = BusinessChannel;
    fn deref(&self) -> &Self::Target {
        &self.channel
    }
}
type Reply = oneshot::Sender<Result<GatewayResponse, String>>;
pub type DownloadFrame = Result<(u64, Vec<u8>), String>;

enum Payload {
    Json(Value),
    Binary(Vec<u8>),
    Pong(Vec<u8>),
}
struct Outgoing {
    sequence: u64,
    remaining: u64,
    priority: usize,
    payload: Payload,
    sent: Option<oneshot::Sender<Result<(), String>>>,
}
#[derive(Default)]
struct Outbox {
    items: Vec<Outgoing>,
    sequence: u64,
    credit: usize,
}
impl Outbox {
    fn scheduled(&mut self, budget: &Arc<SendBudget>) -> Option<(Outgoing, Option<Flight>)> {
        let mut flight = None;
        let item = self.take_admitted(|item| match &item.payload {
            Payload::Binary(bytes) => {
                flight = budget.try_reserve(item.priority, bytes.len() - 24);
                flight.is_some()
            },
            _ => true,
        })?;
        Some((item, flight))
    }
    #[cfg(test)]
    fn take(&mut self) -> Option<Outgoing> {
        self.take_admitted(|_| true)
    }
    fn take_admitted(&mut self, mut admit: impl FnMut(&Outgoing) -> bool) -> Option<Outgoing> {
        self.items
            .retain(|item| item.sent.as_ref().is_none_or(|sent| !sent.is_closed()));
        let mut indices = self
            .items
            .iter()
            .enumerate()
            .filter(|(_, item)| match &item.payload {
                Payload::Binary(bytes) => {
                    let size = bytes.len() - 24;
                    size <= self.credit
                }
                _ => true,
            })
            .map(|(index, item)| (index, item.remaining, item.sequence)).collect::<Vec<_>>();
        indices.sort_by_key(|row| (row.1, row.2));
        let index = indices.into_iter().find(|row| admit(&self.items[row.0]))?.0;
        let item = self.items.remove(index);
        if let Payload::Binary(bytes) = &item.payload {
            self.credit -= bytes.len() - 24;
        }
        Some(item)
    }
}

struct State {
    outbox: Mutex<Outbox>,
    changed: Notify,
    shutdown: Notify,
    closed: AtomicBool,
    replies: Mutex<BTreeMap<String, Reply>>,
    downloads: Mutex<BTreeMap<String, (mpsc::Sender<DownloadFrame>, usize)>>,
    retired_downloads: Mutex<VecDeque<String>>,
    requests: Arc<Semaphore>,
    transfers: Mutex<BTreeMap<String, TransferState>>,
    sending: Arc<SendBudget>,
    flights: Mutex<VecDeque<Flight>>,
}
struct TransferState { error: Option<String>, priority: usize, _lease: PriorityLease }
impl State {
    fn close(&self) {
        if self.closed.swap(true, Ordering::AcqRel) {
            return;
        }
        if let Ok(mut replies) = self.replies.lock() {
            for (_, reply) in std::mem::take(&mut *replies) {
                let _ = reply.send(Err("长期业务连接已关闭；原操作不得重放。".into()));
            }
        }
        if let Ok(mut downloads) = self.downloads.lock() {
            downloads.clear();
        }
        if let Ok(mut outbox) = self.outbox.lock() {
            for item in outbox.items.drain(..) {
                if let Some(sent) = item.sent {
                    let _ = sent.send(Err("长期业务连接已关闭。".into()));
                }
            }
        }
        self.requests.close();
        if let Ok(mut flights) = self.flights.lock() { flights.clear(); }
        if let Ok(mut transfers) = self.transfers.lock() { transfers.clear(); }
        self.changed.notify_one();
        self.shutdown.notify_one();
    }
    fn accept(&self, message: SshMediaMessage) -> Result<(), String> {
        match message {
            SshMediaMessage::Text(text) => {
                let value: Value =
                    serde_json::from_str(&text).map_err(|_| "业务回执 JSON 无效。")?;
                if value["type"] == "credit" {
                    let size = value["bytes"].as_u64().ok_or("文件累计容量无效。")? as usize;
                    let mut outbox = self.outbox.lock().map_err(|_| "发送容量状态不可用。")?;
                    if size == 0 || size > WINDOW_BYTES.saturating_sub(outbox.credit) {
                        return Err("文件累计容量越界。".to_string());
                    }
                    outbox.credit += size;
                    let mut remaining = size;
                    let mut flights = self.flights.lock().map_err(|_| "发送消费状态不可用。")?;
                    while remaining > 0 {
                        let first = flights.front_mut().ok_or("发送消费超过在途容量。")?;
                        let count = remaining.min(first.bytes);
                        first.consume(count); remaining -= count;
                        if first.bytes == 0 { flights.pop_front(); }
                    }
                    self.changed.notify_one();
                } else if value["type"] == "transfer.error" {
                    let transfer = value["transfer_id"]
                        .as_str()
                        .ok_or("文件错误回执缺少编号。")?;
                    if let Some(error) = self
                        .transfers
                        .lock()
                        .map_err(|_| "文件状态不可用。")?
                        .get_mut(transfer)
                    {
                        error.error = Some(value["error"].as_str().unwrap_or("文件读取失败。").into());
                    }
                    let sender = self
                        .downloads
                        .lock()
                        .map_err(|_| "下载状态不可用。")?
                        .get(transfer)
                        .cloned();
                    if let Some((sender, _)) = sender {
                        let _ = sender.try_send(Err(value["error"]
                            .as_str()
                            .unwrap_or("文件读取失败。")
                            .into()));
                    }
                } else {
                    let id = value["id"].as_str().ok_or("业务回执缺少请求号。")?;
                    let reply = self
                        .replies
                        .lock()
                        .map_err(|_| "业务回执状态不可用。")?
                        .remove(id);
                    if let Some(reply) = reply {
                        let status = if value["type"] == "file.description" { 200 } else { value["status"]
                            .as_u64()
                            .filter(|v| (100..=599).contains(v))
                            .ok_or("业务回执状态码无效。")?
                            as u16 };
                        let _ = reply.send(Ok(GatewayResponse {
                            status,
                            body: value["body"].clone(),
                        }));
                    }
                }
            }
            SshMediaMessage::Binary(mut bytes) => {
                if bytes.len() <= 24 || bytes.len() > CHUNK_BYTES + 24 {
                    return Err("文件数据帧长度无效。".into());
                }
                let transfer = bytes[..16]
                    .iter()
                    .map(|b| format!("{b:02x}"))
                    .collect::<String>();
                let offset = u64::from_le_bytes(bytes[16..24].try_into().unwrap());
                let size = bytes.len() - 24;
                let mut downloads = self.downloads.lock().map_err(|_| "下载状态不可用。")?;
                if downloads.values().map(|(_, bytes)| *bytes).sum::<usize>() + size > WINDOW_BYTES
                {
                    return Err("文件接收超过总窗口。".into());
                }
                if let Some((sender, pending)) = downloads.get_mut(&transfer) {
                    *pending += size;
                    match sender.try_send(Ok((offset, bytes.split_off(24)))) {
                        Ok(()) => {}
                        Err(mpsc::error::TrySendError::Full(_)) => {
                            return Err("文件接收队列超过窗口。".into())
                        }
                        Err(mpsc::error::TrySendError::Closed(_)) => {
                            let (_, pending) = downloads.remove(&transfer).unwrap();
                            let mut retired = self
                                .retired_downloads
                                .lock()
                                .map_err(|_| "退休下载状态不可用。")?;
                            retired.push_back(transfer);
                            while retired.len() > 64 {
                                retired.pop_front();
                            }
                            self.queue(
                                Payload::Json(json!({"type":"credit","bytes":pending})),
                                0,
                                None,
                            )?;
                        }
                    }
                } else if self
                    .retired_downloads
                    .lock()
                    .map_err(|_| "退休下载状态不可用。")?
                    .contains(&transfer)
                {
                    self.queue(
                        Payload::Json(json!({"type":"credit","bytes":size})),
                        0,
                        None,
                    )?;
                } else {
                    return Err("文件数据没有原下载票据。".into());
                }
            }
            SshMediaMessage::Ping(bytes) => {
                self.queue(Payload::Pong(bytes), 0, None)?;
            }
            SshMediaMessage::Pong(_) => {}
            SshMediaMessage::Closed => return Err("长期业务连接已关闭。".into()),
        }
        Ok(())
    }
    async fn send(&self, payload: Payload, remaining: u64) -> Result<(), String> {
        let (sent, received) = oneshot::channel();
        self.queue(payload, remaining, Some(sent))?;
        received
            .await
            .map_err(|_| "业务发送所有者已经退出。".to_string())?
    }
    fn queue(
        &self,
        payload: Payload,
        remaining: u64,
        sent: Option<oneshot::Sender<Result<(), String>>>,
    ) -> Result<(), String> {
        {
            let mut outbox = self.outbox.lock().map_err(|_| "业务发送状态不可用。")?;
            if self.closed.load(Ordering::Acquire) {
                return Err("长期业务连接已关闭。".into());
            }
            outbox.sequence += 1;
            let sequence = outbox.sequence;
            outbox.items.push(Outgoing {
                sequence,
                remaining,
                priority: match &payload {
                    Payload::Binary(bytes) => {
                        let id = bytes[..16].iter().map(|b| format!("{b:02x}")).collect::<String>();
                        self.transfers.lock().map_err(|_| "文件归属不可用。")?
                            .get(&id).map_or(BULK, |flow| flow.priority)
                    },
                    _ => SMALL,
                },
                payload,
                sent,
            });
        }
        self.changed.notify_one();
        Ok(())
    }
}

pub struct BusinessChannel {
    state: Arc<State>,
    reading: tokio::task::JoinHandle<()>,
    writing: tokio::task::JoinHandle<()>,
    _connection: Option<Arc<SshDeviceConnection>>,
    pub core_session_id: String,
}
struct PendingReply {
    state: Arc<State>,
    id: String,
}
impl Drop for PendingReply {
    fn drop(&mut self) {
        if let Ok(mut replies) = self.state.replies.lock() {
            replies.remove(&self.id);
        }
    }
}

impl BusinessChannel {
    pub(crate) fn start(
        mut reader: SshMediaReader,
        mut writer: SshMediaWriter,
        connection: Option<Arc<SshDeviceConnection>>,
        core_session_id: String,
        sending: Arc<SendBudget>,
    ) -> Self {
        let state = Arc::new(State {
            outbox: Mutex::new(Outbox {
                credit: WINDOW_BYTES,
                ..Default::default()
            }),
            changed: Notify::new(),
            shutdown: Notify::new(),
            closed: AtomicBool::new(false),
            replies: Mutex::new(BTreeMap::new()),
            downloads: Mutex::new(BTreeMap::new()),
            retired_downloads: Mutex::new(VecDeque::new()),
            requests: Arc::new(Semaphore::new(64)),
            transfers: Mutex::new(BTreeMap::new()),
            sending,
            flights: Mutex::new(VecDeque::new()),
        });
        let output = state.clone();
        let writing = tokio::spawn(async move {
            loop {
                let notified = output.changed.notified();
                let capacity = output.sending.changed.notified();
                tokio::pin!(notified, capacity);
                notified.as_mut().enable(); capacity.as_mut().enable();
                if output.closed.load(Ordering::Acquire) {
                    break;
                }
                let next = match output.outbox.lock() {
                    Ok(mut outbox) => outbox.scheduled(&output.sending),
                    Err(_) => break,
                };
                let Some((item, mut flight)) = next else {
                    tokio::select! { _ = notified => {}, _ = capacity => {} }
                    continue;
                };
                let result = match item.payload {
                    Payload::Json(value) => writer.send_text(&value.to_string()).await,
                    Payload::Binary(bytes) => {
                        if output.closed.load(Ordering::Acquire) { break; }
                        output.flights.lock().unwrap().push_back(flight.take().unwrap());
                        writer.send_binary(&bytes).await
                    },
                    Payload::Pong(bytes) => writer.send_pong(&bytes).await,
                };
                let failed = result.is_err();
                if let Some(sent) = item.sent {
                    let _ = sent.send(result);
                }
                if failed {
                    break;
                }
            }
            output.close();
        });
        let input = state.clone();
        let stop_writing = writing.abort_handle();
        let reading = tokio::spawn(async move {
            loop {
                if input.closed.load(Ordering::Acquire) {
                    break;
                }
                let result = tokio::select! {
                    _ = input.shutdown.notified() => break,
                    result = async {
                    input.accept(reader.receive().await?)

                    } => result,
                };
                if result.is_err() {
                    break;
                }
            }
            input.close();
            stop_writing.abort();
        });
        Self {
            state,
            reading,
            writing,
            _connection: connection,
            core_session_id,
        }
    }
    pub fn is_closed(&self) -> bool {
        self.state.closed.load(Ordering::Acquire)
    }
    pub fn close(&self) {
        self.state.close();
        self.reading.abort();
        self.writing.abort();
    }
    pub fn register_transfer(&self, transfer: &str) -> Result<(), String> {
        self.register_prioritized_transfer(transfer, BULK)
    }
    pub(crate) fn register_prioritized_transfer(&self, transfer: &str, priority: usize) -> Result<(), String> {
        let mut transfers = self
            .state
            .transfers
            .lock()
            .map_err(|_| "文件状态不可用。")?;
        if transfers.len() >= 32 || transfers.contains_key(transfer) {
            return Err("文件票据重复或达到并发上限。".into());
        }
        transfers.insert(transfer.to_owned(), TransferState { error: None, priority,
            _lease: self.state.sending.activate(priority) });
        Ok(())
    }
    pub fn finish_transfer(&self, transfer: &str) {
        if let Ok(mut transfers) = self.state.transfers.lock() {
            transfers.remove(transfer);
        }
    }
    pub fn check_transfer(&self, transfer: &str) -> Result<(), String> {
        let transfers = self
            .state
            .transfers
            .lock()
            .map_err(|_| "文件状态不可用。")?;
        match transfers.get(transfer) {
            Some(flow) => flow.error.clone().map_or(Ok(()), Err),
            None => Err("文件原票据已退休。".into()),
        }
    }
    pub async fn request(&self, mut value: Value) -> Result<GatewayResponse, String> {
        let _permit = self
            .state
            .requests
            .acquire()
            .await
            .map_err(|_| "长期控制信道已退出。")?;
        let id = uuid::Uuid::new_v4().simple().to_string();
        value["id"] = json!(id);
        let (reply, received) = oneshot::channel();
        self.state
            .replies
            .lock()
            .map_err(|_| "业务请求状态不可用。")?
            .insert(id.clone(), reply);
        let _pending = PendingReply {
            state: self.state.clone(),
            id,
        };
        self.state.send(Payload::Json(value), 0).await?;
        received
            .await
            .map_err(|_| "原业务回执未返回，禁止自动重放。".to_string())?
    }
    /// 头与正文连续交付，只在完整接纳后等待一次业务回应。
    pub async fn deliver(&self, mut header: Value, transfer: &str, bytes: &[u8]) -> Result<GatewayResponse, String> {
        let id = uuid::Uuid::new_v4().simple().to_string();
        header["id"] = json!(id);
        let (reply, received) = oneshot::channel();
        self.state.replies.lock().map_err(|_| "业务请求状态不可用。")?.insert(id.clone(), reply);
        let _pending = PendingReply { state: self.state.clone(), id };
        self.state.send(Payload::Json(header), 0).await?;
        for (index, chunk) in bytes.chunks(CHUNK_BYTES).enumerate() {
            self.send_file(transfer, (index * CHUNK_BYTES) as u64, chunk.to_vec(),
                (bytes.len() - index * CHUNK_BYTES) as u64).await?;
        }
        received.await.map_err(|_| "材料完成确认未返回，禁止自动重放。".to_owned())?
    }
    pub async fn send_file(
        &self,
        transfer: &str,
        offset: u64,
        raw: Vec<u8>,
        remaining: u64,
    ) -> Result<(), String> {
        self.check_transfer(transfer)?;
        if transfer.len() != 32 || raw.is_empty() || raw.len() > CHUNK_BYTES {
            return Err("文件数据或传输编号无效。".into());
        }
        let mut bytes = Vec::with_capacity(24 + raw.len());
        for pair in transfer.as_bytes().chunks_exact(2) {
            let text = std::str::from_utf8(pair).map_err(|_| "文件编号无效。")?;
            bytes.push(u8::from_str_radix(text, 16).map_err(|_| "文件编号无效。")?);
        }
        bytes.extend_from_slice(&offset.to_le_bytes());
        bytes.extend_from_slice(&raw);
        self.state.send(Payload::Binary(bytes), remaining).await?;
        self.check_transfer(transfer)
    }
    pub fn download(&self, transfer: &str) -> Result<mpsc::Receiver<DownloadFrame>, String> {
        let (sender, receiver) = mpsc::channel(WINDOW_BYTES / CHUNK_BYTES);
        let mut downloads = self
            .state
            .downloads
            .lock()
            .map_err(|_| "下载状态不可用。")?;
        if downloads.len() >= 32 || downloads.contains_key(transfer) {
            return Err("下载票据重复或达到并发上限。".into());
        }
        downloads.insert(transfer.to_owned(), (sender, 0));
        Ok(receiver)
    }
    pub fn finish_download(&self, transfer: &str) {
        if let Ok(mut downloads) = self.state.downloads.lock() {
            if let Some((_, pending)) = downloads.remove(transfer) {
                if pending > 0 {
                    let _ = self.state.queue(
                        Payload::Json(json!({"type":"credit","bytes":pending})),
                        0,
                        None,
                    );
                }
            }
            if let Ok(mut retired) = self.state.retired_downloads.lock() {
                retired.push_back(transfer.to_owned());
                while retired.len() > 64 {
                    retired.pop_front();
                }
            }
        }
    }
    pub fn release(&self, transfer: &str, bytes: usize) -> Result<(), String> {
        if bytes == 0 {
            return Ok(());
        }
        {
            let mut downloads = self
                .state
                .downloads
                .lock()
                .map_err(|_| "下载状态不可用。")?;
            let (_, pending) = downloads.get_mut(transfer).ok_or("下载原票据已退休。")?;
            if bytes > *pending {
                return Err("下载累计消费量越界。".into());
            }
            *pending -= bytes;
        }
        self.state.queue(
            Payload::Json(json!({"type":"credit","bytes":bytes})),
            0,
            None,
        )
    }
}
impl Drop for BusinessChannel {
    fn drop(&mut self) {
        self.close();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn packet(remaining: u64, sequence: u64) -> Outgoing {
        Outgoing {
            sequence,
            remaining,
            priority: BULK,
            payload: Payload::Binary(vec![0; CHUNK_BYTES + 24]),
            sent: None,
        }
    }
    #[test]
    fn business_channel_small_file_preempts_bulk_at_slice_boundary() {
        let mut queue = Outbox {
            credit: WINDOW_BYTES,
            ..Default::default()
        };
        queue.items.push(packet(1024 * 1024 * 100, 1));
        queue.items.push(packet(CHUNK_BYTES as u64, 2));
        assert_eq!(queue.take().unwrap().sequence, 2);
        assert_eq!(queue.take().unwrap().sequence, 1);
    }
    #[test]
    fn business_channel_bulk_uses_the_full_window_without_stop_and_wait() {
        let mut queue = Outbox {
            credit: WINDOW_BYTES,
            ..Default::default()
        };
        for index in 0..16 {
            queue.items.push(packet(100 * 1024 * 1024, index));
        }
        for _ in 0..16 {
            assert!(queue.take().is_some());
        }
        assert!(queue.take().is_none());
        assert_eq!(queue.credit, 0);
    }

    #[test]
    fn business_channel_metadata_and_small_data_pass_a_budget_blocked_bulk_frame() {
        let budget = Arc::new(SendBudget::default());
        let small = budget.activate(SMALL);
        let mut queue = Outbox { credit: WINDOW_BYTES, ..Default::default() };
        queue.items.push(packet(100 * 1024 * 1024, 1));
        assert!(queue.scheduled(&budget).is_none());
        queue.items.push(Outgoing { sequence: 2, remaining: 0, priority: SMALL,
            payload: Payload::Json(json!({"action":"cancel"})), sent: None });
        assert_eq!(queue.scheduled(&budget).unwrap().0.sequence, 2);
        let mut row = packet(1024, 3); row.priority = SMALL;
        queue.items.push(row);
        let (row, flight) = queue.scheduled(&budget).unwrap();
        assert_eq!(row.sequence, 3);
        assert!(queue.scheduled(&budget).is_none());
        drop((flight, small));
        assert_eq!(queue.scheduled(&budget).unwrap().0.sequence, 1);
        assert_eq!(budget.snapshot().0, 0);
    }

    #[tokio::test]
    async fn file_pool_bulk_cannot_occupy_the_reserved_small_file_lane() {
        use futures_util::FutureExt;
        let pool = BusinessChannelPool::new(None, 1);
        let (first, a) = pool.acquire(&[0, 1, 2]).await.unwrap();
        let (_, b) = pool.acquire(&[0, 1, 2]).await.unwrap();
        let (_, c) = pool.acquire(&[0, 1, 2]).await.unwrap();
        assert!(pool.acquire(&[0, 1, 2]).now_or_never().is_none());
        let (reserved, small) = pool.acquire(&[3, 0, 1, 2]).await.unwrap();
        assert_eq!(reserved, 3);
        drop(a);
        assert_eq!(pool.acquire(&[0, 1, 2]).await.unwrap().0, first);
        drop((b, c, small));
    }

    #[tokio::test]
    async fn channel_pool_close_wakes_budget_waiters() {
        let pool = Arc::new(BusinessChannelPool::new(None, 1));
        let (_, held) = pool.acquire(&[0]).await.unwrap();
        let waiting = pool.clone();
        let blocked = tokio::spawn(async move { waiting.acquire(&[0]).await });
        pool.close();
        assert!(blocked.await.unwrap().is_err());
        drop(held);
    }
}
