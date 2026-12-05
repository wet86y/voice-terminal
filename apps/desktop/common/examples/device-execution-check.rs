//! 无界面双机验收。只调用正式设备连接、文件通道与执行分发，不承载模型或另一套业务实现。
#![cfg_attr(windows, windows_subsystem = "windows")]
use russh::{
    keys::{Algorithm, HashAlg, PrivateKey},
    server::{self, Server},
};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Duration,
};
use voice_desktop_common::{
    device_execution::{execute_remote_task, DeviceExecutionManager},
    execution_workspace,
    ssh_device::{SshDeviceManager, SshDeviceTarget},
};

#[derive(Clone)]
struct Tunnel {
    gateway: std::net::SocketAddr,
    identity: String,
    channels: Arc<tokio::sync::Mutex<HashMap<russh::ChannelId, russh::Channel<server::Msg>>>>,
}
impl Server for Tunnel {
    type Handler = Self;
    fn new_client(&mut self, _: Option<std::net::SocketAddr>) -> Self {
        Self {
            channels: Default::default(),
            ..self.clone()
        }
    }
}
impl server::Handler for Tunnel {
    type Error = russh::Error;
    async fn auth_publickey(
        &mut self,
        _: &str,
        key: server::VerifiedPublicKey<'_>,
    ) -> Result<server::Auth, Self::Error> {
        Ok(
            if key.public_key.fingerprint(HashAlg::Sha256).to_string() == self.identity {
                server::Auth::Accept
            } else {
                server::Auth::Reject {
                    proceed_with_methods: None,
                    partial_success: false,
                }
            },
        )
    }
    async fn channel_open_session(
        &mut self,
        channel: russh::Channel<server::Msg>,
        reply: server::ChannelOpenHandle,
        _: &mut server::Session,
    ) -> Result<(), Self::Error> {
        self.channels.lock().await.insert(channel.id(), channel);
        reply.accept().await;
        Ok(())
    }
    async fn exec_request(
        &mut self,
        id: russh::ChannelId,
        command: &[u8],
        session: &mut server::Session,
    ) -> Result<(), Self::Error> {
        if ![
            b"voice-terminal-v1-control".as_slice(),
            b"voice-terminal-v1-file".as_slice(),
        ]
        .contains(&command)
        {
            self.channels.lock().await.remove(&id);
            let _ = session.channel_failure(id);
            return Ok(());
        }
        let channel = self.channels.lock().await.remove(&id).unwrap();
        let mut destination = tokio::net::TcpStream::connect(self.gateway).await?;
        let _ = session.channel_success(id);
        tokio::spawn(async move {
            let mut source = channel.into_stream();
            let _ = tokio::io::copy_bidirectional(&mut source, &mut destination).await;
        });
        Ok(())
    }
}

