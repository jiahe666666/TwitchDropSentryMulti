use std::io::Write;

use base64::{Engine, engine::general_purpose};
use flate2::{Compression, write::GzEncoder};
use reqwest::{Client, Response};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::{error::*, structs::*};

pub const GQL_URL: &'static str = "https://gql.twitch.tv/gql";

/// 允许通过 TWITCH_GQL_URL 把 GQL 请求指向本地 TLS 桥接器：
/// Kasada Client-Integrity 票绑定签发时的 TLS 指纹，reqwest 默认 TLS 与签名器不一致。
/// 未设置时保持上游原行为。
pub fn gql_url() -> &'static str {
    use std::sync::OnceLock;
    static URL: OnceLock<String> = OnceLock::new();
    URL.get_or_init(|| {
        std::env::var("TWITCH_GQL_URL").unwrap_or_else(|_| GQL_URL.to_string())
    })
}

#[derive(Deserialize, Serialize)]
#[allow(non_snake_case)]
pub struct GQLOperation {
    operationName: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    extensions: Option<Extensions>,
    #[serde(skip_serializing_if = "Option::is_none")]
    query: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    variables: Option<Value>,
}
#[derive(Deserialize, Serialize)]
#[allow(non_snake_case)]
struct Extensions {
    persistedQuery: PersistedQuery
}
#[derive(Deserialize, Serialize)]
#[allow(non_snake_case)]
struct PersistedQuery {
    version: u16,
    sha256Hash: String
}

impl GQLOperation {
    fn new (name: &str) -> Self {
        let operation = GQLOperation {
            operationName: name.to_string(),
            extensions: None,
            query: None,
            variables: None,
        };
        operation
    } 

    fn with_extensions (mut self, sha256: &str) -> Self {
        let extensions = Extensions { persistedQuery: PersistedQuery { version: 1, sha256Hash: sha256.to_string() } };
        self.extensions = Some(extensions);
        self
    }

    fn _with_query <V: Serialize>(mut self, query: V) -> Self {
        self.query = Some(serde_json::to_value(query).expect("serialize query"));
        self
    }

    fn with_variables <V: Serialize>(mut self, vars: V) -> Self {
        self.variables = Some(serde_json::to_value(vars).expect("serialize variables"));
        self
    }
}

async fn check_response_error (response: &Response) -> Result<(), TwitchError> {
    if !response.status().is_success() {
        return Err(TwitchError::HttpError(response.status().as_u16()));
    }
    Ok(())
}

fn get_value_from_vec (v: Value, name_vec: &[&str]) -> Result<Value, TwitchError> {
    let mut current = &v;
    for name in name_vec {
        current = current.get(&name).ok_or_else(|| TwitchError::MissingField(name.to_string()))?;
    }
    Ok(current.clone())
}

fn _gzip_compress_then_base64(data: &[u8]) -> String {
    let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
    encoder.write_all(data).unwrap();
    let compressed = encoder.finish().unwrap();
    general_purpose::STANDARD.encode(compressed)
}

#[deprecated(note = "Twitch no longer counts watch-time sent through this GQL mutation; use api::send_watch (spade beacon POST) instead")]
pub async fn _send_watch_gql (client: &Client, user_id: &str, channel_login: &str, channel_id: &str, broadcast_id: &str, game_name: Option<&str>, game_id: Option<&str>) -> Result<(), TwitchError> {
    let event = json!({
        "event": "minute-watched",
        "properties": {
            "broadcast_id": broadcast_id,
            "channel_id": channel_id,
            "channel": channel_login,
            "client_time": chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
            "game": game_name.unwrap_or(""),
            "game_id": game_id.unwrap_or(""),
            "hidden": false,
            "is_live": true,
            "live": true,
            "logged_in": true,
            "minutes_logged": 1,
            "muted": false,
            "user_id": user_id,
        }
    });
    
    let payload_array = json!([event]);
    let json_str = serde_json::to_string(&payload_array)?;
    let compressed_b64 = _gzip_compress_then_base64(json_str.as_bytes());

    let variables = json!({
        "input": {
            "data": compressed_b64
        }
    });

    let query = r#"
        mutation SendEvents($input: SendSpadeEventsInput!) {
            sendSpadeEvents(input: $input) {
                statusCode
            }
        }
    "#;

    let gql = GQLOperation::new("SendEvents").with_variables(variables)._with_query(query);

    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;

    let json_resp: Value = gql.json().await?;

    match get_value_from_vec(json_resp, &["data", "sendSpadeEvents", "statusCode"]) {
        Ok(status_value) => {
            if let Some(204) = status_value.as_u64() {
                Ok(())
            } else {
                return Err(TwitchError::TwitchError(format!("Unexpected statusCode: {}", status_value)));
            }
        },
        Err(_) => return Err(TwitchError::MissingField("statusCode".into()))
    }
}

