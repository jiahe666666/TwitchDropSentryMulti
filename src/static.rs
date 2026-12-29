use std::{collections::{HashMap, HashSet}, path::PathBuf, sync::Arc, time::{Duration, Instant}};

use tokio::{sync::{Mutex, Notify}, time::sleep};
use twitch_gql_rs::{TwitchClient, structs::{Channels, GameDirectory}};

#[derive(Default, Debug, Clone, PartialEq, Eq, Hash)]
pub struct Channel {
    pub channel_id: String,
    pub channel_login: String
}

const MAX_ATTEMPTS: u32 = 3;

#[derive(Debug, Default)]
pub struct AppState {
    pub accounts: Mutex<Option<Vec<Arc<TwitchClient>>>>,
    pub drop_cache: Mutex<HashMap<String, HashSet<String>>>,
    pub channel_pool: Mutex<HashSet<Channel>>,
    pub default_channels: Mutex<HashMap<String, HashSet<GameDirectory>>>,
    pub allow_channels: Mutex<HashMap<String, HashSet<Channels>>>,
    pub campaign_priority: Mutex<HashMap<String, u32>>,
    /// 新版奖励活动当前指定的观看频道（channel_id 集合）；这些频道不会被 drop_sync 当作无掉宝释放
    pub reward_targets: Mutex<HashSet<String>>,
    /// 奖励活动调度器唤醒 update_stream 重新计算频道优先级
    pub reward_notify: Notify,
    /// 频道直播信息短缓存（同一频道所有账号共享，避免几百个账号同时 get_stream_info 打爆桥接器）
    pub stream_info_cache: Mutex<HashMap<String, (Instant, Option<(String, String, String)>)>>,
    /// 最近一次 HLS 观看模拟成功/失败时间（按 channel_login）：识别 HLS 持续失败的频道并及时切换
    pub hls_ok_at: Mutex<HashMap<String, Instant>>,
    pub hls_fail_at: Mutex<HashMap<String, Instant>>,
    pub cache_path: std::sync::OnceLock<PathBuf>,
}

#[macro_export]
macro_rules! retry {
    ($func:expr) => {
        retry_backup(|| $func).await.expect("重试超过最大次数仍失败")
    };
}

pub async fn retry_backup<F, Fut, T, E> (mut f: F) -> Result<T, E> where F: FnMut() -> Fut, Fut: Future<Output = Result<T, E>> {
    let mut attempts = 0;
    loop {
        match f().await {
            Ok(t) => return Ok(t),
            Err(e) => {
                attempts += 1;
                if attempts > MAX_ATTEMPTS {
                    return Err(e);
                } else {
                    sleep(Duration::from_secs(5)).await
                }
            }
        }
    }
}

pub fn spawn_supervised<F, Fut>(name: impl Into<String>, restart_delay: Duration, mut make_future: F) 
where 
    F: FnMut() -> Fut + Send + 'static,
    Fut: Future<Output = ()> + Send + 'static
{
    let name = name.into();
    tokio::spawn(async move {
        loop {
            let handle = tokio::spawn(make_future());
            match handle.await {
                Ok(()) => {
                    tracing::warn!("任务 '{name}' 意外退出（本应常驻运行），{} 秒后重启……", restart_delay.as_secs());
                }
                Err(join_err) if join_err.is_panic() => {
                    tracing::error!("任务 '{name}' 发生 panic：{join_err}，{} 秒后重启……", restart_delay.as_secs());
                }
                Err(join_err) => {
                    tracing::warn!("任务 '{name}' 已被取消：{join_err}");
                    return;
                }
            }
            sleep(restart_delay).await;
        }
    });
} 