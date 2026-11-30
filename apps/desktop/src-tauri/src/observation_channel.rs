//! 长期观察信道：一次启动任务，后续材料、接收水位和控制均复用独立 SSH 通道。
use super::Desktop;
use serde_json::{json, Value};
use std::{
    path::Path,
    sync::{atomic::Ordering, Arc},
    time::Duration,
};
use voice_desktop_common::{
    observation_client::ObservationSubscription,
    ssh_device::{
        RemoteDeviceTask, SshMediaMessage, SshMediaReader, SshMediaWriter, SshObservationGuard,
    },
};

type Channel = (SshMediaReader, SshMediaWriter, SshObservationGuard);

async fn connect(state: &Desktop, task: &RemoteDeviceTask) -> Result<(Channel, Value), String> {
    let cycle = task.arguments["cycle_id"].as_str().ok_or("缺少观察周期")?;
    let channel = state
        .ssh_device
        .open_observation_channel(
            cycle,
            (task.connection_generation, task.executor_generation),
            Duration::from_secs(10),
        )
        .await?;
    if channel.core_session_id != task.core_session_id {
        return Err("观察通道核心运行编号已变化".into());
    }
    let (mut reader, writer, guard) = channel.into_parts();
    let ready = tokio::time::timeout(Duration::from_secs(10), reader.receive())
        .await
        .map_err(|_| "观察就绪回执超时")??;
    let SshMediaMessage::Text(value) = ready else {
        return Err("观察就绪回执无效".into());
    };
    let value: Value = serde_json::from_str(&value).map_err(|_| "观察就绪回执 JSON 无效")?;
    if value["type"] == "observation.retired" {
        return Err("观察周期已经结束".into());
    }
    if value["type"] != "observation.ready"
        || value["protocol_version"] != 1
        || value["cycle_id"] != cycle
        || value["window"] != 2
    {
        return Err("观察就绪回执不匹配".into());
    }
    Ok(((reader, writer, guard), value))
}

fn acknowledge(state: &Desktop, task: &RemoteDeviceTask, value: &Value) -> Result<(), String> {
    state.screen_observation.execute(Path::new(""),(task.connection_generation,task.executor_generation),
        json!({"operation":"ack","cycle_id":task.arguments["cycle_id"],"image":value["image"],"audio":value["audio"]}))?;
    Ok(())
}

pub(super) async fn start(state: Arc<Desktop>, task: &RemoteDeviceTask) -> Result<Value, String> {
    if state.stopping.load(Ordering::Acquire) {
        return Err("客户端正在退出".into());
    }
    if task.arguments["stream_protocol"] != 1
        || !matches!(
            task.arguments["operation"].as_str(),
            Some("open" | "open_window" | "open_region")
        )
    {
        return Err("持续观察需要长期传输协议，旧文件交付操作已移除".into());
    }
    // 先绑定服务器已登记的周期，再启动采集。启动只发生一次，不随每张图片重做认证。
    let (channel, ready) = connect(&state, task).await?;
    let owner = state.clone();
    let header = task.arguments.clone();
    let generations = (task.connection_generation, task.executor_generation);
    let status = tauri::async_runtime::spawn_blocking(move || {
        owner
            .screen_observation
            .execute(Path::new(""), generations, header)
    })
    .await
    .map_err(|e| e.to_string())??;
    acknowledge(&state, task, &ready)?;
    let subscription = state
        .screen_observation
        .subscribe(generations, task.arguments["cycle_id"].as_str().unwrap())?;
    let task = task.clone();
    tauri::async_runtime::spawn(async move {
        run(state, task, channel, subscription).await;
    });
    Ok(status)
}

