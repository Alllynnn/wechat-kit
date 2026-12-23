"""微信 -> 本地 AI Webhook Daemon 管理命令（wx daemon）。"""

from __future__ import annotations

import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import click

from ..core.inbox_daemon import (
    DEFAULT_INBOX_DB,
    DEFAULT_LOG_FILE,
    DEFAULT_STATE_DIR,
    ack_processed_cursor,
    append_jsonl_bounded,
    ensure_config,
    lane_paths,
    load_json,
    post_webhook,
    read_pending_items,
    read_processed_cursor,
    run_daemon_loop,
    save_json_atomic,
)
from ..output.formatter import output_json, output_text

DEFAULT_AGENT_LABEL = os.environ.get("WECHAT_INBOX_DAEMON_LABEL") or "com.wechat-kit.inbox-daemon"


def _find_launch_agent() -> Tuple_Agent:
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    if agents_dir.is_dir():
        for plist in sorted(agents_dir.glob("*wechat-inbox-daemon.plist")):
            label = plist.stem
            return label, plist
    return DEFAULT_AGENT_LABEL, agents_dir / f"{DEFAULT_AGENT_LABEL}.plist"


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


def _inbox_db_stats(db_path: Path) -> Dict[str, Any]:
    info: Dict[str, Any] = {"path": str(db_path), "exists": db_path.is_file(), "total_rows": 0, "max_id": 0}
    if not db_path.is_file():
        return info
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        try:
            row = con.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM inbox_events").fetchone()
            if row:
                info["total_rows"] = int(row[0] or 0)
                info["max_id"] = int(row[1] or 0)
        finally:
            con.close()
    except sqlite3.OperationalError as exc:
        info["error"] = str(exc)
    return info


@click.group("daemon")
@click.option(
    "--state-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_STATE_DIR,
    show_default=True,
    help="wechat-inbox-daemon 配置与状态目录",
)
@click.option(
    "--db-path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_INBOX_DB,
    show_default=True,
    help="group-message-listener 写入的 inbox.db 路径",
)
@click.pass_context
def daemon(ctx, state_dir: Path, db_path: Path):
    """微信 -> 本地 AI（T3 Code Webhook）常驻守护进程与触发规则管理。"""
    ctx.ensure_object(dict)
    ctx.meta["daemon_state_dir"] = state_dir.expanduser()
    ctx.meta["daemon_db_path"] = db_path.expanduser()


def _ctx_paths(ctx: click.Context) -> tuple[Path, Path]:
    return ctx.meta["daemon_state_dir"], ctx.meta["daemon_db_path"]