fn write(path: &Path, value: &Value) -> Result<(), String> {
    fs::write(path, serde_json::to_vec(value).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())
}
#[cfg(windows)]
fn counters() -> Option<(u64, u64, u64)> {
    #[repr(C)]
    #[derive(Default)]
    struct Time {
        low: u32,
        high: u32,
    }
    #[repr(C)]
    #[derive(Default)]
    struct Io {
        read_ops: u64,
        write_ops: u64,
        other_ops: u64,
        read_bytes: u64,
        write_bytes: u64,
        other_bytes: u64,
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentProcess() -> isize;
        fn GetProcessTimes(
            process: isize,
            created: *mut Time,
            exited: *mut Time,
            kernel: *mut Time,
            user: *mut Time,
        ) -> i32;
        fn GetProcessIoCounters(process: isize, io: *mut Io) -> i32;
    }
    let (mut created, mut exited, mut kernel, mut user, mut io) = (
        Time::default(),
        Time::default(),
        Time::default(),
        Time::default(),
        Io::default(),
    );
    unsafe {
        let process = GetCurrentProcess();
        if GetProcessTimes(process, &mut created, &mut exited, &mut kernel, &mut user) == 0
            || GetProcessIoCounters(process, &mut io) == 0
        {
            return None;
        }
    }
    Some((
        ((kernel.high as u64) << 32 | kernel.low as u64)
            + ((user.high as u64) << 32 | user.low as u64),
        io.read_bytes,
        io.write_bytes,
    ))
}
#[cfg(not(windows))]
fn counters() -> Option<(u64, u64, u64)> {
    None
}
fn main() {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    // 调试版长期设备 future 的栈大于 Windows 主线程默认值；辅助现场进程采用有界专用栈。
    let arguments = args.clone();
    let result = std::thread::Builder::new()
        .name("execution-acceptance".into())
        .stack_size(16 * 1024 * 1024)
        .spawn(move || {
            tokio::runtime::Builder::new_multi_thread()
                .worker_threads(2)
                .thread_stack_size(8 * 1024 * 1024)
                .enable_all()
                .build()
                .map_err(|e| e.to_string())
                .and_then(|runtime| runtime.block_on(run(&arguments)))
        })
        .map_err(|e| e.to_string())
        .and_then(|thread| thread.join().map_err(|_| "验收运行线程异常。".to_string()))
        .and_then(|result| result);
    if let Err(error) = result {
        if let Some(root) = args.get(1) {
            let _ = write(
                &PathBuf::from(root).join("execution-error.json"),
                &json!({"error":error}),
            );
        }
        std::process::exit(1);
    }
}
async fn run(args: &[String]) -> Result<(), String> {
    let mode = args.first().ok_or("缺少验收模式。")?;
    let root = PathBuf::from(args.get(1).ok_or("缺少独占验收目录。")?);
    fs::create_dir_all(&root).map_err(|e| e.to_string())?;
    if mode == "tunnel" {
        let gateway = format!("127.0.0.1:{}", args.get(2).ok_or("缺少网关端口。")?)
            .parse()
            .map_err(|_| "网关端口无效。")?;
        let client =
            PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).map_err(|e| e.to_string())?;
        let host =
            PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).map_err(|e| e.to_string())?;
        let host_fingerprint = host.public_key().fingerprint(HashAlg::Sha256).to_string();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .map_err(|e| e.to_string())?;
        let port = listener.local_addr().map_err(|e| e.to_string())?.port();
        write(
            &root.join("client.json"),
            &json!({"device_id":"execution-check-device", "fingerprint":host_fingerprint,
            "private_key":client.to_openssh(russh::keys::ssh_key::LineEnding::LF).map_err(|e| e.to_string())?.to_string()}),
        )?;
        write(
            &root.join("server-ready.json"),
            &json!({"port":port,"public_key":client.public_key().to_openssh().map_err(|e| e.to_string())?, "pid":std::process::id()}),
        )?;
        let mut server = Tunnel {
            gateway,
            identity: client.public_key().fingerprint(HashAlg::Sha256).to_string(),
            channels: Default::default(),
        };
        let config = Arc::new(server::Config {
            keys: vec![host],
            auth_rejection_time: Duration::ZERO,
            auth_rejection_time_initial: Some(Duration::ZERO),
            ..Default::default()
        });
        tokio::time::timeout(
            Duration::from_secs(900),
            server.run_on_socket(config, &listener),
        )
        .await
        .map_err(|_| "验收 SSH 隧道已到期。")?
        .map_err(|e| e.to_string())?;
    } else if mode == "relay" {
        // 验收主机只允许 SSH 正向转发时，将两条回环连接配对；不修改主机 SSH 或防火墙策略。
        let clients = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .map_err(|e| e.to_string())?;
        let servers = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .map_err(|e| e.to_string())?;
        write(
            &root.join("relay-ready.json"),
            &json!({"pid":std::process::id(), "client_port":clients.local_addr().map_err(|e|e.to_string())?.port(),
            "server_port":servers.local_addr().map_err(|e|e.to_string())?.port()}),
        )?;
        let (tx, mut rx) = tokio::sync::mpsc::channel::<tokio::net::TcpStream>(16);
        tokio::spawn(async move {
            while let Ok((stream, _)) = clients.accept().await {
                if tx.send(stream).await.is_err() {
                    break;
                }
            }
        });
        let relay = async move {
            while let Ok((mut server, _)) = servers.accept().await {
                let Some(mut client) = rx.recv().await else {
                    break;
                };
                tokio::spawn(async move {
                    use tokio::io::AsyncWriteExt;
                    if server.write_all(&[1]).await.is_ok() {
                        let _ = tokio::io::copy_bidirectional(&mut server, &mut client).await;
                    }
                });
            }
        };
        let _ = tokio::time::timeout(Duration::from_secs(900), relay).await;
    } else if mode == "client" {
        let config: Value = serde_json::from_slice(
            &fs::read(args.get(2).ok_or("缺少测试连接配置。")?).map_err(|e| e.to_string())?,
        )
        .map_err(|e| e.to_string())?;
        let port = args
            .get(3)
            .ok_or("缺少反向隧道端口。")?
            .parse()
            .map_err(|_| "反向隧道端口无效。")?;
        let key = config["private_key"].as_str().ok_or("缺少临时验收密钥。")?;
        let device_id = config["device_id"].as_str().ok_or("缺少测试设备编号。")?;
        execution_workspace::ensure(&root, "execution-check-installation")?;
        let workspaces = execution_workspace::snapshot(&root, "execution-check-installation")?;
        let client = Arc::new(SshDeviceManager::default());
        client
            .connect_with_test_credentials(
                device_id,
                SshDeviceTarget {
                    address: "127.0.0.1".into(),
                    port,
                    username: "execution-check".into(),
                    host_key_sha256: config["fingerprint"]
                        .as_str()
                        .ok_or("缺少验收主机指纹。")?
                        .into(),
                    gateway_port: 18765,
                },
                key,
                key,
                Duration::from_secs(15),
            )
            .await?;
        let capabilities = vec!["execution_v1".into(), "file_transfer".into()];
        let lease = client
            .open_remote_device_session_with_workspaces(
                capabilities,
                workspaces.clone(),
                Duration::from_secs(10),
            )
            .await?;
        let executor = DeviceExecutionManager::default();
        executor.register(
            workspaces.clone(),
            lease.connection_generation,
            lease.executor_generation,
        )?;
        write(
            &root.join("client-ready.json"),
            &json!({"pid":std::process::id(),"device_id":device_id,"workspaces":workspaces,
            "connection_generation":lease.connection_generation,"executor_generation":lease.executor_generation}),
        )?;
        let stop = Arc::new(AtomicBool::new(false));
        let deadline = stop.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(600)).await;
            deadline.store(true, Ordering::Release);
        });
        let task_client = client.clone();
        let task_executor = executor.clone();
        let metrics = root.join("execution-metrics.jsonl");
        let result = client.run_remote_device_task_channel_for_lease(lease, stop, move |task| {
            let client = task_client.clone(); let executor = task_executor.clone(); let metrics=metrics.clone(); async move {
                let tool=task.arguments["tool"].as_str().unwrap_or(&task.operation).to_owned();
                let start=std::time::Instant::now(); let before=counters();
                let result=execute_remote_task(executor, client, task).await;
                let measured=before.zip(counters()).map(|(a,b)|json!({"cpu_ms":b.0.saturating_sub(a.0) as f64/10000.0,"read_bytes":b.1.saturating_sub(a.1),"write_bytes":b.2.saturating_sub(a.2)}));
                if let Ok(mut file)=fs::OpenOptions::new().create(true).append(true).open(metrics) {use std::io::Write;
                    let _=writeln!(file,"{}",json!({"tool":tool,"elapsed_ms":start.elapsed().as_secs_f64()*1000.0,"client_process_delta":measured}));
                }
                result
            }
        }).await;
        executor.shutdown();
        let _ = client.disconnect().await;
        write(
            &root.join("client-stopped.json"),
            &json!({"result":result.as_ref().err()}),
        )?;
        result?;
    } else {
        return Err("只支持 tunnel 或 client 验收模式。".into());
    }
    Ok(())
}
