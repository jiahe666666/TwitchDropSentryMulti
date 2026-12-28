use std::{collections::{BinaryHeap, HashMap, HashSet, VecDeque}, sync::Arc, time::Duration};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::{Mutex, Notify, watch::Receiver};
use futures_util::{SinkExt, StreamExt, stream};
use serde_json::{Value, json};
use tokio::time::sleep;
use tokio_tungstenite::{client_async_tls_with_config, connect_async, tungstenite::Message, MaybeTlsStream, WebSocketStream};
use tracing::{debug, error, warn};
use twitch_gql_rs::{TwitchClient, structs::{Channels, DropCampaigns, GameDirectory}};

use crate::{r#static::{AppState, Channel, retry_backup}};

const UPDATE_TIME: u64 = 45;
const MAX_TOPICS: usize = 120;
const WS_URL: &'static str = "wss://pubsub-edge.twitch.tv/v1";

async fn check_channel_stream(client: Arc<TwitchClient>, channel: Channel) -> Option<Channel> {
    let stream_info = client.get_stream_info(&channel.channel_login).await.ok()?;
    if stream_info.stream.is_none() {
        return None;
    }

    match retry_backup(|| client.get_available_drops_for_channel(&channel.channel_id)).await {
        Ok(drops) if drops.viewerDropCampaigns.is_some() => Some(channel),
        Ok(_) => None,
        Err(e) => {
            error!("获取频道 {} 的可参与掉宝失败：{}", channel.channel_login, e);
            None
        }
    }
}

pub async fn filter_streams (client: Arc<TwitchClient>, campaigns_arc: Arc<Mutex<VecDeque<VecDeque<DropCampaigns>>>>, state: Arc<AppState>) {
    let campaigns = campaigns_arc.lock().await.clone();
    let mut priority_map = HashMap::new();
    let mut candidate_channels = Vec::new();

    for (game_idx, campaign_queue) in campaigns.iter().enumerate() {
        let base_prio = ((campaigns.len() - game_idx) * 10) as u32;
        for campaign in campaign_queue {
            priority_map.insert(campaign.id.clone(), base_prio);
            let campaign_details = match client.get_campaign_details(&campaign.id).await {
                Ok(details) => details,
                Err(e) => {
                    error!("获取活动 {} 的详情失败：{e}", campaign.id);
                    continue;
                }
            };
            if let Some(allow) = campaign_details.allow.channels {
                let mut allow_channels = state.allow_channels.lock().await;
                let allow: HashSet<Channels> = allow.into_iter().collect();
                allow_channels.insert(campaign.id.to_string(), allow.clone());
                drop(allow_channels);
                for channel in allow {
                    candidate_channels.push(Channel { 
                        channel_id: channel.id, 
                        channel_login: channel.name 
                    });
                }
            } else {
                let game_directory = match client.get_game_directory(&campaign_details.game.slug, 30, true).await {
                    Ok(directory) => directory,
                    Err(e) => {
                        error!("获取游戏分区 {} 的直播列表失败：{e}", campaign_details.game.slug);
                        continue;
                    }
                };
                let mut all_default = state.default_channels.lock().await;
                let game_directory: HashSet<GameDirectory> = game_directory.into_iter().collect();
                all_default.insert(campaign.id.to_string(), game_directory.clone());
                drop(all_default);
                for channel in game_directory {
                    candidate_channels.push(Channel { 
                        channel_id: channel.broadcaster.id, 
                        channel_login: channel.broadcaster.login 
                    });
                }
            }
        }
    }

    let mut cp_lock = state.campaign_priority.lock().await;
    *cp_lock = priority_map;
    drop(cp_lock);

    let channel_pool: HashSet<Channel> = stream::iter(candidate_channels)
        .map(|channel| {
            let client_clone = client.clone();
            async move { check_channel_stream(client_clone, channel).await }
        })
        .buffer_unordered(10)
        .filter_map(|res| async move { res })
        .take(MAX_TOPICS)
        .collect().await;

    let mut channel_pool_lock = state.channel_pool.lock().await;
    *channel_pool_lock = channel_pool;
    drop(channel_pool_lock);
    debug!("掉宝频道池已更新，共 {} 个频道", state.channel_pool.lock().await.len());
    spawn_ws(client.access_token.clone().expect("缺少 Access Token"), state.clone()).await;

    tokio::spawn(async move {
        loop {
            let channel_pool_lock = state.channel_pool.lock().await;
            let count = channel_pool_lock.len();
            drop(channel_pool_lock);
            if count < MAX_TOPICS {
                let mut to_add = HashSet::new();
                let campaigns = campaigns_arc.lock().await.clone();
                for campaign_queue in campaigns.iter() {
                    for campaign in campaign_queue {
                        let allow_snapshot: Option<Vec<Channels>> = {
                            let allow = state.allow_channels.lock().await;
                            allow.get(&campaign.id).map(|s| s.iter().cloned().collect())
                        };
                        if let Some(channels) = allow_snapshot {
                            for channel in channels {
                                if to_add.len() + count  >= MAX_TOPICS {
                                    break;
                                }

                                let stream_info = if let Ok(channel) = client.get_stream_info(&channel.name).await {
                                    channel
                                } else {
                                    continue;
                                };

                                if stream_info.stream.is_some() {
                                    let available_drops = match client.get_available_drops_for_channel(&channel.id).await {
                                        Ok(drops) => drops,
                                        Err(e) => {
                                            error!("获取 {} 的可参与掉宝失败：{e}", channel.name);
                                            continue;
                                        }
                                    };
                                    if available_drops.viewerDropCampaigns.is_some() {
                                        to_add.insert(Channel { channel_id: channel.id.clone(), channel_login: channel.name.clone() });
                                    }
                                }
                            }
                        } else {
                            let slug = match client.get_slug(&campaign.game.displayName).await {
                                Ok(slug) => slug,
                                Err(e) => {
                                    error!("获取游戏 {} 的 slug 失败：{e}", campaign.game.displayName);
                                    continue;
                                }
                            };
                            let game_directory = match client.get_game_directory(&slug, 30, true).await {
                                Ok(directory) => directory,
                                Err(e) => {
                                    error!("获取游戏分区 {} 的直播列表失败：{e}", slug);
                                    continue;
                                }
                            };
                            let game_directory: HashSet<GameDirectory> = game_directory.into_iter().collect();
                            {
                                let mut default_channels = state.default_channels.lock().await;
                                default_channels.insert(campaign.id.clone(), game_directory.clone());
                            }

                            for channel in &game_directory {
                                if to_add.len() + count >= MAX_TOPICS {
                                    break;
                                }

                                let stream_info = if let Ok(stream) = client.get_stream_info(&channel.broadcaster.login).await {
                                    stream
                                } else {
                                    continue;
                                };

                                if stream_info.stream.is_some() {
                                    let available_drops = match client.get_available_drops_for_channel(&channel.broadcaster.id).await {
                                        Ok(drops) => drops,
                                        Err(e) => {
                                            error!("获取 {} 的可参与掉宝失败：{e}", channel.broadcaster.login);
                                            continue;
                                        }
                                    };
                                    if available_drops.viewerDropCampaigns.is_some() {
                                        to_add.insert(Channel { channel_id: channel.broadcaster.id.clone(), channel_login: channel.broadcaster.login.clone() });
                                    }
                                }

                            }
                        }

                        if to_add.len() + count >= MAX_TOPICS {
                            break;
                        }

                    }   
                }

                let mut channel_pool_lock = state.channel_pool.lock().await;
                let mut cur = channel_pool_lock.len();
                for channel in to_add {
                    if cur >= MAX_TOPICS { 
                        break 
                    };
                    channel_pool_lock.insert(channel);
                    cur += 1;
                }
                drop(channel_pool_lock);
            }
            debug!("频道池定时补充检查完成");
            sleep(Duration::from_secs(UPDATE_TIME)).await
        }
    });
}

// WebSocket 逻辑
// 本机 DNS 会把 pubsub-edge.twitch.tv 解析到 127.0.0.1（直连必然 10061），
// 所以与 GQL 一样走本地代理：TCP 连代理 -> HTTP CONNECT 隧道 -> TLS 握手。
fn read_ws_proxy() -> Option<String> {
    if let Ok(p) = std::env::var("TWITCH_WS_PROXY") {
        let p = p.trim().to_string();
        if !p.is_empty() {
            return Some(p);
        }
    }
    if let Ok(s) = std::fs::read_to_string("lists/proxies.txt") {
        if let Some(line) = s.lines().map(str::trim).find(|l| !l.is_empty() && !l.starts_with('#')) {
            return Some(line.to_string());
        }
    }
    None
}

async fn connect_ws_via_proxy(proxy: &str) -> Result<WebSocketStream<MaybeTlsStream<TcpStream>>, String> {
    let u = url::Url::parse(proxy).map_err(|e| format!("proxy url: {e}"))?;
    let host = u.host_str().ok_or_else(|| "proxy host missing".to_string())?;
    let port = u.port().unwrap_or(8080);
    let mut stream = TcpStream::connect((host, port)).await.map_err(|e| format!("proxy connect {host}:{port}: {e}"))?;
    let req = "CONNECT pubsub-edge.twitch.tv:443 HTTP/1.1\r\nHost: pubsub-edge.twitch.tv:443\r\nProxy-Connection: keep-alive\r\n\r\n";
    stream.write_all(req.as_bytes()).await.map_err(|e| format!("proxy write: {e}"))?;
    let mut buf: Vec<u8> = Vec::with_capacity(1024);
    let mut tmp = [0u8; 512];
    loop {
        let n = stream.read(&mut tmp).await.map_err(|e| format!("proxy read: {e}"))?;
        if n == 0 {
            return Err("proxy closed during CONNECT".to_string());
        }
        buf.extend_from_slice(&tmp[..n]);
        if buf.windows(4).any(|w| w == b"\r\n\r\n") {
            break;
        }
        if buf.len() > 8192 {
            return Err("proxy CONNECT header too large".to_string());
        }
    }
    let head = String::from_utf8_lossy(&buf);
    let status = head.lines().next().unwrap_or("");
    if !status.contains(" 200") {
        return Err(format!("proxy CONNECT rejected: {status}"));
    }
    let (ws, _resp) = client_async_tls_with_config(WS_URL, stream, None, None)
        .await
        .map_err(|e| format!("ws tls handshake: {e}"))?;
    Ok(ws)
}

async fn connect_ws() -> Result<WebSocketStream<MaybeTlsStream<TcpStream>>, String> {
    match read_ws_proxy() {
        Some(proxy) => match connect_ws_via_proxy(&proxy).await {
            Ok(ws) => Ok(ws),
            Err(proxy_err) => match connect_async(WS_URL).await {
                Ok((ws, _)) => Ok(ws),
                Err(e) => Err(format!("proxy({proxy}): {proxy_err}; direct: {e}")),
            },
        },
        None => match connect_async(WS_URL).await {
            Ok((ws, _)) => Ok(ws),
            Err(e) => Err(format!("direct: {e}")),
        },
    }
}

async fn spawn_ws (auth_token: String, state: Arc<AppState>) {
    tokio::spawn(async move {
        let mut fail_streak = 0u32;
        loop {
            let ws_stream = match connect_ws().await {
                Ok(stream) => {
                    fail_streak = 0;
                    debug!("WebSocket 已连接（pubsub-edge）");
                    stream
                },
                Err(e) => {
                    fail_streak += 1;
                    if fail_streak == 1 || fail_streak % 10 == 0 {
                        warn!("WebSocket 连接失败（第 {fail_streak} 次）：{e}，60 秒后重试……");
                    } else {
                        debug!("WebSocket 连接失败：{e}");
                    }
                    sleep(Duration::from_secs(60)).await;
                    continue;
                }
            };
            let (mut write, mut read) = ws_stream.split();
            let mut send_channels: HashSet<Channel> = HashSet::new();
            loop {
                let channel_pool = state.channel_pool.lock().await;
                let new_channels: Vec<Channel> = channel_pool.iter().filter(|id| !send_channels.contains(*id)).cloned().collect();
                let delete_channels: Vec<Channel> = send_channels.iter().filter(|id| !channel_pool.contains(&id)).cloned().collect();
                drop(channel_pool);

                let mut send_failed = false;
                // Twitch pubsub 单条 LISTEN 过大时会以 1009(Size) 关闭连接，按 20 个 topic 分批
                const TOPIC_BATCH: usize = 20;
                if !new_channels.is_empty() {
                    for chunk in new_channels.chunks(TOPIC_BATCH) {
                        let topics: Vec<String> = chunk.iter().map(|channel| format!("video-playback-by-id.{}", channel.channel_id)).collect();
                        let payload = json!({
                            "type": "LISTEN",
                            "data": {
                                "topics": topics,
                                "auth_token": auth_token
                            }
                        });
                        let payload = serde_json::to_string(&payload).expect("JSON 构造必然可序列化");
                        let payload = tokio_tungstenite::tungstenite::Message::Text(payload.into());
                        if let Err(e) = write.send(payload).await {
                            debug!("向 WebSocket 发送订阅失败：{e}");
                            send_failed = true;
                            break;
                        }
                        send_channels.extend(chunk.iter().cloned());
                        sleep(Duration::from_millis(120)).await;
                    }
                }

                if !send_failed && !delete_channels.is_empty() {
                    for chunk in delete_channels.chunks(TOPIC_BATCH) {
                        let delete_topics: Vec<String> = chunk.iter().map(|channel| format!("video-playback-by-id.{}", channel.channel_id)).collect();
                        let payload = json!({
                            "type": "UNLISTEN",
                            "data": {
                                "topics": delete_topics,
                                "auth_token": auth_token
                            }
                        });
                        let payload = serde_json::to_string(&payload).expect("JSON 构造必然可序列化");
                        let payload = tokio_tungstenite::tungstenite::Message::Text(payload.into());
                        if let Err(e) = write.send(payload).await {
                            debug!("向 WebSocket 发送取消订阅失败：{e}");
                            send_failed = true;
                            break;
                        }
                        for delete in chunk {
                            send_channels.remove(delete);
                        }
                        sleep(Duration::from_millis(120)).await;
                    }
                };
                if send_failed {
                    sleep(Duration::from_secs(10)).await;
                    break;
                }

                match read.next().await {
                    Some(Ok(Message::Text(text))) => {
                        debug!("收到 WebSocket 消息：{text}");
                        let json: Value = match serde_json::from_str(&text) {
                            Ok(v) => v,
                            Err(e) => {
                                error!("解析 JSON 文本失败：{e}");
                                continue;
                            }
                        };
                        let msg_type = json.get("type").and_then(|t| t.as_str()).unwrap_or("");
                        match msg_type {
                            "PING" => {
                                debug!("收到 WebSocket PING，回复 PONG");
                                let pong = Message::Text("{\"type\":\"PONG\"}".into());
                                let _ = write.send(pong).await;
                                continue;
                            },
                            "PONG" => {continue;}
                            "RECONNECT" => {
                                debug!("收到 WebSocket RECONNECT，正在重连……");
                                sleep(Duration::from_secs(5)).await;
                                break;
                            },
                            "RESPONSE" => {
                                if let Some(err) = json.get("error").and_then(|e| e.as_str()) {
                                    if !err.is_empty() {
                                        warn!("WebSocket RESPONSE 错误：{err}");
                                    }
                                }
                                continue;
                            },
                            "MESSAGE" => {
                                if let Some(data) = json.get("data") {
                                    let topic = data.get("topic").and_then(|t| t.as_str()).unwrap_or_default();
                                    let message_str = data.get("message").and_then(|m| m.as_str()).unwrap_or_default();
                                    if let Ok(message_json) = serde_json::from_str::<Value>(message_str) {
                                        if let Some(viewers) = message_json.get("viewers").and_then(|v| v.as_u64()) {
                                            debug!("直播 {} 当前观众数 {}", topic, viewers);
                                            if viewers == 0 {
                                                if let Some(id_str) = topic.split('.').last() {
                                                    let mut channel_pool = state.channel_pool.lock().await;
                                                    channel_pool.retain(|channel| channel.channel_id != id_str);
                                                    send_channels.retain(|channel| channel.channel_id != id_str);
                                                }
                                            }
                                        } else {
                                            debug!("主题 {} 的消息中没有 viewers 字段", topic);
                                        }
                                    } else {
                                        error!("解析主题 {} 的消息 JSON 失败", topic);
                                    }
                                }
                            },
                            _ => { debug!("收到未知消息类型：{}", msg_type) }
                        }
                    },
                    Some(Ok(Message::Ping(ping))) => {
                        let _ = write.send(Message::Pong(ping)).await;
                    },
                    Some(Ok(Message::Close(frame))) => {
                        debug!("WebSocket 被服务端关闭：{:?}", frame);
                        sleep(Duration::from_secs(10)).await;
                        break;
                    },
                    Some(Ok(_)) => {},
                    Some(Err(e)) => {
                        debug!("WebSocket 错误：{e}");
                        sleep(Duration::from_secs(UPDATE_TIME)).await;
                        break;
                    },
                    None => {
                        debug!("WebSocket 连接已断开");
                        sleep(Duration::from_secs(10)).await;
                        break;
                    }
                }
            }
        }   
    });
}

#[derive(PartialEq, Eq, Clone)]
struct Priority {
    priority: u32,
    name: Channel
}

impl Ord for Priority {
    fn cmp (&self, other: &Self) -> std::cmp::Ordering {
        self.priority.cmp(&other.priority).then_with(|| self.name.channel_id.cmp(&other.name.channel_id))
    }
}

impl PartialOrd for Priority {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

async fn send_now_watched (mut stream_candidates_rx: Receiver<BinaryHeap<Priority>>, tx_now_watch: tokio::sync::watch::Sender<Option<Channel>>, notify: Arc<Notify>, tx_for_delete: tokio::sync::watch::Sender<Channel>) {
    tokio::spawn(async move {
        loop {
            if stream_candidates_rx.changed().await.is_ok() {
                let watch = stream_candidates_rx.borrow().clone();
                    if let Some(max) = watch.peek() {
                        debug!("推送观看频道：{}", max.name.channel_login);
                        // 清掉上一个频道遗留的 notify 许可，避免新频道刚推送就被当作"看完"删掉
                        while tokio::time::timeout(Duration::from_millis(5), notify.notified()).await.is_ok() {}
                        if let Err(e) = tx_now_watch.send(Some(Channel { channel_id: max.name.channel_id.to_string(), channel_login: max.name.channel_login.to_string() })) {
                            error!("推送观看频道 {} 失败：{e}", max.name.channel_login);
                        };
                        notify.notified().await;
                        debug!("已通知领取掉宝：{}", max.name.channel_login);

                        loop {
                            if let Err(e) = tx_for_delete.send(max.name.clone()) {
                                error!("发送已看频道 {} 的移除通知失败：{e}", max.name.channel_login);
                                sleep(Duration::from_secs(5)).await;
                                continue;
                            } else {
                                break;
                            }
                        }

                        sleep(Duration::from_secs(5)).await;
                        continue;
                    } else {
                        sleep(Duration::from_secs(5)).await;
                        continue;
                    }  
                
            }  
        }

    });
}

const ALLOW_TIER: u32 = 10_000;
const DEFAULT_TIER: u32 = 0;
const REWARD_TIER: u32 = 100_000;

pub async fn update_stream (tx_now_watch: tokio::sync::watch::Sender<Option<Channel>>, notify: Arc<Notify>, state: Arc<AppState>) {
    tokio::spawn(async move {
        let mut old_channel_pool: HashSet<Channel> = HashSet::new();
        let mut watched: HashSet<Channel> = HashSet::new();
        let mut empty_cycles = 0;

        let (stream_candidates_tx, stream_candidates_rx) = tokio::sync::watch::channel(BinaryHeap::new());
        let (tx_for_delete, mut rx_for_delete) = tokio::sync::watch::channel(Channel::default());

        send_now_watched(stream_candidates_rx, tx_now_watch, notify, tx_for_delete).await;

        let channel_to_delete = Arc::new(Mutex::new(Channel::default()));
        let channel_to_delete_clone = Arc::clone(&channel_to_delete);

        tokio::spawn(async move {
            loop {
                if rx_for_delete.changed().await.is_ok() {
                    let channel = rx_for_delete.borrow().clone();
                    debug!("待移除已看频道：{}", channel.channel_login);
                    *channel_to_delete.lock().await = channel;
                }
            }
        });

        loop {
            // 用快照而不是持有 Mutex 守卫，避免 45 秒等待期间阻塞奖励调度器/其他任务修改频道池
            let channel_pool = state.channel_pool.lock().await.clone();
            let allow_channels = state.allow_channels.lock().await.clone();
            let default_channels = state.default_channels.lock().await.clone();
            let campaign_priority = state.campaign_priority.lock().await.clone();

            let has_reward_target = !state.reward_targets.lock().await.is_empty();
            if channel_pool.is_empty() || (allow_channels.is_empty() && default_channels.is_empty() && !has_reward_target) {
                tokio::select! {
                    _ = sleep(Duration::from_secs(UPDATE_TIME)) => {},
                    _ = state.reward_notify.notified() => {},
                }
                continue;
            }

            let offline: Vec<Channel> = old_channel_pool.difference(&channel_pool).cloned().collect();
            for ch in offline {
                debug!("频道已下播：{}", ch.channel_login);
                watched.remove(&ch);
            }

            let just_watched = {
                let mut guard = channel_to_delete_clone.lock().await;
                if *guard != Channel::default() {
                    let ch = guard.clone();
                    *guard = Channel::default();
                    ch
                } else {
                    Channel::default()
                }
            };

            debug!("刚看过的频道：{}", just_watched.channel_login);
            if just_watched != Channel::default() {
                watched.insert(just_watched.clone());
            }
            
            let mut new_heap: BinaryHeap<Priority> = BinaryHeap::new();
            let reward_targets = state.reward_targets.lock().await.clone();
            for channel in channel_pool.iter() {
                let is_reward = reward_targets.contains(&channel.channel_id);
                if is_reward {
                    // 奖励活动目标频道：优先级最高，且不受 watched 限制（同一频道可能服务多个奖励活动）
                    new_heap.push(Priority {
                        priority: REWARD_TIER,
                        name: channel.clone(),
                    });
                    continue;
                }
                if watched.contains(channel) {
                    continue;
                }

                let mut prio = 0;

                for (camp_id, allow_set) in allow_channels.iter() {
                    if allow_set.iter().any(|s| s.id == channel.channel_id) {
                        let base = *campaign_priority.get(camp_id).unwrap_or(&0);
                        let current_prio = ALLOW_TIER + base;
                        if current_prio > prio { prio = current_prio; }
                    }
                }
            
                for (camp_id, def_set) in default_channels.iter() {
                    if def_set.iter().any(|s| s.broadcaster.id == channel.channel_id) {
                        let base = *campaign_priority.get(camp_id).unwrap_or(&0);
                        let current_prio = DEFAULT_TIER + base;
                        if current_prio > prio { prio = current_prio; }
                    }
                }

                if prio > 0 {
                    new_heap.push(Priority {
                        priority: prio,
                        name: channel.clone(),
                    });
                }
            }

            if new_heap.is_empty() {
                empty_cycles += 1;
                watched.clear();

                let pause = if empty_cycles >= 3 {
                    warn!("连续 3 轮未找到可看直播，暂停 45 秒后继续");
                    empty_cycles = 0;
                    Duration::from_secs(45)
                } else {
                    Duration::from_secs(UPDATE_TIME)
                };

                tokio::select! {
                    _ = sleep(pause) => {},
                    _ = state.reward_notify.notified() => {},
                }
                continue;
            }
            
            empty_cycles = 0;
            old_channel_pool = channel_pool.clone();
            let _ = stream_candidates_tx.send(new_heap);

            tokio::select! {
                _ = sleep(Duration::from_secs(UPDATE_TIME)) => {},
                _ = state.reward_notify.notified() => {},
            }
        }
    });
}