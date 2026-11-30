//! Component reset（组件重置）：明确目录白名单、持久异常及可续做删除。
use crate::{
    component_recovery::{self, Event},
    resources,
    workspace::{atomic_json, remove_owned, safe_path},
    LaunchContext,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{collections::BTreeSet, fs, sync::Mutex};
static LOCK: Mutex<()> = Mutex::new(()); // LOCK（重置记录写入互斥）。
fn path(c: &LaunchContext) -> Result<std::path::PathBuf, String> {
    safe_path(&c.data, "state/component-reset.json")
}
fn load(c: &LaunchContext) -> Result<Value, String> {
    let p = path(c)?;
    if !p.exists() {
        return Ok(
            json!({"schema":1,"workspace_id":c.workspace_id,"faults":{},"pending":null,"fields":{"schema":"重置记录格式","workspace_id":"所属工作区编号","faults":"未解决的组件维护异常","pending":"用户已确认、尚待完成的重置范围"}}),
        );
    }
    let v = resources::load(&p)?;
    if v["schema"] != 1 || v["workspace_id"] != c.workspace_id || !v["faults"].is_object() {
        return Err("组件重置记录格式或工作区身份无效。".into());
    }
    Ok(v)
}
fn ids(id: &str) -> Vec<String> {
    if matches!(
        id,
        "voice-server" | "voice-runtime-cpu" | "voice-runtime-gpu"
    ) {
        vec![
            "voice-server".into(),
            "voice-runtime-cpu".into(),
            "voice-runtime-gpu".into(),
        ]
    } else {
        vec![id.into()]
    }
}
fn targets(c: &LaunchContext, id: &str) -> Result<Vec<String>, String> {
    if id == "tts-aniflive-converter" {
        return Ok(vec!["runtimes/aniflive-tts/export-packages".into(), "runtimes/aniflive-tts/conversion-libs".into()]);
    }
    if id == "tts-aniflive-runtime" {
        // 隔离依赖目录与模型、输入缓存、音色资料分开重置。
        resources::spec(c, id)?;
        return Ok(vec!["runtimes/aniflive-tts".into()]);
    }
    if matches!(
        id,
        "voice-server" | "voice-runtime-cpu" | "voice-runtime-gpu"
    ) {
        return Ok(vec![
            "runtimes/python".into(),
            "cache/dependencies".into(),
            "tmp/voice-environment".into(),
            "tmp/voice-import".into(),
        ]);
    }
    let item = resources::spec(c, id)?;
    let target = resources::destination(c, &item)?;
    if (id == "dsh" && target != c.install.join("runtimes/dsh"))
        || (item["kind"] == "model"
            && (!target.starts_with(c.install.join("models"))
                || target == c.install.join("models")))
    {
        return Err("重置目标不是独立受管组件目录。".into());
    }
    for other in resources::specs(c)?
        .iter()
        .filter(|other| other["resource_id"] != id)
    {
        let other = resources::destination(c, other)?;
        if other.starts_with(&target) {
            return Err("重置目标覆盖其他组件目录，拒绝扩大删除范围。".into());
        }
    }

    let mut result = vec![
        target
            .strip_prefix(&c.install)
            .map_err(|_| "组件路径越界")?
            .to_string_lossy()
            .replace('\\', "/"),
        format!("tmp/resource-downloads/{id}"),
    ];
    if id == "dsh" {
        result.extend(
            [
                "cache/npm",
                "tmp/dsh-npm",
                "cache/component-validation/dsh.json",
                "runtimes/node",
                "cache/node",
            ]
            .map(str::to_owned),
        );
    }
    Ok(result)
}
pub fn fault(c: &LaunchContext, id: &str, reason: &str) -> Result<(), String> {
    if !matches!(
        component_recovery::classify(reason),
        Event::Content | Event::Consistency | Event::Unknown
    ) {
        return Ok(());
    }
    if targets(c, id).is_err() {
        return Ok(());
    }
    let _g = LOCK.lock().map_err(|_| "重置记录锁不可用")?;
    let mut v = load(c)?;
    for id in ids(id) {
        v["faults"][id] = json!(reason);
    }
    atomic_json(&path(c)?, &v)
}
/// transaction_fault（记录可确认归属的旧事务异常）：不执行事务中的任意路径。
pub fn transaction_fault(c: &LaunchContext, reason: &str) -> Result<(), String> {
    let record = resources::load(&safe_path(&c.install, "tmp/native-install.json")?)?;
    let Some(target) = record["target"].as_str() else {
        return Ok(());
    };
    let owner = if matches!(target, "runtimes/python" | "runtime-file-update") {
        Some("voice-runtime-cpu".to_owned())
    } else if target == "runtimes/dsh" {
        Some("dsh".to_owned())
    } else {
        resources::specs(c)?.iter().find_map(|r| {
            resources::destination(c, r)
                .ok()
                .and_then(|p| {
                    p.strip_prefix(&c.install)
                        .ok()
                        .map(|v| v.to_string_lossy().replace('\\', "/") == target)
                })
                .filter(|same| *same)
                .and_then(|_| r["resource_id"].as_str().map(str::to_owned))
        })
    };
    if let Some(id) = owner {
        fault(c, &id, reason)?;
    }
    Ok(())
}
pub fn clear(c: &LaunchContext, resources: &[String]) -> Result<(), String> {
    let _g = LOCK.lock().map_err(|_| "重置记录锁不可用")?;
    let mut v = load(c)?;
    for id in resources {
        v["faults"].as_object_mut().unwrap().remove(id);
    }
    atomic_json(&path(c)?, &v)
}
pub fn apply(c: &LaunchContext, rows: &mut [Value]) -> Result<(), String> {
    let v = load(c)?;
    fn project(v: &Value, rows: &mut [Value]) {
        for row in rows {
            let reason = &v["faults"][row["resource_id"].as_str().unwrap_or("")];
            row["reset_available"] = json!(reason.is_string());
            row["reset_reason"] = reason.clone();
            if let Some(children) = row["runtime_components"].as_array_mut() {
                project(v, children);
            }
        }
    }
    project(&v, rows);
    Ok(())
}
// voice_assets（音色素材引用）：同时检查历史版本与迁移来源，保护跨模型共享素材。
fn voice_assets(value: &Value, found: &mut BTreeSet<String>) {
    match value {
        Value::String(value) => {
            found.insert(value.clone());
        }
        Value::Array(rows) => {
            for row in rows {
                voice_assets(row, found);
            }
        }
        Value::Object(rows) => {
            for row in rows.values() {
                voice_assets(row, found);
            }
        }
        _ => {}
    }
}
fn voice_removal(c: &LaunchContext, model: &str) -> Result<(Value, Vec<String>), String> {
    let p = safe_path(&c.data, "tts/aniflive/voices/index.json")?;
    if !p.exists() {
        return Ok((Value::Null, vec![]));
    }
    let index = resources::load(&p)?;
    if index["schema_version"] != 2 || !index["models"].is_object() || !index["assets"].is_object()
    {
        return Err("音色包格式无法确认，请先修复音色库后再删除模型。".into());
    }
    let mut removed = BTreeSet::new();
    voice_assets(&index["models"][model], &mut removed);
    let mut keep = BTreeSet::new();
    for (key, bucket) in index["models"].as_object().unwrap() {
        if key != model {
            voice_assets(bucket, &mut keep);
        }
    }
    voice_assets(&index["migrations"], &mut keep);
    let mut assets = vec![];
    for asset in removed.difference(&keep) {
        if index["assets"].get(asset).is_none() {
            continue;
        }
        if asset.len() != 32 || !asset.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err("音色素材编号无效，保留原件。".into());
        }
        for suffix in ["wav", "hifi.wav", "source"] {
            safe_path(
                &c.data,
                &format!("tts/aniflive/voices/assets/{asset}.{suffix}"),
            )?;
        }
        assets.push(asset.clone());
    }
    Ok((index, assets))
}
fn delete_model_voices(c: &LaunchContext, model: &str) -> Result<(), String> {
    let (mut index, assets) = voice_removal(c, model)?;
    if index.is_null() {
        return Ok(());
    }
    for asset in &assets {
        for suffix in ["wav", "hifi.wav", "source"] {
            let p = safe_path(
                &c.data,
                &format!("tts/aniflive/voices/assets/{asset}.{suffix}"),
            )?;
            remove_owned(&p, &c.data)?;
        }
        index["assets"].as_object_mut().unwrap().remove(asset);
    }
    index["models"].as_object_mut().unwrap().remove(model);
    atomic_json(
        &safe_path(&c.data, "tts/aniflive/voices/index.json")?,
        &index,
    )?;
    let p = safe_path(&c.data, "config/product-settings.json")?;
    if p.exists() {
        let mut settings = resources::load(&p)?;
        if let Some(selections) = settings["tts"]["active_voice_by_model"].as_object_mut() {
            selections.remove(model);
        }
        atomic_json(&p, &settings)?;
    }
    Ok(())
}
pub fn plan(c: &LaunchContext, id: &str) -> Result<Value, String> {
    let uninstall = pending(c)?.is_some_and(|v| v["uninstall"] == true && v["resource_id"] == id);
    plan_mode(c, id, uninstall)
}
/// uninstall_plan（正常卸载）：保留用户资料，必需组件禁止卸载。
pub fn uninstall_plan(c: &LaunchContext, id: &str) -> Result<Value, String> {
    if c.install.join("tmp/storage-model-cleanup.json").exists() { return Err("请先在清理页面完成上次模型维护。".into()); }
    if id == crate::runtime::GPU_RESOURCE {
        let settings = gpu_uninstall_settings(c)?;
        let environment = crate::runtime::plan(c, "remove-gpu")?;
        let record = resources::load(&c.install.join("runtimes/python/runtime.json"))?;
        let token = format!("{:x}", Sha256::digest(json!([c.workspace_id,settings,record,environment]).to_string().as_bytes()));
        return Ok(json!({"resource_id":id,"resource_ids":[id],"token":token,"paths":["runtimes/python/Lib/site-packages"],"environment":environment,
            "message":"将通过增量事务恢复处理器依赖并移除显卡依赖；基础语音环境和用户资料保留。缺失的处理器包通过正式组件任务补齐。",
            "fields":{"resource_id":"组件编号","resource_ids":"卸载组件","token":"范围确认值","paths":"增量维护目录，不会整体删除","environment":"处理器依赖准备计划","message":"卸载影响"}}));
    }
    plan_mode(c, id, true)
}
fn gpu_uninstall_settings(c: &LaunchContext) -> Result<Value,String> {
    let settings = resources::load(&safe_path(&c.data,"config/product-settings.json")?)?;
    fn gpu(v: &Value) -> bool { match v { Value::String(s) => s == "cuda" || s == "auto", Value::Object(o) => o.values().any(gpu), Value::Array(a) => a.iter().any(gpu), _ => false } }
    if gpu(&settings["compute"]) { return Err("请先将本机计算设备及回退设备全部切换到 CPU（中央处理器）。".into()); }
    Ok(settings)
}
/// uninstall_check（只读卸载准入）：空间盘点不启动解释器探测或下载准备。
pub fn uninstall_check(c: &LaunchContext, id: &str) -> Result<(),String> {
    if id == crate::runtime::GPU_RESOURCE { gpu_uninstall_settings(c).map(|_|()) }
    else { uninstall_plan(c,id).map(|_|()) }
}
fn plan_mode(c: &LaunchContext, id: &str, uninstall: bool) -> Result<Value, String> {
    if uninstall {
        let item = resources::spec(c, id)?;
        if item["required"] != false { return Err("必需组件不能卸载。".into()); }
        let settings = resources::load(&safe_path(&c.data, "config/product-settings.json")?)?;
        let enabled = resources::audio_enhancements(&c.data, None)?;
        let flag = match id { "paraformer-offline" => "dual_pass", "emotion2vec-plus-base" => "emotion", "yamnet" => "acoustic_events", _ => "" };
        if enabled[flag] == true { return Err("请先在组件设置中停用对应增强功能。".into()); }
        if id == "tts-aniflive-runtime" && settings["tts"]["backend"] == "aniflive" {
            return Err("请先在语音与音色设置中切换播放目标。".into());
        }
    }
    let v = load(c)?;
    let model = id
        .strip_prefix("tts-aniflive-")
        .filter(|model| !matches!(*model, "runtime" | "converter"));
    let registry = if model.is_some() {
        resources::load(&safe_path(&c.data, "config/aniflive-models.json")?)?
    } else {
        Value::Null
    };
    let registered = model.is_some_and(|model| registry["models"][model].is_object());
    let (voice_index, assets) = if registered && !uninstall {
        voice_removal(c, model.unwrap())?
    } else {
        (Value::Null, vec![])
    };
    let voice_paths: Vec<String> = assets
        .iter()
        .flat_map(|asset| {
            ["wav", "hifi.wav", "source"]
                .map(|suffix| format!("tts/aniflive/voices/assets/{asset}.{suffix}"))
        })
        .collect();
    if registered {
        let settings = resources::load(&safe_path(&c.data, "config/product-settings.json")?)
            .unwrap_or(Value::Null);
        if settings["tts"]["backend"] == "aniflive"
            && settings["tts"]["local_model"].as_str() == model
        {
            return Err("该模型是当前播放目标，请先在音色设置中切换播放目标后再删除。".into());
        }
    }
    if !uninstall && !registered && !v["faults"][id].is_string() {
        return Err("当前组件没有待重置的维护异常。".into());
    }
    let paths = targets(c, id)?;
    for relative in &paths {
        safe_path(&c.install, relative)?;
    }
    let journal = c.install.join("tmp/native-install.json");
    let transaction = if journal.exists() {
        crate::workspace::file_hash(&journal)?
    } else {
        String::new()
    };
    let release = resources::load(&c.installed_program().join("release.json"))?;
    let token = format!(
        "{:x}",
        Sha256::digest(
            json!([
                c.workspace_id,
                release["build"],
                id,
                paths,
                transaction,
                registry,
                voice_index,
                v["faults"][id], uninstall
            ])
            .to_string()
            .as_bytes()
        )
    );
    let mut result = json!({"resource_id":id,"resource_ids":ids(id),"paths":paths,"token":token,"reason":v["faults"][id],"message":if ids(id).len()>1{"将删除整个 CPU（中央处理器）和 GPU（图形处理器）共享环境及下载缓存；模型与用户资料保留。"}else{"将删除此组件及对应下载缓存；其他组件和用户资料保留。"},"fields":{"resource_id":"请求的组件编号","resource_ids":"实际重置的组件组","paths":"工作区内受管删除目录","token":"本次范围确认身份","reason":"维护异常原因","message":"删除影响中文说明"}});
    if uninstall && id == "tts-aniflive-runtime" {
        result["message"] = json!("将同时卸载本地语音推理框架和转换框架；已转换模型、音色、录音及原始资料保留。");
    }
    result["uninstall"] = json!(uninstall);
    result["fields"]["uninstall"] = json!("正常卸载并保留用户资料");
    if registered && !uninstall {
        result["voice_paths"] = json!(voice_paths);
        result["message"] = json!(
            "将删除此模型全部版本、该模型的音色包和独占参考录音；其他模型仍在引用的共享录音保留。"
        );
        result["fields"]["voice_paths"] =
            json!("资料目录内待删除的独占音色素材；同时从共享索引移除该模型音色包");
    }
    Ok(result)
}
pub fn pending(c: &LaunchContext) -> Result<Option<Value>, String> {
    let v = load(c)?;
    Ok(v["pending"].is_object().then(|| v["pending"].clone()))
}
pub fn uninstall(c: &LaunchContext, id: &str, token: &str, progress: &mut resources::Progress) -> Result<Vec<String>, String> {
    execute_mode(c, id, token, progress, true)
}
pub fn execute(
    c: &LaunchContext,
    id: &str,
    token: &str,
    progress: &mut resources::Progress,
) -> Result<Vec<String>, String> {
    let uninstall = pending(c)?.is_some_and(|v| v["uninstall"] == true && v["resource_id"] == id);
    execute_mode(c, id, token, progress, uninstall)
}
fn execute_mode(c: &LaunchContext, id: &str, token: &str, progress: &mut resources::Progress, uninstall: bool) -> Result<Vec<String>, String> {
    let _guards = crate::workspace_cleanup::component_file_guards(&c.install)?;
    let fresh = plan_mode(c, id, uninstall)?;
    let existing = pending(c)?;
    if existing.is_none() && fresh["token"] != token {
        return Err("组件维护范围已经变化，请重新确认。".into());
    }
    if let Some(p) = &existing {
        if p["paths"] != fresh["paths"] {
            return Err("受管目录已变化，请先处理上次重置记录并重新确认。".into());
        }
        if p["resource_id"] != id {
            return Err("另一个组件的重置尚未完成。".into());
        }
    }

    {
        let _g = LOCK.lock().map_err(|_| "重置记录锁不可用")?;
        let mut v = load(c)?;
        v["pending"] = fresh.clone();
        atomic_json(&path(c)?, &v)?;
    }
    // 已确认意图先落盘，再处理可能改变组件内容的旧事务。
    if let Some(fault) = resources::recover_for_integrity(c)? {
        if !fault
            .resource_id
            .as_deref()
            .is_some_and(|owner| ids(id).contains(&owner.to_owned()))
        {
            return Err("无法确认旧事务属于本次组件，请先校验完整性。".into());
        }
        let journal = resources::load(&c.install.join("tmp/native-install.json"))?;
        if journal["companions"]
            .as_array()
            .into_iter()
            .flatten()
            .any(|r| {
                !matches!(
                    r["path"].as_str(),
                    Some("models/manifest.json" | "app/release.json")
                ) && !(id == "dsh" && journal["target"] == "runtimes/dsh" && r["path"] == "runtimes/node" && r["replacement"].is_boolean() && (r["replacement"] == true || r["original"] == true))
            })
        {
            return Err("旧事务包含需保护的用户资料，请先校验完整性。".into());
        }
        resources::archive_failed_activation_for(c, &fault, "reset")?;
    }
    if ids(id).len() > 1 {
        let state = safe_path(&c.data, "state/compatibility.json")?;
        let mut v = resources::load(&state)?;
        v["enforcement"] = json!({"phase":"settings_pending","reset_devices":true,"reason":"用户重置共享运行环境，重新安装后完成设备设置维护。"});
        atomic_json(&state, &v)?;
    }
    if uninstall && id == "tts-aniflive-converter" {
        crate::runtime::worker(c, &c.python, "aniflive-layout", &[
            "--target".into(), c.install.to_string_lossy().into_owned(),
            "--program".into(), c.installed_program().to_string_lossy().into_owned()
        ], &std::sync::atomic::AtomicBool::new(false))?;
    }
    for relative in fresh["paths"].as_array().unwrap() {
        let relative = relative.as_str().unwrap();
        progress(&format!("正在{}：{relative}（受管路径）", if uninstall {"卸载"} else {"重置"}), 0, 0);
        remove_owned(&safe_path(&c.install, relative)?, &c.install)?;
    }
    if uninstall && id == "tts-aniflive-converter" {
        let p = safe_path(&c.install, "runtimes/aniflive-tts/packages/aniflive-packages.json")?;
        if p.is_file() {
            let mut receipt = resources::load(&p)?;
            receipt["conversion_installed"] = json!(false);
            atomic_json(&p, &receipt)?;
        }
    }
    progress("更新组件登记", 0, 0);
    let removed = ids(id);
    let release_path = c.installed_program().join("release.json");
    let mut release = resources::load(&release_path)?;
    let kind = if removed.len() > 1 {
        "python"
    } else if id == "dsh" {
        "dsh"
    } else {
        ""
    };
    if let Some(rows) = release["components"].as_array_mut() {
        rows.retain(|r| r["kind"] != kind && !(id == "dsh" && r["kind"] == "node"));
    }
    atomic_json(&release_path, &release)?;
    if kind.is_empty() && !matches!(id, "tts-aniflive-runtime" | "tts-aniflive-converter") {
        let item = resources::spec(c, id)?;
        let prefix = format!("{}/", item["destination"].as_str().ok_or("模型目录缺失")?);
        let p = c.install.join("models/manifest.json");
        let mut m = match resources::load(&p) {
            Ok(v) if v["files"].is_array() => v,
            _ => {
                if p.exists() {
                    let evidence = safe_path(
                        &c.install,
                        &format!(
                            "tmp/component-recovery/reset-manifest-{}.json",
                            crate::workspace::file_hash(&p)?
                        ),
                    )?;
                    if !evidence.exists() {
                        fs::create_dir_all(evidence.parent().unwrap())
                            .map_err(|e| e.to_string())?;
                        fs::copy(&p, evidence).map_err(|e| e.to_string())?;
                    }
                }
                let mut files = vec![];
                for other in resources::specs(c)?
                    .iter()
                    .filter(|r| r["kind"] == "model" && r["resource_id"] != id)
                {
                    let root = resources::destination(c, other)?;
                    if let Ok((owner, _, rows)) = resources::read_model_receipt(&root) {
                        if other["resource_id"] != owner {
                            continue;
                        }
                        for row in rows {
                            let Some(name) = row["path"].as_str() else {
                                continue;
                            };
                            let file = safe_path(&root, name)?;
                            if file
                                .metadata()
                                .is_ok_and(|m| Some(m.len()) == row["size"].as_u64())
                            {
                                files.push(json!({"path":format!("{}/{}",other["destination"].as_str().unwrap_or(""),name),"size":row["size"],"sha256":row["sha256"]}));
                            }
                        }
                    }
                }
                json!({"schema":1,"kind":"models","build":crate::workspace::new_id(),"files":files})
            }
        };
        m["files"]
            .as_array_mut()
            .ok_or("模型总清单无效，请校验完整性")?
            .retain(|r| !r["path"].as_str().unwrap_or("").starts_with(&prefix));
        atomic_json(&p, &m)?;
        let mut binding = c.clone();
        binding.program = c.installed_program();
        resources::bind_component(&binding, "models", "models", &c.install.join("models"))?;
    }
    if let Some(model) = id
        .strip_prefix("tts-aniflive-")
        .filter(|model| !matches!(*model, "runtime" | "converter"))
    {
        if !uninstall { delete_model_voices(c, model)?; }
        let p = safe_path(&c.data, "config/aniflive-models.json")?;
        let mut registry = resources::load(&p)?;
        if uninstall {
            registry["models"][model]["installation_state"] = json!("uninstalled");
        } else {
            registry["models"].as_object_mut().ok_or("模型登记格式无效")?.remove(model);
        }
        atomic_json(&p, &registry)?;
    }
    if id == "dsh" {
        let p = safe_path(&c.data, "state/native-dsh-binding.json")?;
        if p.exists() {
            fs::remove_file(p).map_err(|e| e.to_string())?;
        }
    }
    if removed.len() > 1 {
        let p = safe_path(&c.data, "config/gpu-environment.json")?;
        if p.exists() {
            fs::remove_file(p).map_err(|e| e.to_string())?;
        }
    }
    crate::component_maintenance::resolved(c, &removed)?;
    {
        let _g = LOCK.lock().map_err(|_| "重置记录锁不可用")?;
        let mut v = load(c)?;
        for id in &removed {
            v["faults"].as_object_mut().unwrap().remove(id);
        }
        v["pending"] = Value::Null;
        atomic_json(&path(c)?, &v)?;
    }
    Ok(removed)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn model_voice_deletion_removes_all_owned_versions_and_preserves_shared_assets() {
        let (root, c) = fixture();
        let owned = "11111111111111111111111111111111";
        let shared = "22222222222222222222222222222222";
        let other = "33333333333333333333333333333333";
        let index = json!({"schema_version":2,"assets":{owned:{},shared:{},other:{}},"migrations":{},"models":{
            "delete-me":{"voices":{"voice":{"revisions":{"old":{"reference_asset_id":owned},"new":{"references":[{"asset_id":shared}]}}}}},
            "keep-me":{"voices":{"voice":{"revisions":{"one":{"reference_asset_id":shared,"source_reference_asset_id":other}}}}}
        }});
        let p = c.data.join("tts/aniflive/voices/index.json");
        fs::create_dir_all(p.parent().unwrap().join("assets")).unwrap();
        atomic_json(&p, &index).unwrap();
        for asset in [owned, shared, other] {
            for suffix in ["wav", "hifi.wav", "source"] {
                fs::write(
                    p.parent().unwrap().join(format!("assets/{asset}.{suffix}")),
                    b"audio",
                )
                .unwrap();
            }
        }
        atomic_json(&c.data.join("config/product-settings.json"), &json!({"tts":{"active_voice_by_model":{"delete-me":{"voice_id":"voice"},"keep-me":{"voice_id":"voice"}}}})).unwrap();
        delete_model_voices(&c, "delete-me").unwrap();
        let result = resources::load(&p).unwrap();
        assert!(result["models"].get("delete-me").is_none());
        assert_eq!(result["models"]["keep-me"], index["models"]["keep-me"]);
        assert!(result["assets"].get(owned).is_none());
        for suffix in ["wav", "hifi.wav", "source"] {
            assert!(!p
                .parent()
                .unwrap()
                .join(format!("assets/{owned}.{suffix}"))
                .exists());
            assert!(p
                .parent()
                .unwrap()
                .join(format!("assets/{shared}.{suffix}"))
                .exists());
        }
        let settings = resources::load(&c.data.join("config/product-settings.json")).unwrap();
        assert!(settings["tts"]["active_voice_by_model"]
            .get("delete-me")
            .is_none());
        assert!(settings["tts"]["active_voice_by_model"]["keep-me"].is_object());
        delete_model_voices(&c, "delete-me").unwrap();
        crate::workspace::remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn aniflive_runtime_reset_scope_preserves_models_inputs_and_recordings() {
        let (root, c) = fixture();
        let catalog = root.join("app/config/resources/catalog.json");
        fs::create_dir_all(catalog.parent().unwrap()).unwrap();
        atomic_json(&catalog,&json!({"resources":[{"resource_id":"tts-aniflive-runtime","kind":"model","destination":"aniflive-tts/runtime-registration","preparation":"aniflive_runtime"}]})).unwrap();
        // 资源目录实际格式由规范读取；此处直接核对固定特殊范围。
        let result = targets(&c, "tts-aniflive-runtime");
        assert!(result.is_ok(), "{result:?}");
        assert_eq!(result.unwrap(), vec!["runtimes/aniflive-tts"]);
        crate::workspace::remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    pub(super) fn fixture() -> (std::path::PathBuf, LaunchContext) {
        let owner = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../../.local/tmp/component-reset-tests");
        fs::create_dir_all(&owner).unwrap();
        let root = crate::canonical_path(&owner)
            .unwrap()
            .join(crate::workspace::new_id());
        crate::workspace::initialize(&root).unwrap();
        fs::create_dir_all(root.join("app/config")).unwrap();
        fs::create_dir_all(root.join("app/scripts")).unwrap();
        fs::write(root.join("app/config/default.yaml"), "{}").unwrap();
        fs::write(root.join("app/scripts/backend-entry.py"), "# fixture").unwrap();
        let c = LaunchContext::portable(&root).unwrap();
        atomic_json(
            &root.join("app/release.json"),
            &json!({"build":"test","components":[]}),
        )
        .unwrap();
        atomic_json(
            &c.data.join("state/compatibility.json"),
            &json!({"schema":1}),
        )
        .unwrap();
        (root, c)
    }
    #[test]
    fn reset_runtime_preserves_models_and_user_data_and_rejects_stale_plan() {
        let (root, c) = fixture();
        for name in [
            "runtimes/python/python.exe",
            "cache/dependencies/wheels/bad.whl",
            "models/keep/model.bin",
            "data/history/keep.txt",
        ] {
            let p = root.join(name);
            fs::create_dir_all(p.parent().unwrap()).unwrap();
            fs::write(p, b"keep").unwrap();
        }
        fault(&c, "voice-runtime-gpu", "TypeError: unknown").unwrap();
        let p = plan(&c, "voice-runtime-gpu").unwrap();
        assert!(execute(&c, "voice-runtime-gpu", "stale", &mut |_, _, _| {}).is_err());
        assert!(root.join("runtimes/python/python.exe").exists());
        let removed = execute(
            &c,
            "voice-runtime-gpu",
            p["token"].as_str().unwrap(),
            &mut |_, _, _| {},
        )
        .unwrap();
        assert_eq!(removed.len(), 3);
        assert!(!root.join("runtimes/python").exists());
        assert!(!root.join("cache/dependencies").exists());
        assert_eq!(
            fs::read(root.join("models/keep/model.bin")).unwrap(),
            b"keep"
        );
        assert_eq!(
            fs::read(root.join("data/history/keep.txt")).unwrap(),
            b"keep"
        );
        assert!(pending(&c).unwrap().is_none());
        assert!(plan(&c, "voice-runtime-gpu").is_err());
        crate::workspace::remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn routine_failures_do_not_offer_reset() {
        let (root, c) = fixture();
        for reason in [
            "下载失败 HTTP 503",
            "拒绝访问 os error 5",
            "空间不足",
            "文件被占用 os error 32",
        ] {
            fault(&c, "voice-runtime-cpu", reason).unwrap();
            assert!(plan(&c, "voice-runtime-cpu").is_err());
        }
        crate::workspace::remove_owned(&root, root.parent().unwrap()).unwrap();
    }
}

#[cfg(test)]
mod reset_scenarios {
    use super::*;
    #[test]
    fn registered_model_deletion_requires_target_switch_and_removes_registration() {
        let (root, c) = setup();
        let catalog = c.installed_program().join("config/resources/catalog.json");
        let mut value = resources::load(&catalog).unwrap();
        value["resources"].as_array_mut().unwrap().push(json!({"resource_id":"tts-aniflive-template","model_id":"template","kind":"model","preparation":"aniflive_local_build","destination":"aniflive-tts/packages/template","files":[]}));
        atomic_json(&catalog, &value).unwrap();
        let p = c.data.join("config/aniflive-models.json");
        atomic_json(&p, &json!({"schema":1,"models":{"mine":{"name":"我的模型","versions":{},"current_revision":"test"}}})).unwrap();
        let settings = c.data.join("config/product-settings.json");
        atomic_json(
            &settings,
            &json!({"tts":{"backend":"aniflive","local_model":"mine"}}),
        )
        .unwrap();
        assert!(plan(&c, "tts-aniflive-mine")
            .unwrap_err()
            .contains("切换播放目标"));
        atomic_json(
            &settings,
            &json!({"tts":{"backend":"minimax","local_model":"mine"}}),
        )
        .unwrap();
        put(&root, "models/aniflive-tts/packages/mine/test/engine.bin");
        let approved = plan(&c, "tts-aniflive-mine").unwrap();
        execute(
            &c,
            "tts-aniflive-mine",
            approved["token"].as_str().unwrap(),
            &mut |_, _, _| {},
        )
        .unwrap();
        assert!(resources::load(&p).unwrap()["models"].get("mine").is_none());
        assert!(!root.join("models/aniflive-tts/packages/mine").exists());
        assert!(!resources::specs(&c)
            .unwrap()
            .iter()
            .any(|row| row["preparation"] == "aniflive_local_build"));
        remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn normal_model_uninstall_preserves_alias_voice_and_original_recording() {
        let (root, c) = setup();
        let catalog = c.installed_program().join("config/resources/catalog.json");
        let mut value = resources::load(&catalog).unwrap();
        value["resources"].as_array_mut().unwrap().push(json!({"resource_id":"tts-aniflive-template","required":false,"model_id":"template","kind":"model","preparation":"aniflive_local_build","destination":"aniflive-tts/packages/template","files":[]}));
        atomic_json(&catalog,&value).unwrap();
        atomic_json(&c.data.join("config/aniflive-models.json"),&json!({"schema":1,"models":{"mine":{"name":"我的别名","versions":{},"current_revision":"test"}}})).unwrap();
        atomic_json(&c.data.join("config/product-settings.json"),&json!({"tts":{"backend":"minimax","local_model":"mine"}})).unwrap();
        put(&root,"models/aniflive-tts/packages/mine/test/engine.bin");
        put(&root,"data/tts/aniflive/voices/assets/original.source");
        put(&root,"data/tts/aniflive/voices/index.json");
        let approved = uninstall_plan(&c,"tts-aniflive-mine").unwrap();
        let guard = crate::workspace_cleanup::component_file_guards(&root).unwrap();
        assert!(uninstall(&c,"tts-aniflive-mine",approved["token"].as_str().unwrap(),&mut|_,_,_|{}).unwrap_err().contains("组件正在"));
        assert!(root.join("models/aniflive-tts/packages/mine/test/engine.bin").is_file());
        drop(guard);
        uninstall(&c,"tts-aniflive-mine",approved["token"].as_str().unwrap(),&mut|_,_,_|{}).unwrap();
        assert!(!root.join("models/aniflive-tts/packages/mine").exists());
        assert_eq!(fs::read(root.join("data/tts/aniflive/voices/assets/original.source")).unwrap(),b"keep");
        assert_eq!(fs::read(root.join("data/tts/aniflive/voices/index.json")).unwrap(),b"keep");
        let registry=resources::load(&c.data.join("config/aniflive-models.json")).unwrap();
        assert_eq!(registry["models"]["mine"]["name"],"我的别名");
        assert_eq!(registry["models"]["mine"]["installation_state"],"uninstalled");
        remove_owned(&root,root.parent().unwrap()).unwrap();
    }

    fn setup() -> (std::path::PathBuf, LaunchContext) {
        let (root, c) = super::tests::fixture();
        fs::create_dir_all(root.join("app/config/resources")).unwrap();
        atomic_json(&root.join("app/config/resources/catalog.json"),&json!({"resources":[
   {"resource_id":"model-a","kind":"model","destination":"test/a","files":[]},
   {"resource_id":"model-b","kind":"model","destination":"test/b","files":[]},
   {"resource_id":"tts-aniflive-runtime","kind":"model","destination":"aniflive-tts/runtime-registration","preparation":"aniflive_runtime","files":[]},
   {"resource_id":"dsh","kind":"dsh","destination":"runtimes/dsh"}
  ]})).unwrap();
        fs::create_dir_all(root.join("models")).unwrap();
        atomic_json(&root.join("models/manifest.json"),&json!({"schema":1,"kind":"models","build":"fixture","files":[{"path":"test/a/model.bin","size":4,"sha256":"00"},{"path":"test/b/model.bin","size":4,"sha256":"11"}]})).unwrap();
        (root, c)
    }
    fn put(root: &std::path::Path, name: &str) {
        let p = root.join(name);
        fs::create_dir_all(p.parent().unwrap()).unwrap();
        fs::write(p, b"keep").unwrap();
    }
    fn reset(c: &LaunchContext, id: &str) -> Result<Vec<String>, String> {
        fault(c, id, "TypeError: internal failure")?;
        let p = plan(c, id)?;
        execute(c, id, p["token"].as_str().unwrap(), &mut |_, _, _| {})
    }
    #[test]
    fn model_reset_preserves_other_files_and_removes_only_its_manifest_prefix() {
        let (root, c) = setup();
        for p in [
            "models/test/a/model.bin",
            "models/test/b/model.bin",
            "tmp/resource-downloads/model-a/bad.part",
            "data/tts/voice.wav",
        ] {
            put(&root, p);
        }
        reset(&c, "model-a").unwrap();
        assert!(!root.join("models/test/a").exists());
        assert!(root.join("models/test/b/model.bin").exists());
        assert!(root.join("data/tts/voice.wav").exists());
        assert_eq!(
            resources::load(&root.join("models/manifest.json")).unwrap()["files"]
                .as_array()
                .unwrap()
                .len(),
            1
        );
        remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn dsh_reset_keeps_user_runtime_cache() {
        let (root, c) = setup();
        for p in [
            "runtimes/dsh/node.exe",
            "cache/npm/package",
            "data/dsh/cache/npm/user",
            "data/dsh/pnpm/store/user",
        ] {
            put(&root, p);
        }
        reset(&c, "dsh").unwrap();
        assert!(!root.join("runtimes/dsh").exists());
        assert!(!root.join("cache/npm").exists());
        assert!(root.join("data/dsh/cache/npm/user").exists());
        assert!(root.join("data/dsh/pnpm/store/user").exists());
        remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn aniflive_reset_keeps_legacy_runtime_weights_and_recordings() {
        let (root, c) = setup();
        for p in [
            "models/audiocpp/runtime/cuda/audiocpp_server.exe",
            "runtimes/audiocpp/cuda/audiocpp_server.exe",
            "models/audiocpp/tts/model.gguf",
            "runtimes/aniflive-tts/packages/model.dll",
            "data/tts/aniflive/voices/assets/user.wav",
        ] {
            put(&root, p);
        }
        assert!(reset(&c, "tts-audiocpp-runtime").is_err());
        reset(&c, "tts-aniflive-runtime").unwrap();
        assert!(!root.join("runtimes/aniflive-tts").exists());
        assert!(root
            .join("runtimes/audiocpp/cuda/audiocpp_server.exe")
            .exists());
        assert!(root
            .join("models/audiocpp/runtime/cuda/audiocpp_server.exe")
            .exists());
        assert!(root
            .join("data/tts/aniflive/voices/assets/user.wav")
            .exists());
        assert!(root.join("models/audiocpp/tts/model.gguf").exists());
        remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn partial_failure_keeps_confirmed_intent_and_can_resume() {
        let (root, c) = setup();
        put(&root, "runtimes/python/python.exe");
        fs::remove_file(c.data.join("state/compatibility.json")).unwrap();
        assert!(reset(&c, "voice-runtime-cpu").is_err());
        assert!(pending(&c).unwrap().is_some());
        assert!(root.join("runtimes/python/python.exe").exists());
        atomic_json(
            &c.data.join("state/compatibility.json"),
            &json!({"schema":1}),
        )
        .unwrap();
        let p = pending(&c).unwrap().unwrap();
        execute(
            &c,
            "voice-runtime-cpu",
            p["token"].as_str().unwrap(),
            &mut |_, _, _| {},
        )
        .unwrap();
        assert!(!root.join("runtimes/python").exists());
        remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn unknown_transaction_never_deletes_component_or_user_data() {
        let (root, c) = setup();
        put(&root, "runtimes/python/python.exe");
        put(&root, "data/history/user");
        atomic_json(
            &root.join("tmp/native-install.json"),
            &json!({"target":"data/history"}),
        )
        .unwrap();
        assert!(reset(&c, "voice-runtime-cpu")
            .unwrap_err()
            .contains("无法确认"));
        assert!(root.join("runtimes/python/python.exe").exists());
        assert!(root.join("data/history/user").exists());
        assert!(root.join("tmp/native-install.json").exists());
        remove_owned(&root, root.parent().unwrap()).unwrap();
    }
    #[test]
    fn known_broken_transaction_is_preserved_as_reset_evidence() {
        let (root, c) = setup();
        put(&root, "runtimes/python/python.exe");
        atomic_json(
            &root.join("tmp/native-install.json"),
            &json!({"target":"runtime-file-update","delta":null,"companions":[]}),
        )
        .unwrap();
        reset(&c, "voice-runtime-cpu").unwrap();
        let records = fs::read_dir(root.join("tmp/component-recovery"))
            .unwrap()
            .map(|r| r.unwrap().path())
            .collect::<Vec<_>>();
        assert_eq!(records.len(), 1);
        let evidence = resources::load(&records[0].join("evidence.json")).unwrap();
        assert_eq!(evidence["operation"], "reset");
        assert!(evidence["scan_scope"].is_null());
        assert!(records[0].join("native-install.json").exists());
        remove_owned(&root, root.parent().unwrap()).unwrap();
    }
}
