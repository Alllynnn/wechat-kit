# 跨平台协议桥接指南（Windows / Linux / macOS 通用）

除了 macOS Apple Silicon 专用的 Go+Frida 桌面 Bridge 之外，`wechat-kit` 内置了**跨平台纯协议桥接层（`wx protocol`）**，可在 **Windows / Linux / macOS** 无头、锁屏状态下稳定运行，并对外暴露与 Mac 版完全兼容的本地 `127.0.0.1:58080` 接口与同一份 SQLite `inbox.db`，让 `wx send`、`wx daemon` 与主仓 [`Alllynnn/lark-doppel`](https://github.com/Alllynnn/lark-doppel) `ChannelAdapter` 三端零改动复用。

---

## 两种协议后端对比

| 后端模式 | 协议原理 | 账号风控 | 能力范围 | 适用平台 |
| --- | --- | --- | --- | --- |
| **`ilink`（内置官方协议）** | 微信官方 iLink / ClawBot 协议（`ilinkai.weixin.qq.com` 扫码登录 + 长轮询 + `context_token` + AES-128-ECB CDN） | **官方合规，零封号风险** | 专属 AI 机器人对话收发指令、文本与媒体 | Windows / Linux / macOS |
| **`pad`（`gewechat` / `wechatpadpro`）** | 对接自托管 iPad 协议服务端（HTTP API + Webhook 回调） | 非官方模拟登录，存在风控（建议小号或低频稳态验证） | 接管个人号全部私聊、群聊、文本/图片/文件/视频与群 `@` | Windows / Linux / macOS |

---

## 方式一：官方 iLink 协议（零风控，三端扫码即用）

```bash
# 1. 初始化 iLink 配置
wx protocol init --backend ilink

# 2. 扫码登录（自动轮询并在确认后保存 bot_token，权限 0600）
wx protocol login

# 3. 启动本地跨平台协议桥（监听 127.0.0.1:58080，并把消息写入 ~/.wechat-kit/runtime/inbox.db）
wx protocol serve

# 4. 另开终端即可用完全一致的命令发消息或启动守护进程
wx send "<ilink_user_id>" "你好，来自跨平台 iLink 协议桥！"
wx daemon --db-path ~/.wechat-kit/runtime/inbox.db run
```

---

## 方式二：iPad 协议适配桥（GeWeChat / WeChatPadPro）

1. 先按上游文档通过 Docker 启动你的 `GeWeChat` 或 `WeChatPadPro` 服务端（例如监听 `http://127.0.0.1:2531`）。
2. 初始化适配桥配置并设置环境变量鉴权 Token（严禁把真实 Token 提交到仓库）：

```bash
# GeWeChat 示例（WeChatPadPro 将 --backend 改为 wechatpadpro）
wx protocol init --backend gewechat --pad-url http://127.0.0.1:2531 --pad-app-id "<your_app_id>" --self-wxid "<your_wxid>"

export WECHAT_PAD_TOKEN="<your_pad_token>"   # Windows PowerShell: $env:WECHAT_PAD_TOKEN="..."

# 启动适配桥（同时提供本地 58080 OneBot 接口 + /webhook/pad 回调入口）
wx protocol serve
```

3. 在你的 GeWeChat / WeChatPadPro 服务端将回调地址（Webhook URL）指向 `http://<host>:58080/webhook/pad`：
   - 所有入站私聊、群聊消息会自动归一化写入 `inbox.db`（自动剥离群聊 `wxid:\n内容` 前缀）；
   - 上层 `wx send` / `wx send-image` / `wx send-file` / `wx daemon` 以及 `lark-doppel` 无需任何修改即可在 Windows / Linux / macOS 无头闭环运行。

---

## Windows 无黑窗后台常驻

Windows 下使用 `runtime/scripts/register-windows-task.ps1`（普通用户权限终端，无需管理员权限）：

```powershell
# 注册并启动 WeChatKit-ProtocolBridge 与 WeChatKit-InboxDaemon
powershell -ExecutionPolicy Bypass -File runtime\scripts\register-windows-task.ps1 -Install

# 查看状态 / 卸载
powershell -ExecutionPolicy Bypass -File runtime\scripts\register-windows-task.ps1 -Status
powershell -ExecutionPolicy Bypass -File runtime\scripts\register-windows-task.ps1 -Uninstall
```
