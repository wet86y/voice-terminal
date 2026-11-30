use super::*;
use std::{fs, path::PathBuf};
use sha2::{Digest, Sha256};

fn core() -> ObservationCore {
    ObservationCore::new("fixture", 64, 36, BUFFER_BYTES).unwrap()
}
fn frame(n: u64, pixels: Vec<u8>) -> Frame {
    Frame {
        rgb: pixels,
        t: n as f64 / 12.,
        captured_at: 1700000000. + n as f64 / 12.,
        device_time_us: (n as f64 * 1e6 / 12.).round() as u64,
        monitor_bounds: json!([-1920, 0, 0, 1080]),
    }
}
fn feed(core: &mut ObservationCore, start: u64, count: u64) -> Vec<Value> {
    let mut rows = Vec::new();
    for n in start..start + count {
        core.push(frame(
            n,
            vec![if n / 24 % 2 == 1 { 220 } else { 30 }; 64 * 36 * 3],
        ))
        .unwrap();
        rows.extend(core.drain_ready().into_iter().map(|p| p.header));
    }
    rows
}

#[test]
fn consumer_frequency_does_not_change_selection_and_collage_pixels() {
    let mut a = core();
    let mut b = core();
    let left = feed(&mut a, 0, 110);
    let mut right = Vec::new();
    for n in 0..110 {
        for row in feed(&mut b, n, 1) {
            let id = format!("r{}", row["sequence"]);
            b.freeze(&id, None).unwrap();
            assert!(b.acknowledge(&id));
            right.push(row);
        }
    }
    let simplify = |rows: Vec<Value>| {
        rows.into_iter()
            .map(|r| json!([r["sequence"], r["captured_at"], r["major"]]))
            .collect::<Vec<_>>()
    };
    assert_eq!(simplify(left), simplify(right));
    let frozen = a.freeze("batch", None).unwrap();
    assert!(frozen.assets.len() >= 2);
    let pixels = image::decode(&frozen.assets[0].data, 64, 36).unwrap();
    let sample = |x: usize, y: usize| pixels[(y * 64 + x) * 3];
    assert_eq!(
        [sample(8, 4), sample(40, 4), sample(8, 22), sample(40, 22)],
        [30, 220, 30, 220]
    );
    assert!(frozen
        .assets
        .iter()
        .all(|a| a.metadata["frames"].as_array().unwrap().len() <= 4));
    assert!(a.restore("batch"));
    assert_eq!(a.status()["pending"], 5);
}

#[test]
fn freeze_is_idempotent_with_new_frames_and_acknowledged_id_cannot_claim_again() {
    let mut c = core();
    feed(&mut c, 0, 30);
    let first = c.freeze("one", Some(1)).unwrap().assets[0].metadata.clone();
    let original_data = c.freeze("one", Some(1)).unwrap().assets[0].data.clone();
    feed(&mut c, 30, 50);
    let retry = c.freeze("one", Some(3)).unwrap();
    assert_eq!(first, retry.assets[0].metadata);
    assert!(Arc::ptr_eq(&original_data, &retry.assets[0].data));
    assert!(c.acknowledge("one"));
    assert!(!c.acknowledge("one"));
    assert!(c.freeze("one", None).is_err());
    let rest = c.freeze("two", None).unwrap();
    let sequences = rest
        .assets
        .iter()
        .flat_map(|a| a.metadata["frames"].as_array().unwrap())
        .map(|f| f["sequence"].as_u64().unwrap())
        .collect::<Vec<_>>();
    assert_eq!(sequences, [2, 3, 4]);
    assert!(c.acknowledge("two"));
    assert_eq!(c.status()["bytes"], 0);
}

#[test]
fn restore_orders_batches_without_losing_later_frames_and_accounts_shared_images() {
    let mut c = core();
    feed(&mut c, 0, 110);
    let before = c.status()["bytes"].as_u64().unwrap();
    c.freeze("first", Some(2)).unwrap();
    c.freeze("later", Some(4)).unwrap();
    assert!(c.status()["bytes"].as_u64().unwrap() > before);
    c.restore("later");
    c.restore("first");
    assert_eq!(c.status()["bytes"], before);
    let all = c.freeze("all", None).unwrap();
    let sequences = all
        .assets
        .iter()
        .flat_map(|a| a.metadata["frames"].as_array().unwrap())
        .map(|f| f["sequence"].as_u64().unwrap())
        .collect::<Vec<_>>();
    assert_eq!(sequences, [1, 2, 3, 4, 5]);
    for a in &all.assets {
        assert_eq!(
            a.metadata["sha256"],
            format!("{:x}", Sha256::digest(&a.data))
        );
    }
    c.acknowledge("all");
    assert_eq!(c.status()["bytes"], 0);
}

