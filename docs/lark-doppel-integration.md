# 将 `wechat-kit` 挂载为 `lark-doppel` 独立外部渠道（`ChannelAdapter`）

本文说明如何将本机运行的 `wechat-kit`（`group-message-listener.js` + `wx daemon`）作为独立外部消息渠道接入 [`Alllynnn/lark-doppel`](https://github.com/Alllynnn/lark-doppel) 的 `channels.external[]`（`kind: "jsonl_queue"`），实现微信入站消息统一消费、防循环回发与附件按需拉取，而无需让 `lark-doppel` 直接耦合微信 Hook / 数据库细节。

---

## 1. 架构与数据流

```text
WeChat (4.2.1.9) + OneBot Bridge (127.0.0.1:58080)
  └─▶ runtime/scripts/group-message-listener.js
        ├─ 实时解析结构化消息（引用 type=57 / 合并转发 type=19 / 文件 / 链接 / 小程序 / 视频号）
        └─ 写入 SQLite (WAL): $WECHAT_KIT_INBOX_DB (默认 ~/Documents/mac/wechat_chatter/runtime/inbox.db)
              └─▶ wx daemon run (wechat-inbox-daemon)
                    ├─ 过滤噪音 + 可选轻量门控 + 图片自动下载 + 语音离线转写
                    ├─ 追加结构化事件到 <state_dir>/inbox-queue.jsonl
                    ├─ 读取 <state_dir>/processed_cursor.json 判断已消费游标
                    ├─ 读取 <state_dir>/ai_sent.jsonl 防止 AI 自发消息循环触发
                    └─ 可选推送 Webhook 唤醒下游
                          └─▶ lark-doppel External ChannelAdapter (kind: "jsonl_queue")
                                ├─ 消费 inbox-queue.jsonl 中 id > last_processed_id 的记录
                                ├─ 可选只读查询 inbox.db 补充近期上下文
                                ├─ 调用 wx send / wx reply / wx fetch-file 执行回复与取件
                                └─ 调用 wx daemon ack <id> 推进 processed_cursor.json
```

---

## 2. 准备 `wechat-inbox-daemon` 配置

1. 初始化配置目录（默认 `~/.config/wechat-inbox-daemon`，权限 `0700`）：

```bash
wx daemon init
```

2. 参考脱敏模板 [runtime/config/inbox-daemon.example.json](../runtime/config/inbox-daemon.example.json) 配置 `inbound_listen` 与 `lanes.default`：

- `inbound_listen.enabled`: 开启被动入站监听（私聊 + 群内 `@本人`）。
- `inbound_listen.owner_wxid` / `mention_names`: 填写你的微信账号 `wxid` 与群内常见 `@` 昵称。
- `inbound_listen.auto_reply_chats`: 允许外部 AI 自动回复的会话白名单（支持 `wxid`、`@chatroom` 或群名/备注）；不在白名单内的消息会标记 `"auto_reply_allowed": false`，由上层仅做提醒或人工确认。
- `inbound_listen.ignore_chats`: 静音列表，忽略指定会话的他人消息。
- `inbound_listen.decision_gate`: 可选 OpenAI-compatible 轻量门控；通过 `env_file`（如 `~/.config/wechat-inbox-daemon/.gate.env`）或环境变量 `WECHAT_KIT_GATE_BASE_URL` / `WECHAT_KIT_GATE_API_KEY` 提供密钥，接口不可用时自动启用 `smart_fallback` 启发式降噪兜底。

---

## 3. `state_dir` 队列与游标契约

默认状态目录：`~/.config/wechat-inbox-daemon`（可通过 `WECHAT_INBOX_DAEMON_DIR` 覆盖）。

| 文件 | 角色 | 读写约定 |
|---|---|---|
| `inbox-queue.jsonl` | 标准化入站事件队列（单行 JSON，自动裁剪保留最近 200~500 行） | `wechat-kit` 追加写；`lark-doppel` 只读消费 |
| `processed_cursor.json` | 已消费游标 `{"last_processed_id": 123, "lane": "default", "updated_at": "..."}` | `lark-doppel` 消费完成后通过 `wx daemon ack <id>` 或原子写入更新 |
| `ai_sent.jsonl` | AI 主动发送消息指纹缓存（`ts` / `chat_id` / `message_id` / `fingerprint`） | `wx send` / `wx reply` / `wx send-*` 自动追加；daemon 用来防止自循环 |
| `inbox.db`（可选，位于 runtime 目录） | `group-message-listener.js` 写入的全量 SQLite WAL 数据库（表 `inbox_events`） | 仅以 `mode=ro` 只读方式查询历史上下文，禁止写入 |

### `inbox-queue.jsonl` 单条记录结构

```json
{
  "id": 1042,
  "source_inbox_id": 1042,
  "lane": "default",
  "matched_by": "wechat_inbound_group_mention",
  "rule_name": "inbound_listen",
  "matched_prefix": "",
  "chat_id": "20000000000@chatroom",
  "chat_name": "项目交流群",
  "message_type": "group",
  "user_id": "wxid_member_demo",
  "sender_nickname": "张三",
  "is_self": false,
  "message_id": "7391827364512345678",
  "event_time": "2026-12-20T09:15:00.000Z",
  "local_time": "17:15:00",
  "observed_at": "2026-12-20T09:15:01.000Z",
  "content": "[引用 Owner: \"接口文档\"] 已更新，请查看 [文件: api-spec.pdf (1.2MB)]",
  "message_types": ["text"],
  "prompt": "[引用 Owner: \"接口文档\"] 已更新，请查看 [文件: api-spec.pdf (1.2MB)]",
  "instruction": "[引用 Owner: \"接口文档\"] 已更新，请查看 [文件: api-spec.pdf (1.2MB)]",
  "auto_reply_allowed": true,
  "gate_layer": "rule",
  "gate_reason": "微信群内@本人",
  "queued_at": "2026-12-20T17:15:02",
  "local_media_path": "/tmp/example/img_or_voice.jpg",
  "voice_transcript": "可选：语音离线转写文本"
}
```

> 说明：`local_media_path` 与 `voice_transcript` 仅在收到图片/语音且 `auto_enrich_media=true` 时按需附带。

---

## 4. `lark-doppel` `channels.external[]` 对接配置示例

在 `lark-doppel` 配置中添加一个 `kind: "jsonl_queue"` 的外部渠道条目（以下均为脱敏占位路径与模板）：

```json
{
  "channels": {
    "external": [
      {
        "id": "wechat",
        "name": "WeChat (wechat-kit)",
        "enabled": true,
        "kind": "jsonl_queue",
        "state_dir": "~/.config/wechat-inbox-daemon",
        "queue_file": "inbox-queue.jsonl",
        "cursor_file": "processed_cursor.json",
        "sent_log_file": "ai_sent.jsonl",
        "readonly_inbox_db": "~/Documents/mac/wechat_chatter/runtime/inbox.db",
        "poll_interval_ms": 1500,
        "commands": {
          "ack": ["wx", "daemon", "ack", "{id}"],
          "send_text": ["wx", "send", "{chat_id}", "{text}"],
          "send_group_at": ["wx", "send", "{chat_id}", "{text}", "--at", "{user_id}"],
          "reply": ["wx", "reply", "{chat_id}", "{message_id}", "{text}"],
          "send_file": ["wx", "send-file", "{chat_id}", "{file_path}"],
          "send_image": ["wx", "send-image", "{chat_id}", "{file_path}"],
          "fetch_file": [
            "wx",
            "fetch-file",
            "--message-id",
            "{message_id}",
            "--chat",
            "{chat_id}",
            "--out-dir",
            "{out_dir}"
          ],
          "transcribe_voice": ["wx", "transcribe-voice", "{message_id}"]
        },
        "safety": {
          "respect_auto_reply_allowed": true,
          "default_reply_mode": "notify_only_when_not_whitelisted"
        }
      }
    ]
  }
}
```

### 命令模板要点

- **发文本（`wx send`）**：自动记录指纹到 `ai_sent.jsonl`；群聊传入 `--at "{user_id}"` 时会按「群昵称 > 微信昵称」渲染 `@显示名`，不会泄露私下备注或原始 `wxid`。
- **引用回复（`wx reply`）**：底层走无头 `sendappmsg type=57`，锁屏可用，自动从 `inbox.db` 补全被引用消息元数据，同样写入 `ai_sent.jsonl`。
- **拉取入站附件（`wx fetch-file`）**：统一支持文件、图片、视频、语音；传入 `--out-dir` 会做路径安全检查并复制到指定工作目录，返回包含 `path` / `copied_to` / `exists` 的 JSON。
- **推进游标（`wx daemon ack <id>`）**：单调递增写入 `processed_cursor.json`，确保并发消费时不回退、不丢消息。

---

## 5. 可选只读查询 `inbox.db` 补充上下文

当 `lark-doppel` 需要拉取某个微信会话最近 N 条对话记录作为上下文时，可以以只读 URI 打开 `inbox.db`：

```sql
SELECT id, local_time, sender_nickname, is_self, message_id, msg_type, content
FROM inbox_events
WHERE chat_id = ?
ORDER BY id DESC
LIMIT 20;
```

- 务必使用只读模式打开（如 Python `sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)`），避免与 `group-message-listener.js` 写锁冲突。

---

## 6. 联调验证清单

```bash
# 1. 确认本地 Bridge 与监听健康
wx bridge status
wx daemon status

# 2. 干跑验证发送/引用模板（不实际发出）
wx send "filehelper" "渠道连通性测试" --dry-run
wx reply "filehelper" "100001" "引用测试" --dry-run

# 3. 查看待消费队列并确认游标推进
wx daemon pending --format json
# wx daemon ack <max_pending_id>
```