@daemon.command("init")
@click.pass_context
def daemon_init(ctx):
    """初始化 ~/.config/wechat-inbox-daemon/config.json 默认配置（幂等）。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    output_json({"ok": True, "config_path": str(cfg_path), "config": cfg})


@daemon.command("status")
@click.option("--lane", default="default", show_default=True)
@click.pass_context
def daemon_status(ctx, lane: str):
    """查看 daemon 运行状态、inbox.db 游标、待处理指令数与 Webhook 配置状态（不输出密钥）。"""
    state_dir, db_path = _ctx_paths(ctx)
    cfg_path = state_dir / "config.json"
    cfg = load_json(cfg_path) or {}
    lp = lane_paths(state_dir, lane, cfg)
    webhook_cfg = load_json(lp["webhook_config_file"])
    cursor = load_json(state_dir / "cursor.json") or {}
    push_state = load_json(state_dir / "lane-push-state.json") or {}
    pending = read_pending_items(state_dir, lane=lane, cfg=cfg)
    label, plist_path = _find_launch_agent()

    output_json(
        {
            "state_dir": str(state_dir),
            "config_exists": cfg_path.is_file(),
            "enabled": bool(cfg.get("enabled", True)),
            "allowed_chats": cfg.get("allowed_chats", ["filehelper"]),
            "prefixes": cfg.get("prefixes", ["#ai", "/ai", "@ai", "ai:", "ai："]),
            "rules_count": len(cfg.get("rules") or []),
            "inbound_listen": {
                "enabled": bool((cfg.get("inbound_listen") or {}).get("enabled", False)),
                "auto_reply_chats": (cfg.get("inbound_listen") or {}).get("auto_reply_chats") or [],
                "ignore_chats": (cfg.get("inbound_listen") or {}).get("ignore_chats") or [],
                "auto_fetch_images": bool((cfg.get("inbound_listen") or {}).get("auto_fetch_images", True)),
                "auto_transcribe_voice": bool((cfg.get("inbound_listen") or {}).get("auto_transcribe_voice", True)),
            },
            "inbox_db": _inbox_db_stats(db_path),
            "scan_cursor": cursor,
            "lane": {
                "name": lp["name"],
                "processed_id": pending["processed_id"],
                "pending_count": pending["count"],
                "max_pending_id": pending["max_pending_id"],
                "push_state": push_state.get(lp["name"]) or {},
                "webhook_configured": bool(webhook_cfg and webhook_cfg.get("webhook_url") and webhook_cfg.get("secret")),
                "webhook_file": str(lp["webhook_config_file"]),
                "scheduled_task_id": (webhook_cfg or {}).get("scheduled_task_id"),
                "bound_thread_id": (webhook_cfg or {}).get("bound_thread_id"),
            },
            "launch_agent": {
                "label": label,
                "plist": str(plist_path),
                "plist_exists": plist_path.is_file(),
                **_launchctl_status(label),
            },
            "log_file": str(DEFAULT_LOG_FILE),
        }
    )


@daemon.command("run")
@click.option("--interval", type=float, default=1.5, show_default=True, help="轮询 inbox.db 间隔（秒）")
@click.option("--once", is_flag=True, help="仅执行一轮扫描与唤醒后退出（调试用）")
@click.pass_context
def daemon_run(ctx, interval: float, once: bool):
    """在前台运行 wechat-inbox-daemon 守护循环（LaunchAgent 入口）。"""
    state_dir, db_path = _ctx_paths(ctx)
    rc = run_daemon_loop(state_dir=state_dir, db_path=db_path, interval=interval, once=once)
    sys.exit(rc)


@daemon.command("pending")
@click.option("--lane", default="default", show_default=True)
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_context
def daemon_pending(ctx, lane: str, fmt: str):
    """读取尚未 ack 的微信 AI 触发指令（供被唤醒的 T3 Code 线程调用）。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg = load_json(state_dir / "config.json") or {}
    result = read_pending_items(state_dir, lane=lane, cfg=cfg)
    if fmt == "json":
        output_json(result)
        return
    if not result["items"]:
        output_text(f"泳道 {result['lane']} 暂无待处理指令（processed_id={result['processed_id']}）。")
        return
    lines = [f"待处理微信指令（{result['count']} 条，max_id={result['max_pending_id']}）："]
    for item in result["items"]:
        chat = item.get("chat_name") or item.get("chat_id")
        lines.append(
            f"- [#{item['id']}] ({item.get('local_time', '')}) {chat} ({item.get('chat_id')}) "
            f"[{item.get('rule_name')}]: {item.get('instruction')}"
        )
    output_text("\n".join(lines))


@daemon.command("ack")
@click.argument("processed_id", type=int)
@click.option("--lane", default="default", show_default=True)
@click.pass_context
def daemon_ack(ctx, processed_id: int, lane: str):
    """确认已处理到指定队列 id（推进 processed_cursor.json）。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg = load_json(state_dir / "config.json") or {}
    payload = ack_processed_cursor(state_dir, processed_id, lane=lane, cfg=cfg)
    output_json({"ok": True, **payload})


@daemon.command("allow-chat")
@click.argument("target")
@click.pass_context
def daemon_allow_chat(ctx, target: str):
    """将群聊或好友加入 AI 触发白名单（支持群名自动解析为 @chatroom，或直接传 filehelper/群ID）。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    app = ctx.obj
    resolved = target
    if target not in ("filehelper", "*") and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    chats = [str(c) for c in (cfg.get("allowed_chats") or [])]
    if resolved not in chats:
        chats.append(resolved)
    cfg["allowed_chats"] = chats
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "added": resolved, "input": target, "allowed_chats": chats})


