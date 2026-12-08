"""AstrBot <-> 微信 OneBot v11 反向 WS 桥接管理命令（wx astrbot）。"""

from __future__ import annotations

import os
import plistlib
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.parse import urlparse

import click

from ..core.astrbot_bridge import (
    DEFAULT_ASTRBOT_BRIDGE_DIR,
    DEFAULT_ASTRBOT_LOG_FILE,
    IdMapper,
    ensure_bridge_config,
    run_bridge_daemon,
)
from ..core.inbox_daemon import DEFAULT_INBOX_DB, load_json, save_json_atomic
from ..output.formatter import output_json, output_text

DEFAULT_BRIDGE_AGENT_LABEL = os.environ.get("WECHAT_ASTRBOT_BRIDGE_LABEL") or "com.wechat-kit.astrbot-bridge"


def _find_agent(suffix: str, default_label: str) -> Tuple[str, Path]:
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    if agents_dir.is_dir():
        for plist in sorted(agents_dir.glob(f"*{suffix}.plist")):
            return plist.stem, plist
    return default_label, agents_dir / f"{default_label}.plist"


def _launchctl_status(label: str) -> Dict[str, Any]:
    uid = os.getuid()
    proc = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return {"loaded": False, "pid": None, "state": "unloaded"}
    pid = None
    state = "loaded"
    for line in proc.stdout.splitlines():
        s = line.strip()
        if s.startswith("pid = "):
            try:
                pid = int(s.split("=", 1)[1].strip())
            except ValueError:
                pass
        elif s.startswith("state = "):
            state = s.split("=", 1)[1].strip()
    return {"loaded": True, "pid": pid, "state": state}


def _tcp_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _http_status(url: str, timeout: float = 1.5) -> Optional[int]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return int(resp.status)
    except Exception:
        return None


@click.group("astrbot")
@click.option(
    "--state-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_ASTRBOT_BRIDGE_DIR,
    show_default=True,
    help="wechat-astrbot-bridge 配置与状态目录",
)
@click.option(
    "--db-path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_INBOX_DB,
    show_default=True,
    help="group-message-listener 写入的 inbox.db 路径",
)
@click.pass_context
def astrbot(ctx, state_dir: Path, db_path: Path):
    """AstrBot 陪聊机器人 <-> 本地微信桥接管理（默认暂停，白名单安全放行）。"""
    ctx.ensure_object(dict)
    ctx.meta["ab_state_dir"] = state_dir.expanduser()
    ctx.meta["ab_db_path"] = db_path.expanduser()


def _paths(ctx: click.Context) -> Tuple[Path, Path]:
    return ctx.meta["ab_state_dir"], ctx.meta["ab_db_path"]


@astrbot.command("init")
@click.pass_context
def ab_init(ctx):
    """初始化 ~/.config/wechat-astrbot-bridge/config.json（默认 enabled=false 暂停状态）。"""
    state_dir, _ = _paths(ctx)
    cfg_path, cfg = ensure_bridge_config(state_dir)
    safe = dict(cfg)
    if safe.get("ws_token"):
        safe["ws_token"] = "<SET>"
    output_json({"ok": True, "config_path": str(cfg_path), "config": safe})


