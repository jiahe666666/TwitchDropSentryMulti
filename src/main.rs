use std::{collections::{BTreeMap, HashMap, HashSet, VecDeque}, error::Error, path::Path, sync::Arc, time::{Duration, Instant}};

use indicatif::{MultiProgress, ProgressBar, ProgressStyle};
use rand::{RngExt, SeedableRng, rng, rngs::SmallRng, seq::{IndexedRandom, SliceRandom}};
use tokio::{fs::{self}, sync::{Mutex, Notify, mpsc::{self, UnboundedSender}}, time::sleep};
use tracing::{debug, info, error, warn, level_filters::LevelFilter};
use tracing_appender::rolling;
use tracing_subscriber::fmt::{time::ChronoLocal, writer::BoxMakeWriter};
use twitch_gql_rs::{TwitchClient, client_type::ClientType, error::ClaimDropError, structs::DropCampaigns};
use clap::Parser;
use futures_util::StreamExt;

mod r#static;
mod stream;
mod config;
mod webhook;

use crate::{config::*, r#static::*, stream::*, webhook::{WebhookSendFormat, webhook_message_worker}};

const STREAM_SLEEP: u64 = 59;
const WATCH_TICK: u64 = 20;
const MAX_COUNT: u64 = 3;

async fn create_client_inner (home_dir: &Path, random_proxy: &Option<String>, state: &AppState, client_type: &ClientType) -> Result<(), Box<dyn Error>> {
    let mut client = TwitchClient::new(client_type, random_proxy).await?;
    let mut count = 0;

    loop {
        count += 1;
        if count >= MAX_COUNT {
            warn!("认证失败：已达到最大重试次数（{MAX_COUNT}）。");
            return Ok(());
        }
        info!("正在开始 Twitch 设备授权（第 {count}/{MAX_COUNT} 次）[client_id={}]", client_type.client_id);
        let get_auth = client.request_device_auth().await?;
        println!("请在浏览器中打开以下链接完成授权：\n{}", get_auth.verification_uri);
        if !get_auth.verification_uri.is_empty() {
            println!("验证码：{}", get_auth.user_code);
        }
        match client.auth(get_auth).await {
            Ok(_) => break,
            Err(twitch_gql_rs::error::AuthError::DeviceTokenExpired) => {
                warn!("设备授权码已过期，正在重新申请（第 {count}/{MAX_COUNT} 次）……");
                continue
            },
            Err(twitch_gql_rs::error::AuthError::TwitchError(e)) => {
                error!("Twitch 在授权过程中返回错误：{e}");
                return Err(format!("{e}").into());
            }
        }
    }
    let path = home_dir.join(format!("{}.json", client.login.clone().expect("缺少登录名")));
    let path = Path::new(&path);
    if !path.exists() {
        client.save_file(&path).await?;
    }
    let client = TwitchClient::load_from_file(&path, random_proxy).await?;
    let login = client.login.clone().expect("缺少登录名");

    let mut accounts = state.accounts.lock().await;
    let already_exists = if let Some(accs) = &*accounts {
        accs.iter().any(|c| c.login.as_ref().map_or(false, |l| l == &login))
    } else {
        false
    };

    if already_exists {
        println!("账号 {} 已经添加过", login);
        return Ok(());
    }

    match & mut *accounts {
        Some(account) => account.push(Arc::new(client.clone())),
        None => *accounts = Some(vec![Arc::new(client.clone())])
    }
    Ok(())
}

async fn create_client (home_dir: &Path, proxies: &[String], state: &AppState) -> Result<(), Box<dyn Error>> {
    let random_proxy = proxies.choose(&mut rng()).cloned();

    // Twitch 已吊销部分 client_id（android_app / web 返回 400 invalid client），
    // 按可用性依次尝试：mobile_web -> smartbox -> web -> android_app
    let candidates = vec![
        ClientType::mobile_web(),
        ClientType::smartbox(),
        ClientType::web(),
        ClientType::android_app(),
    ];

    let mut last_err: Option<Box<dyn Error>> = None;
    for ct in &candidates {
        match create_client_inner(home_dir, &random_proxy, state, ct).await {
            Ok(()) => return Ok(()),
            Err(e) => {
                let msg = e.to_string();
                // 400 invalid client 为永久失效，网络抖动也应尝试下一个
                warn!("client_id {} 尝试失败（{}），尝试下一个…", ct.client_id, msg);
                last_err = Some(e);
                // 短暂等待避免对同一代理/服务端连续冲击
                sleep(Duration::from_millis(800)).await;
                continue;
            }
        }
    }
    if let Some(e) = last_err {
        error!("所有 client 类型均失败，最后错误：{e}");
        return Err(e);
    }
    Ok(())
}

fn group_campaigns (campaign: Vec<DropCampaigns>, current_id_to_index: &mut HashMap<String, usize>, current_grouped: &mut BTreeMap<usize, VecDeque<DropCampaigns>>) {
    let mut next_index: usize = 0;
    for obj in campaign {
        if obj.status == "EXPIRED" {
            continue;
        }
        let idx = *current_id_to_index.entry(obj.game.id.clone()).or_insert_with(|| {
            let i = next_index;
            next_index += 1;
            i
        });

        current_grouped.entry(idx).or_default().push_front(obj);
    }
}

#[derive(Debug, Parser)]
#[command(author, version, about = "Twitch 掉宝多账号挂机工具")]
struct Args {
    #[arg(short = 's', long = "sessions", default_value_t = 0, help = "批量创建的账号会话数量")]
    sessions: usize,
    #[arg(long = "debug", default_value_t = false, help = "开启调试日志")]
    debug: bool
}

#[tokio::main]
async fn main () -> Result<(), Box<dyn Error>> {
    let args = Args::parse();
    let level = if args.debug { LevelFilter::DEBUG } else { LevelFilter::INFO };

    let file_appender = rolling::never(".", "app.log");
    tracing_subscriber::fmt().with_writer(BoxMakeWriter::new(file_appender)).with_max_level(level).with_ansi(false).with_timer(ChronoLocal::new("%Y-%m-%d %H:%M:%S%.3f".into())).init();
    let home_dir = Path::new("data");
    if !home_dir.exists() {
        fs::create_dir_all(&home_dir).await?;
    }

    let config_path = home_dir.join("config.json");
    let config = if !config_path.exists() {
        let mut config = Config::new().await?;
        config.first_time_setup().await?;
        config.save(&config_path).await?;
        config
    } else {
        Config::load(&config_path).await?
    };

    config.configure_autostart()?;

    let mut proxies = config.load_proxies_list().await?;

    let mut rng = rng();
    proxies.shuffle(&mut rng);

    let delete_dir = Path::new("delete_accounts").to_path_buf();
    let mut entries = fs::read_dir(&home_dir).await?;
    let mut session_files: Vec<(std::time::SystemTime, std::path::PathBuf)> = Vec::new();
    while let Some(entry) = entries.next_entry().await? {
        let path = entry.path();
        if path.is_file() && path.extension().map_or(false, |s| s == "json" ) && path.file_name().unwrap_or_default() != "cache.json" && path.file_name().unwrap_or_default() != "config.json"  && path.file_name().unwrap_or_default() != "cash.json" {
            let mtime = entry.metadata().await.and_then(|m| m.modified())
                .unwrap_or(std::time::SystemTime::UNIX_EPOCH);
            session_files.push((mtime, path));
        }
    }
    // 最近写入的账号优先：即时签产出的 1-B 票与桥接器 TLS 匹配，
    // 否则按文件名顺序要扫过上万条旧票后才轮到有效账号。
    session_files.sort_by(|a, b| b.0.cmp(&a.0));
    let total_files = session_files.len();

    // 本地预过滤：只校验票据仍在时效窗口内的账号，避免为 2 万多个过期票据逐个发 GQL。
    let integ_path = std::env::var("KSD_INTEGRITY_FILE").unwrap_or_else(|_| "data/integrity.json".to_string());
    let integ_table: Option<serde_json::Value> = std::fs::read_to_string(&integ_path).ok().and_then(|s| serde_json::from_str(&s).ok());
    let now_ms = chrono::Utc::now().timestamp_millis();
    const MAX_TICKET_AGE_MS: i64 = 55 * 60 * 1000;
    let mut candidates: Vec<(std::path::PathBuf, Option<String>)> = Vec::new();
    let mut skipped_old = 0usize;
    for (_mtime, path) in session_files {
        let raw = match std::fs::read_to_string(&path) { Ok(r) => r, Err(_) => continue };
        let val: serde_json::Value = match serde_json::from_str(&raw) { Ok(v) => v, Err(_) => continue };
        let tok = val.get("access_token").and_then(|x| x.as_str()).unwrap_or("").to_string();
        if let Some(tbl) = &integ_table {
            let wt = tbl.get(&tok)
                .and_then(|e| e.get("cd"))
                .and_then(|c| c.as_str())
                .and_then(|s| serde_json::from_str::<serde_json::Value>(s).ok())
                .and_then(|v| v.get("workTime").and_then(|x| x.as_i64()));
            match wt {
                Some(w) if now_ms - w <= MAX_TICKET_AGE_MS && now_ms - w >= -600_000 => {}
                _ => { skipped_old += 1; continue; }
            }
        }
        let proxy = if proxies.is_empty() { None } else { Some(proxies[candidates.len() % proxies.len()].clone()) };
        candidates.push((path, proxy));
    }
    info!("账号文件 {} 个中，票据仍在时效窗口内待校验 {} 个（跳过过期/无票 {} 个）", total_files, candidates.len(), skipped_old);
    let load_results: Vec<(std::path::PathBuf, Result<Arc<TwitchClient>, String>)> = futures_util::stream::iter(candidates.into_iter().map(|(path, proxy)| {
        let delete_dir = delete_dir.clone();
        async move {
            let client = match TwitchClient::load_from_file(&path, &proxy).await {
                Ok(c) => c,
                Err(e) => return (path, Err(format!("加载失败：{e}"))),
            };
            let check = tokio::time::timeout(Duration::from_secs(12), client.get_campaign()).await;
            let err_msg = match check {
                Ok(Ok(_)) => None,
                Ok(Err(e)) => Some(e.to_string()),
                Err(_) => Some("校验超时(12s)".to_string()),
            };
            if let Some(msg) = err_msg {
                // 只有明确的账号凭据失效才移入待删除；Kasada 票 TLS 指纹不匹配 /
                // IntegrityCheckFailed / dropCampaigns:null / 502 / 网络抖动都不能当作废号，
                // 否则签名侧一次波动就会把几万个正常账号移出 data/。
                let fatal = msg.contains("401") || msg.contains("Unauthorized")
                    || msg.contains("invalid_token") || msg.contains("token_expired");
                if fatal {
                    if !delete_dir.exists() {
                        let _ = fs::create_dir_all(&delete_dir).await;
                    }
                    let new_path = delete_dir.join(path.file_name().unwrap_or_default());
                    let _ = client.save_file(&new_path).await;
                    let _ = fs::remove_file(&path).await;
                    return (path, Err(format!("FATAL：已移入待删除：{msg}")));
                }
                return (path, Err(format!("校验暂不可用：{msg}")));
            }
            (path, Ok(Arc::new(client)))
        }
    })).buffered(24).collect().await;
    let mut loaded_clients = Vec::new();
    for (path, res) in load_results {
        match res {
            Ok(c) => loaded_clients.push(c),
            Err(msg) => {
                if msg.starts_with("FATAL") {
                    error!("从文件 {} {}", path.display(), msg);
                } else {
                    warn!("从文件 {} {}，跳过且不删号", path.display(), msg);
                }
            }
        }
    }
    // 单机活跃账号上限：每个账号都要周期 GQL 轮询，几百个账号会把桥接器/代理打爆；
    // 默认只激活最新的 64 个有效账号（可用 MAX_ACTIVE_ACCOUNTS 调整）。
    let max_active: usize = std::env::var("MAX_ACTIVE_ACCOUNTS").ok().and_then(|s| s.parse().ok()).unwrap_or(64);
    if loaded_clients.len() > max_active {
        info!("有效账号 {} 个，按上限只激活前 {} 个（MAX_ACTIVE_ACCOUNTS）", loaded_clients.len(), max_active);
        loaded_clients.truncate(max_active);
    }
    info!("账号校验完成：成功加载 {} 个有效账号", loaded_clients.len());

    let global_state = Arc::new(AppState::default());
    if !loaded_clients.is_empty() {
        let mut accounts_lock = global_state.accounts.lock().await;
        *accounts_lock = Some(loaded_clients);
    }

    if args.sessions > 0 {
        println!("开始批量创建账号：共请求 {} 个会话", args.sessions);
        info!("批量创建会话开始：共请求 {} 个会话", args.sessions);

        for i in 1..=args.sessions {
            println!("[{}/{}] 正在创建新的账号会话……", i, args.sessions);
            info!("正在创建账号会话 {}/{}", i, args.sessions);

            if let Err(e) = create_client(&home_dir, &proxies, &global_state).await {
                println!("[{}/{}] 创建账号会话失败：{e}", i, args.sessions);
                error!("创建账号会话 {}/{} 失败：{e}", i, args.sessions);
            } else {
                println!("[{}/{}] 账号会话创建成功", i, args.sessions);
                info!("账号会话 {}/{} 创建成功", i, args.sessions);
            }
        }

        println!("批量创建账号完成：共处理 {} 个会话", args.sessions);
        info!("批量创建会话完成：共处理 {} 个会话", args.sessions);
    }

    let games = config.loaded_games().await?;

    let items = vec!["添加账号", "开始挂机"]; 
    loop {
        let accounts_lock = global_state.accounts.lock().await;
        let has_accounts = accounts_lock.as_ref().map_or(false, |accs| !accs.is_empty());
        drop(accounts_lock);

        let select = if !games.is_empty() && has_accounts {
            1
        } else if !has_accounts {
            0
        } else {
            dialoguer::Select::new().with_prompt("请选择操作").items(&items).default(0).interact()?
        };

        match select {
            0 => {
                create_client(&home_dir, &proxies, &global_state).await?
            },
            1 => {
                let clients = global_state.accounts.lock().await;
                let client = if let Some(accounts) = clients.clone() {
                    accounts.first().cloned().ok_or("未找到账号")?
                } else {
                    return Err("未找到账号")?;
                };
                drop(clients);

                let campaign = client.get_campaign().await?;
                let campaign = campaign.dropCampaigns;

                let mut id_to_index = HashMap::new();
                let mut grouped: BTreeMap<usize, VecDeque<DropCampaigns>> = BTreeMap::new();
                group_campaigns(campaign, &mut id_to_index, &mut grouped);

                main_logic(client, grouped, home_dir, &games, config.discord_webhook_url.clone(), &proxies, global_state.clone()).await?;
            },
            _ => {}
        } 
    }
}

async fn main_logic (client: Arc<TwitchClient> ,grouped: BTreeMap<usize, VecDeque<DropCampaigns>>, home_dir: &Path, games: &VecDeque<String>, webhook_url: String, proxies: &[String], global_state: Arc<AppState>) -> Result<(), Box<dyn Error>> {
    let query_games: VecDeque<VecDeque<DropCampaigns>> = if !games.is_empty() {
        games.iter().filter_map(|game_name| {
            let campaigns_for_game: VecDeque<DropCampaigns> = grouped.values().flat_map(|campaigns_vec| {
                campaigns_vec.iter().filter(|campaign| campaign.game.displayName.to_lowercase().trim() == game_name.to_lowercase().trim()).cloned()
            }).collect();

            if campaigns_for_game.is_empty() {
                None
            } else {
                Some(campaigns_for_game)
            }
        }).collect()
    } else {
        VecDeque::new()
    };

    if query_games.is_empty() && !games.is_empty() {
        info!("配置的游戏暂无进行中的旧式掉宝活动，仍会继续运行新版奖励活动任务并定时刷新……");
    }

    let current_campaigns = if !games.is_empty() {
        query_games
    } else {
        for (id, obj) in &grouped {
            for i in obj {
                println!("{} | {}", id, i.game.displayName);
            }
        }
        let input: usize = dialoguer::Input::new().with_prompt("请选择游戏（输入编号）").interact_text()?;
        let selected = grouped.get(&input).cloned().unwrap_or_default();
        vec![selected].into()
    };

    let (webhook_tx, webhook_rx) = mpsc::channel(10);
    let (drop_id_tx, mut drop_id_rx) = mpsc::unbounded_channel::<String>();
    let (channel_tx, channel_rx) = tokio::sync::watch::channel(Option::<Channel>::None);
    let channel_rx2 = channel_tx.subscribe();
    let reward_watch_rx = channel_tx.subscribe();

    let notify = Arc::new(Notify::new());
    let drop_campaigns = Arc::new(Mutex::new(current_campaigns.clone()));

    let clients = global_state.accounts.lock().await;
    let clients = if let Some(accounts) = clients.clone() {
        accounts
    } else {
        return Err("未找到账号")?;
    };

    let weebhook_is_active = if !webhook_url.is_empty() {
        webhook_message_worker(webhook_url, webhook_rx, proxies).await;
        true
    } else {
        false
    };
    // HLS 观看模拟只给前 N 个账号做（单个账号每 ~20s 需要 1 次播放列表 + 6 个分片 HEAD，
    // 几百个账号同时做会把代理与 Twitch CDN 打爆）；其余账号仍保留 spade 心跳。
    let hls_limit: usize = std::env::var("REWARD_HLS_ACCOUNTS").ok().and_then(|s| s.parse().ok()).unwrap_or(32);
    let hls_sem = Arc::new(tokio::sync::Semaphore::new(12));
    watch_sync(clients.clone(), channel_rx, notify.clone(), hls_sem, global_state.clone(), hls_limit).await;
    info!("观看同步任务已成功启动（HLS 模拟账号上限 {} 个）", hls_limit);
    drop_sync(clients.clone(), home_dir, channel_rx2, notify.clone(), webhook_tx, weebhook_is_active, global_state.clone()).await;
    info!("掉宝进度追踪已启动");
    sweep_claim_all(clients.clone(), drop_id_tx, global_state.clone()).await;
    filter_streams(client.clone(), drop_campaigns.clone(), global_state.clone()).await;
    info!("已开始筛选直播间");
    update_stream(channel_tx, notify.clone(), global_state.clone()).await;
    info!("直播优先级已更新");
    let reward_client = client.clone();
    let reward_state = global_state.clone();
    let reward_notify = notify.clone();
    let claim_clients: Vec<Arc<TwitchClient>> = clients.iter().take(hls_limit).cloned().collect();
    let games_priority: Vec<String> = games.iter().cloned().collect();
    tokio::spawn(async move {
        reward_watch_scheduler(reward_client, reward_watch_rx, reward_notify, reward_state, claim_clients, games_priority).await;
    });
    info!("新版奖励活动观看调度已启动");

    let pending_drops = Arc::new(Mutex::new(HashSet::new()));
    {
        let cache = global_state.drop_cache.lock().await.clone();
        let mut pd_lock = pending_drops.lock().await;

        for game_campaign in current_campaigns {
            for campaign in game_campaign {
                let mut campaign_details = match client.get_campaign_details(&campaign.id).await {
                    Ok(details) => details,
                    Err(e) => {
                        error!("获取活动 {}（{}）的详情失败：{e}", campaign.id, campaign.game.displayName);
                        continue;
                    }
                };
                for (_, claimed_drops) in &cache {
                    for drop_id_cache in claimed_drops {
                        if let Some(pos) = campaign_details.timeBasedDrops.iter().position(|d| d.id == *drop_id_cache) {
                            campaign_details.timeBasedDrops.remove(pos);
                        }
                    }
                }
                for drop in campaign_details.timeBasedDrops {
                    pd_lock.insert(drop.id);
                }
        }
        }
    }

    if !games.is_empty() {
        let games_clone = games.clone();
        let pending_drops_clone = pending_drops.clone();
        let global_state_clone = global_state.clone();

        let mut rng = rng();
        let mut rng = SmallRng::from_rng(&mut rng);
        tokio::spawn(async move {
            loop {
                let jitter = rng.random_range(15..=30);
                sleep(Duration::from_secs(jitter * 60)).await;
                info!("正在刷新活动数据……");
                let campaign_res = match client.get_campaign().await {
                    Ok(c) => c,
                    Err(e) => {
                        error!("刷新活动数据失败：{e}");
                        continue;
                    }
                };

                let campaign = campaign_res.dropCampaigns;
                let mut id_to_index = HashMap::new();
                let mut grouped: BTreeMap<usize, VecDeque<DropCampaigns>> = BTreeMap::new();
                group_campaigns(campaign, &mut id_to_index, &mut grouped);

                let new_query_games: VecDeque<VecDeque<DropCampaigns>> = games_clone.iter().filter_map(|game_name| {
                    let campaigns_for_game: VecDeque<DropCampaigns> = grouped.values().flat_map(|campaigns_vec| {
                        campaigns_vec.iter().filter(|campaign| campaign.game.displayName.to_lowercase().trim() == game_name.to_lowercase().trim()).cloned()
                    }).collect();
                
                    if campaigns_for_game.is_empty() {
                        None
                    } else {
                        Some(campaigns_for_game)
                    }
                }).collect();

                if new_query_games.is_empty() {
                    info!("配置的游戏暂无进行中的活动，15-30 分钟后再次检查……");
                    continue;
                }

                let mut priority_map = HashMap::new();
                for (game_idx, campaign_queue) in new_query_games.iter().enumerate() {
                    let base_prio = ((new_query_games.len() - game_idx) * 10) as u32;
                    for camp in campaign_queue {
                        priority_map.insert(camp.id.clone(), base_prio);
                    }
                }

                {
                    let mut lock = global_state_clone.campaign_priority.lock().await;
                    *lock = priority_map;
                }

                {
                    let mut lock = drop_campaigns.lock().await;
                    *lock = new_query_games.clone();
                }

                let cache = global_state_clone.drop_cache.lock().await.clone();
                let mut new_pending = HashSet::new();

                for game_campaign in new_query_games {
                    for camp in game_campaign {
                        if let Ok(mut campaign_details) = client.get_campaign_details(&camp.id).await {
                            if let Some(allow) = &campaign_details.allow.channels {
                                let mut allow_lock = global_state_clone.allow_channels.lock().await;
                                let allow_set = allow.clone().into_iter().collect();
                                allow_lock.insert(camp.id.clone(), allow_set);
                            }

                            for (_, claimed_drops) in &cache {
                                for drop_id_cache in claimed_drops {
                                    if let Some(pos) = campaign_details.timeBasedDrops.iter().position(|d| d.id == *drop_id_cache) {
                                        campaign_details.timeBasedDrops.remove(pos);
                                    }
                                }
                            }
                            for drop in campaign_details.timeBasedDrops {
                                new_pending.insert(drop.id);
                            }
                        }
                    }
                }

                let mut pd_lock = pending_drops_clone.lock().await;
                pd_lock.extend(new_pending);
            }
        });
    }

    let mut empty_notified = false;
    while let Some(drop_id) = drop_id_rx.recv().await {
        let mut pd_lock = pending_drops.lock().await;
        if pd_lock.remove(&drop_id) {
            info!("掉宝 {} 已处理（剩余：{}）", drop_id, pd_lock.len());
            empty_notified = false;
        }

        if pd_lock.is_empty() {
            if games.is_empty() {
                info!("✅ 所选游戏的掉宝已全部领取！");
                break;
            } else if !empty_notified {
                info!("✅ 当前已知掉宝已全部领取！等待新活动中……");
                empty_notified = true;
            }
        }
    }
    Ok(())
}

async fn watch_sync (clients: Vec<Arc<TwitchClient>>, rx: tokio::sync::watch::Receiver<Option<Channel>>, notify: Arc<Notify>, hls_sem: Arc<tokio::sync::Semaphore>, state: Arc<AppState>, hls_limit: usize) {
    for (client_idx, client) in clients.into_iter().enumerate() {
        let do_hls = client_idx < hls_limit;
        let notify = notify.clone();
        let hls_sem = hls_sem.clone();
        let state = state.clone();
        let mut watch_rx = rx.clone();
        tokio::spawn(async move {
            let mut old_stream_name = String::new();
            let mut now_watching_stream: Option<(String, String, String)> = None;
            let mut hls_cache: Option<String> = None;
            let mut last_hls_ok: Option<Instant> = None;
            let mut last_spade: Option<Instant> = None;
            let mut tick_rng = { let mut r = rng(); SmallRng::from_rng(&mut r) };
            loop {
                let watching = {
                    let current = watch_rx.borrow();
                    current.clone()
                };

                let watching = match watching {
                    Some(w) => w,
                    None => {
                        tokio::select! {
                            _ = watch_rx.changed() => {},
                            _ = sleep(Duration::from_secs(STREAM_SLEEP)) => {},
                        };
                        continue;
                    }
                };

                if old_stream_name.is_empty() || old_stream_name != watching.channel_login {
                    info!("正在观看频道 {}", watching.channel_login);
                    old_stream_name = watching.channel_login.clone();
                    now_watching_stream = None;
                    hls_cache = None;
                    last_hls_ok = None;
                    last_spade = None;
                }

                let (stream_id, game_name, game_id) = match &now_watching_stream {
                    Some(s) => s.clone(),
                    None => {
                        // 同一频道所有账号共享 20 秒直播信息缓存；缓存过期时只放一个账号去拉，其余复用
                        let mut cache = state.stream_info_cache.lock().await;
                        let fresh = cache
                            .get(&watching.channel_login)
                            .filter(|(t, _)| t.elapsed() < Duration::from_secs(20))
                            .map(|(_, v)| v.clone());
                        let info_opt = if let Some(v) = fresh {
                            v
                        } else {
                            match client.get_stream_info(&watching.channel_login).await {
                                Ok(info) => {
                                    let val = info.stream.map(|s| (s.id, info.broadcastSettings.game.name, info.broadcastSettings.game.id));
                                    cache.insert(watching.channel_login.clone(), (Instant::now(), val.clone()));
                                    let cutoff = Duration::from_secs(90);
                                    cache.retain(|_, (t, _)| t.elapsed() < cutoff);
                                    val
                                }
                                Err(e) => {
                                    drop(cache);
                                    error!("获取频道 {} 的直播信息失败：{e}", watching.channel_login);
                                    continue;
                                }
                            }
                        };
                        drop(cache);
                        if let Some(data) = info_opt {
                            now_watching_stream = Some(data.clone());
                            data
                        } else {
                            debug!("直播间未开播：{}", watching.channel_login);
                            notify.notify_one();
                            tokio::select! {
                                _ = watch_rx.changed() => {},
                                _ = sleep(Duration::from_secs(STREAM_SLEEP)) => {},
                            };
                            continue;
                        }
                    }
                };

                // 新版掉宝/奖励活动由播放侧计数：每 ~20s 用 HLS 播放列表 + 分片 HEAD 模拟观看
                if do_hls {
                    let hls_res = {
                        let _permit = tokio::select! {
                            p = hls_sem.acquire() => match p {
                                Ok(p) => p,
                                Err(_) => continue,
                            },
                            _ = watch_rx.changed() => continue,
                        };
                        client.send_watch_hls_cached(&watching.channel_login, &mut hls_cache).await
                    };
                    match hls_res {
                        Ok(_) => {
                            last_hls_ok = Some(Instant::now());
                            state.hls_ok_at.lock().await.insert(watching.channel_login.clone(), Instant::now());
                        }
                        Err(e) => {
                            state.hls_fail_at.lock().await.insert(watching.channel_login.clone(), Instant::now());
                            // 32 个账号的 HLS tick 可能同时失败，全局每 5 分钟只打一条 WARN
                            static LAST_HLS_WARN: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
                            let now_s = std::time::SystemTime::now()
                                .duration_since(std::time::UNIX_EPOCH)
                                .map(|d| d.as_secs())
                                .unwrap_or(0);
                            let prev = LAST_HLS_WARN.load(std::sync::atomic::Ordering::Relaxed);
                            let allow = now_s.saturating_sub(prev) >= 300
                                && LAST_HLS_WARN.compare_exchange(
                                    prev, now_s,
                                    std::sync::atomic::Ordering::Relaxed,
                                    std::sync::atomic::Ordering::Relaxed,
                                ).is_ok();
                            if allow {
                                warn!("频道 {} HLS 观看模拟失败：{e}", watching.channel_login);
                            } else {
                                debug!("频道 {} HLS 观看模拟失败：{e}", watching.channel_login);
                            }
                        }
                    }
                }

                // 保留原有 minute-watched 上报（约每 55s 一次，兼容旧掉宝）
                let send_spade = last_spade.map(|t| t.elapsed() >= Duration::from_secs(55)).unwrap_or(true);
                if send_spade {
                    last_spade = Some(Instant::now());
                    if let Err(e) = client.send_watch(&watching.channel_login, &stream_id, &watching.channel_id, Some(&game_name), Some(&game_id)).await {
                        debug!("发送频道 {} 的观看心跳失败：{e}", watching.channel_login);
                    }
                }

                let _ = last_hls_ok;
                // 加 0~4s 随机抖动，避免 32 个账号同时打同一 HLS 播放列表被 CDN 限流
                let tick_ms = WATCH_TICK * 1000 + tick_rng.random_range(0..4000u64);
                tokio::select! {
                    _ = watch_rx.changed() => {},
                    _ = sleep(Duration::from_millis(tick_ms)) => {},
                }
            }
        });
    }
}

async fn drop_sync(clients: Vec<Arc<TwitchClient>>, home_dir: &Path, rx_watch: tokio::sync::watch::Receiver<Option<Channel>>, notify: Arc<Notify>, webhook_tx: mpsc::Sender<WebhookSendFormat>, webhook_is_active: bool, state: Arc<AppState>) {
    let cache_path = home_dir.join("cache.json");
    let old_cache_path = home_dir.join("cash.json");

    if old_cache_path.exists() {
        if let Err(e) = fs::rename(&old_cache_path, &cache_path).await {
            error!("重命名缓存文件失败：{e}");
        }
    }

    if !cache_path.exists() {
        if let Err(e) = fs::write(&cache_path, "{}").await {
            error!("创建缓存文件 {} 失败：{e}", cache_path.display());
        }
    } else {
        match fs::read_to_string(&cache_path).await {
            Ok(cache_str) => match serde_json::from_str::<HashMap<String, HashSet<String>>>(&cache_str) {
                Ok(cache_vec) => {
                    let mut cache = state.drop_cache.lock().await;
                    *cache = cache_vec;
                }
                Err(e) => {
                    error!("缓存文件 {} 已损坏，将使用空缓存启动：{e}", cache_path.display());
                }
            },
            Err(e) => {
                error!("读取缓存文件 {} 失败，将使用空缓存启动：{e}", cache_path.display());
            }
        }
    }
    let _ = state.cache_path.set(cache_path);

    let bars = Arc::new(MultiProgress::new());

    for client in clients {
        let notify = notify.clone();
        let webhook_tx = webhook_tx.clone();
        let bars = bars.clone();
        let state_clone = state.clone();
        let mut rx_watch_clone = rx_watch.clone();
        let init_delay_ms = rng().random_range(0..40000u64);

        tokio::spawn(async move {
            // 错开各账号首次请求时间，避免上百账号同时打爆桥接器
            sleep(Duration::from_millis(init_delay_ms)).await;
            //进度条
            let bar = bars.add(ProgressBar::new(1));
            bar.set_style(ProgressStyle::with_template("[{bar:40.cyan/blue}] {percent:.1}% ({pos}/{len} 分钟) {msg}").expect("创建进度条样式失败"));
            bar.set_message("初始化中……");
            bar.enable_steady_tick(Duration::from_millis(500));

            let mut last_message = String::new();
            let mut last_drop_id = String::new();
            let mut last_channel_login = String::new();

            loop {
                let watching = {
                    let current = rx_watch_clone.borrow();
                    current.clone()
                };

                let watching = match watching {
                    Some(w) => w,
                    None => {
                        tokio::select! {
                            _ = rx_watch_clone.changed() => {},
                            _ = sleep(Duration::from_secs(60)) => {},
                        };
                        continue;
                    }
                };

                // 切频道时各账号错开 0~5 秒再查进度，避免同一瞬间几十个请求同时打到桥接器
                if watching.channel_login != last_channel_login {
                    last_channel_login = watching.channel_login.clone();
                    let d = { let mut r = rand::rng(); r.random_range(0..5000u64) };
                    sleep(Duration::from_millis(d)).await;
                }

                let drop_progress = match client.get_current_drop_progress_on_channel(&watching.channel_login).await {
                    Ok(progress) => progress,
                    Err(e) => {
                        // 502 / 超时多为代理或上游偶发抖动，稍等重试一次再报错
                        sleep(Duration::from_millis(1500)).await;
                        match client.get_current_drop_progress_on_channel(&watching.channel_login).await {
                            Ok(progress) => progress,
                            Err(e2) => {
                                error!("获取频道 {} 的掉宝进度失败：{e2}（首次：{e}）", watching.channel_login);
                                tokio::select! {
                                    _ = rx_watch_clone.changed() => {},
                                    _ = sleep(Duration::from_secs(60)) => {},
                                };
                                continue;
                            }
                        }
                    }
                };
                debug!("{:?}", drop_progress);

                let current_minutes = drop_progress.currentMinutesWatched;
                let required_minutes = drop_progress.requiredMinutesWatched;
                let has_active_drop = !drop_progress.dropID.is_empty();
                let tracked_drop_id = drop_progress.dropID.clone();
                let is_reward_target = state_clone.reward_targets.lock().await.contains(&watching.channel_id);

                // 奖励活动目标频道即使没有旧式掉宝也要持续观看，由 reward_watch_scheduler 负责释放
                let leave_channel = !has_active_drop && !is_reward_target;

                let message = if leave_channel {
                    "暂无可刷掉宝 • 等待中……"
                } else if !has_active_drop && is_reward_target {
                    "奖励活动观看中……"
                } else if required_minutes > 0 && current_minutes >= required_minutes {
                    "✅ 可领取了！"
                } else {
                    "观看中"
                };

                if webhook_is_active && last_message != message {
                    let progress_percent = if required_minutes > 0 {
                        ((current_minutes as f64 / required_minutes as f64) * 100.0) as u8
                    } else { 0 };

                    let progress_text = format!("{}分钟 / {}分钟", current_minutes, required_minutes);

                    let (game_name, game_avatar_url) = if drop_progress.dropID.is_empty() {
                        ("暂无".to_string(), "None".to_string())
                    } else {
                        let inv = match client.get_inventory().await {
                            Ok(i) => i,
                            Err(e) => {
                                error!("获取 {} 的库存失败：{e}", client.login.clone().unwrap_or_default());
                                continue;
                            }
                        };
                        if let Some(found) = inv.inventory.dropCampaignsInProgress.as_ref().and_then(|campaigns| {
                            campaigns.iter().find(|campaign| {
                                campaign.timeBasedDrops.iter().any(|time_based| {
                                    time_based.id == drop_progress.dropID
                                })
                            })
                        }) {
                            (found.game.name.clone(), found.imageURL.clone())   
                        } else {
                            (drop_progress.game.map(|game| game.displayName).unwrap_or_else(|| "未知".to_string()), "None".to_string())
                        }
                    };

                    let payload = WebhookSendFormat {
                        twitch_name: client.login.clone().unwrap_or("未知账号".to_string()),
                        game_name,
                        game_avatar_url,
                        streamer_name: watching.channel_login.clone(),
                        progress_percent,
                        progress_text,
                        status: message.to_string()
                    };
                    let _ = webhook_tx.send(payload).await;
                }

                last_message = message.to_string();

                let message = format!("{} | {}", client.login.clone().unwrap_or_default(), message);
            
                if leave_channel || tracked_drop_id.is_empty() {
                    last_drop_id = String::new()
                } else if tracked_drop_id != last_drop_id {
                    last_drop_id = tracked_drop_id.clone();
                    bar.set_position(0);
                    bar.set_length(required_minutes.max(1));
                    bar.set_message(message);
                } else {
                    bar.set_message(message);
                }
            
                bar.set_length(required_minutes.max(1));
                bar.set_position(current_minutes);
            
                if leave_channel {
                    debug!("{} 上暂无可刷掉宝，从候选池中释放", watching.channel_login);
                    notify.notify_one();
                    let mut channel_pool_lock = state_clone.channel_pool.lock().await;
                    channel_pool_lock.retain(|c| c.channel_id != watching.channel_id);
                }

                tokio::select! {
                    _ = rx_watch_clone.changed() => {},
                    _ = sleep(Duration::from_secs(60)) => {},
                }
            }
        });
    }
}

async fn sweep_claim_all(clients: Vec<Arc<TwitchClient>>, drop_id_tx: UnboundedSender<String>, state: Arc<AppState>) {
    for client in clients {
        let drop_id_tx = drop_id_tx.clone();
        let state = state.clone();
        tokio::spawn(async move {
            let init_ms = { let mut r = rand::rng(); r.random_range(0..150000u64) };
            sleep(Duration::from_millis(init_ms)).await;
            loop {
                sleep(Duration::from_secs({ let mut r = rand::rng(); 240 + r.random_range(0..30u64) })).await;

                let inv = match client.get_inventory().await {
                    Ok(inv) => inv,
                    Err(e) => {
                        error!("轮询领取：获取 {} 的库存失败：{e}", client.login.clone().unwrap_or_default());
                        continue;
                    }
                };
                if let Some(campaigns) = inv.inventory.dropCampaignsInProgress {
                    for campaign in campaigns {
                        for drop in campaign.timeBasedDrops {
                            let ready = drop.requiredMinutesWatched > 0 && drop.self_drop.currentMinutesWatched >= drop.requiredMinutesWatched;
                            if !ready || drop.self_drop.isClaimed { continue; }
                            if let Some(instance_id) = drop.self_drop.dropInstanceID {
                                claim_now_or_queue(client.clone(), drop.id.clone(), instance_id, &drop_id_tx, &state).await;
                            } else { 
                                continue 
                            };
                        }
                    }
                } else { 
                    continue 
                };
            }
        });
    }
}

async fn persist_drop_cache(state: &AppState) {
    if let Some(path) = state.cache_path.get() {
        let json_str = {
            let cache = state.drop_cache.lock().await;
            match serde_json::to_string(&*cache) {
                Ok(s) => s,
                Err(e) => {
                    error!("序列化掉宝缓存失败：{e}");
                    return;
                }
            }
        };
        if let Err(e) = fs::write(path, json_str).await {
            error!("写入缓存文件 {} 失败：{e}", path.display());
        }
    }
}

async fn claim_now_or_queue(client: Arc<TwitchClient>, drop_id: String, instance_id: String, drop_id_tx: &UnboundedSender<String>, state: &AppState) {
    let user_id = client.user_id.clone().unwrap_or_default();

    match client.claim_drop(&instance_id).await {
        Ok(_) | Err(ClaimDropError::DropAlreadyClaimed) => {
            info!("✅ 已领取掉宝 {drop_id}（{}）", client.login.clone().unwrap_or_default());

            let mut cache = state.drop_cache.lock().await;
            cache.entry(user_id).or_default().insert(drop_id.clone());
            drop(cache);
            
            persist_drop_cache(state).await;

            let _ = drop_id_tx.send(drop_id);
        },
        Err(e) => {
            error!("领取掉宝 {drop_id}（{}）失败：{e}", client.login.clone().unwrap_or_default());
        }
    }
}
// ---------------------------------------------------------------------------
// 新版奖励活动（Rewards / Collections）观看调度
// ---------------------------------------------------------------------------

async fn release_reward_channel(state: &Arc<AppState>, ch: &Channel) {
    state.reward_targets.lock().await.remove(&ch.channel_id);
    state.channel_pool.lock().await.remove(ch);
}

// 已写入 rewards_codes.jsonl 的 (account, campaign_id, reward_id)：防止达标取码重复追加。
static CODE_SEEN: std::sync::OnceLock<tokio::sync::Mutex<HashSet<(String, String, String)>>> = std::sync::OnceLock::new();

fn code_seen_set() -> &'static tokio::sync::Mutex<HashSet<(String, String, String)>> {
    CODE_SEEN.get_or_init(|| {
        let mut set = HashSet::new();
        if let Ok(txt) = std::fs::read_to_string("rewards_codes.jsonl") {
            for line in txt.lines() {
                if let Ok(v) = serde_json::from_str::<serde_json::Value>(line) {
                    let acc = v.get("account").and_then(|x| x.as_str()).unwrap_or("").to_string();
                    let cid = v.get("campaign_id").and_then(|x| x.as_str()).unwrap_or("").to_string();
                    let rid = v.get("reward_id").and_then(|x| x.as_str()).unwrap_or("").to_string();
                    if !acc.is_empty() && !cid.is_empty() && !rid.is_empty() {
                        set.insert((acc, cid, rid));
                    }
                }
            }
        }
        tokio::sync::Mutex::new(set)
    })
}

