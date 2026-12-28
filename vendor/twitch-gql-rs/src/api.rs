use std::time::Duration;

use base64::Engine;
use regex::Regex;
use reqwest::{Client, header::CONTENT_TYPE};
use serde_json::{json, Value};
use tokio::{time::{Instant, sleep}};

use crate::{error::{AuthError, TwitchError}, gql::playback_access_token};

const DEVICE_URL: &'static str = "https://id.twitch.tv/oauth2/device";
const TOKEN_URL: &'static str = "https://id.twitch.tv/oauth2/token";

#[derive(Debug, Clone)]
pub struct DeviceAuth {
    device_code: String,
    pub user_code: String,
    interval: u64,
    pub verification_uri: String,
    expires_in: u64
}

async fn validate (client: &Client, oauth: &str) -> Result<(String, String), TwitchError> {
    let url = "https://id.twitch.tv/oauth2/validate";
    let get_validate = client.get(url).header("Authorization", format!("OAuth {}", oauth)).send().await?;
    let get_validate: Value = get_validate.json().await?;
    if let Some(user_id) = get_validate.get("user_id").and_then(|s| s.as_str()) {
        if let Some(login) = get_validate.get("login").and_then(|s| s.as_str()) {
            return Ok((user_id.to_string(), login.to_string()));
        } else {
            return Err(TwitchError::TwitchError("Not found login".into()));
        }
    } else {
        return Err(TwitchError::TwitchError("Not found user_id".into()));
    }
}

pub async fn request_device_auth (client: &Client, client_id: &str) -> Result<DeviceAuth, TwitchError> {
    let payload = [
        ("client_id", client_id),
        ("scope", "")
    ];
    let response = client.post(DEVICE_URL).form(&payload).send().await?;
    if !response.status().is_success() {
        return Err(TwitchError::HttpError(response.status().as_u16()));
    }
    let response: Value = response.json().await?;
    let device_code = response.get("device_code").and_then(|s| s.as_str()).ok_or_else(|| TwitchError::MissingField("device_code".into()))?;
    let user_code = response.get("user_code").and_then(|s| s.as_str()).ok_or_else(|| TwitchError::MissingField("user_code".into()))?;
    let interval = response.get("interval").and_then(|s| s.as_u64()).ok_or_else(|| TwitchError::MissingField("interval".into()))?;
    let verification_uri = response.get("verification_uri").and_then(|s| s.as_str()).ok_or_else(|| TwitchError::MissingField("verification_uri".into()))?;
    let expires_in = response.get("expires_in").and_then(|s| s.as_u64()).ok_or_else(|| TwitchError::MissingField("expires_in".into()))?;
    Ok(DeviceAuth { device_code: device_code.to_string(), user_code: user_code.to_string(), interval: interval, verification_uri: verification_uri.to_string(), expires_in: expires_in })
}

pub async fn poll_device_auth (client: &Client, client_id: &str, device_auth: DeviceAuth) -> Result<(String, String, String), AuthError> {
    let payload = [
        ("client_id", client_id),
        ("device_code", &device_auth.device_code),
        ("grant_type", "urn:ietf:params:oauth:grant-type:device_code"),
    ];
    let expires_in = Instant::now() + Duration::from_secs(device_auth.expires_in);
    loop {
        if Instant::now() >= expires_in {
            return Err(AuthError::DeviceTokenExpired);
        }
        let status = client.post(TOKEN_URL).form(&payload).send().await?;
        let code = status.status().as_u16();
        if !status.status().is_success() && code != 400 {
            return Err(AuthError::TwitchError(TwitchError::HttpError(code)));
        }
        
        let status: Value = status.json().await?;
        if let Some(access_token) = status.get("access_token").and_then(|s| s.as_str()) {
            let user = validate(&client, &access_token).await?;
            return Ok((access_token.to_string(), user.0, user.1));
        } else {
            sleep(Duration::from_secs(device_auth.interval)).await;
        }
    }
}

async fn _watch_stream (client: &Client, channel_login: &str) -> Result<(), TwitchError> {
    let playback = playback_access_token(client, channel_login).await?;
    let url = format!("https://usher.ttvnw.net/api/channel/hls/{}.m3u8", channel_login);
    let get_available_qualities = client.get(url).query(&[("sig", &playback.signature), ("token", &playback.value)]).send().await?;
    let text = get_available_qualities.text().await?;
    if let Ok(json) = serde_json::from_str::<Value>(&text) {
        if let Some(error) = json.get(0).and_then(|s| s.get("error")) {
            return Err(TwitchError::TwitchError(error.to_string()));
        }
    }
    println!("{}", text);
    Ok(())
}