@astrbot.command("status")
@click.pass_context
def ab_status(ctx):
    """查看 AstrBot WebUI、OneBot 反向 WS 端口、桥接开关（暂停/生效）与白名单状态。"""
    state_dir, db_path = _paths(ctx)
    _, cfg = ensure_bridge_config(state_dir)
    ws_url = str(cfg.get("ws_url") or "ws://127.0.0.1:6199/ws")
    parsed = urlparse(ws_url)
    ws_host = parsed.hostname or "127.0.0.1"
    ws_port = parsed.port or 6199
    webui_url = str(cfg.get("astrbot_webui_url") or "http://127.0.0.1:6185")

    id_map = IdMapper(state_dir / "id_map.json")
    cursor = load_json(state_dir / "cursor.json") or {}
    bridge_label, bridge_plist = _find_agent("wechat-astrbot-bridge", DEFAULT_BRIDGE_AGENT_LABEL)
    ab_label, ab_plist = _find_agent("astrbot", "com.wechat-kit.astrbot")

    allowed_details = [
        {
            "wxid": wx,
            "name": id_map.name_for(wx),
            "onebot_id": id_map.wx_to_int.get(wx),
            "allow_self": wx in (cfg.get("allow_self_chats") or []),
        }
        for wx in (cfg.get("allowed_chats") or [])
    ]

    output_json(
        {
            "enabled": bool(cfg.get("enabled", False)),
            "mode": "ACTIVE" if cfg.get("enabled", False) else "PAUSED",
            "state_dir": str(state_dir),
            "inbox_db": str(db_path),
            "scan_cursor": cursor,
            "debounce_secs": cfg.get("debounce_secs", 3.0),
            "ws_url": ws_url,
            "ws_token_set": bool(cfg.get("ws_token")),
            "astrbot_ws_listening": _tcp_open(ws_host, ws_port),
            "astrbot_webui_url": webui_url,
            "astrbot_webui_http": _http_status(webui_url),
            "allowed_chats": allowed_details,
            "bridge_agent": {
                "label": bridge_label,
                "plist": str(bridge_plist),
                "plist_exists": bridge_plist.is_file(),
                **_launchctl_status(bridge_label),
            },
            "astrbot_agent": {
                "label": ab_label,
                "plist": str(ab_plist),
                "plist_exists": ab_plist.is_file(),
                **_launchctl_status(ab_label),
            },
            "log_file": str(DEFAULT_ASTRBOT_LOG_FILE),
        }
    )


@astrbot.command("pause")
@click.pass_context
def ab_pause(ctx):
    """立即暂停向 AstrBot 转发消息并阻止所有自动回复（热生效，无需重启）。"""
    state_dir, _ = _paths(ctx)
    cfg_path, cfg = ensure_bridge_config(state_dir)
    cfg["enabled"] = False
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "enabled": False, "mode": "PAUSED"})


@astrbot.command("resume")
@click.pass_context
def ab_resume(ctx):
    """恢复转发与自动回复（仅放行 allowed_chats 中的联系人/群，热生效）。"""
    state_dir, _ = _paths(ctx)
    cfg_path, cfg = ensure_bridge_config(state_dir)
    if not (cfg.get("allowed_chats") or []):
        click.echo("白名单 allowed_chats 为空，请先运行 `wx astrbot allow-chat <备注或wxid>` 再恢复。", err=True)
        sys.exit(1)
    cfg["enabled"] = True
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "enabled": True, "mode": "ACTIVE", "allowed_chats": cfg["allowed_chats"]})


@astrbot.command("allow-chat")
@click.argument("target")
@click.option("--allow-self", is_flag=True, help="允许自己发出的消息也触发 AstrBot（仅推荐用于 filehelper 试聊）")
@click.pass_context
def ab_allow_chat(ctx, target: str, allow_self: bool):
    """将指定联系人或群聊加入 AstrBot 陪聊白名单（支持按微信备注/昵称/群名自动解析）。"""
    state_dir, _ = _paths(ctx)
    cfg_path, cfg = ensure_bridge_config(state_dir)
    app = ctx.obj
    resolved = target
    if target != "filehelper" and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    if not (resolved.startswith("wxid_") or resolved.endswith("@chatroom") or resolved == "filehelper"):
        click.echo(
            f"未能将 '{target}' 解析为唯一 wxid/@chatroom，请先运行 `wx contacts --query \"{target}\"` 查到精确 wxid 后再传入。",
            err=True,
        )
        sys.exit(1)

    chats = [str(c) for c in (cfg.get("allowed_chats") or [])]
    if resolved not in chats:
        chats.append(resolved)
    cfg["allowed_chats"] = chats

    self_chats = [str(c) for c in (cfg.get("allow_self_chats") or [])]
    if allow_self and resolved not in self_chats:
        self_chats.append(resolved)
    cfg["allow_self_chats"] = self_chats

    save_json_atomic(cfg_path, cfg)
    id_map = IdMapper(state_dir / "id_map.json")
    display = "文件传输助手" if resolved == "filehelper" else (target if target != resolved else "")
    ob_id = id_map.to_int(resolved, display)
    output_json(
        {
            "ok": True,
            "wxid": resolved,
            "display": display or resolved,
            "onebot_id": ob_id,
            "allow_self": resolved in self_chats,
            "enabled": bool(cfg.get("enabled", False)),
            "allowed_chats": chats,
        }
    )


