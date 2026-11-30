//! 本仓库采集接入检查：直接检查持续内存推流，不启动语音、模型或文件交付。
use serde_json::json;
use std::{path::Path, time::Duration};
use voice_desktop_common::observation_client::ObservationClient;

async fn run() -> Result<(), String> {
    if std::env::args().skip(1).collect::<Vec<_>>() != ["--capture"] {
        return Err("使用 --capture（检查真实采集及持续内存交付）".into());
    }
    let mut client = ObservationClient::start(Path::new(""), "native-integration-check")?;
    let mut subscription = client.subscribe();
    let deadline = tokio::time::Instant::now() + Duration::from_secs(12);
    let (sequence, metadata, mut pixels) = loop {
        let packet = tokio::time::timeout_at(deadline, subscription.next_packet())
            .await
            .map_err(|_| "采集首图超时")??
            .ok_or("观察结束")?;
        if packet.header["kind"] == "image" {
            break (
                packet.header["sequence"].as_u64().ok_or("缺少水位")?,
                packet.header["metadata"].clone(),
                packet.data,
            );
        }
    };
    while pixels.len() < metadata["bytes"].as_u64().ok_or("缺少图片长度")? as usize {
        let packet = subscription.next_packet().await?.ok_or("观察结束")?;
        if packet.header["kind"] == "image" && packet.header["sequence"] == sequence {
            pixels.extend(packet.data);
        }
    }
    use sha2::{Digest, Sha256};
    if metadata["sha256"] != format!("{:x}", Sha256::digest(&pixels)) {
        return Err("图片摘要不匹配".into());
    }
    let mut reconnect = client.subscribe();
    let replay = reconnect.next_packet().await?.ok_or("观察结束")?;
    if replay.header["metadata"] != metadata {
        return Err("重连续传改变了图片身份".into());
    }
    client.request(json!({"operation":"ack","image":sequence,"audio":0}))?;
    client.stop();
    println!(
        "{}",
        json!({"原生采集接入":"通过","持续内存交付":"通过","重连续传":"相同身份","接收确认":"通过","图片":metadata})
    );
    Ok(())
}
fn main() {
    let runtime = tokio::runtime::Runtime::new().unwrap();
    if let Err(e) = runtime.block_on(run()) {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