async fn claim_reward_groups(
    clients: Vec<Arc<TwitchClient>>,
    campaign_id: String,
    group_id: String,
    group_name: String,
    rewards: Vec<(String, String)>,
) {
    let total = clients.len();
    let results: Vec<(Result<Vec<String>, String>,)> = futures_util::stream::iter(clients.into_iter().map(|client| {
        let cid = campaign_id.clone();
        let gid = group_id.clone();
        let gname = group_name.clone();
        let rewards = rewards.clone();
        async move {
            let uid = client.user_id.clone().unwrap_or_default();
            if uid.is_empty() {
                return (Err("no user_id".to_string()),);
            }
            let inst = format!("{uid}#{cid}#{gid}");
            let claim_res = match client.claim_drop(&inst).await {
                Ok(_) => Ok(()),
                Err(ClaimDropError::DropAlreadyClaimed) => Ok(()),
                Err(e) => Err(e.to_string()),
            };
            if let Err(e) = claim_res {
                return (Err(e),);
            }
            // 领取成功后立刻用 RewardCodeModal 查询兑换码，写入项目根 rewards_codes.jsonl
            let login = client.login.clone().unwrap_or_default();
            let mut lines = Vec::new();
            for (rid, rname) in &rewards {
                match client.get_reward_code(&cid, rid).await {
                    Ok(Some(code)) => {
                        let raw = code.value.trim().to_string();
                        let clean = raw.trim_end_matches(',').trim().to_string();
                        let line = serde_json::json!({
                            "at": chrono::Utc::now().to_rfc3339(),
                            "account": login,
                            "user_id": uid,
                            "campaign_id": cid,
                            "reward_group_id": gid,
                            "reward_group": gname,
                            "reward_id": rid,
                            "reward_name": rname,
                            "code": raw,
                            "code_clean": clean,
                            "expires_at": code.expiresAt,
                        }).to_string();
                        // 去重：同一账号/活动/奖励只写一次
                        let key = (login.clone(), cid.clone(), rid.clone());
                        let fresh = { code_seen_set().lock().await.insert(key) };
                        if fresh {
                            lines.push(line);
                        }
                    }
                    Ok(None) => {
                        debug!("奖励「{rname}」({rid}) 暂无兑换码（可能为直发/账号绑定奖励）");
                    }
                    Err(e) => debug!("查询奖励「{rname}」兑换码失败：{e}"),
                }
            }
            debug!("账号 {login} 领取奖励组 {gname} 完成，取得 {} 个兑换码", lines.len());
            (Ok(lines),)
        }
    })).buffer_unordered(8).collect().await;
    let mut ok = 0usize;
    let mut fail = 0usize;
    let mut sample_err: Option<String> = None;
    let mut code_lines: Vec<String> = Vec::new();
    for (r,) in results {
        match r {
            Ok(lines) => { ok += 1; code_lines.extend(lines); }
            Err(e) => {
                fail += 1;
                if sample_err.is_none() { sample_err = Some(e); }
            }
        }
    }
    if !code_lines.is_empty() {
        use tokio::io::AsyncWriteExt;
        let path = "rewards_codes.jsonl";
        let payload = code_lines.join("\n") + "\n";
        let res = async {
            let mut f = tokio::fs::OpenOptions::new().create(true).append(true).open(path).await?;
            f.write_all(payload.as_bytes()).await?;
            Ok::<(), std::io::Error>(())
        }.await;
        if let Err(e) = res {
            warn!("写入 {path} 失败：{e}");
        } else {
            info!("已写入 {} 条兑换码到 {path}", code_lines.len());
        }
    } else {
        debug!("奖励组「{group_name}」本轮没有新兑换码（{ok} 个账号均已记录或尚无码）");
    }
    if fail > 0 {
        warn!(
            "奖励组「{group_name}」领取：成功 {ok}/{total}，失败 {fail}，示例错误：{}",
            sample_err.unwrap_or_default().chars().take(180).collect::<String>()
        );
    } else {
        info!("奖励组「{group_name}」已为全部 {ok}/{total} 个账号领取");
    }
}

