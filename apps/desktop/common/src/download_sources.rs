//! Download sources（下载来源）：与脚本共用配置，保持内容锁与安装收据不变。
use serde_json::Value;
use std::sync::OnceLock;

pub fn policy() -> &'static Value {
    static POLICY: OnceLock<Value> = OnceLock::new();
    POLICY.get_or_init(|| {
        serde_json::from_str(include_str!("../../../../config/download-sources.json"))
            .expect("随包下载来源配置无效")
    })
}

fn query_path(path: &str) -> String {
    let mut bytes = vec![];
    let mut source = path.as_bytes().iter().copied();
    while let Some(byte) = source.next() {
        if byte == b'%' {
            let pair: Vec<_> = source.by_ref().take(2).collect();
            if let Ok(value) = u8::from_str_radix(&String::from_utf8_lossy(&pair), 16) {
                bytes.push(value);
            } else {
                bytes.push(byte);
                bytes.extend(pair);
            }
        } else {
            bytes.push(byte);
        }
    }
    bytes
        .iter()
        .map(|byte| {
            if byte.is_ascii_alphanumeric() || b"-._~".contains(byte) {
                (*byte as char).to_string()
            } else {
                format!("%{byte:02X}")
            }
        })
        .collect()
}

pub fn candidates(url: &str) -> Vec<String> {
    // update.json（未独立签名的更新清单）只能通过原站建立信任。
    if url
        .split('?')
        .next()
        .unwrap_or(url)
        .ends_with("/update.json")
    {
        return vec![url.into()];
    }
    // GitHub（代码托管平台）安装计划与原生节点池共用配置，避免双重代理包装。
    if crate::download::github_source(url) {
        let mut result = vec![];
        if policy()["github_download"]["acceleration_enabled"] != false {
            if let Some(nodes) = policy()["github_download"]["nodes"].as_array() {
                let mut nodes = nodes
                    .iter()
                    .filter(|node| node["enabled"] == true && node["id"] != "github-direct")
                    .collect::<Vec<_>>();
                nodes.sort_by_key(|node| node["priority"].as_i64().unwrap_or(1000));
                for node in nodes {
                    if let Some(template) = node["template"].as_str() {
                        result.push(template.replace("{url}", url));
                    }
                }
            }
        }
        result.push(url.to_owned());
        result.dedup();
        return result;
    }
    let mut result = vec![];
    // Node.js（脚本环境）完整包沿用既有头文件镜像策略，内容仍按官方锁定摘要核验。
    for prefix in ["https://nodejs.org/download/release/", "https://nodejs.org/dist/"] {
        if let Some(path) = url.strip_prefix(prefix) {
            if let Some(mirror) = policy()["node_dist"].as_str() {
                result.push(format!("{}/{path}", mirror.trim_end_matches('/')));
            }
        }
    }
    for row in policy()["models"].as_array().unwrap() {
        if let Some(path) = url.strip_prefix(row["origin_prefix"].as_str().unwrap()) {
            result.push(format!(
                "https://modelscope.cn/api/v1/models/{}/repo?Revision={}&FilePath={}",
                row["repo_id"].as_str().unwrap(),
                row["revision"].as_str().unwrap(),
                query_path(path)
            ));
        }
    }
    for row in policy()["prefixes"].as_array().unwrap() {
        if let Some(path) = url.strip_prefix(row["origin_prefix"].as_str().unwrap()) {
            result.push(format!("{}{path}", row["mirror_prefix"].as_str().unwrap()));
        }
    }
    result.push(url.into());
    result.dedup();
    result
}

pub fn host(url: &str) -> &str {
    url.split("://")
        .nth(1)
        .unwrap_or(url)
        .split('/')
        .next()
        .unwrap_or("")
        .rsplit('@')
        .next()
        .unwrap_or("")
}

/// plan_sources（安装计划来源）：只投影域名，不暴露临时签名或认证信息。
pub fn plan_sources(item: &Value) -> Vec<String> {
    let mut urls = vec![];
    if item["source"]["transfer"]["kind"] == "npm_package" {
        urls.extend(
            policy()["npm_registries"]
                .as_array()
                .unwrap()
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_owned),
        );
    } else if item["source"]["platform"] == "huggingface" {
        if let Some(row) = item["files"]
            .as_array()
            .and_then(|rows| rows.iter().find(|row| row["asset"].is_null()))
        {
            urls.push(format!(
                "https://huggingface.co/{}/resolve/{}/{}",
                item["source"]["repo_id"].as_str().unwrap_or(""),
                item["source"]["revision"].as_str().unwrap_or(""),
                row["source_path"]
                    .as_str()
                    .or(row["path"].as_str())
                    .unwrap_or("")
            ));
        }
    } else if item["source"]["platform"] == "modelscope" {
        urls.push("https://modelscope.cn".into());
    } else {
        if let Some(url) = item["source"]["transfer"]["artifact"]["url"].as_str() {
            urls.push(url.into());
        }
        if let Some(rows) = item["source"]["transfer"]["artifacts"].as_array() {
            urls.extend(
                rows.iter()
                    .filter_map(|row| row["url"].as_str())
                    .map(str::to_owned),
            );
        }
    }
    let mut hosts = vec![];
    for url in urls {
        for candidate in candidates(&url) {
            let domain = host(&candidate).to_owned();
            if !hosts.contains(&domain) {
                hosts.push(domain);
            }
        }
    }
    hosts
}

