# wechat-kit (`wx`)

统一的 macOS 微信工具箱：**本地加密数据库只读全库查询** + **实时 Frida/OneBot Bridge 主动交互** + **AI Agent Skill（低 Token、免 MCP）**。

将以下两个方向的能力整合进单个命令行工具 `wx`：
- **本地只读层**（基于 `huohuoer/wechat-cli`，零风控、毫秒级）：实时 SQLCipher 解密 + WAL 回放，覆盖聊天记录、未读、通讯录、群成员、收藏夹、统计导出，并新增 **公众号推送（`biz`）**、**本地朋友圈（`sns-local`）**、**群接龙（`solitaire`）**。
- **实时 Hook 层**（基于 `wechat_chatter` / `Gusion1017/WeChat-ChatBot-Mac` 4.2.x Bridge）：按昵称/备注/群名自动解析发送消息与语音、按需拉取入站图片/语音、实时朋友圈读写与配图解密、增强版实时群归档（群名/备注自动翻译 + 防撤回留档）、LaunchAgent 服务管理。
- **Agent Skill**：内置 [skills/wechat-kit/SKILL.md](skills/wechat-kit/SKILL.md)，让 Claude Code / Codex / Antigravity 直接调用 `wx`，无需常驻 MCP 占用上下文 Token。

---

## 安装

```bash
git clone https://github.com/Alllynnn/wechat-kit.git
cd wechat-kit
uv tool install --editable .
# 或 pip install -e .
```

安装后即可全局使用 `wx`（同时保留 `wechat-cli` 别名）。

### 一键体检与安装 Go+Frida Bridge（路线 B 自研源码 + CI 自动构建）

本仓库已合规整合 GPL-3.0 的 Go + Frida Bridge 完整源码（`bridge/`）与 GitHub Actions `macos-15` 自动构建发布流水线，支持直接下载预编译 Release 或本地从源码编译：

```bash
# 一键检查环境就绪状态（只读查库 / Bridge / Node 监听 / 可选语音依赖）
wx doctor

# 下载 GitHub Actions 自动编译并校验 SHA256 的 macOS arm64 Bridge
wx setup-bridge

# 或在 macOS Apple Silicon 本机直接从 bridge/ 源码编译安装
wx setup-bridge --from-source
```

> 底层 Go+Frida 二次开发与自动发版详见 [docs/bridge-development.md](docs/bridge-development.md)。

### 跨平台协议桥接（Windows / Linux / macOS 无头通用）

不依赖桌面端 Hook，内置**官方 iLink 协议**（扫码即用、零风控）与 **iPad 协议通用适配桥**（兼容 `GeWeChat` / `WeChatPadPro`），统一暴露本地 `127.0.0.1:58080` 接口与同一份 `inbox.db`：

```bash
wx protocol init --backend ilink      # 或 gewechat / wechatpadpro
wx protocol login                     # 官方 iLink 扫码自动保存 bot_token
wx protocol serve                     # 启动跨平台协议桥（Windows/Linux/macOS 通用）
```

> 完整配置与 Windows 无黑窗常驻脚本详见 [docs/protocol-bridge.md](docs/protocol-bridge.md)。

---

## 命令速查

### 1. 本地只读查询（SQLCipher）

首次使用先提取数据库密钥（macOS 需运行微信并授权）：

```bash
wx init
```

已有 `~/.wechat-cli/config.json` 与 `all_keys.json` 时会自动无缝复用，无需重新初始化。

