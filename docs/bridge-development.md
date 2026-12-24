# Bridge Go+Frida 源码开发与自动发布指南

`wechat-kit` 已在 **GPL-3.0** 协议下合规整合上游 `Gusion1017/WeChat-ChatBot-Mac/bridge/`（基于 `yincongcyincong/weixin-macos`）的完整 Go + Frida OneBot Bridge 源码，位于仓库根目录 [`bridge/`](../bridge/)，同时在 [`NOTICE`](../NOTICE)、[`ThirdPartyNotices.txt`](../ThirdPartyNotices.txt) 与 [`LICENSES/`](../LICENSES/) 保留全部上游版权与许可声明。

---

## 目录说明

- `bridge/`：Go 1.25 + `frida-go` + `silkenc`（SILK v3 编码）+ `script.js`（Frida Hook）+ 全套 Go 单元/契约测试
- `bridge/versions/`：macOS 微信 4.2.x 版本内存偏移表（含 `4_2_1_9_mac.json`、`4_2_1_12_mac.json` 等 8 个版本）
- `scripts/build_bridge.sh`：可复现 macOS arm64 编译脚本（固定校验 Go 1.25.14 与 `frida-core-devkit 17.8.0` SHA256，编译 `bridge/onebot` 并自动运行 `go test ./...`）
- `scripts/package_bridge.sh`：打包 `wechat-kit-bridge-macos-arm64.tar.gz` 与 `SHA256SUMS.txt`（随包附带 `LICENSE`、`NOTICE`、`LICENSES/` 与版本表）
- `.github/workflows/bridge-release.yml`：GitHub Actions `macos-15`（Apple Silicon）自动编译、单测、打包与 Release 发布流水线

---

## 本地二次开发与编译（macOS Apple Silicon）

```bash
# 1. 修改 bridge/*.go 或 bridge/script.js 后，一键编译并运行全部 Go 单元测试
bash scripts/build_bridge.sh

# 2. 直接安装编译产物到 ~/.wechat-kit/runtime/bridge
wx setup-bridge --from-source

# 3. 体检环境状态
wx doctor
```

> **提示**：`scripts/build_bridge.sh` 将工具链缓存放在 `/tmp/chatbot-bridge-cache`（可通过 `BRIDGE_CACHE_DIR` 覆盖），不会污染本机 Homebrew 或全局 Go 环境。

---

## 一键安装预编译 Release（终端用户）

普通用户无需本机编译，直接下载 GitHub Actions 自动构建并校验过 SHA256 的预编译包：

```bash
wx setup-bridge
# 或指定版本 Tag / 离线本地包：
wx setup-bridge --tag v0.2.0-bridge
wx setup-bridge --archive ./wechat-kit-bridge-macos-arm64.tar.gz
```

---

## 触发自动编译与发布新 Release

1. **自动 CI 校验**：任何修改 `bridge/**` 或 `scripts/build_bridge.sh` 的提交/PR 都会自动触发 `macos-15` 编译与全量 Go 单元测试，并上传构建产物 Artifact。
2. **发布带预编译二进制的 GitHub Release**：
   - 方式 A：推送 `v*` 标签（例如 `git tag v0.2.0-bridge && git push origin v0.2.0-bridge`）；
   - 方式 B：在 GitHub Actions 页面手动触发 `Bridge Build & Release (macOS arm64)`，勾选 `publish_release=true` 并填入 `release_tag`。

---

## 后续底层二开方向

整合 `bridge/` 源码后，后续可直接在本仓库演进底层能力并通过 CI 自动发版：
- 突破 R3 无头图片/文件/视频发送链路（减少对桌面 GUI 粘贴和未锁屏状态的依赖）；
- 增强 R3 语音发送与新微信版本的偏移表自动化适配；
- 与主开源编排框架 [`Alllynnn/lark-doppel`](https://github.com/Alllynnn/lark-doppel) 的 `ChannelAdapter` 深度协同。
