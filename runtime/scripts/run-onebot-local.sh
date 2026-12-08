#!/bin/zsh
set -euo pipefail

project_root="${WECHAT_KIT_RUNTIME_DIR:-$HOME/Documents/mac/wechat_chatter}"
runtime_dir="$project_root/dist/v4.2.5-bridge"
onebot_dir="$runtime_dir/onebot"
onebot_bin="$onebot_dir/onebot"
wechat_app="${WECHAT_KIT_APP:-/Applications/WeChat-Chatter.app}"
wechat_bin="$wechat_app/Contents/MacOS/WeChat"
wechat_conf="${WECHAT_KIT_HOOK_CONF:-$runtime_dir/wechat_version/4_2_1_9_mac.json}"
expected_wechat_version="${WECHAT_KIT_EXPECTED_VERSION:-4.2.1.9}"
state_dir="$project_root/runtime"
attached_pid_file="$state_dir/attached-wechat.pid"

if [[ ! -x "$onebot_bin" ]]; then
  print -u2 "OneBot binary is missing or not executable: $onebot_bin"
  exit 1
fi

if [[ ! -f "$wechat_conf" ]]; then
  print -u2 "WeChat hook configuration is missing: $wechat_conf"
  exit 1
fi

mkdir -p "$state_dir" "$onebot_dir/log"
cd "$onebot_dir"

while true; do
  wechat_pid="$(
    ps -axo pid=,command= |
      awk -v target="$wechat_bin" '
        $2 == target && pid == "" { pid = $1 }
        END { if (pid != "") print pid }
      '
  )"

  if [[ -n "$wechat_pid" ]]; then
    installed_version="$(
      defaults read "$wechat_app/Contents/Info" WeChatBundleVersion 2>/dev/null ||
        true
    )"
    if [[ "$installed_version" != "$expected_wechat_version" ]]; then
      print -u2 "Refusing to inject: expected WeChat $expected_wechat_version, found $installed_version"
      sleep 30
      continue
    fi

    previous_pid=""
    if [[ -f "$attached_pid_file" ]]; then
      previous_pid="$(<"$attached_pid_file")"
    fi

    if [[ "$previous_pid" == "$wechat_pid" ]]; then
      sleep 5
      continue
    fi

    if ! lsof -p "$wechat_pid" 2>/dev/null |
      awk '/\/db_storage\/message\// { found = 1 } END { exit !found }'; then
      sleep 5
      continue
    fi

    sleep 10
    if ! kill -0 "$wechat_pid" 2>/dev/null; then
      continue
    fi

    print -r -- "$wechat_pid" > "$attached_pid_file"
    exec "$onebot_bin" \
      -wechat_pid="$wechat_pid" \
      -wechat_conf="$wechat_conf" \
      -receive_host="${WECHAT_KIT_BRIDGE_HOST:-127.0.0.1:58080}" \
      -conn_type="websocket" \
      -token="${WECHAT_KIT_TOKEN:-${ONEBOT_TOKEN:-MuseBot}}" \
      -log_level="${WECHAT_KIT_LOG_LEVEL:-info}"
  fi

  sleep 5
done