@daemon.command("deny-chat")
@click.argument("target")
@click.pass_context
def daemon_deny_chat(ctx, target: str):
    """从 AI 触发白名单移除指定会话。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    app = ctx.obj
    resolved = target
    if target not in ("filehelper", "*") and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    before = [str(c) for c in (cfg.get("allowed_chats") or [])]
    after = [c for c in before if c not in (target, resolved)]
    cfg["allowed_chats"] = after
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "removed": list(set(before) - set(after)), "allowed_chats": after})


@daemon.command("mute-chat")
@click.argument("target")
@click.pass_context
def daemon_mute_chat(ctx, target: str):
    """将指定私聊或群聊加入入站监听静音列表（inbound_listen.ignore_chats）。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    app = ctx.obj
    resolved = target
    if target not in ("filehelper", "*") and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    inbound = cfg.setdefault("inbound_listen", {})
    lst = [str(c) for c in (inbound.get("ignore_chats") or []) if str(c).strip()]
    for val in (resolved, target):
        if val and val not in lst:
            lst.append(val)
    inbound["ignore_chats"] = lst
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "muted": resolved, "input": target, "ignore_chats": lst})


@daemon.command("unmute-chat")
@click.argument("target")
@click.pass_context
def daemon_unmute_chat(ctx, target: str):
    """从入站监听静音列表移除指定会话。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    app = ctx.obj
    resolved = target
    if target not in ("filehelper", "*") and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    inbound = cfg.setdefault("inbound_listen", {})
    before = [str(c) for c in (inbound.get("ignore_chats") or []) if str(c).strip()]
    after = [c for c in before if c not in (target, resolved)]
    inbound["ignore_chats"] = after
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "removed": list(set(before) - set(after)), "ignore_chats": after})


@daemon.command("auto-reply")
@click.argument("target")
@click.option("--off", is_flag=True, help="从自动回复白名单移除")
@click.pass_context
def daemon_auto_reply(ctx, target: str, off: bool):
    """添加或移除入站自动回复白名单（inbound_listen.auto_reply_chats）。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    app = ctx.obj
    resolved = target
    if target not in ("filehelper", "*") and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    inbound = cfg.setdefault("inbound_listen", {})
    before = [str(c) for c in (inbound.get("auto_reply_chats") or []) if str(c).strip()]
    if off:
        after = [c for c in before if c not in (target, resolved)]
    else:
        after = list(before)
        for val in (resolved, target):
            if val and val not in after:
                after.append(val)
    inbound["auto_reply_chats"] = after
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "enabled": not off, "target": resolved, "input": target, "auto_reply_chats": after})


@daemon.group("rule")
def daemon_rule():
    """管理自定义触发提示词规则（支持按会话/关键词/前缀/正则注入 prompt）。"""


@daemon_rule.command("list")
@click.pass_context
def rule_list(ctx):
    """列出全部自定义触发规则。"""
    state_dir, _ = _ctx_paths(ctx)
    _, cfg = ensure_config(state_dir)
    output_json({"count": len(cfg.get("rules") or []), "rules": cfg.get("rules") or []})