#[test]
fn pause_and_monitor_segments_do_not_mix_and_closed_cycle_rejects_retry() {
    let mut c = core();
    feed(&mut c, 0, 3);
    c.pause();
    assert!(c.status()["state"] == "paused");
    c.resume().unwrap();
    feed(&mut c, 0, 3);
    let images = &c.freeze("two-segments", None).unwrap().assets;
    assert_eq!(images.len(), 2);
    assert_ne!(
        images[0].metadata["segment_id"],
        images[1].metadata["segment_id"]
    );
    c.close();
    assert!(c.freeze("two-segments", None).is_err());
    assert!(!c.restore("two-segments"));
}

#[test]
fn freeze_does_not_force_future_candidates_and_offline_finish_keeps_last_cut() {
    let mut detector = detector::Detector::new(64, 36);
    let mut selected = Vec::new();
    for n in 0..=120 {
        selected
            .extend(detector.push(frame(n, vec![if n == 120 { 220 } else { 30 }; 64 * 36 * 3])));
    }
    assert_eq!(selected.len(), 1);
    assert_eq!(selected[0].via, "start");
    let last = detector.finish();
    assert_eq!(last.len(), 1);
    assert_eq!(last[0].frame.t, 10.);
    assert_eq!(last[0].via, "cut");
    let mut c = core();
    feed(&mut c, 0, 3);
    c.push(frame(24, vec![220; 64 * 36 * 3])).unwrap();
    assert_eq!(
        c.freeze("still-confirming", None).unwrap().assets[0].metadata["frames"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
}

#[test]
fn invalid_input_and_capacity_cannot_mutate_or_resume_full_buffers() {
    let mut c = core();
    let mut invalid = frame(0, vec![0; 64 * 36 * 3]);
    invalid.device_time_us = 9_007_199_254_740_992;
    assert!(c.push(invalid).is_err());
    let mut invalid = frame(0, vec![0; 64 * 36 * 3]);
    invalid.t = f64::NAN;
    assert!(c.push(invalid).is_err());
    feed(&mut c, 0, 2);
    assert!(c.push(frame(1, vec![0; 64 * 36 * 3])).is_err());
    let previous = c.status();
    assert!(c.freeze("invalid", Some(20)).is_err());
    assert_eq!(c.status(), previous);
    // 合法低预算配合不可压缩输入，真实触发容量保护。
    let budget = 20 * 1024 * 1024 + 64 * 36 * 3 * 4;
    let mut limited = ObservationCore::new("limited", 64, 36, budget).unwrap();
    for n in 0..80 {
        limited.begin_segment().unwrap();
        for k in 0..2 {
            limited
                .push(frame(
                    k,
                    (0..64 * 36 * 3)
                        .map(|p| ((p * 73 + p * p * 17 + n * 53) % 256) as u8)
                        .collect(),
                ))
                .unwrap();
        }
        if limited.status()["state"] == "paused" {
            break;
        }
    }
    assert_eq!(limited.status()["pause_reason"], "capacity");
    assert!(limited.resume().is_err());
    limited.freeze("free-space", None).unwrap();
    limited.acknowledge("free-space");
    limited.resume().unwrap();
}

#[test]
fn standard_canvas_high_entropy_frames_pause_at_budget_and_resume_after_delivery() {
    let mut c = ObservationCore::new(
        "high-entropy",
        OBSERVATION_WIDTH,
        OBSERVATION_HEIGHT,
        BUFFER_BYTES,
    )
    .unwrap();
    let mut seed = 0x4a71_29d3u32;
    for n in 0..300 {
        let pixels = (0..OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 3)
            .map(|_| {
                seed ^= seed << 13;
                seed ^= seed >> 17;
                seed ^= seed << 5;
                seed as u8
            })
            .collect();
        c.push(frame(n, pixels)).unwrap();
        c.drain_ready();
        if c.status()["state"] == "paused" {
            break;
        }
    }
    assert_eq!(c.status()["pause_reason"], "capacity");
    assert!(c.resume().is_err());
    let budget = c.status()["bytes"].as_u64().unwrap();
    assert!(budget < 32 * 1024 * 1024, "容量暂停不能继续无限收图");
    let batch = c.freeze("full-buffer", None).unwrap();
    assert!(!batch.assets.is_empty());
    for a in &batch.assets {
        assert!(a.data.len() <= 2 * 1024 * 1024);
        assert_eq!(
            image::decode(&a.data, OBSERVATION_WIDTH, OBSERVATION_HEIGHT)
                .unwrap()
                .len(),
            OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 3
        );
    }
    assert!(c.acknowledge("full-buffer"));
    assert_eq!(c.status()["bytes"], 0);
    c.resume().unwrap();
    assert_eq!(c.status()["state"], "running");
}

#[test]
fn native_delivery_retry_preserves_identity_without_node_or_pixel_files() {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../.local/tmp")
        .join(format!("observation-native-test-{}", uuid::Uuid::new_v4()));
    fs::create_dir_all(&root).unwrap();
    let root = crate::canonical_path(&root).unwrap();
    let mut worker = NativeWorker::start(&root, "fixture-cycle").unwrap();
    for n in 0..2 {
        worker
            .push_frame(frame(
                n,
                vec![47; OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 3],
            ))
            .unwrap();
    }
    let command = json!({"operation":"freeze","request_id":"same","through_seq":1});
    let first = worker.request(command.clone(), &[]).unwrap();
    let retry = worker.request(command, &[]).unwrap();
    let a = first.iter().find(|p| p.header["event"] == "asset").unwrap();
    let b = retry.iter().find(|p| p.header["event"] == "asset").unwrap();
    assert_eq!(a.header, b.header);
    assert_eq!(a.data, b.data);
    assert_eq!(
        a.header["asset"]["sha256"],
        format!("{:x}", Sha256::digest(&a.data))
    );
    worker
        .request(json!({"operation":"acknowledge","request_id":"same"}), &[])
        .unwrap();
    drop(worker);
    assert_eq!(fs::read_dir(&root).unwrap().count(),0);
    fs::remove_dir(root).unwrap();
}

fn reference_pixels(kind: u64, n: u64) -> Vec<u8> {
    reference_pixels_sized(kind, n, 64, 36)
}
fn reference_pixels_sized(kind: u64, n: u64, width: u64, height: u64) -> Vec<u8> {
    let mut rgb = Vec::with_capacity((width * height * 3) as usize);
    for y in 0..height {
        for x in 0..width {
            let scene = n / 31 % 3;
            let color = match kind {
                0 => [if n / 24 % 2 == 1 { 220 } else { 30 }; 3],
                1 => [
                    (x * 17 + y * 31 + scene * 71) % 256,
                    (x * 43 + y * 7 + scene * 41) % 256,
                    (x * 3 + y * 53 + scene * 29) % 256,
                ],
                2 => {
                    if !(4..32).contains(&y) {
                        [0; 3]
                    } else {
                        [
                            (x * 3 + scene * 11) % 64,
                            (y * 2 + scene * 17) % 64,
                            (x + y + scene * 23) % 64,
                        ]
                    }
                }
                3 => {
                    if n % 70 >= 24 && n % 70 < 28 && (5..59).contains(&x) && (4..32).contains(&y) {
                        [240, 170, 80]
                    } else {
                        [
                            (x * 13 + y * 7) % 256,
                            (x * 3 + y * 11) % 256,
                            (x * 5 + y * 3) % 256,
                        ]
                    }
                }
                4 => {
                    let shift = (x + n * 2) % 64;
                    if (shift / 4 + y / 4) % 2 == 0 {
                        [30, 90, 180]
                    } else {
                        [180, 90, 30]
                    }
                }
                5 => {
                    let v = (x * 73 + y * 97 + n * 31 + (x * y * n) % 257) % 256;
                    [v, (v * 11 + n) % 256, (v * 7 + y) % 256]
                }
                _ => {
                    if n >= 250 {
                        [190, 20, 70]
                    } else {
                        [42; 3]
                    }
                }
            };
            rgb.extend(color.map(|v| v as u8));
        }
    }
    rgb
}

#[test]
#[ignore = "参考对照专用：显式运行时才需要 Node.js（旧实现运行时）；产品与常规测试无需它"]
fn reference_javascript_scores_and_decisions_match_native() {
    fn time_bits(t: f64) -> String {
        t.to_le_bytes().iter().map(|b| format!("{b:02x}")).collect()
    }
    let script = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../scripts/compare-observation-core.mjs");
    let node =
        std::env::var_os("VOXLOCK_OBSERVATION_REFERENCE_NODE").unwrap_or_else(|| "node.exe".into());
    let output = std::process::Command::new(node)
        .arg(script)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let reference: Value = serde_json::from_slice(&output.stdout).unwrap();
    for (kind, expected) in reference["cases"].as_array().unwrap().iter().enumerate() {
        let mut scorer = cuts::Scorer::new(64, 36);
        let mut detector = detector::Detector::new(64, 36);
        let mut selected = Vec::new();
        for n in 0..=250 {
            let pixels = reference_pixels(kind as u64, n);
            let r = scorer.score(&pixels);
            let values = [
                r.value,
                Some(r.mc),
                Some(r.mc_box),
                Some(r.mc_fill),
                Some(r.mc_span_y),
                Some(r.guard_y),
                r.bg,
                Some(r.bg_stable as f64),
                Some(r.bg_changed as f64),
            ];
            for (ch, value) in values.iter().enumerate() {
                let expected_value = expected["scores"][n as usize][ch].as_f64();
                match (value, expected_value) {
                    (Some(a), Some(b)) => assert!(
                        (a - b).abs() < 1e-9,
                        "素材 {kind} 帧 {n} 通道 {ch}：原生 {a}，脚本 {b}"
                    ),
                    (None, None) => (),
                    _ => panic!("素材 {kind} 帧 {n} 通道 {ch} 空值不一致"),
                }
            }
            let mut f = frame(n, pixels);
            f.t += (n / 41) as f64 * 0.23;
            selected.extend(
                detector
                    .push(f)
                    .into_iter()
                    .map(|s| json!([time_bits(s.frame.t), s.via])),
            );
        }
        let compare = |actual: &[Value], name: &str| {
            let expected = expected[name].as_array().unwrap();
            assert_eq!(
                actual.len(),
                expected.len(),
                "素材 {kind} 的 {name}（确认序列）数量不同"
            );
            for (a, b) in actual.iter().zip(expected) {
                assert_eq!(a[0], b[0], "素材 {kind} 留帧时刻不同");
                assert_eq!(a[1], b[1], "素材 {kind} 留帧原因不同");
            }
        };
        compare(&selected, "selected");
        selected.extend(
            detector
                .finish()
                .into_iter()
                .map(|s| json!([time_bits(s.frame.t), s.via])),
        );
        compare(&selected, "finished");
    }
    for expected in reference["gridCases"].as_array().unwrap() {
        let width = expected["width"].as_u64().unwrap();
        let height = expected["height"].as_u64().unwrap();
        let mut scorer = cuts::Scorer::new(width as usize, height as usize);
        for n in 0..24 {
            let r = scorer.score(&reference_pixels_sized(5, n, width, height));
            let values = [
                r.value,
                Some(r.mc),
                Some(r.mc_box),
                Some(r.mc_fill),
                Some(r.mc_span_y),
                Some(r.guard_y),
                r.bg,
                Some(r.bg_stable as f64),
                Some(r.bg_changed as f64),
            ];
            for (ch, value) in values.iter().enumerate() {
                match (value, expected["scores"][n as usize][ch].as_f64()) {
                    (Some(a), Some(b)) => assert!(
                        (a - b).abs() < 1e-9,
                        "{width}×{height}采样帧{n}通道{ch}不同：{a}与{b}"
                    ),
                    (None, None) => (),
                    _ => panic!("采样空值不同"),
                }
            }
        }
    }
    fn snapshot(c: &ObservationCore) -> Value {
        let s = c.status();
        json!({"sequence":s["sequence"],"pending":s["pending"],"frozen":s["frozen"],"state":s["state"],"pause_reason":s["pause_reason"]})
    }
    fn freeze(c: &mut ObservationCore, id: &str, through: Option<u64>) -> Value {
        let batch = c.freeze(id, through).unwrap();
        let sheets=batch.assets.iter().map(|a| {
            let frames=a.metadata["frames"].as_array().unwrap().iter().map(|f|{let mut f=f.clone(); f.as_object_mut().unwrap().remove("segment_id"); f}).collect::<Vec<_>>();
            json!({"from":a.metadata["from"],"to":a.metadata["to"],"frames":frames,"rgb_sha256":format!("{:x}",Sha256::digest(image::decode(&a.data,64,36).unwrap()))})
        }).collect::<Vec<_>>();
        json!({"sheets":sheets,"status":snapshot(c)})
    }
    let mut c = core();
    let mut transactions = Vec::new();
    feed(&mut c, 0, 36);
    transactions.push(freeze(&mut c, "first", Some(1)));
    feed(&mut c, 36, 74);
    transactions.push(freeze(&mut c, "first", Some(4)));
    transactions.push(freeze(&mut c, "second", Some(3)));
    c.restore("first");
    c.pause();
    c.resume().unwrap();
    feed(&mut c, 0, 36);
    transactions.push(freeze(&mut c, "third", Some(5)));
    c.restore("second");
    c.acknowledge("third");
    transactions.push(freeze(&mut c, "fourth", None));
    c.acknowledge("fourth");
    transactions.push(json!({"status":snapshot(&c)}));
    // 时间按原始双精度字节比较，保证帧时钟没有被十进制解析误差掩盖。
    fn canonical_times(value: &mut Value) {
        match value {
            Value::Array(a) => a.iter_mut().for_each(canonical_times),
            Value::Object(o) => {
                for (key, v) in o {
                    if matches!(key.as_str(), "t" | "captured_at" | "from" | "to") && v.is_number()
                    {
                        *v = json!(time_bits(v.as_f64().unwrap()));
                    } else {
                        canonical_times(v);
                    }
                }
            }
            _ => (),
        }
    }
    let mut native = json!(transactions);
    let mut expected = reference["transactions"].clone();
    canonical_times(&mut native);
    canonical_times(&mut expected);
    assert_eq!(
        native, expected,
        "旧实现与原生批次元数据、状态或解码像素不同"
    );
}

#[test]
#[ignore = "压力验收专用：四个并发周期各推送一万两千张标准画布并反复执行批次事务"]
fn stress_four_native_cycles_and_transaction_churn() {
    use std::{collections::HashSet, time::Instant};
    let started = Instant::now();
    let threads=(0..4).map(|cycle|std::thread::spawn(move || {
        let mut c=ObservationCore::new(&format!("stress-{cycle}"),OBSERVATION_WIDTH,OBSERVATION_HEIGHT,BUFFER_BYTES).unwrap();
        let mut delivered=HashSet::new();
        let (mut peak,mut batches)=(0u64,0u64);
        let mut times=Vec::with_capacity(12000);
        for n in 0..12000 {
            let before=Instant::now();
            c.push(frame(n,vec![if (n/14+cycle)%2==1 {220}else{30};OBSERVATION_WIDTH*OBSERVATION_HEIGHT*3])).unwrap();
            c.drain_ready();
            times.push(before.elapsed().as_micros() as u64);
            peak=peak.max(c.status()["bytes"].as_u64().unwrap());
            assert_eq!(c.status()["state"],"running");
            if n%37==36 {
                let id=format!("{cycle}-{n}");
                let first=c.freeze(&id,None).unwrap().assets.iter().map(|a|(a.metadata.clone(),a.data.clone())).collect::<Vec<_>>();
                let retry=c.freeze(&id,None).unwrap();
                assert_eq!(retry.assets.len(),first.len());
                for (a,b) in retry.assets.iter().zip(&first) {assert_eq!(a.metadata,b.0);assert!(Arc::ptr_eq(&a.data,&b.1));}
                if n%3==0 {c.restore(&id);} else {
                    for a in &retry.assets {for f in a.metadata["frames"].as_array().unwrap() {assert!(delivered.insert(f["sequence"].as_u64().unwrap()),"重复交付");}}
                    assert!(c.acknowledge(&id)); batches+=1;
                }
            }
            if n%293==292 {c.pause();c.resume().unwrap();}
        }
        let total=c.status()["sequence"].as_u64().unwrap();
        for a in &c.freeze("final",None).unwrap().assets {for f in a.metadata["frames"].as_array().unwrap() {assert!(delivered.insert(f["sequence"].as_u64().unwrap()));}}
        c.acknowledge("final");
        assert_eq!(delivered.len() as u64,total,"冻结、恢复不能丢失确认帧");
        assert!((1..=total).all(|s|delivered.contains(&s)));
        assert_eq!(c.status()["bytes"],0); assert_eq!(c.status()["pending"],0); assert_eq!(c.status()["frozen"],0);
        times.sort_unstable();
        println!("周期{cycle}：输入12000帧，确认{total}帧，确认批次{batches}，图片计费峰值{peak}字节，单帧处理第95百分位{}微秒",times[times.len()*95/100]);
        total
    })).collect::<Vec<_>>();
    let selected = threads.into_iter().map(|t| t.join().unwrap()).sum::<u64>();
    println!(
        "压力验收：四周期共48000帧、{}字节原始像素，确认{selected}帧，实际用时{:.3}秒",
        48000u64 * (OBSERVATION_WIDTH * OBSERVATION_HEIGHT * 3) as u64,
        started.elapsed().as_secs_f64()
    );
}
