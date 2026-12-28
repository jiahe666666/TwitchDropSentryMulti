# 接入 Kasada integrity（本地改动说明）

> 目的：让本工具能刷**新注册**的账号。Twitch 现在对掉宝面板做了 integrity 校验，
> 没有 `Client-Integrity` 时 `ViewerDropsDashboard` 直接返回
> `{"errors":[{"message":"failed integrity check","extensions":{"code":"IntegrityCheckFailed"}}]}`，
> 账号会在启动时被判失效并移进 `delete_accounts/`。

## 改了哪三处

### 1. `Cargo.toml` —— gql 依赖改成本地副本

```toml
twitch-gql-rs = { path = "vendor/twitch-gql-rs" }
```

### 2. `vendor/twitch-gql-rs/src/lib.rs` —— `get_headers()` 里注入 Kasada 头

在 `Authorization` 之后追加：读 `KSD_INTEGRITY_FILE`（默认 `data/integrity.json`），
按**当前 access_token** 取条目，注入

```
Client-Integrity: <v4.local.…>
x-kpsdk-v: j-1.2.1020
x-kpsdk-ct: <票>
x-kpsdk-cd: <cd>
client-session-id: <签名时用的那个>
```

没有对应条目就什么都不加（行为与上游一致，不会破坏旧用法）。

### 3. 账号文件（`data/<login>.json`）

`client_id` 必须等于**签发该 access_token 的那个 Client-ID**。
我们自己注册用的是 `kimne78kx3ncx6brgo4mv6wki5h1ko`；
用模板里的 `r8s4dac0…` 会直接 401（`Unauthorized`）。

## 怎么跑

```bash
# ① 签名：铸一张票 -> 以该用户身份调 /integrity -> 写 integrity.json
python <twitchdrop>/pack_kasada/integrity.py \
  --accounts data/*.json \
  --out integrity.json \
  --loop 600            # 每 600s 续签；去掉就是只签一次

# ② 启动（签名表放在 data/ 外面，否则会被当成账号文件解析）
KSD_INTEGRITY_FILE=integrity.json ./target/release/twitchdrops_miner.exe --debug
```

> 注意：`integrity.json` 不能放在 `data/` 里 —— 启动时会遍历 `data/*.json` 当账号加载。

## 已验到的程度

| 环节 | 结果 |
|---|---|
| 账号加载（`get_campaign`） | 通过，不再被移入 `delete_accounts/` |
| 掉宝面板（campaign 列表） | 返回真实数据（实测 4 个活动） |
| 观看同步 / 进度追踪 | 启动成功 |
| 观看心跳（spade） | `POST https://beacon.twitch.tv/track` → **204，已计入** |
| 频道掉宝查询 | 正常返回 |

## 还卡着两处（都与 Kasada 无关）

1. **`DropCampaignDetails` 返回 `{"data":{"user":null}}`**
   连 `shroud` 这种老频道也一样 ⇒ 该持久查询的 hash/变量在 Twitch 侧已变，
   上游 crate 的用法过时。要么换成 web 端当前用的查询，要么用 `dropCampaigns` 里已有的字段绕过。

2. **WebSocket 不走代理**
   `src/stream.rs` 里 `connect_async("wss://pubsub-edge.twitch.tv/v1")` 直连，
   在只能通过代理出网的机器上必然失败（`os error 10061`）。
   需要给它加 `tokio-tungstenite` 的代理支持，或整机做透明代理。

## 关键结论（省得下次重踩）

- `/integrity` **必须带 `Authorization`**：不带签出来的是匿名 token（492 字符），GQL 不认；
  带了是 505~511 字符，才管用。
- token 与 **device_id / client-session-id** 绑定：签名时用的那一对，发请求时必须一致。
- token 是**按用户**签的，所以每个账号都要单独签一次（一次约 7 秒）。