#[cfg(test)]
mod tests {
    #[test]
    fn node_archives_use_shared_mirror_then_fixed_official_source() {
        let origin = "https://nodejs.org/download/release/v24.22.3/node-v24.22.3-win-x64.zip";
        assert_eq!(candidates(origin), vec!["https://npmmirror.com/mirrors/node/v24.22.3/node-v24.22.3-win-x64.zip", origin]);
    }
    use super::*;
    #[test]
    fn public_mirrors_preserve_origin_and_private_sources() {
        let origin = "https://download.pytorch.org/whl/cu128/torch.whl";
        assert_eq!(
            candidates(origin),
            vec![
                "https://mirror.sjtu.edu.cn/pytorch-wheels/cu128/torch.whl",
                origin
            ]
        );
        let private = "https://private.example/pkg.whl";
        assert_eq!(candidates(private), vec![private]);
        let manifest =
            "https://github.com/wet86y/voice-terminal/releases/latest/download/update.json";
        assert_eq!(candidates(manifest), vec![manifest]);
        assert!(!crate::download::github_source(manifest));
        assert!(!crate::download::github_source(&format!(
            "{manifest}?release=1"
        )));
    }
    #[test]
    fn model_mirror_keeps_original_revision_and_encodes_path() {
        let origin="https://huggingface.co/emotion2vec/emotion2vec_plus_base/resolve/b318240bfe67db81a8c572ecb37ce9c3759b81c9/probe/a%20b.bin";
        let rows = candidates(origin);
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[1], origin);
        assert!(rows[0].contains(
            "Revision=a4a780d91424116a2d46330c045336a6f62a66a1&FilePath=probe%2Fa%20b.bin"
        ));
        assert_eq!(
            candidates(&origin.replace("b318240bfe67db81a8c572ecb37ce9c3759b81c9", "different"))
                .len(),
            1
        );
    }
    #[test]
    fn emotion_modelscope_candidate_uses_pinned_domestic_revision_then_upstream_fallback() {
        let source_revision = "b318240bfe67db81a8c572ecb37ce9c3759b81c9";
        let mirror_revision = "a4a780d91424116a2d46330c045336a6f62a66a1";
        for path in [
            "model.pt",
            "config.yaml",
            "configuration.json",
            "tokens.txt",
        ] {
            let origin=format!("https://huggingface.co/emotion2vec/emotion2vec_plus_base/resolve/{source_revision}/{path}");
            let rows = candidates(&origin);
            assert_eq!(rows.len(), 2);
            assert_eq!(rows[1], origin);
            assert!(rows[0].starts_with(
                "https://modelscope.cn/api/v1/models/iic/emotion2vec_plus_base/repo?"
            ));
            assert!(rows[0].contains(&format!("Revision={mirror_revision}&FilePath={path}")));
        }
        let changed =
            "https://huggingface.co/emotion2vec/emotion2vec_plus_base/resolve/changed/model.pt";
        assert_eq!(candidates(changed), vec![changed.to_owned()]);
    }
    #[test]
    fn yamnet_uses_hf_mirror_proxy_then_locked_upstream() {
        let origin="https://huggingface.co/audiomagic/yamnet-onnx/resolve/f25b741c2f0bdc6d7e6db24b5fddda23347dbafd/yamnet.onnx";
        assert_eq!(candidates(origin),vec!["https://hf-mirror.net/audiomagic/yamnet-onnx/resolve/f25b741c2f0bdc6d7e6db24b5fddda23347dbafd/yamnet.onnx".to_owned(),origin.to_owned()]);
    }
    #[test]
    fn github_and_raw_assets_share_sdk_nodes_and_keep_canonical_source_last() {
        for url in [
            "https://github.com/example/project/releases/download/v1/asset.zip",
            "https://raw.githubusercontent.com/example/project/v1/weights.bin",
        ] {
            let sources = candidates(url);
            assert_eq!(sources.last().unwrap(), url);
            assert_eq!(sources.len(), 4);
            assert!(sources[0].starts_with("https://gh-proxy.org/https://"));
            assert!(sources
                .iter()
                .all(|source| source.matches("https://gh-proxy.org/").count() <= 1));
        }
    }
}
