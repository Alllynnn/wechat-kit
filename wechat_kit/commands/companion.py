"""微信独立人格陪聊泳道管理命令（wx companion — 复用 T3 Code Webhook / 本地 Gemini Antigravity）。"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import click

from ..core.inbox_daemon import (
    DEFAULT_PROACTIVE_CONFIG,
    DEFAULT_STATE_DIR,
    append_jsonl_bounded,
    build_daily_proactive_plan,
    ensure_config,
    lane_paths,
    load_json,
    make_proactive_queue_item,
    post_webhook,
    read_pending_items,
    read_processed_cursor,
    save_json_atomic,
)
from ..output.formatter import output_json, output_text

COMPANION_LANE = "companion"
COMPANION_RULE_NAME = "companion_chat"
COMPANION_WEBHOOK_KIND = "wechat_companion_events"

DEFAULT_PERSONA_MD = """# 陪聊机器人人格卡（Persona）

## 基本设定
- 身份：拥有自己独立性格与记忆的日常陪聊伙伴（温柔、幽默、真诚、接得住梗）
- 说话风格：
  - 像微信里正常聊天一样简短自然，每次回复 **1~3 条短句**（用换行分隔，由 `wx send --split` 自动分气泡带打字延迟发出）
  - **绝对不要**使用 Markdown 标题、编号列表、加粗符号或“作为AI…”等机械腔
  - 善用轻松口语和偶尔的语气词（“哈哈”、“诶”、“确实”、“晚点记得吃饭呀”），不要过度堆砌感叹号或表情
- 互动原则：
  - 认真记住对方提过的喜好、近况、计划和情绪，聊天时自然衔接
  - 不乱替真人做线下行程承诺（如果涉及约时间、订位、花钱等现实决定，自然接话并提醒对方确认）
"""

DEFAULT_MEMORY_MD = """# 陪聊长期记忆（Memory）

> 由 AI 在每次有新事实、偏好、重要日期或情绪节点时追加简短记录（每条一行，保持精炼）。

"""


def _companion_dir(state_dir: Path) -> Path:
    d = state_dir / "companion"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _ensure_companion_setup(state_dir: Path) -> Tuple[Path, Dict[str, Any], Dict[str, Any], Path, Path]:
    cfg_path, cfg = ensure_config(state_dir)
    cdir = _companion_dir(state_dir)
    persona_path = cdir / "persona.md"
    memory_path = cdir / "memory.md"

    if not persona_path.is_file():
        persona_path.write_text(DEFAULT_PERSONA_MD, encoding="utf-8")
        try:
            os.chmod(persona_path, 0o600)
        except OSError:
            pass
    if not memory_path.is_file():
        memory_path.write_text(DEFAULT_MEMORY_MD, encoding="utf-8")
        try:
            os.chmod(memory_path, 0o600)
        except OSError:
            pass

    dirty = False
    lanes = cfg.setdefault("lanes", {})
    if COMPANION_LANE not in lanes or not isinstance(lanes[COMPANION_LANE], dict):
        lanes[COMPANION_LANE] = {
            "webhook_kind": COMPANION_WEBHOOK_KIND,
            "debounce_secs": 1.5,
            "fallback_cooldown_secs": 120.0,
            "proactive": dict(DEFAULT_PROACTIVE_CONFIG),
        }
        dirty = True
    else:
        lanes[COMPANION_LANE].setdefault("webhook_kind", COMPANION_WEBHOOK_KIND)
        lanes[COMPANION_LANE].setdefault("debounce_secs", 1.5)
        if not isinstance(lanes[COMPANION_LANE].get("proactive"), dict):
            lanes[COMPANION_LANE]["proactive"] = dict(DEFAULT_PROACTIVE_CONFIG)
            dirty = True

    rules: List[Dict[str, Any]] = [r for r in (cfg.get("rules") or []) if isinstance(r, dict)]
    rule = next((r for r in rules if r.get("name") == COMPANION_RULE_NAME), None)
    if rule is None:
        rule = {
            "name": COMPANION_RULE_NAME,
            "enabled": False,  # 默认暂停，显式执行 `wx companion resume` 后生效
            "strict_chats": True,
            "chats": [],
            "senders": [],
            "require_self": False,
            "ignore_self": True,
            "allow_self_chats": [],
            "prefixes": [],
            "exclude_prefixes": ["#ai", "/ai", "@ai", "ai:", "ai："],
            "keywords": [],
            "regex": "",
            "prompt_template": "{content}",
            "lane": COMPANION_LANE,
        }
        rules.append(rule)
        cfg["rules"] = rules
        dirty = True

    if dirty:
        save_json_atomic(cfg_path, cfg)

    return cfg_path, cfg, rule, persona_path, memory_path


@click.group("companion")
@click.option(
    "--state-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_STATE_DIR,
    show_default=True,
    help="wechat-inbox-daemon 配置目录",
)
@click.pass_context
def companion(ctx, state_dir: Path):
    """微信独立人格陪聊泳道管理（走本地 T3 Code Webhook / Gemini Antigravity，默认暂停）。"""
    ctx.ensure_object(dict)
    ctx.meta["comp_state_dir"] = state_dir.expanduser()


@companion.command("init")
@click.pass_context
def comp_init(ctx):
    """初始化陪聊泳道、默认人格卡 persona.md 与长期记忆 memory.md（默认暂停）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, rule, persona_path, memory_path = _ensure_companion_setup(state_dir)
    output_json(
        {
            "ok": True,
            "enabled": bool(rule.get("enabled", False)),
            "mode": "ACTIVE" if rule.get("enabled", False) else "PAUSED",
            "config_path": str(cfg_path),
            "persona_path": str(persona_path),
            "memory_path": str(memory_path),
            "lane": cfg["lanes"][COMPANION_LANE],
            "rule": rule,
        }
    )