pub async fn get_spade_url (client: &Client, client_url: &str, channel_login: &str) -> Result<String, TwitchError> {
    let url = format!("{}/{}", client_url, channel_login);
    let html = client.get(&url).send().await?.text().await?;
    
    let settings_pattern = Regex::new(r#"src="(https://[\w.]+/config/settings\.[0-9a-f]{32}\.js)""#).unwrap();
    let spade_pattern = Regex::new(r#""(?:beacon|spade)_?url": ?"(https://[.\w\-/]+)""#).unwrap();
    
    if let Some(caps) = spade_pattern.captures(&html) {
        let spade_url = caps.get(1).unwrap().as_str();
        return Ok(spade_url.to_string());
    }
    if let Some(caps) = settings_pattern.captures(&html) {
        let settings_url = caps.get(1).unwrap().as_str();
        let settings_js = client.get(settings_url).send().await?.text().await?;
        if let Some(caps2) = spade_pattern.captures(&settings_js) {
            let spade_url = caps2.get(1).unwrap().as_str();
            return Ok(spade_url.to_string());
        } else {
            return Err(TwitchError::TwitchError("Error while spade_url extraction: step #2".into()));
        }
    } else {
        return Err(TwitchError::TwitchError("Error while spade_url extraction: step #1".into()));
    }
}

pub async fn send_watch (client: &Client, user_id: &str, channel_login: &str, broadcast_id: &str, channel_id: &str, game_name: Option<&str>, game_id: Option<&str>, spade_url: &str) -> Result<(), TwitchError> {
    let payload = json!([
        {
            "event": "minute-watched",
            "properties": {
                "broadcast_id": broadcast_id,
                "channel_id": channel_id,
                "channel": channel_login,
                "client_time": chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
                "game": game_name.unwrap_or_default(),
                "game_id": game_id.unwrap_or_default(),
                "hidden": false,
                "is_live": true,
                "live": true,
                "logged_in": true,
                "minutes_logged": 1,
                "muted": false,
                "user_id": user_id,
            }
        }
    ]);
    let payload = serde_json::to_vec(&payload)?;
    let base64_str = base64::engine::general_purpose::STANDARD.encode(&payload);
    let body = format!("data={}", urlencoding::encode(&base64_str));
    let send_watch = client.post(spade_url).body(body).header(CONTENT_TYPE, "application/x-www-form-urlencoded").send().await?;
    if send_watch.status().as_u16() == 204 {
        return Ok(());
    } else {
        return Err(TwitchError::TwitchError("Error while sending watch event".into()));
    }
}
/// 通过 HLS 播放列表 + 分片 HEAD 模拟观看（与 TwitchDropsMiner 的 send_watch 一致）：
/// 新版奖励活动 / 掉宝进度由播放侧计数，仅发 spade minute-watched 不再推进。
/// 首次会调用 PlaybackAccessToken + usher 获取最低画质媒体播放列表 URL 并缓存到 `cache`，
/// 后续 tick 只 GET 该媒体列表并并发 HEAD 所有分片。
pub async fn send_watch_hls_cached (client: &Client, channel_login: &str, cache: &mut Option<String>) -> Result<(), TwitchError> {
    for attempt in 0..2 {
        let stream_url = match cache.clone() {
            Some(u) => u,
            None => {
                let playback = playback_access_token(client, channel_login).await?;
                let usher_url = format!("https://usher.ttvnw.net/api/channel/hls/{}.m3u8", channel_login);
                let resp = client
                    .get(&usher_url)
                    .query(&[("sig", playback.signature.as_str()), ("token", playback.value.as_str())])
                    .header("Connection", "close")
                    .timeout(Duration::from_secs(12))
                    .send()
                    .await?;
                if !resp.status().is_success() {
                    return Err(TwitchError::HttpError(resp.status().as_u16()));
                }
                let qualities = resp.text().await?;
                let trimmed = qualities.trim_start();
                if trimmed.starts_with('[') {
                    return Err(TwitchError::TwitchError(format!("usher error: {}", trimmed.chars().take(160).collect::<String>())));
                }
                let url = qualities
                    .lines()
                    .map(str::trim)
                    .filter(|l| l.starts_with("http"))
                    .last()
                    .map(str::to_string)
                    .ok_or_else(|| TwitchError::MissingField("usher variant url".into()))?;
                *cache = Some(url.clone());
                url
            }
        };
        let playlist_resp = client
            .get(&stream_url)
            .header("Connection", "close")
            .timeout(Duration::from_secs(10))
            .send()
            .await?;
        let status = playlist_resp.status().as_u16();
        if status == 403 || status == 404 || status >= 500 {
            *cache = None;
            if attempt == 0 {
                continue;
            }
            return Err(TwitchError::HttpError(status));
        }
        if status >= 400 {
            return Err(TwitchError::HttpError(status));
        }
        let playlist = playlist_resp.text().await?;
        let chunks: Vec<String> = playlist
            .lines()
            .map(str::trim)
            .filter(|l| l.starts_with("http"))
            .map(str::to_string)
            .collect();
        if chunks.is_empty() {
            *cache = None;
            if attempt == 0 {
                continue;
            }
            return Err(TwitchError::MissingField("hls chunks".into()));
        }
        // 实测 5~6 个最近分片的 HEAD 已足以推进进度（15 个全 HEAD 请求量是 3 倍），上限取 6 个控制并发。
        let mut set = tokio::task::JoinSet::new();
        for chunk in chunks.into_iter().take(6) {
            let c = client.clone();
            set.spawn(async move {
                match c.head(&chunk).timeout(Duration::from_secs(6)).send().await {
                    Ok(r) => r.status().as_u16(),
                    Err(_) => 0,
                }
            });
        }
        let collect = async {
            let mut ok = 0u32;
            while let Some(res) = set.join_next().await {
                if let Ok(200) = res {
                    ok += 1;
                }
            }
            ok
        };
        let ok = tokio::time::timeout(Duration::from_secs(12), collect).await.unwrap_or(0);
        set.abort_all();
        if ok == 0 {
            *cache = None;
            if attempt == 0 {
                continue;
            }
            return Err(TwitchError::TwitchError("no HLS chunk HEAD succeeded".into()));
        }
        return Ok(());
    }
    Err(TwitchError::TwitchError("HLS watch failed".into()))
}

pub async fn send_watch_hls (client: &Client, channel_login: &str) -> Result<(), TwitchError> {
    let mut cache = None;
    send_watch_hls_cached(client, channel_login, &mut cache).await
}
