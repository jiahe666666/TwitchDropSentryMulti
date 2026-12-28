# 🚀 DropSentry
[![Discord](https://img.shields.io/discord/1437005378750775359?style=for-the-badge&logo=discord&label=加入Discord)](https://discord.gg/7H7n4RPtJG)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Rust](https://img.shields.io/badge/Rust-000000?style=for-the-badge&logo=rust&logoColor=white)](https://www.rust-lang.org)
[![Version](https://img.shields.io/badge/Version-1.0.8-success?style=for-the-badge)](https://github.com/this-is-really/TwitchDropSentryMulti/releases)

**新一代 Twitch 掉宝多账号挂机工具。**
同时为**所有账号**观看直播并领取限时掉宝——全自动、极速、轻量。

---
> [!IMPORTANT]
> **DropSentry 1.0.8 —— 掉宝领取更可靠、运行更稳定**
>
> 本版本重点优化了掉宝领取成功率、错误处理，并升级了依赖，挂机更流畅。
>
> 排查问题请使用 `--debug` 查看完整运行时日志

## ✨ 为什么选择 DropSentry
- **真正的多账号支持**——想同时挂多少个 Twitch 账号都可以
- **智能游戏优先级**——只需在文件里列出游戏，越靠上优先级越高
- **代理支持**——每个账号可配独立代理，隐私更安全
- **Discord Webhook 通知**——掉宝领取、挂机状态实时推送
- **自动账号体检**——失效账号自动检测并隔离清理
- **开机自启 + 配置全可定制**
- **精美实时界面**，每个账号独立进度条
- **自动领取 + 防重复领取**
- **轻量极速**——纯 Rust，无浏览器，无臃肿

![DropSentry 界面](assets/bars.gif)

**本项目是原版 [TwitchDropSentry](https://github.com/this-is-really/TwitchDropSentry) 的多账号进化分支**，为真正的掉宝农场主打造。

## 🚀 快速上手（30 秒）
1. 从 [Releases](https://github.com/this-is-really/TwitchDropSentryMulti/releases) 下载最新版本
2. **Windows**：直接双击运行 `twitchdrops_miner.exe`  
   **Linux**：先赋予执行权限  
   ```bash
   chmod +x twitchdrops_miner-linux-x86_64
   ```
   再运行 `./twitchdrops_miner-linux-x86_64`
3. 登录你的所有账号（会话会自动保存）
4. 完成——工具会自动创建 `lists/` 文件夹并立即开始挂机

## ⚙️ 配置说明（1.0.1 起）
所有设置都集中在一个文件里：  
**`data/config.json`**

```json
{
  "games_path": "./lists/games.txt",
  "proxies_path": "./lists/proxies.txt",
  "autostart": false,
  "discord_webhook_url": ""
}
```

### Discord Webhook 推送（1.0.1 起）
- 新增字段：**`discord_webhook_url`**
- 粘贴你的 Discord Webhook 地址即可开启通知。
- 留空（`""`）则完全关闭通知。

**开启推送示例：**
```json
{
  "games_path": "./lists/games.txt",
  "proxies_path": "./lists/proxies.txt",
  "autostart": false,
  "discord_webhook_url": "https://discord.com/api/webhooks/1488241374007660735/VndLpLuv6iE_jBiNwVBmsIoiSA8pDNsxssjsCxDs_DaA-U2fwrge7wPfSFctVwSAo1X_"
}
```

**通知预览：**  
![Webhook 通知](assets/webhook.png)

### 账号有效性检查（1.0.4 起）
- DropSentry 会在启动时及挂机过程中检查每个账号的健康状态。
- 对每个账号向 Twitch 发起真实请求——若返回错误（封禁、会话过期、凭证无效），即判定为失效账号。
- 失效账号会自动移入 **`delete_accounts/`** 文件夹，活跃账号列表保持干净，无需手动清理。
- 其余有效账号的挂机不受影响、继续进行。

### 程序会自动完成的事
- 首次启动自动创建 `lists/` 文件夹及所需文件
- 也可自行指定自定义路径
- 老配置会自动补上 `discord_webhook_url` 字段
- 失效账号自动检测并移入 `delete_accounts/`

### `lists/games.txt`（越靠上优先级越高）
```txt
THE FINALS
Marvel Rivals
Warhammer 40,000: Darktide
Rust
Valorant
```
**游戏在列表中越靠上，优先级越高。**  
工具会先为排第一的游戏找直播间，再依次往下找。

### `lists/proxies.txt`（每行一个代理）
```txt
socks5://user:pass@123.45.67.89:1080
http://192.168.0.1:8080
socks5://2esfs:323e@192.168.0.1:8000
```
完整支持 HTTP 与 SOCKS5（可带或不带账号密码）。

## 工作原理
1. 登录**所有**已配置的 Twitch 账号
2. 通过 Twitch API 校验每个账号健康度，隔离失效账号
3. 拉取当前掉宝活动
4. 为每个账号挑选最高优先级的符合条件游戏
5. 为该游戏寻找最优直播间（没开播就耐心等待）
6. 通过官方 Twitch GQL 模拟真实观看
7. 每个账号实时显示精美进度
8. 自动领取掉宝并记录历史防重复
9. 已配置时推送 Discord Webhook 通知

## 📥 预编译版本

DropSentry 为主流平台提供**官方预编译二进制**。  
全部构建见 [Releases 页面](https://github.com/this-is-really/TwitchDropSentryMulti/releases)。

### 支持的平台

| 操作系统       | 架构              | 文件名                                      | 说明 |
|------------------------|---------------------------|--------------------------------------------------|-------|
| **Windows**            | x86_64                    | `twitchdrops_miner-windows-x86_64.exe`          | 双击运行 |
| **Linux**              | x86_64                    | `twitchdrops_miner-linux-x86_64`                | 需 `chmod +x` |
| **Linux**              | aarch64 (ARM64)           | `twitchdrops_miner-linux-aarch64`               | 需 `chmod +x` |
| **macOS**              | Apple Silicon (aarch64)   | `twitchdrops_miner-macos-aarch64`               | 需 `chmod +x` |
| **macOS**              | Intel (x86_64)            | `twitchdrops_miner-macos-x86_64`                | 需 `chmod +x` |

**Linux / macOS 一键赋权：**
```bash
chmod +x twitchdrops_miner-*
```

## 💾 数据与安全
所有会话与数据均以明文 JSON 存放在 `data/` 文件夹。  
**建议：** 使用专用挂机小号，并务必配置代理。  
封号或数据泄露风险自负。

## 🐞 反馈 Bug
发现 Bug（严重或轻微）请立即提 **Issue**。  
每一条反馈都会让项目变得更好。

## 🛠️ 调试模式（`--debug`）
- 以 `--debug` 运行可输出启动、账号校验、观看、掉宝拉取的详细诊断日志。
- 排查问题时最推荐的采集方式。
- 提 Issue 时请附上：
  - 完整的 `--debug` 控制台输出
  - 你执行的确切命令
  - 相关的 `data/config.json` 设置
  - 被移入 `delete_accounts/` 的文件情况

## ⭐ 支持本项目
如果 DropSentry 帮你刷到了掉宝，欢迎点个 **star** ⭐  
这是持续更新的最大动力。

## ❤️ 赞助开发者
<div align="center">
  <a href="https://www.donationalerts.com/r/this_is_really">
    <img src="https://www.donationalerts.com/img/brand/donationalerts.svg" height="45">
  </a>
  <br><br>
  <a href="https://boosty.to/this-is-really">Boosty</a>
  <br><br>
  <b>USDT (TRC20):</b> <code>TRiVzMYpcDovpw2g614FGGzFR9Ws6gXqgU</code>
</div>

---
**用 ❤️ 献给 Twitch 社区**  
**许可证：** [MIT](LICENSE)  
**版本：** 1.0.8