| 命令 | 说明 |
|---|---|
| `wx sessions [--limit 20]` | 最近会话列表 |
| `wx unread` | 未读会话列表 |
| `wx new-messages` | 自上次调用以来的增量新消息 |
| `wx history "<联系人/群>" [--limit 30]` | 查询聊天历史 |
| `wx search "<关键词>" [--chat "<群>"]` | 全文搜索聊天记录 |
| `wx contacts [--query "<词>"]` | 搜索联系人 / 群聊 |
| `wx members "<群名>"` | 查看群成员名单 |
| `wx favorites [--limit 20]` | 查看微信收藏夹 |
| `wx files [--kind file\|image\|video\|all] [--ext pdf] [--exists-only]` | 检索本地落盘的聊天文件、图片、视频真实磁盘路径（`hardlink.db`） |
| `wx biz [--account "<号>"] [--days 7]` | 查询公众号 / 服务号推送文章列表与链接 |
| `wx biz-read "<mp.weixin.qq.com URL>" [--save out.md]` | 抓取公众号文章正文、图片并导出 Markdown |
| `wx finder list` / `wx finder search "<博主名>"` / `wx finder author "<博主名>" --all [--download]` | 视频号本地聚合 + 在线搜索博主、拉取主页全部视频并一键批量解密下载 MP4 |
| `wx finder comments <id>` / `wx finder replays "<博主>"` / `wx finder tasks` | 视频号评论、直播回放与批量下载队列进度 |
| `wx mp list` / `wx mp articles "<公众号/biz>" [--all]` | 公众号在线历史文章列表翻页拉取 |
| `wx channels status \| start \| stop \| logs \| clash-snippet` | 管理本地 `wx_channels_download` 视频号/公众号引擎（附 Clash 协同规则） |
| `wx voice-local [--export <svr_id> -o out.silk]` | 查询本地历史语音并导出 SILK v3 音频 |
| `wx emoticons [--packs]` | 查询自定义表情包与表情商店专辑 |
| `wx sns-local [--author "<人>"] [--notifications]` | 查询本地缓存朋友圈与互动通知 |
| `wx solitaire [--chat "<群>"]` | 查询群接龙 |
| `wx stats "<群名>"` / `wx export "<群名>"` | 聊天活跃度统计 / 导出 Markdown |

### 2. 实时 Bridge 与主动交互

搭配 macOS WeChat `4.2.1.9` + OneBot bridge（默认监听 `127.0.0.1:58080`）：

| 命令 | 说明 |
|---|---|
| `wx bridge status \| start \| stop \| restart \| logs` | 查看与管理 WeChat-Chatter、Bridge 和 LaunchAgent |
| `wx bridge toggle --sns-enable true --sns-write false --pat-send false` | 切换 `4_2_1_9_mac.json` 中的发送 / 朋友圈 / 语音 / 拍一拍开关 |
| `wx send "<昵称/群名/wxid>" "<文本>" [--at "<成员>"] [--dry-run]` | 发送文本消息（自动用通讯录解析目标，群 `@` 优先群昵称/微信昵称） |
| `wx reply "<目标>" <message_id> "<文本>" [--dry-run]` | 无头引用回复指定消息（`sendappmsg type=57`，锁屏可用） |
| `wx revoke "<目标>" <message_id> [--dry-run]` | 无头撤回 2 分钟内本人消息（`revokemsg 0x252`，锁屏可用） |
| `wx send-image` / `wx send-file` / `wx send-video` / `wx send-voice` / `wx pat` | 发送图片、文件、视频、原生语音与拍一拍 |
| `wx fetch-file` / `wx fetch-image` / `wx fetch-voice` / `wx transcribe-voice` | 统一拉取入站文件/图片/语音，并支持本地离线语音转文字 |
| `wx media-status` / `wx voice-status` | 查看收发媒体与语音通道诊断状态 |
| `wx sns status \| timeline \| sync \| detail \| media` | 实时朋友圈读取与配图自动解密 |
| `wx sns post \| comment \| like` | 朋友圈发布、评论回复、点赞（需 `snsWrite=true`） |
| `wx archive [--date YYYY-MM-DD] [--recalls] [--group "<群>"]` | 查看实时群聊归档与防撤回记录 |

### 3. 实时监听（群名翻译 + 防撤回）