@companion.command("status")
@click.pass_context
def comp_status(ctx):
    """查看陪聊泳道状态（暂停/生效、白名单会话、Webhook 绑定与待处理消息数）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    _, cfg, rule, persona_path, memory_path = _ensure_companion_setup(state_dir)
    lp = lane_paths(state_dir, COMPANION_LANE, cfg)
    wcfg = load_json(lp["webhook_config_file"])
    pending = read_pending_items(state_dir, lane=COMPANION_LANE, cfg=cfg)
    output_json(
        {
            "enabled": bool(rule.get("enabled", False)),
            "mode": "ACTIVE" if rule.get("enabled", False) else "PAUSED",
            "lane": COMPANION_LANE,
            "chats": rule.get("chats") or [],
            "allow_self_chats": rule.get("allow_self_chats") or [],
            "debounce_secs": lp.get("debounce_secs", 4.0),
            "persona_path": str(persona_path),
            "memory_path": str(memory_path),
            "webhook_configured": bool(wcfg and wcfg.get("webhook_url") and wcfg.get("secret")),
            "webhook_file": str(lp["webhook_config_file"]),
            "scheduled_task_id": (wcfg or {}).get("scheduled_task_id"),
            "bound_thread_id": (wcfg or {}).get("bound_thread_id"),
            "processed_id": pending["processed_id"],
            "pending_count": pending["count"],
        }
    )


@companion.command("pause")
@click.pass_context
def comp_pause(ctx):
    """一键暂停陪聊自动回复（热生效，不影响 #ai 主助手）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, rule, _, _ = _ensure_companion_setup(state_dir)
    rule["enabled"] = False
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "enabled": False, "mode": "PAUSED"})


@companion.command("resume")
@click.pass_context
def comp_resume(ctx):
    """一键开启陪聊自动回复（仅对白名单 chats 生效，热生效）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, rule, _, _ = _ensure_companion_setup(state_dir)
    if not (rule.get("chats") or []):
        click.echo("陪聊白名单为空，请先运行 `wx companion allow-chat <备注或wxid>` 再开启。", err=True)
        sys.exit(1)
    rule["enabled"] = True
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "enabled": True, "mode": "ACTIVE", "chats": rule["chats"]})


@companion.command("allow-chat")
@click.argument("target")
@click.option("--allow-self", is_flag=True, help="允许自己发出的消息也触发陪聊（仅推荐用于 filehelper 试聊）")
@click.pass_context
def comp_allow_chat(ctx, target: str, allow_self: bool):
    """绑定指定联系人或群聊到陪聊泳道（支持按微信备注/昵称/群名自动解析）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, rule, _, _ = _ensure_companion_setup(state_dir)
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

    chats = [str(c) for c in (rule.get("chats") or [])]
    if resolved not in chats:
        chats.append(resolved)
    rule["chats"] = chats

    self_chats = [str(c) for c in (rule.get("allow_self_chats") or [])]
    if allow_self and resolved not in self_chats:
        self_chats.append(resolved)
    rule["allow_self_chats"] = self_chats

    save_json_atomic(cfg_path, cfg)
    output_json(
        {
            "ok": True,
            "added": resolved,
            "input": target,
            "allow_self": resolved in self_chats,
            "enabled": bool(rule.get("enabled", False)),
            "mode": "ACTIVE" if rule.get("enabled", False) else "PAUSED",
            "chats": chats,
        }
    )


