use std::{collections::{BinaryHeap, HashMap, HashSet, VecDeque}, sync::Arc, time::Duration};

use tokio::sync::{Mutex, Notify, watch::Receiver};

use futures_util::{SinkExt, StreamExt, stream};
use serde_json::{Value, json};
use tokio::time::sleep;
use tokio_tungstenite::{connect_async, tungstenite::Message};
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
async fn spawn_ws (auth_token: String, state: Arc<AppState>) {
    tokio::spawn(async move {
        loop {
            let (ws_stream, _) = match connect_async(WS_URL).await {
                Ok(stream) => stream,
                Err(e) => {
                    error!("WebSocket 连接失败：{e}，30 秒后重试……");
                    sleep(Duration::from_secs(30)).await;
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

                if !new_channels.is_empty() {
                    let topics: Vec<String> = new_channels.iter().map(|channel| format!("video-playback-by-id.{}", channel.channel_id)).collect();
                    let payload = json!({
                        "type": "LISTEN",
                        "data": {
                            "topics": topics,
                            "auth_token": auth_token
                        }
                    });
                    let payload = serde_json::to_string(&payload).expect("JSON 构造必然可序列化");
                    let payload = tokio_tungstenite::tungstenite::Message::Text(payload.into());
                    write.send(payload).await.unwrap_or_else(|e| warn!("向 WebSocket 发送订阅失败：{e}"));
                    send_channels.extend(new_channels);
                }

                if !delete_channels.is_empty() {
                    let delete_topics: Vec<String> = delete_channels.iter().map(|channel| format!("video-playback-by-id.{}", channel.channel_id)).collect();
                    let payload = json!({
                        "type": "UNLISTEN",
                        "data": {
                            "topics": delete_topics,
                            "auth_token": auth_token
                        }
                    });
                    let payload = serde_json::to_string(&payload).expect("JSON 构造必然可序列化");
                    let payload = tokio_tungstenite::tungstenite::Message::Text(payload.into());
                    write.send(payload).await.unwrap_or_else(|e| warn!("向 WebSocket 发送取消订阅失败：{e}"));
                    for delete in delete_channels {
                        send_channels.remove(&delete);
                    }
                };

                if let Some(msg) = read.next().await {
                    match msg {
                        Ok(Message::Text(text)) => {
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
                                    warn!("收到 WebSocket RECONNECT，正在重连……");
                                    break;
                                },
                                "RESPONSE" => {
                                    if let Some(err) = json.get("error").and_then(|e| e.as_str()) {
                                        if !err.is_empty() {
                                            error!("WebSocket RESPONSE 错误：{err}");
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
                        Ok(Message::Ping(ping)) => write.send(Message::Pong(ping)).await.unwrap_or_else(|e| error!("向 WebSocket 发送 PONG 失败：{e}")),
                        Ok(_) => {},
                        Err(e) => {
                            debug!("WebSocket 错误：{e}");
                            sleep(Duration::from_secs(UPDATE_TIME)).await;
                            break
                        } 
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