@daemon_rule.command("add")
@click.option("--name", required=True, help="规则唯一名称")
@click.option("--chat", "chats", multiple=True, help="限定会话 ID 或名称（可多次传；留空则沿用 allowed_chats）")
@click.option("--sender", "senders", multiple=True, help="限定发送者 wxid 或昵称")
@click.option("--prefix", "prefixes", multiple=True, help="触发前缀（如 #日报）")
@click.option("--keyword", "keywords", multiple=True, help="触发关键词（包含即命中）")
@click.option("--regex", "regex_pattern", default="", help="触发正则（可选）")
@click.option("--prompt", "prompt_template", required=True, help="注入给 AI 的提示词模板（支持 {content}/{prompt}/{chat_name}/{sender}/{time}）")
@click.option("--lane", default="default", show_default=True, help="目标泳道名称")
@click.option("--allow-others", is_flag=True, help="允许他人消息触发（默认仅自己发送的消息触发）")
@click.pass_context
def rule_add(
    ctx,
    name: str,
    chats: tuple[str, ...],
    senders: tuple[str, ...],
    prefixes: tuple[str, ...],
    keywords: tuple[str, ...],
    regex_pattern: str,
    prompt_template: str,
    lane: str,
    allow_others: bool,
):
    """新增或覆盖一条自定义触发提示词规则。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    app = ctx.obj
    resolved_chats: List[str] = []
    for c in chats:
        if c not in ("filehelper", "*") and app is not None and hasattr(app, "try_resolve_username"):
            resolved_chats.append(app.try_resolve_username(c) or c)
        else:
            resolved_chats.append(c)

    rule_obj: Dict[str, Any] = {
        "name": name.strip(),
        "enabled": True,
        "chats": resolved_chats,
        "senders": [s.strip() for s in senders if s.strip()],
        "require_self": not allow_others,
        "prefixes": [p.strip() for p in prefixes if p.strip()],
        "keywords": [k.strip() for k in keywords if k.strip()],
        "regex": regex_pattern.strip(),
        "prompt_template": prompt_template,
        "lane": lane.strip() or "default",
    }
    rules = [r for r in (cfg.get("rules") or []) if isinstance(r, dict) and r.get("name") != rule_obj["name"]]
    rules.append(rule_obj)
    cfg["rules"] = rules
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "rule": rule_obj, "total_rules": len(rules)})


@daemon_rule.command("remove")
@click.argument("name")
@click.pass_context
def rule_remove(ctx, name: str):
    """按名称删除自定义触发规则。"""
    state_dir, _ = _ctx_paths(ctx)
    cfg_path, cfg = ensure_config(state_dir)
    before = cfg.get("rules") or []
    after = [r for r in before if not (isinstance(r, dict) and r.get("name") == name)]
    cfg["rules"] = after
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "removed": len(before) - len(after), "remaining": len(after)})


@daemon.command("test-webhook")
@click.option("--lane", default="default", show_default=True)
@click.option("--enqueue", "enqueue_prompt", default="", help="可选：同时写入一条模拟待处理指令并立即推送 Webhook")
@click.pass_context
def daemon_test_webhook(ctx, lane: str, enqueue_prompt: str):
    """测试 T3 Code Webhook 连通性与 HMAC-SHA256 签名校验。"""
    state_dir, _ = _ctx_paths(ctx)
    _, cfg = ensure_config(state_dir)
    lp = lane_paths(state_dir, lane, cfg)
    webhook_cfg = load_json(lp["webhook_config_file"])
    if not webhook_cfg:
        click.echo(f"未找到 Webhook 配置文件: {lp['webhook_config_file']}", err=True)
        sys.exit(1)

    processed_id = read_processed_cursor(lp["processed_cursor_file"])
    latest_id = processed_id
    if enqueue_prompt:
        latest_id = max(processed_id + 1, int(time.time()))
        synthetic = {
            "id": latest_id,
            "lane": lp["name"],
            "matched_by": "manual_test",
            "rule_name": "manual_test",
            "matched_prefix": "#ai",
            "chat_id": "filehelper",
            "chat_name": "文件传输助手",
            "message_type": "private",
            "user_id": "self",
            "sender_nickname": "me",
            "is_self": True,
            "message_id": f"test-{latest_id}",
            "event_time": datetime.now().isoformat(timespec="seconds"),
            "local_time": datetime.now().strftime("%H:%M:%S"),
            "observed_at": datetime.now().isoformat(timespec="seconds"),
            "content": f"#ai {enqueue_prompt}",
            "prompt": enqueue_prompt,
            "instruction": enqueue_prompt,
            "queued_at": datetime.now().isoformat(timespec="seconds"),
        }
        append_jsonl_bounded(lp["queue_file"], synthetic)

    payload = {
        "kind": str(webhook_cfg.get("webhook_kind") or lp["webhook_kind"]),
        "lane": lp["name"],
        "event_id": f"{lp['name']}-test-{int(time.time())}",
        "daemon_ts": datetime.now().isoformat(timespec="seconds"),
        "processed_id": processed_id,
        "latest_queued_id": latest_id,
        "reason": "manual_test",
    }
    ok, status, resp = post_webhook(webhook_cfg, payload)
    output_json(
        {
            "ok": ok,
            "http_status": status,
            "response": resp,
            "enqueued_id": latest_id if enqueue_prompt else None,
            "payload": payload,
        }
    )
    if not ok:
        sys.exit(1)


@daemon.command("install-agent")
@click.option("--label", default=DEFAULT_AGENT_LABEL, show_default=True)
@click.option("--interval", type=float, default=1.5, show_default=True)
@click.pass_context
def daemon_install_agent(ctx, label: str, interval: float):
    """生成并加载 macOS LaunchAgent（开机自启 + 崩溃自动拉起）。"""
    state_dir, db_path = _ctx_paths(ctx)
    ensure_config(state_dir)
    wx_bin = shutil.which("wx") or str(Path.home() / ".local" / "bin" / "wx")
    if not Path(wx_bin).is_file():
        prog_args = [sys.executable, "-m", "wechat_kit.main"]
    else:
        prog_args = [wx_bin]
    prog_args.extend(
        [
            "daemon",
            "--state-dir",
            str(state_dir),
            "--db-path",
            str(db_path),
            "run",
            "--interval",
            str(interval),
        ]
    )

    agents_dir = Path.home() / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    plist_path = agents_dir / f"{label}.plist"
    DEFAULT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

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
        "StandardOutPath": str(DEFAULT_LOG_FILE),
        "StandardErrorPath": str(DEFAULT_LOG_FILE),
    }
    with open(plist_path, "wb") as fh:
        plistlib.dump(plist_obj, fh)

    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True, check=False)
    boot = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if boot.returncode != 0:
        click.echo(f"launchctl bootstrap 失败: {boot.stderr.strip()}", err=True)
        sys.exit(1)

    time.sleep(0.5)
    output_json({"ok": True, "label": label, "plist": str(plist_path), "status": _launchctl_status(label)})


@daemon.command("start")
def daemon_start():
    """启动已安装的 LaunchAgent。"""
    label, plist_path = _find_launch_agent()
    if not plist_path.is_file():
        click.echo(f"LaunchAgent plist 不存在，请先运行 `wx daemon install-agent`: {plist_path}", err=True)
        sys.exit(1)
    uid = os.getuid()
    st = _launchctl_status(label)
    if not st["loaded"]:
        proc = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            click.echo(f"启动失败: {proc.stderr.strip()}", err=True)
            sys.exit(1)
    else:
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"], capture_output=True, check=False)
    time.sleep(0.4)
    output_json({"ok": True, "label": label, "status": _launchctl_status(label)})


@daemon.command("stop")
def daemon_stop():
    """停止 LaunchAgent。"""
    label, _ = _find_launch_agent()
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True, check=False)
    output_json({"ok": True, "label": label, "status": _launchctl_status(label)})


@daemon.command("restart")
def daemon_restart():
    """重启 LaunchAgent。"""
    label, plist_path = _find_launch_agent()
    uid = os.getuid()
    st = _launchctl_status(label)
    if st["loaded"]:
        proc = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            click.echo(f"重启失败: {proc.stderr.strip()}", err=True)
            sys.exit(1)
    else:
        if not plist_path.is_file():
            click.echo(f"LaunchAgent plist 不存在: {plist_path}", err=True)
            sys.exit(1)
        proc = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            click.echo(f"重启失败: {proc.stderr.strip()}", err=True)
            sys.exit(1)
    time.sleep(0.5)
    output_json({"ok": True, "label": label, "status": _launchctl_status(label)})


@daemon.command("logs")
@click.option("--lines", "-n", type=int, default=40, show_default=True)
def daemon_logs(lines: int):
    """查看 wechat-inbox-daemon 最近日志。"""
    if not DEFAULT_LOG_FILE.is_file():
        output_text(f"日志文件尚不存在: {DEFAULT_LOG_FILE}")
        return
    all_lines = DEFAULT_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    output_text("\n".join(all_lines[-max(1, lines) :]))


Tuple_Agent = tuple[str, Path]