/// 统计 `integrity.json` 中 workTime 落在最近 `within_ms` 内的新签账号数量。
/// 文本格式形如 `\"workTime\":1798539274738`，直接按文本扫描避免解析几十 MB JSON。
fn fresh_account_supply(within_ms: i64) -> usize {
    let path = std::env::var("KSD_INTEGRITY_FILE").unwrap_or_else(|_| "data/integrity.json".to_string());
    let raw = match std::fs::read_to_string(&path) {
        Ok(s) => s,
        Err(_) => return 0,
    };
    let now = chrono::Utc::now().timestamp_millis();
    let bytes = raw.as_bytes();
    let needle = b"workTime";
    let mut i = 0usize;
    let mut count = 0usize;
    while i + needle.len() < bytes.len() {
        if &bytes[i..i + needle.len()] == needle {
            let mut j = i + needle.len();
            while j < bytes.len() && !bytes[j].is_ascii_digit() {
                j += 1;
            }
            let mut k = j;
            while k < bytes.len() && bytes[k].is_ascii_digit() {
                k += 1;
            }
            if k > j {
                if let Ok(wt) = raw[j..k].parse::<i64>() {
                    let age = now - wt;
                    if age <= within_ms && age >= -600_000 {
                        count += 1;
                    }
                }
                i = k;
                continue;
            }
        }
        i += 1;
    }
    count
}

