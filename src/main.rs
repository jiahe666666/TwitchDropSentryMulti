use std::{collections::{BTreeMap, HashMap, HashSet, VecDeque}, error::Error, path::Path, sync::Arc, time::Duration};

use indicatif::{MultiProgress, ProgressBar, ProgressStyle};
use rand::{RngExt, SeedableRng, rng, rngs::SmallRng, seq::{IndexedRandom, SliceRandom}};
use tokio::{fs::{self}, sync::{Mutex, Notify, mpsc::{self, UnboundedSender}}, time::sleep};
use tracing::{debug, info, error, warn, level_filters::LevelFilter};
use tracing_appender::rolling;
use tracing_subscriber::fmt::{time::ChronoLocal, writer::BoxMakeWriter};
use twitch_gql_rs::{TwitchClient, client_type::ClientType, error::ClaimDropError, structs::{DropCampaigns}};
use clap::Parser;

mod r#static;
mod stream;
mod config;
mod webhook;

use crate::{config::*, r#static::*, stream::*, webhook::{WebhookSendFormat, webhook_message_worker}};

const STREAM_SLEEP: u64 = 59;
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

    let mut proxy_pool = proxies.iter().cycle();

    let delete_dir = Path::new("delete_accounts");
    let mut loaded_clients = Vec::new();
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
    for (_mtime, path) in session_files {
        {
            let selected_proxy = proxy_pool.next();
            let client = TwitchClient::load_from_file(&path, &selected_proxy.cloned()).await?;
            if let Err(e) = client.get_campaign().await {
                // 只有明确的账号凭据失效才移入待删除；Kasada 票 TLS 指纹不匹配 /
                // IntegrityCheckFailed / dropCampaigns:null / 502 / 网络抖动都不能当作废号，
                // 否则签名侧一次波动就会把几万个正常账号移出 data/。
                let msg = e.to_string();
                let fatal = msg.contains("401") || msg.contains("Unauthorized")
                    || msg.contains("invalid_token") || msg.contains("token_expired");
                if fatal {
                    if !delete_dir.exists() {
                        fs::create_dir_all(&delete_dir).await?;
                    }
                    let new_path = delete_dir.join(path.file_name().unwrap_or_default());
                    client.save_file(&new_path).await?;
                    fs::remove_file(&path).await?;
                    error!("从文件 {} 加载账号失败，已移入待删除：{e}", path.display());
                } else {
                    warn!("从文件 {} 校验暂不可用，跳过且不删号：{e}", path.display());
                }
                continue;
            }
            loaded_clients.push(Arc::new(client));
        }
    }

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
        info!("配置的游戏暂无进行中的掉宝活动，10 分钟后重试……");
        sleep(Duration::from_secs(10*60)).await;
        return Ok(());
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
    watch_sync(clients.clone(), channel_rx, notify.clone()).await;
    info!("观看同步任务已成功启动");
    drop_sync(clients.clone(), home_dir, channel_rx2, notify.clone(), webhook_tx, weebhook_is_active, global_state.clone()).await;
    info!("掉宝进度追踪已启动");
    sweep_claim_all(clients.clone(), drop_id_tx, global_state.clone()).await;
    filter_streams(client.clone(), drop_campaigns.clone(), global_state.clone()).await;
    info!("已开始筛选直播间");
    update_stream(channel_tx, notify, global_state.clone()).await;
    info!("直播优先级已更新");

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

async fn watch_sync (clients: Vec<Arc<TwitchClient>>, rx: tokio::sync::watch::Receiver<Option<Channel>>, notify: Arc<Notify>) {
    for client in clients {
        let notify = notify.clone();
        let mut watch_rx = rx.clone();
        tokio::spawn(async move {
            let mut old_stream_name = String::new();
            let mut now_watching_stream: Option<(String, String, String)> = None;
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
                }

                let (stream_id, game_name, game_id) = match &now_watching_stream {
                    Some(s) => s.clone(),
                    None => {
                        let stream_info = match client.get_stream_info(&watching.channel_login).await {
                            Ok(info) => info,
                            Err(e) => {
                                error!("获取频道 {} 的直播信息失败：{e}", watching.channel_login);
                                continue;
                            }
                        };

                        if let Some(stream) = stream_info.stream {
                            let data = (stream.id, stream_info.broadcastSettings.game.name, stream_info.broadcastSettings.game.id);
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

                match client.send_watch(&watching.channel_login, &stream_id, &watching.channel_id, Some(&game_name), Some(&game_id)).await {
                    Ok(_) => {
                        tokio::select! {
                            _ = watch_rx.changed() => {},
                            _ = sleep(Duration::from_secs(STREAM_SLEEP)) => {},
                        };
                    },
                    Err(e) => {
                        error!("发送频道 {} 的观看心跳失败：{e}", watching.channel_login);
                        tokio::select! {
                            _ = watch_rx.changed() => {},
                            _ = sleep(Duration::from_secs(STREAM_SLEEP)) => {},
                        };
                    }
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

        tokio::spawn(async move {
            //进度条
            let bar = bars.add(ProgressBar::new(1));
            bar.set_style(ProgressStyle::with_template("[{bar:40.cyan/blue}] {percent:.1}% ({pos}/{len} 分钟) {msg}").expect("创建进度条样式失败"));
            bar.set_message("初始化中……");
            bar.enable_steady_tick(Duration::from_millis(500));

            let mut last_message = String::new();
            let mut last_drop_id = String::new();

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
                            _ = sleep(Duration::from_secs(30)) => {},
                        };
                        continue;
                    }
                };

                let drop_progress = match client.get_current_drop_progress_on_channel(&watching.channel_login).await {
                    Ok(progress) => progress,
                    Err(e) => {
                        error!("获取频道 {} 的掉宝进度失败：{e}", watching.channel_login);
                        tokio::select! {
                            _ = rx_watch_clone.changed() => {},
                            _ = sleep(Duration::from_secs(30)) => {},
                        };
                        continue;
                    }
                };
                debug!("{:?}", drop_progress);

                let current_minutes = drop_progress.currentMinutesWatched;
                let required_minutes = drop_progress.requiredMinutesWatched;
                let has_active_drop = !drop_progress.dropID.is_empty();
                let tracked_drop_id = drop_progress.dropID.clone();

                let leave_channel = !has_active_drop;

                let message = if leave_channel {
                    "暂无可刷掉宝 • 等待中……"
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
                    _ = sleep(Duration::from_secs(30)) => {},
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
            loop {
                sleep(Duration::from_secs(90)).await;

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