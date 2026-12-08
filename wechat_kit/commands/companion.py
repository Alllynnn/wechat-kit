"""微信独立人格陪聊泳道管理命令（wx companion — 复用 T3 Code Webhook / 本地 Gemini Antigravity）。"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import click

from ..core.inbox_daemon import (
    DEFAULT_STATE_DIR,
    ensure_config,
    lane_paths,
    load_json,
    read_pending_items,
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
            "debounce_secs": 4.0,
            "fallback_cooldown_secs": 120.0,
        }
        dirty = True
    else:
        lanes[COMPANION_LANE].setdefault("webhook_kind", COMPANION_WEBHOOK_KIND)
        lanes[COMPANION_LANE].setdefault("debounce_secs", 4.0)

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