/// 账号签名（Client-Integrity）过期后所有 GQL 进度/领取都会返回 null：
/// 若近期有足够多新签账号（生产链持续产出），则拉起新进程重新加载最新账号池并退出本进程。
/// 返回 true 表示已成功拉起新进程（调用方应退出）；冷却期内/新账号不足返回 false。
fn auto_refresh_restart_if_ready(reason: &str) -> bool {
    let marker = Path::new("data/.miner_auto_restart");
    if let Ok(md) = std::fs::metadata(marker) {
        if let Ok(mt) = md.modified() {
            if std::time::SystemTime::now().duration_since(mt).map(|d| d.as_secs() < 600).unwrap_or(false) {
                return false;
            }
        }
    }
    let fresh = fresh_account_supply(50 * 60 * 1000);
    if fresh < 16 {
        warn!("账号池需要刷新（{reason}），但 50 分钟内新签账号仅 {fresh} 个，暂不重启");
        return false;
    }
    let _ = std::fs::create_dir_all("data");
    let _ = std::fs::write(marker, chrono::Local::now().to_rfc3339());
    let exe = std::env::current_exe().unwrap_or_else(|_| std::path::PathBuf::from("twitchdrops_miner.exe"));
    let args: Vec<String> = std::env::args().skip(1).collect();
    match std::process::Command::new(&exe)
        .args(&args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::inherit())
        .stderr(std::process::Stdio::inherit())
        .spawn()
    {
        Ok(child) => {
            info!("{reason}：近 50 分钟新签账号 {fresh} 个，已启动新进程 PID={} 重新加载账号池，旧进程退出", child.id());
            true
        }
        Err(e) => {
            error!("刷新账号池失败：无法启动新进程：{e}");
            false
        }
    }
}