@astrbot.command("deny-chat")
@click.argument("target")
@click.pass_context
def ab_deny_chat(ctx, target: str):
    """从 AstrBot 陪聊白名单移除指定联系人或群聊。"""
    state_dir, _ = _paths(ctx)
    cfg_path, cfg = ensure_bridge_config(state_dir)
    app = ctx.obj
    resolved = target
    if target != "filehelper" and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    before = [str(c) for c in (cfg.get("allowed_chats") or [])]
    cfg["allowed_chats"] = [c for c in before if c not in (target, resolved)]
    cfg["allow_self_chats"] = [c for c in (cfg.get("allow_self_chats") or []) if c not in (target, resolved)]
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "removed": list(set(before) - set(cfg["allowed_chats"])), "allowed_chats": cfg["allowed_chats"]})


@astrbot.command("set-ws")
@click.option("--url", default=None, help="AstrBot aiocqhttp 反向 WS 地址（如 ws://127.0.0.1:6199/ws）")
@click.option("--token", default=None, help="ws_reverse_token")
@click.option("--debounce", type=float, default=None, help="连发消息防抖合句秒数")
@click.pass_context
def ab_set_ws(ctx, url: str | None, token: str | None, debounce: float | None):
    """更新 AstrBot 反向 WS 连接配置。"""
    state_dir, _ = _paths(ctx)
    cfg_path, cfg = ensure_bridge_config(state_dir)
    if url is not None:
        cfg["ws_url"] = url.strip()
    if token is not None:
        cfg["ws_token"] = token.strip()
    if debounce is not None:
        cfg["debounce_secs"] = max(0.0, float(debounce))
    save_json_atomic(cfg_path, cfg)
    output_json(
        {
            "ok": True,
            "ws_url": cfg["ws_url"],
            "ws_token_set": bool(cfg["ws_token"]),
            "debounce_secs": cfg["debounce_secs"],
        }
    )


@astrbot.command("run")
@click.pass_context
def ab_run(ctx):
    """前台运行 AstrBot <-> 微信反向 WS 桥接守护进程。"""
    state_dir, db_path = _paths(ctx)
    rc = run_bridge_daemon(state_dir=state_dir, db_path=db_path)
    sys.exit(rc)


@astrbot.command("install-agent")
@click.option("--label", default=DEFAULT_BRIDGE_AGENT_LABEL, show_default=True)
@click.pass_context
def ab_install_agent(ctx, label: str):
    """安装并启动 macOS LaunchAgent（wechat-astrbot-bridge）。"""
    state_dir, db_path = _paths(ctx)
    ensure_bridge_config(state_dir)
    wx_bin = shutil.which("wx") or str(Path.home() / ".local" / "bin" / "wx")
    prog_args = [wx_bin] if Path(wx_bin).is_file() else [sys.executable, "-m", "wechat_kit.main"]
    prog_args.extend(["astrbot", "--state-dir", str(state_dir), "--db-path", str(db_path), "run"])

    agents_dir = Path.home() / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    plist_path = agents_dir / f"{label}.plist"
    DEFAULT_ASTRBOT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

    plist_obj = {
        "Label": label,
        "ProgramArguments": prog_args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 5,
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "LANG": "en_US.UTF-8",
            "PATH": f"{Path.home() / '.local' / 'bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONUNBUFFERED": "1",
        },
        "StandardOutPath": str(DEFAULT_ASTRBOT_LOG_FILE),
        "StandardErrorPath": str(DEFAULT_ASTRBOT_LOG_FILE),
    }
    with open(plist_path, "wb") as fh:
        plistlib.dump(plist_obj, fh)

    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True, check=False)
    boot = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True, check=False)
    if boot.returncode != 0:
        click.echo(f"launchctl bootstrap 失败: {boot.stderr.strip()}", err=True)
        sys.exit(1)
    time.sleep(0.5)
    output_json({"ok": True, "label": label, "plist": str(plist_path), "status": _launchctl_status(label)})


@astrbot.command("logs")
@click.option("--lines", "-n", type=int, default=40, show_default=True)
def ab_logs(lines: int):
    """查看 wechat-astrbot-bridge 最近日志。"""
    if not DEFAULT_ASTRBOT_LOG_FILE.is_file():
        output_text(f"日志文件尚不存在: {DEFAULT_ASTRBOT_LOG_FILE}")
        return
    all_lines = DEFAULT_ASTRBOT_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    output_text("\n".join(all_lines[-max(1, lines) :]))
