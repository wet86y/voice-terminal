// Included only by the existing SSH test module. No product or debug entry is added.
mod latency_simulation {
    use super::*;
    use std::sync::atomic::{AtomicU64, AtomicUsize};
    use tokio::{io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt}, net::{TcpListener, TcpStream}};

    #[derive(Clone, Copy, serde::Serialize)]
    struct Profile { name: &'static str, bytes_per_second: u64, rtt_ms: u64 }

    #[link(name = "winmm")]
    unsafe extern "system" { fn timeBeginPeriod(period: u32) -> u32; fn timeEndPeriod(period: u32) -> u32; }
    struct SimulationTimer;
    impl SimulationTimer {
        fn start() -> Self { assert_eq!(unsafe { timeBeginPeriod(1) }, 0); Self }
    }
    impl Drop for SimulationTimer { fn drop(&mut self) { unsafe { timeEndPeriod(1); } } }

    struct Link {
        profile: Profile,
        next: [Mutex<tokio::time::Instant>; 2],
        bytes: [AtomicU64; 2],
    }
    impl Link {
        fn reserve(&self, direction: usize, count: usize) -> tokio::time::Instant {
            let now = tokio::time::Instant::now();
            self.bytes[direction].fetch_add(count as u64, Ordering::Relaxed);
            let mut next = self.next[direction].lock().unwrap();
            let transmission = if self.profile.bytes_per_second == 0 { Duration::ZERO }
                else { Duration::from_secs_f64(count as f64 / self.profile.bytes_per_second as f64) };
            *next = (*next).max(now) + transmission;
            *next + Duration::from_micros(self.profile.rtt_ms * 500)
        }
    }

    async fn shaped_pipe<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
        mut input: R, mut output: W, link: Arc<Link>, direction: usize,
    ) -> std::io::Result<()> {
        // Queueing is bounded; delay is pipelined once per direction, not an ACK per chunk.
        let (send, mut receive) = tokio::sync::mpsc::channel::<(tokio::time::Instant, Vec<u8>)>(8);
        let reading = async move {
            loop {
                let mut bytes = vec![0; 64 * 1024];
                let count = input.read(&mut bytes).await?;
                if count == 0 { break; }
                bytes.truncate(count);
                let ready = link.reserve(direction, count);
                if send.send((ready, bytes)).await.is_err() { break; }
            }
            Ok::<_, std::io::Error>(())
        };
        let writing = async move {
            while let Some((ready, bytes)) = receive.recv().await {
                if ready > tokio::time::Instant::now() { tokio::time::sleep_until(ready).await; }
                output.write_all(&bytes).await?;
            }
            output.shutdown().await
        };
        tokio::try_join!(reading, writing)?;
        Ok(())
    }

    struct Proxy { address: std::net::SocketAddr, task: tokio::task::JoinHandle<()>, link: Arc<Link> }
    impl Drop for Proxy { fn drop(&mut self) { self.task.abort(); } }
    impl Proxy {
        async fn start(target: std::net::SocketAddr, profile: Profile) -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let link = Arc::new(Link { profile, next: std::array::from_fn(|_| Mutex::new(tokio::time::Instant::now())),
                bytes: std::array::from_fn(|_| AtomicU64::new(0)) });
            let shared = link.clone();
            let task = tokio::spawn(async move {
                let mut connections = tokio::task::JoinSet::new();
                loop {
                    tokio::select! {
                        connection = listener.accept() => {
                            let Ok((socket, _)) = connection else { break; };
                            let link = shared.clone();
                            connections.spawn(async move {
                                let target = TcpStream::connect(target).await?;
                                socket.set_nodelay(true)?; target.set_nodelay(true)?;
                                let (incoming, outgoing) = socket.into_split();
                                let (reply, request) = target.into_split();
                                tokio::try_join!(shaped_pipe(incoming, request, link.clone(), 0),
                                                shaped_pipe(reply, outgoing, link, 1))?;
                                Ok::<_, std::io::Error>(())
                            });
                        }
                        _ = connections.join_next(), if !connections.is_empty() => {}
                    }
                }
            });
            Self { address, task, link }
        }
    }

    async fn calibrate(profile: Profile) -> serde_json::Value {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let echo = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            socket.set_nodelay(true).unwrap();
            let (mut read, mut write) = socket.split();
            tokio::io::copy(&mut read, &mut write).await.unwrap();
        });
        let proxy = Proxy::start(address, profile).await;
        let mut socket = TcpStream::connect(proxy.address).await.unwrap();
        socket.set_nodelay(true).unwrap();
        let mut rtt = Vec::new();
        for _ in 0..20 {
            let started = std::time::Instant::now();
            socket.write_all(b"latency!").await.unwrap();
            let mut reply = [0u8; 8]; socket.read_exact(&mut reply).await.unwrap();
            assert_eq!(&reply, b"latency!");
            rtt.push(started.elapsed().as_secs_f64() * 1000.0);
        }
        let data = vec![b'c'; 16 * 1024 * 1024];
        let mut received = vec![0u8; data.len()];
        let started = std::time::Instant::now();
        let (mut read, mut write) = socket.split();
        tokio::try_join!(write.write_all(&data), read.read_exact(&mut received)).unwrap();
        let bytes_per_second = data.len() as f64 / started.elapsed().as_secs_f64();
        assert_eq!(data, received);
        let mut ordered = rtt.clone(); ordered.sort_by(f64::total_cmp);
        let median = ordered[ordered.len()/2];
        drop(socket); drop(proxy);
        tokio::time::timeout(Duration::from_secs(5), echo).await.unwrap().unwrap();
        serde_json::json!({"rtt_samples_ms":rtt,"median_rtt_ms":median,
            "achieved_bytes_per_second":bytes_per_second,
            "rtt_error_ms":median-profile.rtt_ms as f64,
            "rate_ratio": if profile.bytes_per_second==0 {1.0} else {bytes_per_second/profile.bytes_per_second as f64}})
    }

    struct ActiveBulk(Arc<AtomicUsize>);
    impl Drop for ActiveBulk { fn drop(&mut self) { self.0.fetch_sub(1, Ordering::AcqRel); } }

    struct SimClient {
        manager: Arc<SshDeviceManager>,
        lease: RemoteDeviceSessionLease,
        runtime: Arc<crate::native_screen::ScreenCaptureRuntime>,
        active_bulk: Arc<AtomicUsize>,
        stop: Arc<AtomicBool>,
        work: tokio::task::JoinHandle<Result<(), String>>,
    }
    impl SimClient {
        async fn start(target: SshDeviceTarget, product_key: &str, pixels: Arc<Vec<u8>>, data_root: PathBuf) -> Self {
            let login = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
            let login = login.to_openssh(LineEnding::LF).unwrap();
            let connection = SshDeviceConnection::connect(target.clone(), login.as_str(), Duration::from_secs(20)).await.unwrap();
            let manager = Arc::new(SshDeviceManager::default());
            *manager.connection.lock().await = Some(Arc::new(ConnectedDeviceSession {
                connection, management: tokio::sync::Mutex::new(None), control: tokio::sync::Mutex::new(None),
                files: tokio::sync::Mutex::new(None), device_id: "test-device".into(),
                identity_credential_ref: "simulation-key".into(), transport_credential_ref: "simulation-login".into(),
                target, signing_key_for_test: Some(Zeroizing::new(product_key.to_owned())),
                transport_key_for_test: Some(Zeroizing::new(login.to_string())),
            }));
            let lease = manager.open_remote_device_session_with_capabilities(
                vec!["desktop_control".into(), "file_transfer".into(), "screen_capture".into()], Duration::from_secs(20)).await.unwrap();
            *manager.active_lease.lock().await = Some(lease.clone());
            let runtime = Arc::new(crate::native_screen::ScreenCaptureRuntime::default());
            let active_bulk = Arc::new(AtomicUsize::new(0));
            let stop = Arc::new(AtomicBool::new(false));
            let execute = {
                let manager = manager.clone(); let runtime = runtime.clone(); let active_bulk = active_bulk.clone();
                tokio::sync::Mutex::new(move |task: RemoteDeviceTask| {
                    let manager = manager.clone(); let runtime = runtime.clone(); let pixels = pixels.clone();
                    let active_bulk = active_bulk.clone();
                    async move {
                        let started = std::time::Instant::now();
                        let busy = active_bulk.load(Ordering::Acquire);
                        let transfer = task.arguments["transfer_id"].as_str().ok_or("模拟任务缺少票据")?;
                        if task.operation == "file.sftp.download" {
                            return manager.execute_file_download_task(&task,
                                Path::new(task.arguments["local_path"].as_str().ok_or("下载目标缺失")?), transfer,
                                task.arguments["parent_request_id"].as_str().unwrap(), task.arguments["sha256"].as_str().unwrap(),
                                task.arguments["maximum_bytes"].as_u64().unwrap(), Duration::from_secs(30)).await;
                        }
                        let (receipt, capture, encode_ms) = if task.operation == "screen.capture_file" {
                            let (bytes, capture) = tokio::task::spawn_blocking(move ||
                                crate::native_screen::encode_simulated_screen(&runtime, &pixels)).await.map_err(|e| e.to_string())??;
                            let encode_ms = started.elapsed().as_secs_f64() * 1000.0;
                            return RemoteDeviceTaskResult::with_material(bytes, serde_json::json!({
                                "transfer_id":transfer,"capture":capture,
                                "simulation_stages_ms":{"encode":encode_ms,"bulk_active":busy}
                            }));
                        } else if task.operation == "file.sftp.upload" && task.arguments["simulation_bytes"].is_u64() {
                            let bytes = vec![b's'; task.arguments["simulation_bytes"].as_u64().unwrap() as usize];
                            return RemoteDeviceTaskResult::with_material(bytes, serde_json::json!({"transfer_id":transfer}));
                        } else if task.operation == "file.sftp.upload" {
                            active_bulk.fetch_add(1, Ordering::AcqRel);
                            let _active = ActiveBulk(active_bulk);
                            let path = PathBuf::from(task.arguments["path"].as_str().ok_or("模拟文件路径缺失")?);
                            let receipt = manager.device_file_upload(&path, transfer, &task.task_id,
                                task.connection_generation, task.executor_generation, 16 * 1024 * 1024, Duration::from_secs(90)).await?;
                            (receipt, serde_json::Value::Null, 0.0)
                        } else { return Err("模拟执行器拒绝其他操作".to_owned()); };
                        Ok(RemoteDeviceTaskResult { material: None, succeeded: true, result: serde_json::json!({
                            "transfer_id":transfer,"path":receipt.path,"bytes":receipt.bytes,"sha256":receipt.sha256,
                            "capture":capture,"simulation_stages_ms":{"encode":encode_ms,
                                "upload":started.elapsed().as_secs_f64()*1000.0-encode_ms,"bulk_active":busy}
                        }) })
                    }
                })
            };
            let running = manager.clone(); let bound = lease.clone(); let stopped = stop.clone();
            let work = tokio::spawn(async move {
                let journal = crate::device_receipts::DeviceTaskReceiptJournal::new(data_root);
                // The same production loop and durable receipts; cold reference deliberately omits startup preparation.
                running.run_remote_device_tasks(&bound, &stopped, Some(&journal), &execute).await
            });
            Self { manager, lease, runtime, active_bulk, stop, work }
        }
        async fn warm(&self) -> f64 {
            let started = std::time::Instant::now();
            let session = self.manager.current_session().await.unwrap();
            let graphics = self.runtime.clone();
            let ((), encoded, response) = tokio::join!(self.manager.warm_business_channels(&session, &self.lease),
                tokio::task::spawn_blocking(move || graphics.prepare()),
                call_python_gateway_test_route("POST", "/__test__/latency/codecs"));
            encoded.unwrap().unwrap(); assert_eq!(response.status, 200);
            let files = session.files.lock().await.as_ref().unwrap().2.clone();
            let control = session.control.lock().await.as_ref().unwrap().clone();
            for pool in [files, control] { for lane in &pool.lanes { assert!(!lane.lock().await.as_ref().unwrap().is_closed()); } }
            started.elapsed().as_secs_f64() * 1000.0
        }
        async fn close(self) -> serde_json::Value {
            self.stop.store(true, Ordering::Release);
            tokio::time::timeout(Duration::from_secs(15), self.work).await.unwrap().unwrap().unwrap();
            self.manager.close_remote_device_session(&self.lease, Duration::from_secs(10)).await.unwrap();
            self.manager.disconnect().await.unwrap();
            serde_json::to_value(self.manager.material_timings.lock().unwrap().clone()).unwrap()
        }
    }

    fn sample(response: GatewayResponse) -> serde_json::Value {
        assert_eq!(response.status, 200, "{response:?}");
        response.body
    }
    fn summary(rows: &[serde_json::Value]) -> serde_json::Value {
        let mut times: Vec<_> = rows.iter().map(|row| row["elapsed_ms"].as_f64().unwrap()).collect();
        times.sort_by(f64::total_cmp);
        serde_json::json!({"samples":times.len(),"median_ms":times[times.len()/2],
            "p95_ms":times[(times.len()*95).div_ceil(100)-1],"maximum_ms":times[times.len()-1],
            "within_400":times.iter().filter(|&&ms|ms<=400.0).count()})
    }

    #[tokio::test(flavor="multi_thread", worker_threads=4)]
    #[ignore = "显式用 -Release -Ignored 测量共享带宽下的截图与小材料；不作为普通单元测试计时门禁"]
    async fn small_transfer_latency_simulation() {
        let _guard = PYTHON_GATEWAY_TEST_LOCK.lock().await;
        let _timer = SimulationTimer::start();
        assert!(cfg!(not(debug_assertions)), "性能模拟须使用正式优化模式");
        let repository = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../..").canonicalize().unwrap();
        let report = repository.join(".local/cache/reports/material-delivery-20261130");
        fs::create_dir_all(&report).unwrap();
        let work_root = repository.join(".local/tmp").join(format!("latency-{}", crate::workspace::new_id()));
        fs::create_dir(&work_root).unwrap();
        for port in [DEFAULT_GATEWAY_PORT, 18766] { drop(TcpListener::bind(("127.0.0.1", port)).await.expect("测试端口须空闲")); }
        let product_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let key_text = product_key.to_openssh(LineEnding::LF).unwrap();
        let mut python = start_python_gateway_test_server_with_diagnostics(&product_key.public_key().to_openssh().unwrap(),
            Some(&report.join("python.log"))).await;
        let host_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();
        let pin = host_key.public_key().fingerprint(HashAlg::Sha256).to_string();
        let server_config = Arc::new(russh::server::Config { keys:vec![host_key], nodelay:true,
            inactivity_timeout:Some(Duration::from_secs(120)), auth_rejection_time:Duration::ZERO,
            auth_rejection_time_initial:Some(Duration::ZERO), ..Default::default() });
        let (started, ready) = tokio::sync::oneshot::channel();
        let ssh = tokio::spawn(async move {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let mut server = LoopbackForwardSshServer {gateway:([127,0,0,1], DEFAULT_GATEWAY_PORT).into()};
            let running = russh::server::Server::run_on_socket(&mut server, server_config, &listener);
            let _ = started.send((address, running.handle()));
            running.await
        });
        let (address, shutdown) = ready.await.unwrap();
        sample(call_python_gateway_test_route("POST", "/__test__/latency/prepare").await);
        let mut seed = 20261130u32;
        let pixels = Arc::new((0..2560*1440*4).map(|_| {seed^=seed<<13;seed^=seed>>17;seed^=seed<<5;seed as u8}).collect::<Vec<_>>());
        let mut results = Vec::new();
        for profile in [
            Profile{name:"loopback",bytes_per_second:0,rtt_ms:0},
            Profile{name:"300mbps-rtt4",bytes_per_second:37_500_000,rtt_ms:4},
            Profile{name:"300mbps-rtt12",bytes_per_second:37_500_000,rtt_ms:12},
            Profile{name:"1000mbps-rtt4",bytes_per_second:125_000_000,rtt_ms:4},
        ] {
            let calibration = calibrate(profile).await;
            fs::write(report.join(format!("calibration-{}.json",profile.name)),
                serde_json::to_vec_pretty(&calibration).unwrap()).unwrap();
            assert!(calibration["rtt_error_ms"].as_f64().unwrap().abs() < 5.0,
                "注入 RTT 未校准：{calibration}");
            assert!(calibration["rate_ratio"].as_f64().unwrap() > 0.8,
                "注入带宽未校准：{calibration}");
            let proxy = Proxy::start(address, profile).await;
            let target = SshDeviceTarget{address:"127.0.0.1".into(),port:proxy.address.port(),username:"simulation".into(),
                host_key_sha256:pin.clone(),gateway_port:DEFAULT_GATEWAY_PORT};
            let cold = SimClient::start(target.clone(), key_text.as_str(), pixels.clone(), work_root.join(format!("{}-cold",profile.name))).await;
            let cold_sample = sample(call_python_gateway_test_route("POST", &format!("/__test__/latency/capture/{}-cold",profile.name)).await);
            let cold_timings = cold.close().await;
            let client = SimClient::start(target.clone(), key_text.as_str(), pixels.clone(), work_root.join(format!("{}-warm",profile.name))).await;
            let preparation_ms = client.warm().await;
            let mut idle = Vec::new();
            for i in 0..20 { idle.push(sample(call_python_gateway_test_route("POST", &format!("/__test__/latency/capture/{}-idle-{i}",profile.name)).await)); }
            sample(call_python_gateway_test_route("POST", &format!("/__test__/latency/bulk/{}",profile.name)).await);
            let deadline = tokio::time::Instant::now()+Duration::from_secs(10);
            while client.active_bulk.load(Ordering::Acquire)<3 {
                assert!(tokio::time::Instant::now()<deadline,"三份普通文件须实际开始");
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            let mut busy = Vec::new(); let mut small = Vec::new(); let mut control_ms = Vec::new();
            for i in 0..8 {
                busy.push(sample(call_python_gateway_test_route("POST", &format!("/__test__/latency/capture/{}-busy-{i}",profile.name)).await));
                let started = std::time::Instant::now();
                assert_eq!(client.manager.post_json("/v1/status", &serde_json::json!({"protocol_version":1}),Duration::from_secs(10)).await.unwrap().status,200);
                control_ms.push(started.elapsed().as_secs_f64()*1000.0);
            }
            for size in [65536,262144] {for i in 0..3 {
                small.push(sample(call_python_gateway_test_route("POST",&format!("/__test__/latency/small/{}-{size}-{i}?size={size}",profile.name)).await));
            }}
            let mut downloads = Vec::new();
            for size in [65536,262144,10*1024*1024] {
                downloads.push(sample(call_python_gateway_test_route("POST",
                    &format!("/__test__/latency/download/{}-download-{size}?size={size}",profile.name)).await));
            }
            let bulk = sample(call_python_gateway_test_route("POST", "/__test__/latency/bulk-stop").await);
            assert!(bulk["completed"].as_u64().unwrap()>=3);
            assert!(busy.iter().all(|r|r["client"]["bulk_active"].as_u64().unwrap()>0));
            let unique:std::collections::HashSet<_> = idle.iter().chain(&busy).map(|r|r["capture_id"].as_str().unwrap()).collect();
            assert_eq!(unique.len(),28,"每次测量必须产生新的实际图像包");
            let session = client.manager.current_session().await.unwrap();
            let budget = session.files.lock().await.as_ref().unwrap().2.sending.snapshot();
            assert_eq!(budget.0,0); assert_eq!(budget.2,[0;3]);
            let completion_timings = client.close().await;
            let reconnect = SimClient::start(target, key_text.as_str(), pixels.clone(), work_root.join(format!("{}-reconnect",profile.name))).await;
            let reconnect_preparation_ms = reconnect.warm().await;
            let reconnect_first = sample(call_python_gateway_test_route("POST", &format!("/__test__/latency/capture/{}-reconnect",profile.name)).await);
            let reconnect_timings = reconnect.close().await;
            results.push(serde_json::json!({"profile":profile,"calibration":calibration,"preparation_ms":preparation_ms,"cold":cold_sample,
                "idle_summary":summary(&idle),"busy_summary":summary(&busy),"idle":idle,"busy":busy,
                "reconnect_preparation_ms":reconnect_preparation_ms,"reconnect_first":reconnect_first,"file_budget":budget,
                "client_completion_timings_ms":completion_timings,"cold_completion_timings_ms":cold_timings,
                "reconnect_completion_timings_ms":reconnect_timings,
                "small_materials":small,"control_ms_under_load":control_ms,"bulk":bulk,
                "downloads":downloads,
                "encrypted_link_bytes":[proxy.link.bytes[0].load(Ordering::Relaxed),proxy.link.bytes[1].load(Ordering::Relaxed)]}));
            fs::write(report.join("results.json"),serde_json::to_vec_pretty(&results).unwrap()).unwrap();
        }
        sample(call_python_gateway_test_route("POST", "/__test__/shutdown").await);
        for _ in 0..100 {if python.0.try_wait().unwrap().is_some(){break;}tokio::time::sleep(Duration::from_millis(50)).await;}
        assert!(python.0.try_wait().unwrap().is_some());
        shutdown.shutdown("simulation complete".into()); ssh.await.unwrap().unwrap();
        // Only the unique owned test directory; no junctions or user data are present.
        assert!(work_root.starts_with(repository.join(".local/tmp")));
        fs::remove_dir_all(&work_root).unwrap();
    }
}