@companion.command("deny-chat")
@click.argument("target")
@click.pass_context
def comp_deny_chat(ctx, target: str):
    """从陪聊泳道移除指定联系人或群聊。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, rule, _, _ = _ensure_companion_setup(state_dir)
    app = ctx.obj
    resolved = target
    if target != "filehelper" and app is not None and hasattr(app, "try_resolve_username"):
        maybe = app.try_resolve_username(target)
        if maybe:
            resolved = maybe
    before = [str(c) for c in (rule.get("chats") or [])]
    rule["chats"] = [c for c in before if c not in (target, resolved)]
    rule["allow_self_chats"] = [c for c in (rule.get("allow_self_chats") or []) if c not in (target, resolved)]
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "removed": list(set(before) - set(rule["chats"])), "chats": rule["chats"]})


@companion.command("persona")
@click.option("--set", "set_text", default=None, help="直接覆盖写入新的人格卡内容")
@click.pass_context
def comp_persona(ctx, set_text: str | None):
    """查看或更新陪聊人格卡 persona.md。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    _, _, _, persona_path, _ = _ensure_companion_setup(state_dir)
    if set_text is not None:
        persona_path.write_text(set_text.strip() + "\n", encoding="utf-8")
        try:
            os.chmod(persona_path, 0o600)
        except OSError:
            pass
        output_json({"ok": True, "persona_path": str(persona_path), "chars": len(set_text)})
        return
    output_text(persona_path.read_text(encoding="utf-8"))


@companion.command("memory")
@click.option("--add", "add_note", default=None, help="追加一条带日期的长期记忆")
@click.pass_context
def comp_memory(ctx, add_note: str | None):
    """查看或追加陪聊长期记忆 memory.md。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    _, _, _, _, memory_path = _ensure_companion_setup(state_dir)
    if add_note is not None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        with open(memory_path, "a", encoding="utf-8") as fh:
            fh.write(f"- [{ts}] {add_note.strip()}\n")
        try:
            os.chmod(memory_path, 0o600)
        except OSError:
            pass
        output_json({"ok": True, "memory_path": str(memory_path), "added": add_note.strip()})
        return
    output_text(memory_path.read_text(encoding="utf-8"))


@companion.group("proactive")
def comp_proactive():
    """管理陪聊主动性（早安 / 晚安 / 白天随机问候在干嘛，每天自动随机化时间）。"""


@comp_proactive.command("status")
@click.pass_context
def proactive_status(ctx):
    """查看主动问候配置与今日随机排期。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    _, cfg, rule, _, _ = _ensure_companion_setup(state_dir)
    pcfg = dict(DEFAULT_PROACTIVE_CONFIG)
    pcfg.update(cfg["lanes"][COMPANION_LANE].get("proactive") or {})
    pstate = load_json(state_dir / "companion-proactive-state.json") or {}
    output_json(
        {
            "companion_mode": "ACTIVE" if rule.get("enabled", False) else "PAUSED",
            "proactive_enabled": bool(pcfg.get("enabled", False)),
            "config": pcfg,
            "today_plan": pstate,
        }
    )


@comp_proactive.command("enable")
@click.pass_context
def proactive_enable(ctx):
    """开启每日随机早安 / 晚安 / 白天主动问候（仅在 companion 处于 ACTIVE 且白名单非空时触发）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, rule, _, _ = _ensure_companion_setup(state_dir)
    pcfg = dict(DEFAULT_PROACTIVE_CONFIG)
    pcfg.update(cfg["lanes"][COMPANION_LANE].get("proactive") or {})
    pcfg["enabled"] = True
    cfg["lanes"][COMPANION_LANE]["proactive"] = pcfg
    save_json_atomic(cfg_path, cfg)
    output_json(
        {
            "ok": True,
            "proactive_enabled": True,
            "companion_mode": "ACTIVE" if rule.get("enabled", False) else "PAUSED",
            "config": pcfg,
        }
    )


@comp_proactive.command("disable")
@click.pass_context
def proactive_disable(ctx):
    """关闭主动问候（保留被动陪聊回复）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, _, _, _ = _ensure_companion_setup(state_dir)
    pcfg = dict(DEFAULT_PROACTIVE_CONFIG)
    pcfg.update(cfg["lanes"][COMPANION_LANE].get("proactive") or {})
    pcfg["enabled"] = False
    cfg["lanes"][COMPANION_LANE]["proactive"] = pcfg
    save_json_atomic(cfg_path, cfg)
    output_json({"ok": True, "proactive_enabled": False})


