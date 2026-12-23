---
name: wechat-kit
description: >
  Unified macOS WeChat CLI (`wx`): query local encrypted WeChat databases (chat history,
  unread sessions, search, contacts, group members, favorites, local chat files/images/videos,
  official account articles + full Markdown fetch, WeChat Channels/Finder videos, local voice
  SILK export, custom emoticons, cached Moments, group solitaire) and interact live via local
  OneBot/Frida bridge (send text/image/file/video/voice/pat, fetch inbound media, live Moments
  timeline/media/post/comment/like, anti-recall archive, bridge service management). Use
  whenever the user asks to read, search, summarize, export, or send WeChat messages, read
  official account articles, inspect Finder videos or chat files, check Moments/favorites, or
  manage WeChat-Chatter.
---

# WeChat Kit (`wx`)

Use `wx` directly via shell instead of MCP to keep token usage minimal. Commands output compact JSON by default (`--format text` or `--format markdown` where supported).

## 1. Local Read-Only Queries (Fast, Zero Ban Risk)

Uses local SQLCipher decryption (`~/.wechat-kit` or `~/.wechat-cli` keys). Works even when the live bridge is stopped.

- **Sessions & chat history**:
  - `wx sessions --limit 15` / `wx unread` / `wx new-messages`
  - `wx history "<name_or_group>" --limit 30 [--start-time YYYY-MM-DD]`
  - `wx search "<keyword>" [--chat "<name_or_group>"] --limit 30`
  - `wx export "<name_or_group>" --format md --output <file>` / `wx stats "<name_or_group>"`
- **Contacts, groups, favorites**:
  - `wx contacts --query "<keyword>"` / `wx members "<group_name>"` / `wx favorites --limit 20`
- **Local chat files / images / videos (`hardlink.db`)**:
  - `wx files --kind file|image|video|all [--chat "<name>"] [--query "<kw>"] [--ext pdf] [--exists-only] --limit 30`
- **Official Accounts (公众号列表 + 文章正文提取)**:
  - `wx biz [--account "<name>"] [--query "<kw>"] [--days 7] --limit 20`
  - `wx biz-read "<mp.weixin.qq.com URL>" [--format markdown] [--save <out.md>]`
- **WeChat Channels / Finder (视频号本地聚合 + 在线博主全量抓取/批量下载)**:
  - Local DB: `wx finder list [--source all|chat|favorite|sns] [--chat "<name>"] [--author "<name>"] [--query "<kw>"] --limit 30`
  - Local cover/media: `wx finder download <object_id> [--kind cover|media] -o <file>`
  - Online creator search: `wx finder search "<creator_name>"`
  - Online creator full feed & batch MP4 download: `wx finder author "<creator_name_or_username>" [--all | --limit 20] [--download -o ~/Downloads/wx-channels] [--save-json out.json]`
  - Online comments / live replays / download queue: `wx finder comments <id>` / `wx finder replays "<creator>"` / `wx finder tasks`
- **Online Official Account History (公众号在线历史文章)**:
  - `wx mp list [--query "<name>"]` / `wx mp articles "<biz_or_name>" [--all] --format text`
- **Channels Sidecar Management**:
  - `wx channels status|start|stop|logs|clash-snippet`
- **Historical voices, custom emoticons, cached Moments, solitaire**:
  - `wx voice-local [--chat "<name>"] [--export <svr_id> -o <out.silk>] --limit 20`
  - `wx emoticons [--packs] [--query "<kw>"] --limit 30`
  - `wx sns-local [--author "<name>"] [--query "<kw>"] [--notifications] --limit 20`
  - `wx solitaire [--chat "<group>"] --limit 10`

## 2. Live Bridge Actions (Requires `WeChat-Chatter` + OneBot Bridge)

Check health first if a bridge call fails: `wx bridge status`.

- **Send messages & media** (auto-resolves remark/nickname/group name via `contact.db`; **ALWAYS confirm with the user before sending**):
  - `wx send "<target>" "<text>" [--at "<member>"] [--dry-run]`
  - `wx reply "<target>" <message_id> "<text>" [--dry-run]`（R3 底层无头引用回复 `sendappmsg type=57`，锁屏可用，自动从 `inbox.db` 补全被引用消息元数据）
  - `wx revoke "<target>" <message_id> [--dry-run]`（R3 底层无头撤回 `revokemsg 0x252`，锁屏可用，仅支持 2 分钟内本人消息）
  - `wx send-file "<target>" <path_or_url> [--mode auto|bridge|gui] [--caption "<附言>"] [--dry-run]`（4.2.1.9 已打通 R3 底层无头协议 `uploadappattach`+`sendappmsg`，锁屏直发且自动保留原文件名/后缀）
  - `wx send-image "<target>" <path_or_url> [--mode auto|bridge|gui] [--caption "<附言>"] [--dry-run]`（4.2.1.9 已打通 R3 底层无头传图 `CdnManager`+`uploadmsgimg`，锁屏直发）
  - `wx send-video "<target>" <path_or_url> [--mode auto|bridge|gui] [--caption "<附言>"] [--dry-run]`（4.2.1.9 已打通 R3 底层无头传视频 `uploadvideo 0x95`，锁屏直发，失败自动降级桌面通道）
  - `wx send-voice "<target>" <audio_file> [--duration-ms 0] [--dry-run]`（自动将 MP3/M4A/WAV/AIFF/SILK/PCM 转为 16kHz 单声道 PCM 并自动计算时长，R3 底层无头 `uploadvoice 0x7f` 锁屏直发）
  - `wx pat "<target>" [--member "<group_member>"] [--dry-run]`（R3 底层无头拍一拍 `sendpat 0x351`，支持冷启动无 seed 兜底）