async fn session(
    state: &Arc<Desktop>,
    task: &RemoteDeviceTask,
    channel: Channel,
    subscription: &mut ObservationSubscription,
) -> Result<(), String> {
    let (mut reader, mut writer, _guard) = channel;
    // receive 的分帧读不可被另一条材料就绪事件取消，独立读任务保留半帧状态。
    let (sender, mut incoming) = tokio::sync::mpsc::channel(8);
    let reading = tokio::spawn(async move {
        loop {
            let message = reader.receive().await;
            let end = message.is_err() || matches!(message, Ok(SshMediaMessage::Closed));
            if sender.send(message).await.is_err() || end {
                break;
            }
        }
    });
    let result=async {
        loop {
            tokio::select! {biased;
                message=incoming.recv()=>match message.ok_or("观察信道已关闭")?? {
                    SshMediaMessage::Text(value)=>{
                        let value:Value=serde_json::from_str(&value).map_err(|_|"观察控制 JSON 无效")?;
                        if value["cycle_id"]!=task.arguments["cycle_id"] {return Err("观察控制周期不匹配".into());}
                        match value["type"].as_str() {
                            Some("ack")=>acknowledge(state,task,&value)?,
                            Some("control")=>{
                                let status=if value["operation"]=="stop" {
                                    let owner=state.clone();let header=value.clone();
                                    let generations=(task.connection_generation,task.executor_generation);
                                    tauri::async_runtime::spawn_blocking(move||owner.screen_observation.execute(Path::new(""),generations,header))
                                        .await.map_err(|e|e.to_string())?
                                } else {state.screen_observation.execute(Path::new(""),
                                    (task.connection_generation,task.executor_generation),value.clone())};
                                let reply=match status {Ok(result)=>json!({"type":"reply","ok":true,"result":result,"request_id":value["request_id"]}),
                                    Err(error)=>json!({"type":"reply","ok":false,"error":error,"request_id":value["request_id"]})};
                                writer.send_text(&reply.to_string()).await?;
                                if value["operation"]=="stop"{return Ok(());}
                            },
                            _=>return Err("观察控制类型无效".into()),
                        }
                    },
                    SshMediaMessage::Ping(value)=>writer.send_pong(&value).await?,
                    SshMediaMessage::Pong(_)=>(),
                    SshMediaMessage::Closed=>return Err("观察信道已关闭".into()),
                    SshMediaMessage::Binary(_)=>return Err("观察下行不能包含材料".into()),
                },
                packet=subscription.next_packet()=>match packet? {
                    Some(packet)=>writer.send_binary(&packet.encode()?).await?,
                    None=>return Ok(()),
                },
            }
        }
    }.await;
    reading.abort();
    let _ = reading.await;
    let _ = writer.send_close().await;
    result
}

async fn run(
    state: Arc<Desktop>,
    task: RemoteDeviceTask,
    mut channel: Channel,
    mut subscription: ObservationSubscription,
) {
    let cycle = task.arguments["cycle_id"].as_str().unwrap().to_owned();
    let generations = (task.connection_generation, task.executor_generation);
    let mut failures = 0u32;
    loop {
        let _ = session(&state, &task, channel, &mut subscription).await;
        if subscription.is_closed() || state.stopping.load(Ordering::Acquire) {
            break;
        }
        // 只有异常断线重连；正常运行无接收轮询或逐批握手。
        loop {
            failures = (failures + 1).min(4);
            tokio::time::sleep(Duration::from_millis(500u64 << failures)).await;
            if subscription.is_closed() {
                return;
            }
            let Ok(next) = state.screen_observation.subscribe(generations, &cycle) else {
                return;
            };
            if next.is_closed() || state.stopping.load(Ordering::Acquire) {
                return;
            }
            subscription = next;
            match connect(&state, &task).await {
                Ok((next_channel, ready)) => {
                    if subscription.is_closed() {
                        return;
                    }
                    if acknowledge(&state, &task, &ready).is_err() {
                        return;
                    }
                    channel = next_channel;
                    failures = 0;
                    break;
                }
                Err(error)
                    if error.contains("周期已经结束") || error.contains("核心运行编号已变化") =>
                {
                    let owner = state.clone();
                    let cycle = cycle.clone();
                    let _ = tauri::async_runtime::spawn_blocking(move || {
                        owner.screen_observation.execute(
                            Path::new(""),
                            generations,
                            json!({"operation":"stop","cycle_id":cycle}),
                        )
                    })
                    .await;
                    return;
                }
                Err(_) => (),
            }
        }
    }
}