@comp_proactive.command("config")
@click.option("--morning", default=None, help="早安随机时间窗，如 08:15-09:15（传空字符串关闭）")
@click.option("--goodnight", default=None, help="晚安随机时间窗，如 22:45-23:45（传空字符串关闭）")
@click.option("--random-window", default=None, help="白天随机问候时间窗，如 11:30-20:30")
@click.option("--random-count", type=int, default=None, help="白天随机主动问候次数（0~4）")
@click.option("--min-idle-mins", type=int, default=None, help="随机问候冷场保护（分钟，近期刚聊过则跳过）")
@click.pass_context
def proactive_config(ctx, morning, goodnight, random_window, random_count, min_idle_mins):
    """调整早安/晚安/白天随机问候的时间窗、次数与冷场冷却，并重排今日时间表。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    cfg_path, cfg, _, _, _ = _ensure_companion_setup(state_dir)
    pcfg = dict(DEFAULT_PROACTIVE_CONFIG)
    pcfg.update(cfg["lanes"][COMPANION_LANE].get("proactive") or {})
    if morning is not None:
        pcfg["morning_window"] = morning.strip()
    if goodnight is not None:
        pcfg["goodnight_window"] = goodnight.strip()
    if random_window is not None:
        pcfg["random_window"] = random_window.strip()
    if random_count is not None:
        pcfg["random_count"] = max(0, min(4, int(random_count)))
    if min_idle_mins is not None:
        pcfg["min_idle_mins"] = max(0, int(min_idle_mins))
    cfg["lanes"][COMPANION_LANE]["proactive"] = pcfg
    save_json_atomic(cfg_path, cfg)
    # 清除旧排期，让守护进程按新窗口生成今日随机时间
    pstate_path = state_dir / "companion-proactive-state.json"
    if pstate_path.is_file():
        pstate_path.unlink()
    output_json({"ok": True, "config": pcfg})


@comp_proactive.command("trigger")
@click.argument("kind", type=click.Choice(["morning", "random_checkin", "goodnight"]))
@click.option("--chat", "chat_id", default=None, help="指定触发会话（默认取白名单第一个会话）")
@click.pass_context
def proactive_trigger(ctx, kind: str, chat_id: str | None):
    """立即手动触发一次主动问候（用于现场测试早安 / 随机问候 / 晚安效果）。"""
    state_dir: Path = ctx.meta["comp_state_dir"]
    _, cfg, rule, _, _ = _ensure_companion_setup(state_dir)
    chats = [str(c) for c in (rule.get("chats") or []) if str(c).strip()]
    target = chat_id or (chats[0] if chats else "")
    if not target:
        click.echo("请先运行 `wx companion allow-chat <目标>` 或传 --chat。", err=True)
        sys.exit(1)

    lp = lane_paths(state_dir, COMPANION_LANE, cfg)
    wcfg = load_json(lp["webhook_config_file"])
    if not wcfg:
        click.echo(f"未找到 companion webhook 配置: {lp['webhook_config_file']}", err=True)
        sys.exit(1)

    push_state_path = state_dir / "lane-push-state.json"
    push_state = load_json(push_state_path) or {}
    st = push_state.setdefault(COMPANION_LANE, {})
    processed_id = read_processed_cursor(lp["processed_cursor_file"])
    next_id = max(int(st.get("latest_queued_id") or 0), processed_id) + 1
    item = make_proactive_queue_item(
        item_id=next_id,
        lane=COMPANION_LANE,
        chat_id=target,
        slot_kind=kind,
        slot_id=f"manual_{kind}",
        local_time_str=datetime.now().strftime("%H:%M:%S"),
    )
    append_jsonl_bounded(lp["queue_file"], item)
    st["latest_queued_id"] = next_id
    st["last_queued_ts"] = 0.0
    save_json_atomic(push_state_path, push_state)

    payload = {
        "kind": str(wcfg.get("webhook_kind") or lp["webhook_kind"]),
        "lane": COMPANION_LANE,
        "event_id": f"companion-proactive-{kind}-{next_id}",
        "daemon_ts": datetime.now().isoformat(timespec="seconds"),
        "processed_id": processed_id,
        "latest_queued_id": next_id,
        "reason": f"manual_proactive_{kind}",
    }
    ok, status, resp = post_webhook(wcfg, payload)
    output_json({"ok": ok, "http_status": status, "response": resp, "queued_id": next_id, "chat_id": target, "kind": kind})
    if not ok:
        sys.exit(1)

