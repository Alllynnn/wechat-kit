---
name: wechat-kit
description: >
  Unified macOS WeChat CLI (`wx`): query local encrypted WeChat databases (chat history,
  unread sessions, search, contacts, group members, favorites, official account articles,
  cached Moments, group solitaire) and interact live via local OneBot/Frida bridge (send
  messages/voice, fetch inbound images/voice, live Moments timeline/media/post/comment/like,
  anti-recall archive, bridge service management). Use whenever the user asks to read,
  search, summarize, export, or send WeChat messages, check Moments/official accounts/favorites,
  or manage WeChat-Chatter.
---

# WeChat Kit (`wx`)

Use the `wx` CLI directly via shell instead of MCP to minimize token overhead. All commands output compact JSON by default (`--format text` for human-readable output).

## 1. Local Read-Only Queries (Fast, Zero Ban Risk)

Uses local SQLCipher decryption (`~/.wechat-kit` or `~/.wechat-cli` keys). Works even when the live bridge is stopped.

- **Recent / unread sessions**:
  - `wx sessions --limit 15`
  - `wx unread`
  - `wx new-messages` (incremental since last call)
- **Chat history & search**:
  - `wx history "<name_or_group>" --limit 30 [--start-time YYYY-MM-DD]`
  - `wx search "<keyword>" [--chat "<name_or_group>"] --limit 30`
  - `wx export "<name_or_group>" --format md --output <file>`
  - `wx stats "<name_or_group>"`
- **Contacts & groups**:
  - `wx contacts --query "<keyword>"`
  - `wx members "<group_name>"`
- **Favorites, Official Accounts, Cached Moments, Solitaire**:
  - `wx favorites --limit 20`
  - `wx biz [--account "<name>"] [--query "<kw>"] [--days 7] --limit 20`
  - `wx sns-local [--author "<name>"] [--query "<kw>"] [--notifications] --limit 20`
  - `wx solitaire [--chat "<group>"] --limit 10`

## 2. Live Bridge Actions (Requires `WeChat-Chatter` + OneBot Bridge)

Check health first if a bridge command fails: `wx bridge status`.

- **Send message** (auto-resolves remark/nickname/group name via `contact.db`; **ALWAYS confirm with the user before sending external messages**):
  - `wx send "<target>" "<text>" [--at "<member>"] [--dry-run]`
  - `wx send-voice "<target>" <16k.wav_or_pcm> --duration-ms 3000`
  - Note: R3 send mode sends via low-level CGI, so sent messages appear on the recipient and mobile WeChat, not in the sending Mac client window. First send after launching WeChat requires one manual message sent in `WeChat-Chatter` to capture the handle.
- **Fetch inbound media** (use `message_id` from history or live archive):
  - `wx fetch-image <message_id>` (downloads/decrypts image for vision inspection)
  - `wx fetch-voice <message_id>`
  - `wx voice-status`
- **Live Moments (SNS)** (requires `snsEnable=true`; writes also require `snsWrite=true`):
  - `wx sns status`
  - `wx sns timeline --limit 20 [--refresh]`
  - `wx sns sync`
  - `wx sns detail <post_id>`
  - `wx sns media <post_id> --index 0` (decrypts Moments photo to local `file://` path)
  - `wx sns post "<text>" [--visibility public|private|partial]` (confirm before posting)
  - `wx sns comment <post_id> "<text>" [--reply-to <comment_id>]` (confirm before posting)
  - `wx sns like <post_id>` (confirm before liking)
- **Live group archive & anti-recall**:
  - `wx archive [--date YYYY-MM-DD] [--group "<name>"] [--query "<kw>"] --limit 50`
  - `wx archive --recalls [--group "<name>"] --limit 30`
- **Bridge service management**:
  - `wx bridge status|start|stop|restart|logs`
  - `wx bridge toggle --sns-enable true|false --sns-write true|false --voice-send true|false`

## Operating Rules

1. Prefer **read-only local queries** (`sessions`, `history`, `search`, `biz`, `sns-local`, `favorites`) whenever possible — they are instant and send zero packets to Tencent.
2. Always keep `--limit` bounded (e.g. `20`–`50`) when reading chat history so tool output stays compact.
3. Never call `wx send`, `wx send-voice`, `wx sns post`, `wx sns comment`, or `wx sns like` without explicit user intent; use `--dry-run` on `wx send` when verifying target resolution first.
4. Never print or expose `~/.wechat-cli/all_keys.json` or raw decryption keys.