`runtime/scripts/group-message-listener.js` 连接 `ws://127.0.0.1:58080/ws`：
- 自动通过 `get_contact_directory` 补全 `group_name` 与发送者备注/昵称；
- 内存环形缓存最近 4096 条消息，捕获微信撤回系统消息（`msg_type=10002` / `revokemsg`）并写入 `recalls.jsonl`；
- 按天归档为 `YYYY-MM-DD.jsonl`（默认保留 7 天，权限 `0600`）；
- 同时将全量消息（含 `filehelper`、私聊与群聊的本人指令）写入本地 SQLite `runtime/inbox.db`（WAL 模式），供 AI 触发守护进程消费。

### 4. 微信触发本地 AI（`wx daemon` + Webhook 唤醒）

支持在微信（例如「文件传输助手 `filehelper`」或白名单专属群）发送 `#ai <提示词>` 或命中自定义规则，触发本地 AI 执行并回传结果（内置历史回放 180s 保护、AI 自发消息指纹防循环、3-游标零竞态合并唤醒与 HMAC-SHA256 签名）：

```bash
# 初始化 ~/.config/wechat-inbox-daemon/config.json（默认仅允许 filehelper 自己发出的 #ai 指令）
wx daemon init

# 添加专属群聊到 AI 触发白名单（支持群名自动解析）
wx daemon allow-chat "我的AI助手群"

# 添加自定义提示词规则（支持前缀 / 关键词 / 正则 / 多泳道）
wx daemon rule add --name "daily_summary" --prefix "#总结" \
  --prompt "请结合本地微信记录完成：{prompt}"

# 安装并启动 macOS LaunchAgent 常驻守护进程
wx daemon install-agent
wx daemon status
wx daemon test-webhook

# 供被唤醒的 AI 线程读取待处理指令并确认游标
wx daemon pending
wx daemon ack <id>
```

> 脱敏配置模板见 [runtime/config/inbox-daemon.example.json](runtime/config/inbox-daemon.example.json)；如需将 `wechat-kit` 作为独立外部渠道（`kind: "jsonl_queue"`）挂载到 `Alllynnn/lark-doppel`，请参阅 [docs/lark-doppel-integration.md](docs/lark-doppel-integration.md)。

### 5. 接入 AstrBot 陪聊机器人（`wx astrbot` 反向 WS 桥接）

无需抢占单连接 `/ws`，直接把 `inbox.db` 与本地 Bridge 封装为标准 OneBot v11 反向 WebSocket 客户端对接本地 AstrBot（`aiocqhttp`），内置 **默认暂停（PAUSED）**、**严格联系人白名单**、**连发防抖合句** 与 **防自循环保护**：

```bash
wx astrbot status
wx astrbot allow-chat "filehelper" --allow-self   # 先在文件传输助手试聊调教
wx astrbot allow-chat "<联系人备注或群名>"          # 添加目标会话白名单
wx astrbot resume                                 # 正式开启（热生效，无需重启）
wx astrbot pause                                  # 一键随时暂停
```

### 6. 配置为 AI Agent Skill

```bash
ln -s "$(pwd)/skills/wechat-kit" ~/.agents/skills/wechat-kit
```

---

## 致谢与许可

本项目采用 **GPL-3.0** 协议开源，整合与借鉴了以下开源项目（完整声明见 [NOTICE](NOTICE)）：
- [huohuoer/wechat-cli](https://github.com/huohuoer/wechat-cli)（Apache-2.0）
- [yincongcyincong/wechat_chatter](https://github.com/yincongcyincong/wechat_chatter)（GPL-3.0）
- [Gusion1017/WeChat-ChatBot-Mac](https://github.com/Gusion1017/WeChat-ChatBot-Mac)（GPL-3.0）

> 免责声明：本项目仅供个人学习与研究使用。使用 Hook / 主动发送能力存在客户端兼容性与账号风控风险，请自行评估并承担责任。
