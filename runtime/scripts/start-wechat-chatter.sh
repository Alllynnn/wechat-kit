#!/bin/zsh
set -euo pipefail

wechat_app="${WECHAT_KIT_APP:-/Applications/WeChat-Chatter.app}"
wechat_bin="$wechat_app/Contents/MacOS/WeChat"

if ps -axo command= | grep -Fqx "$wechat_bin"; then
  exit 0
fi

open -n "$wechat_app"