- **Receive / Fetch inbound files, media & offline Voice ASR**:
  - `wx fetch-file [--message-id <msg_id>] [--chat "<name_or_id>"] [--query "<kw>"] [--ext pdf] [--kind file|image|video|voice|all] [--out-dir /tmp/wx-media]`
  - `wx transcribe-voice <message_id_or_audio_path> [--language zh]`（离线 SILK v3 / WAV / MP3 -> `faster-whisper-large-v3-turbo` 语音转文字，零云端 API 依赖）
  - `wx fetch-image <message_id>` / `wx fetch-voice <message_id>` / `wx media-status` / `wx voice-status`
- **Live Moments (SNS)** (requires `snsEnable=true`; writes also require `snsWrite=true`):
  - `wx sns status|timeline|sync|detail|media|post|comment|like`
- **Live group archive & anti-recall**:
  - `wx archive [--date YYYY-MM-DD] [--group "<name>"] [--query "<kw>"] --limit 50`
  - `wx archive --recalls [--group "<name>"] --limit 30`
- **Bridge lifecycle & switches**:
  - `wx bridge status|start|stop|restart|logs`
  - `wx bridge toggle --sns-enable true|false --sns-write true|false --voice-send true|false --pat-send true|false`
- **WeChat -> Local AI Webhook Daemon (`wx daemon`)**:
  - Single-WS listener writes all inbound/self messages (including `filehelper`, plus full structured parsing for quote/reply, merged forwarded chat records, links/OA articles, and mini-program cards) into SQLite `runtime/inbox.db` (WAL mode); `wx daemon run` watches `inbox.db`, automatically fetches inbound images & transcribes inbound voices offline, applies smart-fallback gate filtering on 503, supports in-WeChat owner control commands (`ai 加白名单/移出白名单/静音/取消静音/暂停监听/恢复监听/监听状态`), and fires HMAC-SHA256 signed Webhooks with 3-cursor coalescing.
  - Inspect & ack pending instructions (for woken AI threads): `wx daemon pending` / `wx daemon ack <id>`
  - Manage allowlist, mute list & custom prompt rules: `wx daemon allow-chat "<target>"` / `wx daemon deny-chat "<id>"` / `wx daemon auto-reply --add|--remove "<target>"` / `wx daemon mute-chat "<target>"` / `wx daemon unmute-chat "<target>"` / `wx daemon rule list|add|remove`
  - Lifecycle & diagnostics: `wx daemon init|status|install-agent|start|stop|restart|logs|test-webhook`
- **AstrBot Companion Bot Reverse-WS Bridge (`wx astrbot`)**:
  - Bridges `inbox.db` + OneBot HTTP bridge to a local AstrBot `aiocqhttp` Reverse-WS server (`ws://127.0.0.1:6199/ws`) with stable `wxid <-> int` ID mapping, 3s message debounce, strict `allowed_chats` gate, and **PAUSED-by-default** kill-switch.
  - Manage: `wx astrbot status|pause|resume|allow-chat "<name_or_wxid>" [--allow-self]|deny-chat "<target>"|set-ws|install-agent|logs`
- **Built-in Companion Lane (`wx companion` + `wx send --split`)**:
  - Dedicated `companion` lane on `wechat-inbox-daemon` with 4s multi-message debounce, editable `persona.md` + `memory.md`, bubble-splitting `wx send <target> "<text>" --split`, and **PAUSED-by-default** gate (zero API key needed when bound to local T3 Code Webhook).
  - Manage: `wx companion init|status|allow-chat "<target>" [--allow-self]|deny-chat "<target>"|pause|resume|persona|memory`

## Operating Rules

1. Prefer **read-only local queries** (`sessions`, `history`, `search`, `files`, `biz`, `finder`, `sns-local`, `favorites`) whenever possible — instant, zero network risk.
2. Keep `--limit` bounded (`20`–`50`) to stay token-efficient.
3. Never call write actions (`send*`, `pat`, `sns post/comment/like`) without explicit user confirmation; use `--dry-run` first to verify target resolution.
4. Never attempt to bypass CAPTCHA/verification if `wx biz-read` reports a verification gate; never print raw decryption keys from `all_keys.json`.
