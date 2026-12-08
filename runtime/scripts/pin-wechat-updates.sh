#!/bin/zsh
set -euo pipefail

wechat_app="${WECHAT_KIT_APP:-/Applications/WeChat-Chatter.app}"
expected_version="${WECHAT_KIT_EXPECTED_VERSION:-4.2.1.9}"

defaults write com.tencent.xinWeChat SUAutomaticallyUpdate -bool false
defaults write com.tencent.xinWeChat SUEnableAutomaticChecks -bool false

installed_version="$(
  defaults read "$wechat_app/Contents/Info" WeChatBundleVersion 2>/dev/null ||
    true
)"

if [[ "$installed_version" != "$expected_version" ]]; then
  print -u2 "WeChat-Chatter version drift: expected $expected_version, found $installed_version"
  exit 2
fi