pub async fn stream_info (client: &Client, channel_login: &str) -> Result<StreamInfo, StreamInfoError> {
    let gql = GQLOperation::new("VideoPlayerStreamInfoOverlayChannel").with_extensions("198492e0857f6aedead9665c81c5a06d67b25b58034649687124083ff288597d").with_variables(json!({
        "channel": channel_login
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let gql = get_value_from_vec(gql, &["data", "user"])?;
    let stream_info: StreamInfo = match serde_json::from_value(gql) {
        Ok(v) => v,
        Err(_) => return Err(StreamInfoError::ChannelNotFound)
    };
    Ok(stream_info)
}
pub async fn claim_drop (client: &Client, drop_instance_id: &str) -> Result<ClaimDrop, ClaimDropError> {
    let gql = GQLOperation::new("DropsPage_ClaimDropRewards").with_extensions("a455deea71bdc9015b78eb49f4acfbce8baa7ccbedd28e549bb025bd0f751930").with_variables(json!({
        "input": {
            "dropInstanceID": drop_instance_id
        }
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    if let Ok(claim_drop) = get_value_from_vec(gql.clone(), &["data", "claimDropRewards"]) {
        let claim_drop: ClaimDrop = serde_json::from_value(claim_drop)?;
        if claim_drop.status == "ELIGIBLE_FOR_ALL" {
            return Ok(claim_drop)
        } else if claim_drop.status == "DROP_INSTANCE_ALREADY_CLAIMED" {
            return Err(ClaimDropError::DropAlreadyClaimed);
        } else {
            if let Ok(error) = get_value_from_vec(gql, &["data", "error"]) {
                return Err(ClaimDropError::FailedClaimDrops(error.to_string()));
            } else {
                return Err(ClaimDropError::FailedClaimDrops("Missing error field".into()));
            }
        }
    } else {
        return Err(ClaimDropError::FailedClaimDrops("Missing claimDropRewards field".into()));
    }
    
}

pub async fn inventory (client: &Client) -> Result<GetInventory, TwitchError> {
    let gql = GQLOperation::new("Inventory").with_extensions("d86775d0ef16a63a33ad52e80eaff963b2d5b72fada7c991504a57496e1d8e4b").with_variables(json!({
        "fetchRewardCampaigns": false
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let gql = get_value_from_vec(gql, &["data", "currentUser"])?;
    let inventory: GetInventory = serde_json::from_value(gql)?;
    Ok(inventory)
}

pub async fn current_drop (client: &Client, channel_login: &str) -> Result<CurrentDrop, TwitchError> {
    let gql = GQLOperation::new("DropCurrentSessionContext").with_extensions("4d06b702d25d652afb9ef835d2a550031f1cf762b193523a92166f40ea3d142b").with_variables(json!({
        "channelLogin": channel_login,
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let gql = get_value_from_vec(gql, &["data", "currentUser", "dropCurrentSession"])?;
    let current: CurrentDrop = serde_json::from_value(gql)?;
    Ok(current)
}

pub async fn campaign (client: &Client) -> Result<Drops, TwitchError> {
    let gql = GQLOperation::new("ViewerDropsDashboard").with_extensions("5a4da2ab3d5b47c9f9ce864e727b2cb346af1e3ea8b897fe8f704a97ff017619").with_variables(json!({
        "fetchRewardCampaigns": false
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let gql = get_value_from_vec(gql, &["data", "currentUser"])?;
    let drops: Drops = serde_json::from_value(gql)?;
    Ok(drops)
}

pub async fn campaign_details (client: &Client, user_login: &str, drop_id: &str) -> Result<CampaignDetails, CampaignDetailsError> {
    let gql = GQLOperation::new("DropCampaignDetails").with_extensions("039277bf98f3130929262cc7c6efd9c141ca3749cb6dca442fc8ead9a53f77c1").with_variables(json!({
        "channelLogin": user_login,
        "dropID": drop_id,
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let details = get_value_from_vec(gql, &["data", "user", "dropCampaign"])?;
    let details: CampaignDetails = match serde_json::from_value(details) {
        Ok(v) => v,
        Err(_) => return Err(CampaignDetailsError::CampaignNotFound)
    };
    Ok(details)
}

pub async fn available_drops (client: &Client, channel_id: &str) -> Result<AvailableDrops, AvailableDropsError> {
    let gql = GQLOperation::new("DropsHighlightService_AvailableDrops").with_extensions("782dad0f032942260171d2d80a654f88bdd0c5a9dddc392e9bc92218a0f42d20").with_variables(json!({
        "channelID": channel_id
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let channel = match get_value_from_vec(gql, &["data", "channel"]) {
        Ok(value) => value,
        Err(_) => return Err(AvailableDropsError::ChannelNotFound)
    };
    let available_drops: AvailableDrops = serde_json::from_value(channel)?;
    Ok(available_drops)
}

pub async fn playback_access_token (client: &Client, channel_login: &str) -> Result<PlaybackAccessToken, TwitchError> {
    let gql = GQLOperation::new("PlaybackAccessToken").with_extensions("ed230aa1e33e07eebb8928504583da78a5173989fadfb1ac94be06a04f3cdbe9").with_variables(json!({
        "isLive": true,
        "isVod": false,
        "login": channel_login,
        "platform": "web",
        "playerType": "site",
        "vodID": "",
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let playback = get_value_from_vec(gql, &["data", "streamPlaybackAccessToken"])?;
    let playback: PlaybackAccessToken = serde_json::from_value(playback)?;
    Ok(playback)
}

pub async fn game_directory (client: &Client, game_slug: &str, limit: u64, drops_enabled: bool) -> Result<Vec<GameDirectory>, GameDirectoryError> {
    let filters = if drops_enabled {
        ["DROPS_ENABLED"]
    } else {
        [""]
    };
    let gql = GQLOperation::new("DirectoryPage_Game").with_extensions("cb5dc816e139dcb8a118f14b4b677d59abc224a4b016c4bc2bb00a47fe0ddec4").with_variables(json!({
        "limit": limit,
        "slug": game_slug,
        "imageWidth": 50,
        "includeCostreaming": false,
        "options": {
            "broadcasterLanguages": [],
            "freeformTags": null,
            "includeRestricted": ["SUB_ONLY_LIVE"],
            "recommendationsContext": {"platform": "web"},
            "sort": "RELEVANCE",
            "systemFilters": filters,
            "tags": [],
            "requestID": "JIRA-VXP-2397",
        },
        "sortTypeIsRecency": false,
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let streams = match get_value_from_vec(gql, &["data", "game", "streams"]) {
        Ok(value) => value,
        Err(_) => return Err(GameDirectoryError::NoStreamsFound(game_slug.into()))
    };
    let edges_vec = streams.get("edges").and_then(|v| v.as_array()).ok_or_else(|| TwitchError::MissingField("edges".to_string()))?;
    let mut directory_vec = Vec::new();
    for edge in edges_vec {
        let edge = edge.get("node").ok_or_else(|| TwitchError::MissingField("edge".to_string()))?;
        let directory: GameDirectory = serde_json::from_value(edge.clone())?;
        directory_vec.push(directory);
    }
    Ok(directory_vec)
}

pub async fn slug_redirect (client: &Client, game_name: &str) -> Result<String, SlugError> {
    let gql = GQLOperation::new("DirectoryGameRedirect").with_extensions("1f0300090caceec51f33c5e20647aceff9017f740f223c3c532ba6fa59f6b6cc").with_variables(json!({
        "name": game_name
    }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let slug = get_value_from_vec(gql, &["data", "game", "slug"])?;
    let slug = match slug.as_str() {
        Some(s) => s,
        None => return Err(SlugError::GameSlugParsingFailed)
    };
    Ok(slug.to_string())
}
// ---------------------------------------------------------------------------
// 新版奖励活动（Rewards / Collections）相关查询
// ---------------------------------------------------------------------------

/// 当前账号仍「可领取/可参与」的奖励活动 ID（ViewerDropsDashboard.rewardCampaignsAvailableToUser）。
/// 限量活动（"While supplies last!"）库存耗尽后会被 Twitch 从该列表移除，而 dropsCampaign
/// 进度接口仍返回 ACTIVE / CLAIMABLE、claim 也只返回 ELIGIBLE_FOR_ALL 却发不出码；
/// 据此可判定「已售罄」，停止无效的观看与领取重试。
pub async fn reward_campaigns_available (client: &Client) -> Result<Vec<String>, TwitchError> {
    let gql = GQLOperation::new("ViewerDropsDashboard")
        .with_extensions("69750554e0a81492f2d343558f84bdf3e324767650a2dbb6e79a3c629b4548cf")
        .with_variables(json!({ "fetchRewardCampaigns": true }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let list = get_value_from_vec(gql, &["data", "rewardCampaignsAvailableToUser"])?;
    let mut ids = Vec::new();
    if let Some(arr) = list.as_array() {
        for c in arr {
            if let Some(id) = c.get("id").and_then(|x| x.as_str()) {
                ids.push(id.to_string());
            }
        }
    }
    Ok(ids)
}

/// 新版掉宝页「所有活动」里的奖励活动（订阅奖励 / 合集 / 每日观看奖励等）。
/// 使用当前 ViewerDropsDashboard 持久化查询 hash 并带 fetchRewardCampaigns: true。
pub async fn reward_campaigns (client: &Client) -> Result<Vec<RewardCampaign>, TwitchError> {
    let gql = GQLOperation::new("ViewerDropsDashboard")
        .with_extensions("69750554e0a81492f2d343558f84bdf3e324767650a2dbb6e79a3c629b4548cf")
        .with_variables(json!({
            "fetchRewardCampaigns": true
        }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let list = get_value_from_vec(gql, &["data", "rewardCampaignsAvailableToUser"])?;
    let mut rewards: Vec<RewardCampaign> = serde_json::from_value(list)?;

    // 官网「所有活动」页的真实查询 NewAllCampaignsPage：rewardCampaignsAvailableToUser 只是
    // 当前账号/地区可领的子集（7 个 Minecraft 奖励活动只返回 4 个），dropsCampaigns 全量里
    // 按 distributionType=CODE 补齐兑换码型奖励活动（Minecraft 7 个、Fallout 等）。
    const ALL_CAMPAIGNS_QUERY: &str = "query NewAllCampaignsPage{dropsCampaigns(includeUpcoming:true){id name brandName description status startAt endAt game{id displayName boxArtURL(width:144,height:192) viewersCount} rewardGroups{id progressCriteria{categories{id displayName} requirementType requirements{minutesWatched subs}} rewards{id name thumbnailURL distributionType}}}}";
    if let Ok(resp) = client
        .post(gql_url())
        .json(&GQLOperation::new("NewAllCampaignsPage")._with_query(ALL_CAMPAIGNS_QUERY).with_variables(json!({})))
        .send()
        .await
    {
        if resp.status().is_success() {
            if let Ok(v) = resp.json::<Value>().await {
                if let Some(arr) = v.pointer("/data/dropsCampaigns").and_then(|x| x.as_array()) {
                    let now = chrono::Utc::now();
                    let mut known: std::collections::HashSet<String> = rewards.iter().map(|r| r.id.clone()).collect();
                    let mut seen_names: std::collections::HashSet<String> = std::collections::HashSet::new();
                    for c in arr {
                        let id = c.get("id").and_then(|x| x.as_str()).unwrap_or("");
                        if id.is_empty() || known.contains(id) {
                            continue;
                        }
                        let name = c.get("name").and_then(|x| x.as_str()).unwrap_or("").to_string();
                        let is_code = c
                            .get("rewardGroups")
                            .and_then(|g| g.as_array())
                            .map(|gs| {
                                gs.iter().any(|g| {
                                    g.get("rewards")
                                        .and_then(|r| r.as_array())
                                        .map(|rs| rs.iter().any(|r| r.get("distributionType").and_then(|d| d.as_str()) == Some("CODE")))
                                        .unwrap_or(false)
                                })
                            })
                            .unwrap_or(false);
                        if !is_code {
                            continue;
                        }
                        let starts = c.get("startAt").and_then(|x| x.as_str()).unwrap_or("").to_string();
                        let ends = c.get("endAt").and_then(|x| x.as_str()).unwrap_or("").to_string();
                        let expired = chrono::DateTime::parse_from_rfc3339(&ends)
                            .map(|t| t.with_timezone(&chrono::Utc) <= now)
                            .unwrap_or(false);
                        if expired || !seen_names.insert(name.to_lowercase()) {
                            continue;
                        }
                        let game = c.get("game").and_then(|g| {
                            let gid = g.get("id")?.as_str()?.to_string();
                            Some(CampaignGame {
                                id: gid,
                                displayName: g.get("displayName").and_then(|x| x.as_str()).unwrap_or("").to_string(),
                                boxArtURL: g.get("boxArtURL").and_then(|x| x.as_str()).unwrap_or("").to_string(),
                            })
                        });
                        let mut groups: Vec<RewardGroupSummary> = Vec::new();
                        let mut goal: u64 = 0;
                        if let Some(gs) = c.get("rewardGroups").and_then(|x| x.as_array()) {
                            for g in gs {
                                let req = g.get("progressCriteria").and_then(|p| p.get("requirements"));
                                let minutes = req.and_then(|r| r.get("minutesWatched")).and_then(|x| x.as_u64()).unwrap_or(0);
                                let subs = req.and_then(|r| r.get("subs")).and_then(|x| x.as_u64()).unwrap_or(0);
                                if minutes > goal {
                                    goal = minutes;
                                }
                                groups.push(RewardGroupSummary {
                                    id: g.get("id").and_then(|x| x.as_str()).unwrap_or("").to_string(),
                                    name: String::new(),
                                    unlockRequirements: Some(RewardUnlockRequirements {
                                        subsGoal: Some(subs),
                                        minuteWatchedGoal: Some(minutes),
                                    }),
                                });
                            }
                        }
                        known.insert(id.to_string());
                        rewards.push(RewardCampaign {
                            id: id.to_string(),
                            name,
                            startsAt: starts,
                            endsAt: ends,
                            status: "ACTIVE".to_string(),
                            summary: c.get("description").and_then(|x| x.as_str()).unwrap_or("").to_string(),
                            isSitewide: false,
                            game,
                            unlockRequirements: Some(RewardUnlockRequirements {
                                subsGoal: Some(0),
                                minuteWatchedGoal: Some(goal),
                            }),
                            rewardGroups: groups,
                        });
                    }
                }
            }
        }
    }
    Ok(rewards)
}

/// 奖励活动的进度与解锁条件（自定义 GraphQL 查询，Twitch 接受非持久化查询）。
pub async fn reward_campaign_progress (client: &Client, campaign_id: &str) -> Result<RewardCampaignProgress, TwitchError> {
    let query = r#"query RCProgress($id: ID!) {
  dropsCampaign(id: $id) {
    id
    name
    status
    startAt
    endAt
    rewardGroups {
      id
      name
      progressCriteria {
        categories { id displayName }
        requirementType
        requirements { minutesWatched subs turboSubs }
        repeatableConfig { repeatableTimes shouldCompleteAllRepeatsToEarn }
      }
      rewards { id name thumbnailURL distributionType isAccountConnected accountLinkURL }
      self { status currentMinutesWatched currentSubs currentTurboSubs grantCount nextEligibleAt currentWindow { expiresAt } }
    }
  }
}"#;
    let gql = GQLOperation::new("RCProgress")
        .with_variables(json!({ "id": campaign_id }))
        ._with_query(query);
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let camp = get_value_from_vec(gql, &["data", "dropsCampaign"])?;
    let progress: RewardCampaignProgress = serde_json::from_value(camp)?;
    Ok(progress)
}

/// 某个奖励活动当前正在参与（且正在直播）的频道列表。
pub async fn reward_participating_channels (client: &Client, campaign_id: &str, first: u64) -> Result<Vec<RewardParticipant>, TwitchError> {
    let query = r#"query DropsCampaignParticipatingStreams($campaignID: ID!, $first: Int) {
  dropsCampaignParticipatingChannels(campaignID: $campaignID, first: $first) {
    totalCount
    isSitewide
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        login
        displayName
        stream { id title viewersCount }
      }
    }
  }
}"#;
    let gql = GQLOperation::new("DropsCampaignParticipatingStreams")
        .with_variables(json!({ "campaignID": campaign_id, "first": first }))
        ._with_query(query);
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let edges = get_value_from_vec(gql, &["data", "dropsCampaignParticipatingChannels", "edges"])?;
    let mut out = Vec::new();
    if let Some(arr) = edges.as_array() {
        for edge in arr {
            if let Some(node) = edge.get("node") {
                if let Ok(p) = serde_json::from_value::<RewardParticipant>(node.clone()) {
                    out.push(p);
                }
            }
        }
    }
    Ok(out)
}

/// 观看某个频道时，该频道下所有奖励活动的当前账号进度（含奖励组 self 状态）。
pub async fn channel_reward_progress (client: &Client, channel_id: &str) -> Result<Vec<RewardCampaignProgress>, TwitchError> {
    let gql = GQLOperation::new("DropChannelCampaignsProgress")
        .with_extensions("723272b344f9179ac5e7e14ac425b4f3438867c69a6634e061908e6c4ef60e66")
        .with_variables(json!({
            "channelID": channel_id
        }));
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let list = get_value_from_vec(gql, &["data", "channelDropCampaignsProgress"])?;
    let out: Vec<RewardCampaignProgress> = serde_json::from_value(list)?;
    Ok(out)
}

/// 查询已领取奖励活动的兑换码（前端 RewardCodeModal 使用的同款查询）。
/// 返回 None 表示尚未领取或平台未生成兑换码。
pub async fn reward_code (client: &Client, campaign_id: &str, reward_id: &str) -> Result<Option<RewardCode>, TwitchError> {
    let query = r#"query RewardCodeModal($rewardCampaignID: ID!, $rewardID: ID!) {
  currentUser {
    id
    inventory {
      rewardValue(rewardCampaignID: $rewardCampaignID, rewardID: $rewardID) {
        value
        rewardID
        rewardCampaignID
        expiresAt
      }
    }
  }
}"#;
    let gql = GQLOperation::new("RewardCodeModal")
        .with_variables(json!({ "rewardCampaignID": campaign_id, "rewardID": reward_id }))
        ._with_query(query);
    let gql = client.post(gql_url()).json(&gql).send().await?;
    check_response_error(&gql).await?;
    let gql: Value = gql.json().await?;
    let val = gql.pointer("/data/currentUser/inventory/rewardValue").cloned().unwrap_or(Value::Null);
    if val.is_null() {
        return Ok(None);
    }
    let code: RewardCode = serde_json::from_value(val)?;
    if code.value.trim().is_empty() {
        return Ok(None);
    }
    Ok(Some(code))
}