/// 六个 Minecraft 指定主播奖励活动：campaign_id、默认展示名、指定主播 login。
/// 这些活动的参与频道查询在主播离线时可能返回空列表，所以 UI 的「主播开播」直接按
/// login 探测主播频道直播状态与分类，并给出频道 URL（不依赖参与频道接口）。
const MC_STREAMER_CAMPAIGNS: &[(&str, &str, &str)] = &[
    ("b0f72154-46ed-4970-9ee8-e4ed13837e77", "Ice Dancer", "withmayx"),
    ("8649e5af-8493-4f15-9c59-1568ea85ab2e", "Defrosting", "bekyamon"),
    ("6a9fe359-dd0e-45bd-9823-b3bd59c404b8", "Fox Dive", "paracetamor"),
    ("628cc2ed-8b12-4c28-bbf2-55dd73990cd6", "A Lot’l Warmer", "vegetta777"),
    ("6a812ff6-3ec0-48f1-b5c7-59301d5d111d", "Brain Freeze", "philza"),
    ("330a3be8-561d-4263-a394-abac693d22be", "Sweater Weather", "willyrex"),
];

async fn reward_watch_scheduler(
    client: Arc<TwitchClient>,
    mut watch_rx: tokio::sync::watch::Receiver<Option<Channel>>,
    notify: Arc<Notify>,
    state: Arc<AppState>,
    claim_clients: Vec<Arc<TwitchClient>>,
    games_priority: Vec<String>,
) {
    use twitch_gql_rs::structs::RewardCampaign;
    let mut campaigns: Vec<RewardCampaign> = Vec::new();
    let mut campaign_games: HashMap<String, String> = HashMap::new();
    // 低优先级活动（Snowball Showdown，任意 Minecraft 主播可刷）：其他 6 个指定主播活动只要
    // 有人开播就优先切过去，避免一直消耗在 Snowball 上错过限时主播。
    let mut low_priority_campaigns: HashSet<String> = HashSet::new();
    let mut campaigns_at = Instant::now() - Duration::from_secs(3600);
    let mut target: Option<Channel> = None;
    let mut target_campaigns: HashSet<String> = HashSet::new();
    let mut consumed: HashMap<String, Instant> = HashMap::new();
    // HLS 持续失败的频道在一段时间内不再选为目标
    let mut bad_until: HashMap<String, Instant> = HashMap::new();
    let mut consec_progress_fail: u32 = 0;
    let mut last_restart_try = Instant::now() - Duration::from_secs(300);
    let mut claim_attempt_at: HashMap<String, Instant> = HashMap::new();
    let mut target_checked = Instant::now() - Duration::from_secs(60);
    // 让位抢占最小间隔：防止候选获取异常时反复换台空耗
    let mut last_preempt_at: Option<Instant> = None;
    // 每个待推进活动当前是否有开播的参与频道（主播是否上线），每 60s 刷新，写入状态文件供 UI 展示
    let mut live_ok: HashMap<String, bool> = HashMap::new();
    let mut live_checked = Instant::now() - Duration::from_secs(3600);
    // 六个 Minecraft 指定主播的开播探测结果（每 60s 刷新，供 Web UI 展示主播状态与频道 URL）
    let mut streamers_json: Vec<serde_json::Value> = Vec::new();
    let mut streamers_checked_at = String::new();

    loop {
        sleep(Duration::from_secs(15)).await;

        if campaigns_at.elapsed() >= Duration::from_secs(300) {
            match client.get_reward_campaigns().await {
                Ok(list) => {
                    let now = chrono::Utc::now();
                    let mut watchable: Vec<RewardCampaign> = list
                        .into_iter()
                        .filter(|c| {
                            let starts_ok = chrono::DateTime::parse_from_rfc3339(&c.startsAt)
                                .map(|t| t.with_timezone(&chrono::Utc) <= now)
                                .unwrap_or(true);
                            let ends_ok = chrono::DateTime::parse_from_rfc3339(&c.endsAt)
                                .map(|t| t.with_timezone(&chrono::Utc) > now)
                                .unwrap_or(true);
                            let watch_goal = c.unlockRequirements.as_ref().and_then(|u| u.minuteWatchedGoal).unwrap_or(0) > 0
                                || c.rewardGroups.iter().any(|g| {
                                    g.unlockRequirements.as_ref().and_then(|u| u.minuteWatchedGoal).unwrap_or(0) > 0
                                });
                            starts_ok && ends_ok && watch_goal
                        })
                        .collect();
                    // GQL 偶尔返回部分活动（实测 11 个突然只返回 7 个），会把仍进行中的活动丢掉，
                    // 导致目标频道被误判「已满足」而释放、进度白刷。未到结束时间的旧活动一律保留合并。
                    {
                        let present: HashSet<String> = watchable.iter().map(|c| c.id.clone()).collect();
                        for old in &campaigns {
                            if present.contains(&old.id) {
                                continue;
                            }
                            let ends_ok = chrono::DateTime::parse_from_rfc3339(&old.endsAt)
                                .map(|t| t.with_timezone(&chrono::Utc) > now)
                                .unwrap_or(true);
                            if ends_ok {
                                watchable.push(old.clone());
                            }
                        }
                    }
                    info!(
                        "新版奖励活动：可观看推进 {} 个：{}",
                        watchable.len(),
                        watchable.iter().map(|c| c.name.clone()).collect::<Vec<_>>().join(" / ")
                    );
                    campaign_games.clear();
                    low_priority_campaigns.clear();
                    for c in &watchable {
                        if let Some(g) = c.game.as_ref() {
                            campaign_games.insert(c.id.clone(), g.displayName.clone());
                        }
                        if c.name.to_lowercase().contains("snowball") {
                            low_priority_campaigns.insert(c.id.clone());
                        }
                    }
                    campaigns = watchable;
                    campaigns_at = Instant::now();
                }
                Err(e) => debug!("获取新版奖励活动列表失败：{e}"),
            }
        }
        if campaigns.is_empty() {
            continue;
        }

        // 1) 查询每个活动进度，归类「需要继续观看」与「奖励可领取」
        let mut needing: Vec<String> = Vec::new();
        let mut ready: Vec<(String, String, String, Vec<(String, String)>)> = Vec::new();
        let mut claimed_groups: Vec<(String, String, String, Vec<(String, String)>)> = Vec::new();
        let mut progress_failed = false;
        let mut progress_err_count: usize = 0;
        let mut watch_groups: Vec<serde_json::Value> = Vec::new();
        for c in &campaigns {
            let prog = match client.get_reward_campaign_progress(&c.id).await {
                Ok(p) => p,
                Err(e) => {
                    progress_failed = true;
                    progress_err_count += 1;
                    debug!("奖励活动 {}（{}）进度查询失败：{e}", c.name, c.id);
                    continue;
                }
            };
            let mut need_this = false;
            for g in &prog.rewardGroups {
                let Some(pc) = &g.progressCriteria else { continue };
                if !pc.requirementType.eq_ignore_ascii_case("WATCH") {
                    continue;
                }
                let minutes = pc.requirements.minutesWatched.unwrap_or(0);
                if minutes == 0 {
                    continue;
                }
                let selfe = g.self_edge.as_ref();
                let status = selfe.map(|s| s.status.to_uppercase()).unwrap_or_default();
                let cur = selfe.and_then(|s| s.currentMinutesWatched).unwrap_or(0);
                let grants = selfe.and_then(|s| s.grantCount).unwrap_or(0);
                let rep = pc.repeatableConfig.as_ref();
                let repeat_times = rep.map(|r| r.repeatableTimes).unwrap_or(1);
                let need_all = rep.map(|r| r.shouldCompleteAllRepeatsToEarn).unwrap_or(false);
                debug!(
                    "奖励进度 {}（{}）组 {}: cur={}/{} status={:?} grants={} repeat={} need_all={}",
                    prog.name, prog.id, g.id, cur, minutes, status, grants, repeat_times, need_all
                );
                watch_groups.push(serde_json::json!({
                    "id": prog.id, "name": prog.name, "group_id": g.id, "group_name": g.name,
                    "status": status, "cur": cur, "need": minutes, "grants": grants,
                    "repeat": repeat_times, "repeat_need_all": need_all,
                    "game": campaign_games.get(&prog.id).cloned().unwrap_or_default(),
                    "summary": c.summary,
                    "has_live": *live_ok.get(&prog.id).unwrap_or(&false),
                    "ends_at": c.endsAt,
                }));
                if matches!(status.as_str(), "EXPIRED" | "EXPIRED_FOR_ALL") {
                    continue;
                }
                if matches!(status.as_str(), "CLAIMED" | "FULFILLED" | "COMPLETED") {
                    // 达标后 Twitch 会自动把奖励标成已领（CLAIMED），并不会经过「待领取」状态；
                    // 此时仍需为账号取回兑换码（claim_reward_groups 内 claim_drop 已领视为成功）。
                    if g.rewards.iter().any(|r| r.distributionType.eq_ignore_ascii_case("CODE")) {
                        let rw: Vec<(String, String)> = g.rewards.iter()
                            .map(|r| (r.id.clone(), r.name.clone()))
                            .collect();
                        claimed_groups.push((prog.id.clone(), g.id.clone(), g.name.clone(), rw));
                    }
                    continue;
                }
                let reward_items: Vec<(String, String)> = g.rewards.iter()
                    .map(|r| (r.id.clone(), r.name.clone()))
                    .collect();
                if cur < minutes {
                    need_this = true;
                } else if repeat_times > 1 && need_all {
                    if grants >= repeat_times {
                        ready.push((prog.id.clone(), g.id.clone(), g.name.clone(), reward_items));
                    }
                    // 其余情况：当前窗口额度已满，等待下一个日窗口，不算 needing
                } else {
                    ready.push((prog.id.clone(), g.id.clone(), g.name.clone(), reward_items));
                }
            }
            if need_this {
                needing.push(prog.id.clone());
            }
        }
        // 全部活动进度查询连续失败（约 45s）：通常是主账号的 Client-Integrity 签名已过期，
        // 加载生产链新签的账号池（自重启）恢复进度查询与领取。
        if !campaigns.is_empty() && progress_err_count >= campaigns.len() {
            consec_progress_fail += 1;
        } else {
            consec_progress_fail = 0;
        }
        if consec_progress_fail >= 3 && last_restart_try.elapsed() >= Duration::from_secs(60) {
            last_restart_try = Instant::now();
            if auto_refresh_restart_if_ready("奖励进度连续查询失败（账号签名可能已过期）") {
                sleep(Duration::from_millis(300)).await;
                std::process::exit(0);
            }
        }
        // 刷新「待推进活动是否有在播参与频道」（06b 主播在线检测；每 60s 一次，每活动 1 个 GQL 请求）
        if live_checked.elapsed() >= Duration::from_secs(60) {
            live_checked = Instant::now();
            for cid in needing.iter() {
                // 只看参与频道里是否真的有在播的 stream；指定主播离线时
                // dropsCampaignParticipatingChannels 仍会返回频道条目（stream=null），不能只看列表非空
                let has = match client.get_reward_participating_channels(cid, 15).await {
                    Ok(v) => v.iter().any(|p| p.stream.is_some()),
                    Err(_) => false,
                };
                live_ok.insert(cid.clone(), has);
            }
            // 六个 Minecraft 指定主播：直接按 login 探测频道是否在播、分类/观众数与频道 URL
            let mut st_list: Vec<serde_json::Value> = Vec::new();
            for &(cid, fallback_name, login) in MC_STREAMER_CAMPAIGNS {
                let cname = campaigns
                    .iter()
                    .find(|c| c.id.as_str() == cid)
                    .map(|c| c.name.clone())
                    .unwrap_or_else(|| fallback_name.to_string());
                match client.get_stream_info(login).await {
                    Ok(info) => {
                        let live = info.stream.is_some();
                        let viewers = info.stream.as_ref().map(|s| s.viewersCount).unwrap_or(0);
                        let game = if live { info.broadcastSettings.game.displayName.clone() } else { String::new() };
                        let title = if live { info.broadcastSettings.title.clone() } else { String::new() };
                        let shown_login = if info.login.is_empty() { login.to_string() } else { info.login.clone() };
                        let in_minecraft = live && game.to_lowercase().contains("minecraft");
                        st_list.push(serde_json::json!({
                            "campaign_id": cid,
                            "campaign": cname,
                            "login": shown_login,
                            "display_name": if info.displayName.is_empty() { shown_login.clone() } else { info.displayName.clone() },
                            "live": live,
                            "in_minecraft": in_minecraft,
                            "viewers": viewers,
                            "title": title,
                            "game": game,
                            "url": format!("https://www.twitch.tv/{shown_login}"),
                            "ok": true,
                        }));
                    }
                    Err(e) => {
                        debug!("主播 {} 开播探测失败：{e}", login);
                        // 保留上一轮结果，避免临时超时把 UI 清空
                        if let Some(old) = streamers_json.iter().find(|x| x.get("login").and_then(|v| v.as_str()) == Some(login)) {
                            st_list.push(old.clone());
                        } else {
                            st_list.push(serde_json::json!({
                                "campaign_id": cid,
                                "campaign": cname,
                                "login": login,
                                "display_name": login,
                                "live": false,
                                "in_minecraft": false,
                                "viewers": 0,
                                "title": "",
                                "game": "",
                                "url": format!("https://www.twitch.tv/{login}"),
                                "ok": false,
                            }));
                        }
                    }
                }
            }
            streamers_json = st_list;
            streamers_checked_at = chrono::Local::now().to_rfc3339();
        }
        // 落盘观看进度状态（Web UI 读取显示）：仅记录需要 WATCH 分钟数的奖励组
        {
            let doc = serde_json::json!({
                "updated_at": chrono::Local::now().to_rfc3339(),
                "watching": target.as_ref().map(|t| t.channel_login.clone()).unwrap_or_default(),
                "watching_campaigns": target_campaigns.iter().cloned().collect::<Vec<_>>(),
                "accounts": claim_clients.len(),
                "needing": needing.len(),
                "ready": ready.len(),
                "progress_failed": progress_failed,
                "groups": watch_groups,
                "streamers": streamers_json.clone(),
                "streamers_updated_at": streamers_checked_at.clone(),
            });
            if let Ok(s) = serde_json::to_string(&doc) {
                let _ = tokio::fs::write("data/reward_status.json", s).await;
            }
        }

        // 2) 领取已满足条件的奖励组（给全部已加载账号）
        if !ready.is_empty() {
            for (cid, gid, gname, rewards) in ready {
                let key = format!("{cid}#{gid}");
                if claim_attempt_at.get(&key).map(|t| t.elapsed() < Duration::from_secs(600)).unwrap_or(false) {
                    continue;
                }
                claim_attempt_at.insert(key, Instant::now());
                if !claim_clients.is_empty() {
                    info!("奖励组「{gname}」满足条件，开始为 {} 个账号领取……", claim_clients.len());
                    tokio::spawn(claim_reward_groups(claim_clients.clone(), cid, gid, gname, rewards));
                }
            }
        }
        // 2b) 已达标但被 Twitch 自动标为 CLAIMED 的兑换码奖励组：直接取回兑换码（10 分钟节流）
        if !claimed_groups.is_empty() {
            for (cid, gid, gname, rewards) in claimed_groups {
                let key = format!("c:{cid}#{gid}");
                if claim_attempt_at.get(&key).map(|t| t.elapsed() < Duration::from_secs(600)).unwrap_or(false) {
                    continue;
                }
                claim_attempt_at.insert(key, Instant::now());
                if !claim_clients.is_empty() {
                    info!("奖励组「{gname}」已达标，开始为 {} 个账号取回兑换码……", claim_clients.len());
                    tokio::spawn(claim_reward_groups(claim_clients.clone(), cid, gid, gname, rewards));
                }
            }
        }

        // 3) 释放不再需要 / 已下播的目标频道
        let current_watch = {
            let w = watch_rx.borrow();
            w.clone()
        };
        if let Some(t) = &target {
            let still_needed = target_campaigns.iter().any(|id| needing.contains(id));
            if !still_needed && !progress_failed {
                info!("新版奖励活动频道 {} 已满足当前轮次，释放频道", t.channel_login);
                release_reward_channel(&state, t).await;
                consumed.insert(t.channel_id.clone(), Instant::now());
                target = None;
                target_campaigns.clear();
                notify.notify_one();
                state.reward_notify.notify_one();
            } else if target_checked.elapsed() >= Duration::from_secs(30) {
                target_checked = Instant::now();
                let offline = matches!(client.get_stream_info(&t.channel_login).await, Ok(info) if info.stream.is_none());
                // HLS 播放列表持续失败（如 404，频道虽显示在线但实际看不了）也视为不可用，换下一个频道
                let hls_bad = {
                    let fail = state.hls_fail_at.lock().await.get(&t.channel_login).copied();
                    let last_ok = state.hls_ok_at.lock().await.get(&t.channel_login).copied();
                    match fail {
                        Some(f) if f.elapsed() < Duration::from_secs(60) => match last_ok {
                            Some(o) => o.elapsed() > Duration::from_secs(150),
                            None => true,
                        },
                        _ => false,
                    }
                };
                let higher_priority_live = target_campaigns
                    .iter()
                    .all(|c| low_priority_campaigns.contains(c))
                    && !target_campaigns.is_empty()
                    && last_preempt_at
                        .map(|t| t.elapsed() >= Duration::from_secs(120))
                        .unwrap_or(true)
                    && needing.iter().any(|c| {
                        !low_priority_campaigns.contains(c)
                            && *live_ok.get(c).unwrap_or(&false)
                    });
                if higher_priority_live {
                    last_preempt_at = Some(Instant::now());
                }
                if offline || hls_bad || higher_priority_live {
                    info!(
                        "新版奖励活动频道 {} {}，释放并切换下一个",
                        t.channel_login,
                        if offline {
                            "已下播"
                        } else if hls_bad {
                            "HLS 观看持续失败"
                        } else {
                            "低于其他活动优先级（其他活动主播已开播），让位切换"
                        }
                    );
                    release_reward_channel(&state, t).await;
                    consumed.insert(t.channel_id.clone(), Instant::now());
                    if hls_bad && !offline {
                        // 暂时屏蔽 15 分钟，避免又选回同一个看不了的频道
                        bad_until.insert(t.channel_id.clone(), Instant::now() + Duration::from_secs(900));
                    }
                    target = None;
                    target_campaigns.clear();
                    notify.notify_one();
                    state.reward_notify.notify_one();
                }
            }
        }

        // 4) 没有目标频道时，从需要推进的活动里选一个能同时覆盖最多活动的直播频道
        if target.is_none() && !needing.is_empty() {
            let mut candidates: HashMap<String, (Channel, u32, u64, HashSet<String>)> = HashMap::new();
            for cid in &needing {
                match client.get_reward_participating_channels(cid, 15).await {
                    Ok(parts) => {
                        for p in parts {
                            let Some(stream) = p.stream.as_ref() else { continue };
                            let e = candidates.entry(p.id.clone()).or_insert_with(|| (
                                Channel { channel_id: p.id.clone(), channel_login: p.login.clone() },
                                0,
                                0,
                                HashSet::new(),
                            ));
                            e.1 += 1;
                            e.2 = e.2.max(stream.viewersCount.unwrap_or(0));
                            e.3.insert(cid.clone());
                        }
                    }
                    Err(e) => debug!("获取奖励活动 {}（{}）参与频道失败：{e}", cid, cid),
                }
            }
            // 目标频道选择：先按 games.txt 的游戏优先级（靠前优先），再按覆盖活动数、观众数
            let game_rank = |cid: &String| -> u32 {
                let unlisted = games_priority.len() as u32 + 1;
                match campaign_games.get(cid) {
                    Some(g) if !g.trim().is_empty() => {
                        let gl = g.trim().to_lowercase();
                        games_priority.iter().position(|x| x.trim().to_lowercase() == gl)
                            .map(|i| i as u32)
                            .unwrap_or(unlisted)
                    }
                    _ => unlisted,
                }
            };
            let best = candidates
                .into_iter()
                .filter(|(id, _)| {
                    consumed.get(id).map(|t| t.elapsed() > Duration::from_secs(180)).unwrap_or(true)
                        && bad_until.get(id).map(|t| Instant::now() >= *t).unwrap_or(true)
                })
                .max_by_key(|(_, (_, cnt, viewers, cset))| {
                    let best_rank = cset.iter().map(game_rank).min().unwrap_or(u32::MAX / 2);
                    // 覆盖任一非 Snowball（指定主播）活动优先于只看 Snowball 的频道
                    let non_low = cset.iter().filter(|cid| !low_priority_campaigns.contains(*cid)).count() as u32;
                    (u32::MAX - best_rank, non_low, *cnt, *viewers)
                });
            if let Some((_id, (ch, cnt, viewers, cset))) = best {
                state.channel_pool.lock().await.insert(ch.clone());
                state.reward_targets.lock().await.insert(ch.channel_id.clone());
                target = Some(ch.clone());
                target_campaigns = cset;
                target_checked = Instant::now();
                let same = current_watch.as_ref().map(|w| w.channel_id == ch.channel_id).unwrap_or(false);
                state.reward_notify.notify_one();
                if !same {
                    notify.notify_one();
                }
                let top_rank = target_campaigns.iter().map(game_rank).min().unwrap_or(u32::MAX / 2);
                let top_game = target_campaigns.iter()
                    .filter(|cid| game_rank(cid) == top_rank)
                    .filter_map(|cid| campaign_games.get(cid))
                    .next()
                    .cloned()
                    .unwrap_or_default();
                info!(
                    "新版奖励活动观看目标：{}（覆盖 {} 个活动，观众 {}，最高优先级游戏：{}）",
                    ch.channel_login, cnt, viewers,
                    if top_game.is_empty() { "未指定".to_string() } else { top_game }
                );
            } else {
                debug!("新版奖励活动暂无可看的直播参与频道（可能指定主播未开播）");
            }
        }
    }
}
