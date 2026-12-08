"""本地 OneBot Bridge 与 LaunchAgent 生命周期管理"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import click

from ..output.formatter import output_json, output_text

_SERVICE_SUFFIXES = (
    "wechat-chatter-update-guard",
    "wechat-chatter-onebot",
    "wechat-chatter-group-listener",
)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _launch_agents_dir() -> str:
    return os.path.expanduser("~/Library/LaunchAgents")


def _find_plists() -> list[tuple[str, str]]:
    base = _launch_agents_dir()
    if not os.path.isdir(base):
        return []
    entries = sorted(os.listdir(base))
    found = []
    for suffix in _SERVICE_SUFFIXES:
        for fname in entries:
            if fname.endswith(f"{suffix}.plist"):
                label = fname[: -len(".plist")]
                found.append((label, os.path.join(base, fname)))
                break
    return found


def _wechat_chatter_pid(wechat_app: str) -> int | None:
    target = os.path.join(wechat_app, "Contents", "MacOS", "WeChat")
    res = _run(["ps", "-axo", "pid=,command="])
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1] == target:
            try:
                return int(parts[0])
            except ValueError:
                pass
    return None


def _wechat_version(wechat_app: str) -> str:
    plist = os.path.join(wechat_app, "Contents", "Info.plist")
    if not os.path.exists(plist):
        return ""
    res = _run(["/usr/libexec/PlistBuddy", "-c", "Print :WeChatBundleVersion", plist])
    return res.stdout.strip() if res.returncode == 0 else ""


@click.group("bridge")
def bridge():
    """管理本地 WeChat-Chatter、OneBot bridge 与 LaunchAgent 服务。"""


@bridge.command("status")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def bridge_status(app, fmt):
    """检查 WeChat-Chatter 进程、OneBot 端口、LaunchAgent 与功能开关状态。"""
    settings = app.bridge_settings
    uid = os.getuid()
    services = {}
    for label, plist in _find_plists():
        res = _run(["launchctl", "print", f"gui/{uid}/{label}"])
        state = "not_loaded"
        pid = None
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                s = line.strip()
                if s.startswith("state = "):
                    state = s.split("=", 1)[1].strip()
                elif s.startswith("pid = "):
                    try:
                        pid = int(s.split("=", 1)[1].strip())
                    except ValueError:
                        pass
        services[label] = {"state": state, "pid": pid, "plist": plist}

    hook_flags = {}
    conf_path = settings["wechat_conf"]
    if os.path.exists(conf_path):
        try:
            with open(conf_path, encoding="utf-8") as f:
                raw = json.load(f)
            for k in ("enableSend", "req2bufSendMode", "contactDirectory", "snsEnable", "snsWrite", "r3VoiceSend", "r3AppMsgSend"):
                if k in raw:
                    hook_flags[k] = raw[k]
        except Exception:
            pass

    data = {
        "bridge_url": settings["bridge_url"],
        "bridge_listening": app.bridge.is_listening(),
        "wechat_app": settings["wechat_app"],
        "wechat_version": _wechat_version(settings["wechat_app"]),
        "wechat_pid": _wechat_chatter_pid(settings["wechat_app"]),
        "wechat_conf": conf_path,
        "hook_flags": hook_flags,
        "services": services,
    }

    if fmt == "json":
        output_json(data)
    else:
        lines = [
            f"Bridge ({data['bridge_url']}): {'UP' if data['bridge_listening'] else 'DOWN'}",
            f"WeChat-Chatter ({data['wechat_version'] or 'missing'}): PID={data['wechat_pid'] or 'not running'}",
            f"Hook flags: {json.dumps(hook_flags, ensure_ascii=False)}",
        ]
        for lbl, info in services.items():
            lines.append(f"  - {lbl}: {info['state']} (pid={info['pid']})")
        output_text("\n".join(lines))


@bridge.command("start")
@click.option("--launch-app/--no-launch-app", default=True, help="是否同时拉起 WeChat-Chatter.app")
@click.pass_obj
def bridge_start(app, launch_app):
    """启动 LaunchAgent 服务并可选拉起 WeChat-Chatter.app。"""
    uid = os.getuid()
    started = []
    for label, plist in _find_plists():
        _run(["launchctl", "bootstrap", f"gui/{uid}", plist])
        started.append(label)

    wechat_app = app.bridge_settings["wechat_app"]
    if launch_app and os.path.exists(wechat_app) and not _wechat_chatter_pid(wechat_app):
        _run(["open", "-n", wechat_app])

    output_json({"ok": True, "bootstrapped": started, "wechat_app_launched": launch_app})


@bridge.command("stop")
@click.pass_obj
def bridge_stop(app):
    """停止所有 wechat-chatter LaunchAgent 服务（不关闭微信窗口）。"""
    uid = os.getuid()
    stopped = []
    for label, _ in _find_plists():
        _run(["launchctl", "bootout", f"gui/{uid}/{label}"])
        stopped.append(label)
    output_json({"ok": True, "stopped": stopped})


@bridge.command("restart")
@click.option("--clear-pid", is_flag=True, help="同时清理 attached-wechat.pid（仅在重启微信后需要）")
@click.pass_obj
def bridge_restart(app, clear_pid):
    """重启 onebot 与 group-listener 两个 LaunchAgent。"""
    uid = os.getuid()
    if clear_pid:
        pid_file = os.path.join(app.bridge_settings["runtime_dir"], "runtime", "attached-wechat.pid")
        if os.path.exists(pid_file):
            os.remove(pid_file)

    restarted = []
    for label, plist in _find_plists():
        _run(["launchctl", "bootout", f"gui/{uid}/{label}"])
        _run(["launchctl", "bootstrap", f"gui/{uid}", plist])
        restarted.append(label)
    output_json({"ok": True, "restarted": restarted})


@bridge.command("logs")
@click.option(
    "--target",
    type=click.Choice(["onebot", "listener", "guard"]),
    default="onebot",
    help="查看哪个组件的日志",
)
@click.option("--stderr", is_flag=True, help="查看 stderr 日志")
@click.option("--lines", "-n", type=int, default=40, help="尾部行数")
@click.pass_obj
def bridge_logs(app, target, stderr, lines):
    """查看 bridge / 监听器的最近日志。"""
    mapping = {
        "onebot": ("onebot.stderr.log" if stderr else "onebot.stdout.log"),
        "listener": ("group-listener.stderr.log" if stderr else "group-listener.stdout.log"),
        "guard": ("update-guard.stderr.log" if stderr else "update-guard.stdout.log"),
    }
    log_path = os.path.join(app.bridge_settings["runtime_dir"], "runtime", "logs", mapping[target])
    if not os.path.exists(log_path):
        click.echo(f"日志文件不存在: {log_path}", err=True)
        sys.exit(1)
    with open(log_path, encoding="utf-8", errors="replace") as f:
        tail = f.readlines()[-lines:]
    output_text("".join(tail))


@bridge.command("toggle")
@click.option("--enable-send", type=click.Choice(["true", "false"]), default=None, help="开关文本发送 (R3)")
@click.option("--sns-enable", type=click.Choice(["true", "false"]), default=None, help="开关朋友圈读接口")
@click.option("--sns-write", type=click.Choice(["true", "false"]), default=None, help="开关朋友圈写接口（发布/评论/点赞）")
@click.option("--voice-send", type=click.Choice(["true", "false"]), default=None, help="开关语音发送 (r3VoiceSend)")
@click.option("--appmsg-send", type=click.Choice(["true", "false"]), default=None, help="开关 AppMsg 发送 (r3AppMsgSend)")
@click.option("--pat-send", type=click.Choice(["true", "false"]), default=None, help="开关拍一拍发送 (r3PatSend)")
@click.pass_obj
def bridge_toggle(app, enable_send, sns_enable, sns_write, voice_send, appmsg_send, pat_send):
    """安全切换 Hook 版本 JSON 中的功能开关（修改后需重启微信与 bridge 生效）。"""
    conf_path = app.bridge_settings["wechat_conf"]
    if not os.path.exists(conf_path):
        click.echo(f"未找到 Hook 配置文件: {conf_path}", err=True)
        sys.exit(1)

    with open(conf_path, encoding="utf-8") as f:
        data = json.load(f)

    updates = {}
    if enable_send is not None:
        data["enableSend"] = enable_send
        data["req2bufSendMode"] = "r3" if enable_send == "true" else "off"
        updates["enableSend"] = enable_send
        updates["req2bufSendMode"] = data["req2bufSendMode"]
    if sns_enable is not None:
        data["snsEnable"] = sns_enable
        updates["snsEnable"] = sns_enable
    if sns_write is not None:
        data["snsWrite"] = sns_write
        updates["snsWrite"] = sns_write
    if voice_send is not None:
        data["r3VoiceSend"] = voice_send
        updates["r3VoiceSend"] = voice_send
    if appmsg_send is not None:
        data["r3AppMsgSend"] = appmsg_send
        updates["r3AppMsgSend"] = appmsg_send
    if pat_send is not None:
        data["r3PatSend"] = pat_send
        updates["r3PatSend"] = pat_send

    if not updates:
        click.echo("未指定任何开关参数。请用 `--help` 查看可用选项。", err=True)
        sys.exit(1)

    with open(conf_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")

    output_json(
        {
            "ok": True,
            "wechat_conf": conf_path,
            "updated": updates,
            "note": "注意：Frida 脚本在 attach 时渲染模板；修改开关后需重启 WeChat-Chatter 让 bridge 重新注入生效。",
        }
    )
