"""WeChat -> Local AI Webhook Daemon 核心引擎（SQLite inbox.db + 规则触发 + 3-游标防并发防重唤醒）。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import signal
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from .platform_compat import acquire_file_lock, release_file_lock

DEFAULT_STATE_DIR = Path(
    os.environ.get("WECHAT_INBOX_DAEMON_DIR") or (Path.home() / ".config" / "wechat-inbox-daemon")
)
DEFAULT_INBOX_DB = Path(
    os.environ.get("WECHAT_KIT_INBOX_DB")
    or (Path.home() / "Documents" / "mac" / "wechat_chatter" / "runtime" / "inbox.db")
)
DEFAULT_LOG_FILE = Path.home() / "Library" / "Logs" / "wechat-inbox-daemon.log"

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "enabled": True,
    "require_self": True,
    "allowed_chats": ["filehelper"],
    "prefixes": ["#ai", "/ai", "@ai", "ai:", "ai："],
    "ai_reply_prefixes": ["[AI]", "🤖"],
    "max_message_age_secs": 180,
    "fallback_cooldown_secs": 120,
    "webhook_kind": "wechat_inbox_events",
    "rules": [],
    "lanes": {},
}

_STOP_REQUESTED = False


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    _log(f"Received signal {signum}; shutting down gracefully.")


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def content_fingerprint(text: str) -> str:
    norm = re.sub(r"\s+", " ", (text or "").strip())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        _log(f"WARN failed reading {path}: {exc}")
        return None


def save_json_atomic(path: Path, data: Dict[str, Any], *, mode: int = 0o600) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def append_jsonl_bounded(path: Path, entry: Dict[str, Any], *, max_lines: int = 500, keep_lines: int = 200) -> None:
    _ensure_private_dir(path.parent)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > max_lines:
            tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.tmp")
            tmp.write_text("\n".join(lines[-keep_lines:]) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
    except Exception as exc:
        _log(f"WARN failed trimming {path}: {exc}")


def record_ai_sent(
    chat_id: str,
    text: str,
    *,
    message_id: str = "",
    state_dir: Path = DEFAULT_STATE_DIR,
    only_if_initialized: bool = True,
) -> bool:
    """记录 AI 主动发送的消息指纹，防止自身回复再次触发 daemon 循环。"""
    if only_if_initialized and not state_dir.is_dir():
        return False
    entry = {
        "ts": time.time(),
        "chat_id": str(chat_id or ""),
        "message_id": str(message_id or ""),
        "fingerprint": content_fingerprint(text),
    }
    try:
        append_jsonl_bounded(state_dir / "ai_sent.jsonl", entry, max_lines=600, keep_lines=300)
        return True
    except Exception:
        return False


def load_recent_ai_sent(state_dir: Path, *, now: Optional[float] = None, window_secs: float = 600.0) -> List[Dict[str, Any]]:
    path = state_dir / "ai_sent.jsonl"
    if not path.is_file():
        return []
    now_ts = time.time() if now is None else now
    out: List[Dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = float(item.get("ts") or 0.0)
            if now_ts - ts <= window_secs:
                out.append(item)
    except Exception:
        return []
    return out


def ensure_config(state_dir: Path = DEFAULT_STATE_DIR) -> Tuple[Path, Dict[str, Any]]:
    _ensure_private_dir(state_dir)
    cfg_path = state_dir / "config.json"
    existing = load_json(cfg_path)
    if existing is None:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        save_json_atomic(cfg_path, cfg)
        return cfg_path, cfg
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    merged.update(existing)
    return cfg_path, merged


def _parse_iso_ts(value: str) -> Optional[float]:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


_CASUAL_AI_PREFIX_RE = re.compile(
    r"^(?:@(?!ai(?![A-Za-z0-9./_-]))\S+\s+)*ai\s*(?:写的|回的|刚回|做的|生成的|自动回复|太|好像|可能|是不是|确实|真|有点|挺)",
    re.IGNORECASE,
)
_LEADING_AT_MENTION_RE = re.compile(
    r"^(?:@(?!ai(?![A-Za-z0-9./_-]))\S+[\s\u2005]+)+",
    re.IGNORECASE,
)
_AI_ASCII_CONT_RE = re.compile(r"^[A-Za-z0-9./_-]")
_AI_PROPER_NOUN_RE = re.compile(
    r"\b(?:Vertex|Open|Gemini|Claude|Grok|New)\s+AI\b",
    re.IGNORECASE,
)
_WECHAT_SYSTEM_ACCOUNTS = frozenset(
    {
        "weixin",
        "filehelper",
        "fmessage",
        "medianote",
        "newsapp",
        "notifymessage",
        "brandsessionholder",
        "brandservicesessionholder",
        "qqmail",
        "mphelper",
        "qmessage",
        "floatbottle",
        "shakeapp",
        "lbsapp",
        "tmessage",
        "weibo",
        "exmail_tool",
        "chatroom_session_box",
        "service_officialaccounts",
        "appbrandcustomerservicemsg",
        "weixin_pay",
    }
)
_WECHAT_EMOJI_ONLY_RE = re.compile(
    r"^(?:\[[^\]]{1,12}\]|[\U00010000-\U0010ffff\u2600-\u27bf\s.,!！?？~～])+$"
)
_WECHAT_SHORT_ACK_RE = re.compile(
    r"^(?:好的?|收到|明白|了解|知道了?|嗯+|哦+|噢+|行|可以|ok|okay|roger|copy|got it|thx|thanks|谢谢|感谢|辛苦了?|没问题|哈哈+|呵呵+|嘿嘿+|666|牛|赞|👍+|👌+|🙏+)[!！。.，,~～\s]*$",
    re.IGNORECASE,
)

_CONTACT_CACHE: Dict[str, Any] = {"ts": 0.0, "names": {}}
_GATE_ENV_CACHE: Dict[str, Any] = {"path": "", "mtime": 0.0, "env": {}}


def _load_contact_names_cached(ttl_secs: float = 300.0) -> Dict[str, str]:
    """懒加载本地已解密微信通讯录名称（失败静默降级，不影响单测和守护循环）。"""
    now = time.time()
    if _CONTACT_CACHE["names"] and (now - float(_CONTACT_CACHE["ts"])) < ttl_secs:
        return _CONTACT_CACHE["names"]
    try:
        from .contacts import get_contact_names
        from .context import AppContext

        ctx = AppContext(require_db=True)
        names = get_contact_names(ctx.cache, ctx.decrypted_dir) or {}
        if isinstance(names, dict) and names:
            _CONTACT_CACHE["names"] = names
            _CONTACT_CACHE["ts"] = now
            return names
    except Exception:
        pass
    return _CONTACT_CACHE["names"]


def _resolve_display_name(raw_id: str, raw_name: str, contact_names: Dict[str, str]) -> str:
    rid = str(raw_id or "").strip()
    rname = str(raw_name or "").strip()
    if rid == "filehelper":
        return "文件传输助手"
    if rname and rname != rid and not rname.startswith("wxid_") and not rname.endswith("@chatroom"):
        return rname
    mapped = contact_names.get(rid)
    if mapped:
        return str(mapped)
    return rname or rid


def _load_gate_env(env_file: str) -> Dict[str, str]:
    raw = str(env_file or os.environ.get("WECHAT_KIT_GATE_ENV_FILE") or (DEFAULT_STATE_DIR / ".gate.env")).strip()
    if not raw:
        return {}
    path = Path(raw).expanduser()
    if not path.is_file():
        return {}
    try:
        mtime = path.stat().st_mtime
        if _GATE_ENV_CACHE["path"] == str(path) and _GATE_ENV_CACHE["mtime"] == mtime:
            return _GATE_ENV_CACHE["env"]
        parsed: Dict[str, str] = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            parsed[k.strip()] = v.strip().strip('"').strip("'")
        _GATE_ENV_CACHE.update({"path": str(path), "mtime": mtime, "env": parsed})
        return parsed
    except Exception:
        return {}


_INBOUND_SUBSTANTIVE_RE = re.compile(
    r"(?:[?？]|帮|查|看下|看一下|问下|问一下|请问|麻烦|发我|发给|传我|文件|文档|报告|方案|ppt|excel|word|pdf|表格|"
    r"会议|开会|时间|几点|确认|审批|报价|合同|账号|密码|登录|报错|故障|异常|上线|发布|部署|项目|需求|排期|加班|"
    r"急|重要|通知|提醒|待办|地址|电话|联系|链接|视频|图片|语音)",
    re.IGNORECASE,
)
_INBOUND_MEDIA_TAGS = (
    "[图片]",
    "[语音]",
    "[视频]",
    "[文件",
    "[链接",
    "[引用 ",
    "[合并转发",
    "[小程序",
    "[视频号",
    "http://",
    "https://",
)


def _heuristic_gate_wechat_inbound(ev: Dict[str, Any]) -> Tuple[bool, str, str]:
    """当轻量 LLM 门控不可用（5xx/超时/缺 Key）时的智能兜底过滤：过滤简短寒暄闲聊，放行提问/工作/媒体消息。"""
    content = str(ev.get("content") or "").strip()
    mtypes = [str(t).lower() for t in (ev.get("message_types") or []) if str(t)]
    msg_type_num = int(ev.get("msg_type") or 0)
    if (
        msg_type_num in (3, 34, 43, 49)
        or any(t in ("image", "voice", "record", "video", "file", "link", "appmsg") for t in mtypes)
        or any(tag in content for tag in _INBOUND_MEDIA_TAGS)
    ):
        return True, "fallback_heuristic", "gate_fallback_media_or_structured"
    if _INBOUND_SUBSTANTIVE_RE.search(content):
        return True, "fallback_heuristic", "gate_fallback_substantive"
    if len(content) > 24:
        return True, "fallback_heuristic", "gate_fallback_long_text"
    return False, "fallback_heuristic", "gate_fallback_casual_filtered"


def _llm_gate_wechat_inbound(
    ev: Dict[str, Any],
    gate_cfg: Dict[str, Any],
) -> Tuple[bool, str, str]:
    """调用轻量模型（与飞书 decision_gate 同源）判断微信入站私聊是否需要总控关注；5xx/异常时启用智能降噪兜底。"""
    if not gate_cfg.get("enabled", True):
        return True, "rule", "inbound_gate_disabled"
    env_vals = _load_gate_env(str(gate_cfg.get("env_file") or ""))
    base_url = str(
        gate_cfg.get("base_url")
        or env_vals.get("GATE_BASE_URL")
        or env_vals.get("NEWAPI_BASE_URL")
        or env_vals.get("OPENAI_BASE_URL")
        or os.environ.get("WECHAT_KIT_GATE_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or ""
    ).rstrip("/")
    api_key = str(
        gate_cfg.get("api_key")
        or env_vals.get("GATE_API_KEY")
        or env_vals.get("NEWAPI_API_KEY")
        or env_vals.get("OPENAI_API_KEY")
        or os.environ.get("WECHAT_KIT_GATE_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    ).strip()
    model = str(
        gate_cfg.get("model")
        or env_vals.get("GATE_MODEL")
        or env_vals.get("NEWAPI_GATE_MODEL")
        or os.environ.get("WECHAT_KIT_GATE_MODEL")
        or "gpt-4o-mini"
    ).strip()
    timeout_secs = float(gate_cfg.get("timeout_secs") or 12.0)
    fail_open = bool(gate_cfg.get("fail_open", True))
    smart_fallback = bool(gate_cfg.get("smart_fallback", True))
    retry_delay = float(gate_cfg.get("retry_delay_secs", 0.6))

    def _fallback(reason_tag: str) -> Tuple[bool, str, str]:
        if smart_fallback:
            ok, layer, h_reason = _heuristic_gate_wechat_inbound(ev)
            return ok, layer, f"{h_reason}({reason_tag})"
        return fail_open, "fallback", reason_tag

    if not api_key or not base_url:
        return _fallback("missing_gate_config")

    chat_name = str(ev.get("chat_name") or ev.get("chat_id") or "")
    sender = str(ev.get("sender_nickname") or ev.get("user_id") or "")
    msg_type = str(ev.get("message_type") or "private")
    content = str(ev.get("content") or "").strip()[:500]
    prompt = (
        "你是微信消息门控过滤器。判断下面这条别人发给用户的微信消息是否值得进入AI总控提醒或协助处理。\n"
        "应当放行(notify=true)：提问、工作/项目需求、约时间/会议、请求帮忙、重要通知、语音/图片/文件/引用消息、需要回复或待办跟进。\n"
        "应当忽略(notify=false)：纯闲聊/问候/表情/群发广告/营销推广/转发鸡汤/无需回复的寒暄或日常报备（如到家了/在路上/我去）。\n"
        '仅输出严格JSON：{"notify": true或false, "reason": "10字以内原因"}\n'
        f"类型: {msg_type} | 会话: {chat_name} | 发送者: {sender}\n"
        f"内容: {content}"
    )
    body = json.dumps(
        {
            "model": model,
            "temperature": 0,
            "max_tokens": 80,
            "messages": [{"role": "user", "content": prompt}],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    last_exc: Optional[Exception] = None
    for attempt in range(2):
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_secs) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            text = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")).strip()
            m = re.search(r"\{.*\}", text, re.DOTALL)
            if m:
                parsed = json.loads(m.group(0))
                notify = bool(parsed.get("notify", fail_open))
                reason = str(parsed.get("reason") or "llm_gate")
                return notify, "llm", reason
            return _fallback("llm_unparsed")
        except Exception as exc:
            last_exc = exc
            if attempt == 0 and retry_delay > 0:
                time.sleep(retry_delay)

    ok, layer, reason = _fallback(f"gate_error:{type(last_exc).__name__}")
    _log(f"WARN wechat inbound gate failed ({last_exc}); fallback={layer}:{ok} ({reason})")
    return ok, layer, reason


def _strip_matching_prefix(text: str, prefixes: List[str]) -> Optional[Tuple[str, str]]:
    stripped = (text or "").strip()
    if not stripped:
        return None
    # 支持群里先 @某人 再召唤 AI（如 "@张三 ai 帮我回一下" / "@张三 发个 AI ..."），与飞书一致
    candidate = _LEADING_AT_MENTION_RE.sub("", stripped).strip()
    if not candidate:
        candidate = stripped
    lowered = candidate.lower()
    for raw_prefix in prefixes:
        prefix = str(raw_prefix or "").strip()
        if not prefix:
            continue
        pl = prefix.lower()
        rest: Optional[str] = None
        matched_pfx = prefix
        if lowered.startswith(pl):
            rest = candidate[len(prefix) :]
        elif " " in pl:
            # 支持中文与英文之间可选空白，例如配置了 "发个 ai" 时也匹配 "发个AI..."
            compact_pat = r"\s*".join(re.escape(part) for part in pl.split())
            m = re.match(rf"^(?:{compact_pat})", candidate, re.IGNORECASE)
            if m:
                matched_pfx = candidate[: m.end()]
                rest = candidate[m.end() :]
        if rest is None:
            continue
        # 若前缀本身以 ASCII 字母/数字结尾，禁止紧跟 ASCII 字母/数字及路径/标识符字符（避免 `#air`/`ai.com`/`ai-bot` 误命中）；
        # 对齐飞书：允许紧跟中文（如 `ai帮我查下`、`ai的xxx`、`ai 帮我查下`、`发个AI帮我...`）
        if matched_pfx[-1].isascii() and matched_pfx[-1].isalnum() and rest:
            if _AI_ASCII_CONT_RE.match(rest):
                continue
        if pl == "ai":
            check_text = _AI_PROPER_NOUN_RE.sub(" ", stripped).strip()
            if _CASUAL_AI_PREFIX_RE.match(check_text):
                continue
        cleaned = rest.lstrip(" \t\r\n:：,，。!！?？")
        return matched_pfx, cleaned
    return None


def _chat_matches(ev: Dict[str, Any], allowed: List[str]) -> bool:
    if not allowed:
        return False
    allowed_set = {str(x).strip() for x in allowed if str(x).strip()}
    if "*" in allowed_set:
        return True
    chat_id = str(ev.get("chat_id") or "").strip()
    chat_name = str(ev.get("chat_name") or "").strip()
    return (chat_id in allowed_set) or (bool(chat_name) and chat_name in allowed_set)


def _sender_matches(ev: Dict[str, Any], senders: List[str]) -> bool:
    if not senders:
        return True
    sender_set = {str(x).strip() for x in senders if str(x).strip()}
    if "*" in sender_set:
        return True
    uid = str(ev.get("user_id") or "").strip()
    nick = str(ev.get("sender_nickname") or "").strip()
    return (uid in sender_set) or (bool(nick) and nick in sender_set)


def _render_prompt_template(template: str, ev: Dict[str, Any], prompt: str) -> str:
    if not template:
        return prompt or str(ev.get("content") or "")
    replacements = {
        "content": str(ev.get("content") or ""),
        "prompt": prompt,
        "chat_id": str(ev.get("chat_id") or ""),
        "chat_name": str(ev.get("chat_name") or ev.get("chat_id") or ""),
        "sender": str(ev.get("sender_nickname") or ev.get("user_id") or ""),
        "user_id": str(ev.get("user_id") or ""),
        "time": str(ev.get("local_time") or ev.get("event_time") or ""),
    }
    rendered = template
    for key, val in replacements.items():
        rendered = rendered.replace("{" + key + "}", val)
    return rendered


def _is_system_wechat_chat(chat_id: str) -> bool:
    cid = str(chat_id or "").strip().lower()
    if not cid:
        return True
    if cid.startswith("gh_"):
        return True
    return cid in _WECHAT_SYSTEM_ACCOUNTS


def _is_owner_mentioned_in_group(ev: Dict[str, Any], owner_wxid: str, mention_names: List[str]) -> bool:
    mentions = ev.get("mentions") or []
    owner_lower = str(owner_wxid or "").strip().lower()
    name_lowers = [str(n or "").strip().lower() for n in mention_names if str(n or "").strip()]
    for m in mentions:
        if isinstance(m, dict):
            vals = [
                str(m.get("wxid") or "").strip().lower(),
                str(m.get("user_id") or "").strip().lower(),
                str(m.get("qq") or "").strip().lower(),
                str(m.get("name") or "").strip().lower(),
                str(m.get("nickname") or "").strip().lower(),
            ]
            if owner_lower and owner_lower in vals:
                return True
            if any(nl in vals for nl in name_lowers):
                return True
        else:
            sv = str(m or "").strip().lower()
            if owner_lower and sv == owner_lower:
                return True
            if sv in name_lowers:
                return True
    content = str(ev.get("content") or "")
    content_lower = content.lower()
    for nl in name_lowers:
        if f"@{nl}" in content_lower:
            return True
    return False


def match_inbox_event(
    ev: Dict[str, Any],
    cfg: Dict[str, Any],
    ai_sent_entries: Optional[List[Dict[str, Any]]] = None,
    *,
    inbound_gate_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Tuple[bool, str, str]]] = None,
) -> Optional[Dict[str, Any]]:
    """判断单条 inbox_events 记录是否命中触发规则，返回待入队载荷或 None。"""
    if not cfg.get("enabled", True):
        return None

    content = str(ev.get("content") or "").strip()
    if not content:
        return None

    # 1. 历史回放保护（避免在 Mac 微信上滑聊天记录时重新触发旧消息）
    max_age = float(cfg.get("max_message_age_secs") or 0)
    if max_age > 0:
        obs_ts = _parse_iso_ts(str(ev.get("observed_at") or ""))
        ev_ts = _parse_iso_ts(str(ev.get("event_time") or ""))
        if obs_ts is not None and ev_ts is not None:
            age = obs_ts - ev_ts
            if age > max_age or age < -300:
                return None

    # 2. 防自循环：跳过 AI 回复前缀或近期 wx send 指纹
    ai_prefixes = [str(p) for p in (cfg.get("ai_reply_prefixes") or []) if str(p)]
    for pfx in ai_prefixes:
        if content.startswith(pfx):
            return None

    msg_id = str(ev.get("message_id") or "")
    chat_id = str(ev.get("chat_id") or "")
    fp = content_fingerprint(content)
    for sent in ai_sent_entries or []:
        sent_mid = str(sent.get("message_id") or "")
        if msg_id and sent_mid and msg_id == sent_mid:
            return None
        if str(sent.get("chat_id") or "") == chat_id and str(sent.get("fingerprint") or "") == fp:
            return None

    is_self = bool(ev.get("is_self"))
    allowed_chats = [str(c) for c in (cfg.get("allowed_chats") or []) if str(c).strip()]

    # 3. 优先评估自定义规则（支持“在某群/收到某关键词 -> 自定义提示词 -> 唤醒指定泳道”）
    for rule in cfg.get("rules") or []:
        if not isinstance(rule, dict) or not rule.get("enabled", True):
            continue
        rule_chats = [str(c) for c in (rule.get("chats") or []) if str(c).strip()]
        if "chats" in rule and not rule_chats and bool(rule.get("strict_chats", False)):
            continue
        target_chats = rule_chats if rule_chats else allowed_chats
        if not _chat_matches(ev, target_chats):
            continue
        if bool(rule.get("require_self", True)):
            if not is_self:
                continue
        elif bool(rule.get("ignore_self", False)) and is_self:
            allow_self_chats = [str(c) for c in (rule.get("allow_self_chats") or []) if str(c).strip()]
            if not _chat_matches(ev, allow_self_chats):
                continue
        if not _sender_matches(ev, [str(s) for s in (rule.get("senders") or [])]):
            continue

        rule_prefixes = [str(p) for p in (rule.get("prefixes") or []) if str(p).strip()]
        rule_exclude_prefixes = [str(p) for p in (rule.get("exclude_prefixes") or []) if str(p).strip()]
        if rule_exclude_prefixes and _strip_matching_prefix(content, rule_exclude_prefixes) is not None:
            continue
        rule_keywords = [str(k) for k in (rule.get("keywords") or []) if str(k).strip()]
        rule_regex = str(rule.get("regex") or "").strip()

        matched = False
        extracted = content
        matched_prefix = ""

        if rule_prefixes:
            res = _strip_matching_prefix(content, rule_prefixes)
            if res is not None:
                matched_prefix, extracted = res
                matched = True
        if not matched and rule_keywords:
            cl = content.lower()
            if any(k.lower() in cl for k in rule_keywords):
                matched = True
        if not matched and rule_regex:
            try:
                if re.search(rule_regex, content, re.IGNORECASE):
                    matched = True
            except re.error:
                matched = False
        if not rule_prefixes and not rule_keywords and not rule_regex:
            matched = True

        if not matched:
            continue

        lane = str(rule.get("lane") or "default").strip() or "default"
        template = str(rule.get("prompt_template") or "").strip()
        instruction = _render_prompt_template(template, ev, extracted)
        return _build_queue_item(
            ev,
            lane=lane,
            matched_by="custom_rule",
            rule_name=str(rule.get("name") or "unnamed_rule"),
            matched_prefix=matched_prefix,
            prompt=extracted,
            instruction=instruction,
            auto_reply_allowed=bool(rule.get("auto_reply_allowed", True)),
            gate_layer="rule",
            gate_reason=f"custom_rule:{rule.get('name') or 'unnamed_rule'}",
        )

    # 4. 内置默认：本人「发个 AI / #ai / @ai / /ai / ai:」召唤（支持 allowed_chats 含 "*"）
    if is_self or not bool(cfg.get("require_self", True)):
        if _chat_matches(ev, allowed_chats):
            prefixes = [str(p) for p in (cfg.get("prefixes") or DEFAULT_CONFIG["prefixes"])]
            res = _strip_matching_prefix(content, prefixes)
            if res is not None:
                matched_prefix, extracted = res
                prompt = extracted if extracted else "请回复当前状态与可用指令示例"
                return _build_queue_item(
                    ev,
                    lane="default",
                    matched_by="owner_ai_summon",
                    rule_name="owner_ai_summon",
                    matched_prefix=matched_prefix,
                    prompt=prompt,
                    instruction=prompt,
                    auto_reply_allowed=True,
                    gate_layer="rule",
                    gate_reason=f"用户在微信主动召唤AI({matched_prefix})",
                )

    # 5. 对齐飞书：被动监听他人发来的微信私聊 & 群聊 @我（经噪音过滤与轻量门控）
    inbound_cfg = cfg.get("inbound_listen")
    if not is_self and isinstance(inbound_cfg, dict) and inbound_cfg.get("enabled", False):
        if _is_system_wechat_chat(chat_id):
            return None
        ignore_chats = [str(c) for c in (inbound_cfg.get("ignore_chats") or []) if str(c).strip()]
        if ignore_chats and _chat_matches(ev, ignore_chats):
            return None

        # 0ms 过滤纯表情/纯致谢/系统提示
        if _WECHAT_EMOJI_ONLY_RE.match(content) or _WECHAT_SHORT_ACK_RE.match(content):
            return None

        is_group = str(ev.get("message_type") or "").lower() == "group" or chat_id.endswith("@chatroom")
        always_watch = [str(c) for c in (inbound_cfg.get("always_watch_chats") or []) if str(c).strip()]
        in_always_watch = bool(always_watch and _chat_matches(ev, always_watch))
        auto_reply_chats = [str(c) for c in (inbound_cfg.get("auto_reply_chats") or []) if str(c).strip()]
        auto_reply_allowed = bool(auto_reply_chats and _chat_matches(ev, auto_reply_chats))
        if not inbound_cfg.get("notify_non_whitelist", True) and not auto_reply_allowed and not in_always_watch:
            return None
        lane = str(inbound_cfg.get("lane") or "default").strip() or "default"

        if is_group:
            if not inbound_cfg.get("listen_group_mentions", True) and not in_always_watch:
                return None
            owner_wxid = str(inbound_cfg.get("owner_wxid") or "").strip()
            mention_names = [str(n) for n in (inbound_cfg.get("mention_names") or []) if str(n).strip()]
            mentioned = _is_owner_mentioned_in_group(ev, owner_wxid, mention_names)
            if not mentioned and not in_always_watch:
                return None
            return _build_queue_item(
                ev,
                lane=lane,
                matched_by="wechat_inbound_group_mention" if mentioned else "wechat_inbound_group_watch",
                rule_name="inbound_listen",
                matched_prefix="",
                prompt=content,
                instruction=content,
                auto_reply_allowed=auto_reply_allowed,
                gate_layer="rule",
                gate_reason="微信群内@本人" if mentioned else "微信白名单关注群消息",
            )

        # 私聊入站
        if not inbound_cfg.get("listen_private", True) and not in_always_watch:
            return None
        gate_cfg = inbound_cfg.get("decision_gate") or {}
        gate_runner = inbound_gate_fn if inbound_gate_fn is not None else _llm_gate_wechat_inbound
        if not in_always_watch and isinstance(gate_cfg, dict) and gate_cfg.get("enabled", True):
            should_notify, gate_layer, gate_reason = gate_runner(ev, gate_cfg)
            if not should_notify:
                return None
        else:
            gate_layer = "rule"
            gate_reason = "微信私聊入站消息"
        return _build_queue_item(
            ev,
            lane=lane,
            matched_by="wechat_inbound_private",
            rule_name="inbound_listen",
            matched_prefix="",
            prompt=content,
            instruction=content,
            auto_reply_allowed=auto_reply_allowed,
            gate_layer=gate_layer,
            gate_reason=gate_reason,
        )

    return None


def _build_queue_item(
    ev: Dict[str, Any],
    *,
    lane: str,
    matched_by: str,
    rule_name: str,
    matched_prefix: str,
    prompt: str,
    instruction: str,
    auto_reply_allowed: bool = True,
    gate_layer: str = "rule",
    gate_reason: str = "",
) -> Dict[str, Any]:
    return {
        "id": int(ev["id"]),
        "lane": lane,
        "matched_by": matched_by,
        "rule_name": rule_name,
        "matched_prefix": matched_prefix,
        "chat_id": str(ev.get("chat_id") or ""),
        "chat_name": str(ev.get("chat_name") or ""),
        "message_type": str(ev.get("message_type") or "private"),
        "user_id": str(ev.get("user_id") or ""),
        "sender_nickname": str(ev.get("sender_nickname") or ""),
        "is_self": bool(ev.get("is_self")),
        "message_id": str(ev.get("message_id") or ""),
        "event_time": str(ev.get("event_time") or ""),
        "local_time": str(ev.get("local_time") or ""),
        "observed_at": str(ev.get("observed_at") or ""),
        "content": str(ev.get("content") or ""),
        "message_types": list(ev.get("message_types") or []),
        "prompt": prompt,
        "instruction": instruction,
        "auto_reply_allowed": bool(auto_reply_allowed),
        "gate_layer": str(gate_layer or "rule"),
        "gate_reason": str(gate_reason or rule_name),
        "queued_at": datetime.now().isoformat(timespec="seconds"),
    }


def lane_paths(state_dir: Path, lane: str = "default", cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    lane_clean = (lane or "default").strip() or "default"
    lane_cfg = ((cfg or {}).get("lanes") or {}).get(lane_clean) or {}
    if lane_clean == "default":
        queue_file = Path(lane_cfg.get("queue_file") or (state_dir / "inbox-queue.jsonl"))
        processed_file = Path(lane_cfg.get("processed_cursor_file") or (state_dir / "processed_cursor.json"))
        webhook_file = Path(lane_cfg.get("webhook_config_file") or (state_dir / "webhook.json"))
    else:
        queue_file = Path(lane_cfg.get("queue_file") or (state_dir / f"{lane_clean}-queue.jsonl"))
        processed_file = Path(lane_cfg.get("processed_cursor_file") or (state_dir / f"{lane_clean}-processed.json"))
        webhook_file = Path(lane_cfg.get("webhook_config_file") or (state_dir / f"webhook-{lane_clean}.json"))

    default_kind = str((cfg or {}).get("webhook_kind") or "wechat_inbox_events")
    return {
        "name": lane_clean,
        "queue_file": queue_file.expanduser(),
        "processed_cursor_file": processed_file.expanduser(),
        "webhook_config_file": webhook_file.expanduser(),
        "webhook_kind": str(lane_cfg.get("webhook_kind") or default_kind),
        "fallback_cooldown_secs": float(
            lane_cfg.get("fallback_cooldown_secs")
            or (cfg or {}).get("fallback_cooldown_secs")
            or 120.0
        ),
        "debounce_secs": max(0.0, float(lane_cfg.get("debounce_secs") or 0.0)),
    }


def read_processed_cursor(path: Path) -> int:
    data = load_json(path)
    if not data:
        return 0
    for key in ("last_processed_id", "last_id"):
        val = data.get(key)
        if isinstance(val, int):
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    return 0


def ack_processed_cursor(state_dir: Path, processed_id: int, *, lane: str = "default", cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    lp = lane_paths(state_dir, lane, cfg)
    path: Path = lp["processed_cursor_file"]
    current = read_processed_cursor(path)
    new_val = max(current, int(processed_id))
    payload = {
        "last_processed_id": new_val,
        "lane": lp["name"],
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_json_atomic(path, payload)
    return payload


def read_pending_items(state_dir: Path, *, lane: str = "default", cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    lp = lane_paths(state_dir, lane, cfg)
    processed_id = read_processed_cursor(lp["processed_cursor_file"])
    queue_file: Path = lp["queue_file"]
    items: List[Dict[str, Any]] = []
    if queue_file.is_file():
        for line in queue_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if int(entry.get("id") or 0) > processed_id:
                items.append(entry)
    max_id = max((int(x.get("id") or 0) for x in items), default=processed_id)
    return {
        "lane": lp["name"],
        "processed_id": processed_id,
        "max_pending_id": max_id,
        "count": len(items),
        "items": items,
    }


def sign_webhook_payload(secret: str, payload: Dict[str, Any]) -> Tuple[bytes, str]:
    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return body_bytes, digest


def post_webhook(
    webhook_cfg: Dict[str, Any],
    payload: Dict[str, Any],
    *,
    timeout: float = 20.0,
) -> Tuple[bool, int, str]:
    url = str(webhook_cfg.get("webhook_url") or "").strip()
    secret = str(webhook_cfg.get("secret") or "").strip()
    sig_header = str(webhook_cfg.get("signature_header") or "x-wechat-inbox-sig").strip()
    sig_prefix = str(webhook_cfg.get("signature_prefix") or "sha256=")
    if not url or not secret:
        return False, 0, "missing webhook_url or secret"

    body_bytes, digest = sign_webhook_payload(secret, payload)
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={
            "Content-Type": "application/json",
            sig_header: f"{sig_prefix}{digest}",
            "User-Agent": "wechat-inbox-daemon/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            body = resp.read().decode("utf-8", errors="replace")[:300]
            return (200 <= status < 300), status, body
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return False, int(exc.code), err_body
    except Exception as exc:
        return False, 0, str(exc)


def flush_lane_wakeups(
    state_dir: Path,
    cfg: Dict[str, Any],
    push_state: Dict[str, Dict[str, Any]],
    push_state_path: Path,
    now: float,
    *,
    poster: Callable[[Dict[str, Any], Dict[str, Any]], Tuple[bool, int, str]] = post_webhook,
) -> List[Dict[str, Any]]:
    """3-游标零竞态唤醒调度（与 feishu_inbox_daemon 完全同构）。"""
    dirty = False
    actions: List[Dict[str, Any]] = []
    for lane_name, st in list(push_state.items()):
        if not isinstance(st, dict):
            continue
        latest_queued_id = int(st.get("latest_queued_id") or 0)
        if latest_queued_id <= 0:
            continue

        lp = lane_paths(state_dir, lane_name, cfg)
        processed_id = read_processed_cursor(lp["processed_cursor_file"])
        if latest_queued_id <= processed_id:
            if int(st.get("last_pushed_id") or 0) < processed_id:
                st["last_pushed_id"] = processed_id
                dirty = True
            continue

        last_pushed_id = int(st.get("last_pushed_id") or 0)
        last_push_ts = float(st.get("last_push_ts") or 0.0)
        next_retry_ts = float(st.get("next_retry_ts") or 0.0)
        cooldown = float(lp["fallback_cooldown_secs"])

        if now < next_retry_ts:
            continue

        debounce_secs = float(lp.get("debounce_secs") or 0.0)
        last_queued_ts = float(st.get("last_queued_ts") or 0.0)
        if debounce_secs > 0 and last_queued_ts > 0 and (now - last_queued_ts) < debounce_secs:
            actions.append({"lane": lane_name, "action": "debouncing", "queued_id": latest_queued_id})
            continue

        ready_for_next = processed_id >= last_pushed_id
        cooldown_expired = (now - last_push_ts) >= cooldown
        if not ready_for_next and not cooldown_expired:
            last_coalesced = int(st.get("last_coalesced_logged_id") or 0)
            if latest_queued_id > last_coalesced:
                _log(
                    f"WAKE_COALESCED lane={lane_name} queued={latest_queued_id} "
                    f"(in_flight pushed={last_pushed_id} processed={processed_id})"
                )
                st["last_coalesced_logged_id"] = latest_queued_id
                dirty = True
            actions.append({"lane": lane_name, "action": "coalesced", "queued_id": latest_queued_id})
            continue

        webhook_cfg = load_json(lp["webhook_config_file"])
        if not webhook_cfg:
            _log(f"WARN webhook config missing for lane={lane_name} at {lp['webhook_config_file']}")
            st["next_retry_ts"] = now + 15.0
            dirty = True
            actions.append({"lane": lane_name, "action": "missing_webhook"})
            continue

        reason = "ready" if ready_for_next else "cooldown_fallback"
        wakeup_payload = {
            "kind": str(webhook_cfg.get("webhook_kind") or lp["webhook_kind"]),
            "lane": lane_name,
            "event_id": f"{lane_name}-w{processed_id + 1}-{latest_queued_id}",
            "daemon_ts": datetime.now().isoformat(timespec="seconds"),
            "processed_id": processed_id,
            "latest_queued_id": latest_queued_id,
            "reason": reason,
        }
        ok, status, resp_text = poster(webhook_cfg, wakeup_payload)
        if ok:
            st["last_pushed_id"] = max(last_pushed_id, latest_queued_id)
            st["last_push_ts"] = now
            st["fail_count"] = 0
            st["next_retry_ts"] = 0.0
            st["last_coalesced_logged_id"] = latest_queued_id
            dirty = True
            _log(
                f"WAKE_DELIVERED lane={lane_name} reason={reason} "
                f"range={processed_id + 1}..{latest_queued_id} status={status} resp={resp_text}"
            )
            actions.append({"lane": lane_name, "action": "delivered", "status": status, "latest_queued_id": latest_queued_id})
        else:
            fails = int(st.get("fail_count") or 0) + 1
            backoff = min(30.0, 2.0 * (2 ** min(fails - 1, 4)))
            st["fail_count"] = fails
            st["next_retry_ts"] = now + backoff
            dirty = True
            _log(
                f"WARN WAKE_FAILED lane={lane_name} attempt={fails} status={status} "
                f"err={resp_text!r}; retry in {backoff:.0f}s"
            )
            actions.append({"lane": lane_name, "action": "failed", "status": status, "error": resp_text})

    if dirty:
        save_json_atomic(push_state_path, push_state)
    return actions


def _open_ro_inbox_db(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


def init_scan_cursor(cursor_path: Path, db_path: Path) -> int:
    data = load_json(cursor_path)
    if data and isinstance(data.get("last_id"), int):
        return int(data["last_id"])
    last_id = 0
    if db_path.is_file():
        con = _open_ro_inbox_db(db_path)
        try:
            row = con.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM inbox_events").fetchone()
            last_id = int(row["max_id"]) if row else 0
        except sqlite3.OperationalError:
            last_id = 0
        finally:
            con.close()
    save_json_atomic(
        cursor_path,
        {"last_id": last_id, "updated_at": datetime.now().isoformat(timespec="seconds")},
    )
    _log(f"Initialized scan cursor from inbox.db MAX(id)={last_id}")
    return last_id


def fetch_new_inbox_events(db_path: Path, after_id: int, *, limit: int = 200) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    con = _open_ro_inbox_db(db_path)
    try:
        rows = con.execute(
            """
            SELECT id, observed_at, event_time, local_time, message_id, message_type,
                   msg_type, chat_id, chat_name, from_wxid, to_wxid, user_id,
                   sender_nickname, is_self, mentions_json, content, message_types_json
            FROM inbox_events
            WHERE id > ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (int(after_id), int(limit)),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()

    events: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["is_self"] = bool(item.get("is_self"))
        try:
            item["mentions"] = json.loads(item.pop("mentions_json", "[]") or "[]")
        except json.JSONDecodeError:
            item["mentions"] = []
        try:
            item["message_types"] = json.loads(item.pop("message_types_json", "[]") or "[]")
        except json.JSONDecodeError:
            item["message_types"] = []
        events.append(item)
    return events


DEFAULT_PROACTIVE_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "timezone": "Asia/Shanghai",
    "morning_window": "08:15-09:15",
    "goodnight_window": "22:45-23:45",
    "random_window": "11:30-20:30",
    "random_count": 1,
    "min_idle_mins": 120,
}


def _parse_hhmm_window(spec: str) -> Optional[Tuple[int, int]]:
    raw = str(spec or "").strip()
    if "-" not in raw:
        return None
    left, right = raw.split("-", 1)
    try:
        lh, lm = [int(x) for x in left.strip().split(":", 1)]
        rh, rm = [int(x) for x in right.strip().split(":", 1)]
    except ValueError:
        return None
    start_m = lh * 60 + lm
    end_m = rh * 60 + rm
    if not (0 <= start_m <= end_m < 24 * 60):
        return None
    return start_m, end_m


def _fmt_hhmm(minute_of_day: int) -> str:
    h, m = divmod(int(minute_of_day), 60)
    return f"{h:02d}:{m:02d}"


def build_daily_proactive_plan(
    proactive_cfg: Dict[str, Any],
    date_str: str,
    *,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    """为指定自然日生成随机化主动问候时间表（早安 / 晚安 / 白天随机问候）。"""
    r = rng if rng is not None else random.Random()
    slots: List[Dict[str, Any]] = []

    m_win = _parse_hhmm_window(str(proactive_cfg.get("morning_window") or ""))
    if m_win:
        m_min = r.randint(m_win[0], m_win[1])
        slots.append({"slot_id": "morning", "kind": "morning", "minute": m_min, "time": _fmt_hhmm(m_min)})

    g_win = _parse_hhmm_window(str(proactive_cfg.get("goodnight_window") or ""))
    if g_win:
        g_min = r.randint(g_win[0], g_win[1])
        slots.append({"slot_id": "goodnight", "kind": "goodnight", "minute": g_min, "time": _fmt_hhmm(g_min)})

    r_win = _parse_hhmm_window(str(proactive_cfg.get("random_window") or ""))
    r_cnt = max(0, min(4, int(proactive_cfg.get("random_count") or 0)))
    if r_win and r_cnt > 0:
        span = max(1, r_win[1] - r_win[0])
        seg = span / r_cnt
        for idx in range(r_cnt):
            seg_lo = int(r_win[0] + idx * seg)
            seg_hi = int(min(r_win[1], r_win[0] + (idx + 1) * seg))
            if seg_hi < seg_lo:
                seg_hi = seg_lo
            pick = r.randint(seg_lo, seg_hi)
            slots.append(
                {
                    "slot_id": f"random_{idx + 1}",
                    "kind": "random_checkin",
                    "minute": pick,
                    "time": _fmt_hhmm(pick),
                }
            )

    slots.sort(key=lambda s: int(s["minute"]))
    return {"date": date_str, "slots": slots, "fired_slots": []}


def _chat_last_activity_ts(db_path: Path, chat_id: str) -> Optional[float]:
    if not db_path.is_file() or not chat_id:
        return None
    con = _open_ro_inbox_db(db_path)
    try:
        row = con.execute(
            "SELECT observed_at FROM inbox_events WHERE chat_id = ? ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        if row and row["observed_at"]:
            return _parse_iso_ts(str(row["observed_at"]))
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()
    return None


def make_proactive_queue_item(
    *,
    item_id: int,
    lane: str,
    chat_id: str,
    slot_kind: str,
    slot_id: str,
    local_time_str: str,
) -> Dict[str, Any]:
    hints = {
        "morning": "主动早安问候（结合时间自然发一句早安，别机械、别重复）",
        "goodnight": "主动晚安问候（结合时间自然发一句晚安/催早点睡，别说教）",
        "random_checkin": "白天随机主动问候（自然问一句在干嘛或随口搭句话，轻松简短）",
    }
    hint = hints.get(slot_kind, "主动发起自然简短问候")
    now_iso = datetime.now().isoformat(timespec="seconds")
    return {
        "id": int(item_id),
        "lane": lane,
        "matched_by": "proactive",
        "rule_name": f"proactive:{slot_kind}",
        "slot_id": slot_id,
        "slot_kind": slot_kind,
        "matched_prefix": "",
        "chat_id": chat_id,
        "chat_name": "文件传输助手" if chat_id == "filehelper" else chat_id,
        "message_type": "group" if chat_id.endswith("@chatroom") else "private",
        "user_id": "proactive_scheduler",
        "sender_nickname": "scheduler",
        "is_self": False,
        "message_id": f"proactive-{slot_id}-{item_id}",
        "event_time": now_iso,
        "local_time": local_time_str,
        "observed_at": now_iso,
        "content": f"[主动问候:{slot_kind}]",
        "prompt": hint,
        "instruction": hint,
        "queued_at": now_iso,
    }


def evaluate_proactive_slots(
    *,
    state_dir: Path,
    db_path: Path,
    cfg: Dict[str, Any],
    push_state: Dict[str, Dict[str, Any]],
    now_ts: float,
    rng: Optional[random.Random] = None,
) -> int:
    """检查 companion 泳道的主动问候计划（早安/晚安/随机问候），到点且满足冷却条件时入队唤醒。"""
    lane_cfg = ((cfg.get("lanes") or {}).get("companion")) or {}
    raw_proactive = lane_cfg.get("proactive")
    if not isinstance(raw_proactive, dict) or not raw_proactive.get("enabled", False):
        return 0

    # 必须 companion_chat 规则处于开启状态且有白名单会话
    rules = [r for r in (cfg.get("rules") or []) if isinstance(r, dict)]
    comp_rule = next((r for r in rules if r.get("name") == "companion_chat"), None)
    if not comp_rule or not comp_rule.get("enabled", False):
        return 0
    chats = [str(c).strip() for c in (comp_rule.get("chats") or []) if str(c).strip()]
    if not chats:
        return 0

    proactive_cfg = dict(DEFAULT_PROACTIVE_CONFIG)
    proactive_cfg.update(raw_proactive)
    tz_name = str(proactive_cfg.get("timezone") or "Asia/Shanghai")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    local_dt = datetime.fromtimestamp(now_ts, tz=tz)
    date_str = local_dt.strftime("%Y-%m-%d")
    now_min = local_dt.hour * 60 + local_dt.minute
    local_time_str = local_dt.strftime("%H:%M:%S")

    proactive_state_path = state_dir / "companion-proactive-state.json"
    pstate = load_json(proactive_state_path)
    if not pstate or pstate.get("date") != date_str:
        pstate = build_daily_proactive_plan(proactive_cfg, date_str, rng=rng)
        # 冷启动当天已经过去超过 20 分钟的槽位自动标记跳过，避免重启补发旧早安
        for sl in pstate["slots"]:
            if int(sl["minute"]) < now_min - 20:
                pstate["fired_slots"].append(sl["slot_id"])
        save_json_atomic(proactive_state_path, pstate)

    fired = set(pstate.get("fired_slots") or [])
    min_idle_secs = max(0.0, float(proactive_cfg.get("min_idle_mins") or 0.0) * 60.0)
    lp = lane_paths(state_dir, "companion", cfg)
    st = push_state.setdefault("companion", {})
    queued_now = 0
    state_changed = False

    for sl in pstate.get("slots") or []:
        slot_id = str(sl.get("slot_id") or "")
        slot_kind = str(sl.get("kind") or "random_checkin")
        target_min = int(sl.get("minute") or 0)
        if not slot_id or slot_id in fired:
            continue
        if now_min < target_min:
            continue
        # 超过目标时间 60 分钟仍未发出则放弃该槽位，避免睡醒补发晚安
        if now_min > target_min + 60:
            fired.add(slot_id)
            state_changed = True
            continue

        for chat_id in chats:
            # random_checkin 遵守冷场冷却（刚聊过天不打扰）；早安/晚安不受短冷却限制
            if slot_kind == "random_checkin" and min_idle_secs > 0:
                last_act = _chat_last_activity_ts(db_path, chat_id)
                if last_act is not None and (now_ts - last_act) < min_idle_secs:
                    _log(
                        f"PROACTIVE_SKIP slot={slot_id} chat={chat_id} "
                        f"(active {int(now_ts - last_act)}s ago < {int(min_idle_secs)}s)"
                    )
                    continue

            next_id = max(
                int(st.get("latest_queued_id") or 0),
                read_processed_cursor(lp["processed_cursor_file"]),
            ) + 1
            item = make_proactive_queue_item(
                item_id=next_id,
                lane="companion",
                chat_id=chat_id,
                slot_kind=slot_kind,
                slot_id=slot_id,
                local_time_str=local_time_str,
            )
            append_jsonl_bounded(lp["queue_file"], item)
            st["latest_queued_id"] = next_id
            # 主动问候无需等待防抖，直接允许立刻触发
            st["last_queued_ts"] = 0.0
            queued_now += 1
            _log(f"PROACTIVE_QUEUED id={next_id} slot={slot_id}({slot_kind}) chat={chat_id} at={local_time_str}")

        fired.add(slot_id)
        state_changed = True

    if state_changed:
        pstate["fired_slots"] = sorted(fired)
        save_json_atomic(proactive_state_path, pstate)
    return queued_now


_OWNER_CONTROL_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("allow_auto_reply", re.compile(r"^(?:加白名单|加入白名单|添加白名单|开启自动回复|白名单加|白名单添加)(?:[\s:：]+(.+))?$")),
    ("remove_auto_reply", re.compile(r"^(?:移出白名单|移除白名单|取消白名单|删除白名单|关闭自动回复|白名单移除|白名单删除)(?:[\s:：]+(.+))?$")),
    ("mute_chat", re.compile(r"^(?:静音|开启静音|免打扰|屏蔽监听|忽略会话|屏蔽)(?:[\s:：]+(.+))?$")),
    ("unmute_chat", re.compile(r"^(?:取消静音|解除静音|关闭静音|取消免打扰|取消屏蔽|恢复该会话)(?:[\s:：]+(.+))?$")),
    ("disable_notify", re.compile(r"^(?:关闭提醒|停止提醒|关闭微信提醒|关闭飞书提醒|不用提醒)$")),
    ("enable_notify", re.compile(r"^(?:开启提醒|打开提醒|恢复提醒|开启微信提醒|开启飞书提醒)$")),
    ("pause_listen", re.compile(r"^(?:暂停监听|关闭监听|停止监听|暂停微信监听)$")),
    ("resume_listen", re.compile(r"^(?:恢复监听|开启监听|打开监听|启动监听|恢复微信监听)$")),
    ("listen_status", re.compile(r"^(?:监听状态|白名单列表|查看白名单|查看监听状态|静音列表|免打扰列表)$")),
]


def parse_owner_control_command(text: str, prefixes: List[str]) -> Optional[Tuple[str, str]]:
    """解析本人在微信内发出的快捷控制指令（如 `ai 加白名单 群名`、`ai 静音 某人`、`ai 暂停监听`、`ai 监听状态`）。"""
    res = _strip_matching_prefix(text, prefixes)
    if res is None:
        return None
    _, rest = res
    cleaned = rest.strip().rstrip("。.!！?？")
    if not cleaned:
        return None
    for action, pat in _OWNER_CONTROL_PATTERNS:
        m = pat.match(cleaned)
        if m:
            arg = (m.group(1) or "").strip() if m.lastindex else ""
            return action, arg
    return None


def _resolve_control_target(
    arg: str,
    ev: Dict[str, Any],
    contact_names: Dict[str, str],
) -> Tuple[str, str]:
    """将控制指令中的目标名解析为 (chat_id, display_name)；缺省时指向当前会话。"""
    raw = str(arg or "").strip()
    if not raw or raw in ("本群", "当前群", "这里", "当前会话", "这个群"):
        cid = str(ev.get("chat_id") or "").strip()
        cname = str(ev.get("chat_name") or "").strip() or cid
        return cid, cname
    if raw.startswith("wxid_") or raw.endswith("@chatroom") or raw == "filehelper":
        return raw, contact_names.get(raw) or raw
    # 1. 通讯录精确匹配
    for cid, cname in (contact_names or {}).items():
        if str(cname).strip() == raw:
            return cid, str(cname).strip()
    # 2. 忽略大小写包含匹配（唯一命中优先）
    raw_low = raw.lower()
    partials = [(cid, str(cname).strip()) for cid, cname in (contact_names or {}).items() if raw_low in str(cname).lower()]
    if len(partials) == 1:
        return partials[0]
    if partials:
        # 群聊优先
        groups = [p for p in partials if p[0].endswith("@chatroom")]
        if len(groups) == 1:
            return groups[0]
    return raw, raw


def _dedup_list(items: List[str]) -> List[str]:
    out: List[str] = []
    for x in items:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def execute_owner_control_command(
    ev: Dict[str, Any],
    state_dir: Path,
    cfg: Dict[str, Any],
    *,
    contact_names: Optional[Dict[str, str]] = None,
    ai_sent_entries: Optional[List[Dict[str, Any]]] = None,
    bridge_client: Any = None,
    replier: Optional[Callable[[str, str], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """若事件命中本人快捷控制指令，直接原子修改 config.json 并原路回发确认（不唤醒总控）。"""
    if not bool(ev.get("is_self")):
        return None
    content = str(ev.get("content") or "").strip()
    if not content:
        return None

    # 历史回放与防自循环保护
    max_age = float(cfg.get("max_message_age_secs") or 0)
    if max_age > 0:
        obs_ts = _parse_iso_ts(str(ev.get("observed_at") or ""))
        ev_ts = _parse_iso_ts(str(ev.get("event_time") or ""))
        if obs_ts is not None and ev_ts is not None:
            age = obs_ts - ev_ts
            if age > max_age or age < -300:
                return None

    ai_prefixes = [str(p) for p in (cfg.get("ai_reply_prefixes") or []) if str(p)]
    for pfx in ai_prefixes:
        if content.startswith(pfx):
            return None
    fp = content_fingerprint(content)
    chat_id = str(ev.get("chat_id") or "")
    msg_id = str(ev.get("message_id") or "")
    for sent in ai_sent_entries or []:
        if msg_id and str(sent.get("message_id") or "") == msg_id:
            return None
        if str(sent.get("chat_id") or "") == chat_id and str(sent.get("fingerprint") or "") == fp:
            return None

    prefixes = [str(p) for p in (cfg.get("prefixes") or DEFAULT_CONFIG["prefixes"])]
    parsed = parse_owner_control_command(content, prefixes)
    if parsed is None:
        return None

    action, arg = parsed
    inbound = cfg.setdefault("inbound_listen", {})
    if not isinstance(inbound, dict):
        inbound = {}
        cfg["inbound_listen"] = inbound

    cnames = contact_names or {}
    mutated = False
    reply_text = ""

    if action == "allow_auto_reply":
        tid, tname = _resolve_control_target(arg, ev, cnames)
        lst = _dedup_list(list(inbound.get("auto_reply_chats") or []))
        for val in (tid, tname):
            if val and val not in lst:
                lst.append(val)
        inbound["auto_reply_chats"] = lst
        mutated = True
        label = f"{tname}（{tid}）" if tname != tid else tid
        reply_text = f"已将「{label}」加入微信自动回复白名单，立刻生效。"
    elif action == "remove_auto_reply":
        tid, tname = _resolve_control_target(arg, ev, cnames)
        before = _dedup_list(list(inbound.get("auto_reply_chats") or []))
        targets = {tid, tname, arg.strip()} - {""}
        after = [x for x in before if x not in targets]
        inbound["auto_reply_chats"] = after
        mutated = True
        label = tname or tid
        reply_text = f"已将「{label}」移出微信自动回复白名单，立刻生效。"
    elif action == "mute_chat":
        tid, tname = _resolve_control_target(arg, ev, cnames)
        lst = _dedup_list(list(inbound.get("ignore_chats") or []))
        for val in (tid, tname):
            if val and val not in lst:
                lst.append(val)
        inbound["ignore_chats"] = lst
        mutated = True
        label = f"{tname}（{tid}）" if tname != tid else tid
        reply_text = f"已将「{label}」设为监听静音，该会话他人消息将不再触发提醒。"
    elif action == "unmute_chat":
        tid, tname = _resolve_control_target(arg, ev, cnames)
        before = _dedup_list(list(inbound.get("ignore_chats") or []))
        targets = {tid, tname, arg.strip()} - {""}
        after = [x for x in before if x not in targets]
        inbound["ignore_chats"] = after
        mutated = True
        label = tname or tid
        reply_text = f"已取消「{label}」的监听静音，恢复正常监听。"
    elif action == "disable_notify":
        inbound["notify_non_whitelist"] = False
        mutated = True
        reply_text = "已关闭微信非白名单消息的飞书提醒（您主动发「ai ...」召唤及白名单自动回复不受影响）。"
    elif action == "enable_notify":
        inbound["notify_non_whitelist"] = True
        mutated = True
        reply_text = "已开启微信非白名单消息的飞书提醒。"
    elif action == "pause_listen":
        inbound["enabled"] = False
        mutated = True
        reply_text = "已暂停微信入站消息监听（您自己主动发「发个 AI / ai ...」仍可随时召唤）。"
    elif action == "resume_listen":
        inbound["enabled"] = True
        mutated = True
        reply_text = "已恢复微信入站消息监听。"
    elif action == "listen_status":
        enabled_str = "开启" if inbound.get("enabled", False) else "已暂停"
        auto_list = _dedup_list(list(inbound.get("auto_reply_chats") or []))
        ignore_list = _dedup_list(list(inbound.get("ignore_chats") or []))
        auto_display = [x for x in auto_list if not x.endswith("@chatroom") and not x.startswith("wxid_")] or auto_list
        ignore_display = [x for x in ignore_list if not x.endswith("@chatroom") and not x.startswith("wxid_")] or ignore_list
        reply_text = (
            f"微信监听状态：{enabled_str}\n"
            f"- 非白名单飞书提醒：{'开启' if inbound.get('notify_non_whitelist', True) else '关闭'}\n"
            f"- 自动回复白名单：{('、'.join(auto_display)) if auto_display else '暂无'}\n"
            f"- 监听静音列表：{('、'.join(ignore_display)) if ignore_display else '暂无'}\n"
            f"- 语音自动转文字：{'开启' if inbound.get('auto_transcribe_voice', True) else '关闭'}\n"
            f"- 图片自动下载：{'开启' if inbound.get('auto_fetch_images', True) else '关闭'}"
        )

    if mutated:
        save_json_atomic(state_dir / "config.json", cfg)

    sent_ok = False
    if reply_text and chat_id:
        record_ai_sent(chat_id, reply_text, state_dir=state_dir, only_if_initialized=False)
        if replier is not None:
            try:
                sent_ok = bool(replier(chat_id, reply_text))
            except Exception as exc:
                _log(f"WARN owner control replier failed: {exc}")
        else:
            bc = bridge_client
            if bc is None:
                try:
                    from .bridge_client import BridgeClient

                    bc = BridgeClient()
                except Exception:
                    bc = None
            if bc is not None:
                try:
                    bc.send_message(chat_id, reply_text, is_group=chat_id.endswith("@chatroom"), at_users=[])
                    sent_ok = True
                except Exception as exc:
                    _log(f"WARN owner control reply failed ({chat_id}): {exc}")

    _log(f"OWNER_CONTROL action={action} arg={arg!r} chat={chat_id} mutated={mutated} replied={sent_ok}")
    return {"action": action, "arg": arg, "mutated": mutated, "replied": sent_ok, "reply_text": reply_text}


def _extract_bridge_file_path(resp: Any) -> str:
    if isinstance(resp, dict):
        for container in (resp, resp.get("data") if isinstance(resp.get("data"), dict) else {}):
            if not isinstance(container, dict):
                continue
            for key in ("path", "file_path", "local_path", "file"):
                val = str(container.get(key) or "").strip()
                if val and (val.startswith("/") or os.path.isfile(val)):
                    return val
    return ""


def enrich_matched_item_media(
    matched: Dict[str, Any],
    ev: Dict[str, Any],
    cfg: Dict[str, Any],
    *,
    bridge_client: Any = None,
) -> Dict[str, Any]:
    """对已命中入队的图片/语音消息自动拉取本地图片路径或执行离线语音转文字。"""
    if not cfg.get("auto_enrich_media", True):
        return matched

    inbound = cfg.get("inbound_listen") if isinstance(cfg.get("inbound_listen"), dict) else {}
    auto_fetch_img = bool(inbound.get("auto_fetch_images", True))
    auto_transcribe = bool(inbound.get("auto_transcribe_voice", True))
    if not auto_fetch_img and not auto_transcribe:
        return matched

    msg_id = str(ev.get("message_id") or matched.get("message_id") or "").strip()
    if not msg_id:
        return matched

    content = str(matched.get("content") or ev.get("content") or "")
    mtypes = [str(t).lower() for t in (matched.get("message_types") or ev.get("message_types") or []) if str(t)]
    msg_type_num = int(ev.get("msg_type") or 0)

    is_image = (msg_type_num == 3) or ("image" in mtypes) or ("[图片]" in content)
    is_voice = (msg_type_num == 34) or ("voice" in mtypes) or ("record" in mtypes) or ("[语音]" in content)
    if not is_image and not is_voice:
        return matched

    bc = bridge_client
    if bc is None:
        try:
            from .bridge_client import BridgeClient

            cand = BridgeClient()
            if cand.is_listening():
                bc = cand
        except Exception:
            bc = None
    if bc is None:
        return matched

    if is_image and auto_fetch_img:
        try:
            resp = bc.fetch_image(msg_id)
            img_path = _extract_bridge_file_path(resp)
            if img_path:
                matched["local_media_path"] = img_path
                suffix = f"\n[图片已自动下载: {img_path}]"
                matched["prompt"] = f"{matched.get('prompt') or ''}{suffix}".strip()
                matched["instruction"] = f"{matched.get('instruction') or ''}{suffix}".strip()
                _log(f"AUTO_FETCH_IMAGE msg_id={msg_id} path={img_path}")
        except Exception as exc:
            _log(f"WARN auto_fetch_image failed msg_id={msg_id}: {exc}")

    if is_voice and auto_transcribe:
        try:
            from .voice_transcribe import transcribe_wechat_voice_message

            tr = transcribe_wechat_voice_message(None, msg_id, bridge_client=bc)
            if isinstance(tr, dict) and tr.get("ok"):
                transcript = str(tr.get("text") or "").strip()
                vpath = str(tr.get("path") or "").strip()
                if vpath:
                    matched["local_media_path"] = vpath
                if transcript:
                    matched["voice_transcript"] = transcript
                    note = f"[语音转文字]: {transcript}"
                    matched["content"] = f"{matched.get('content') or ''}\n{note}".strip()
                    matched["prompt"] = f"{matched.get('prompt') or ''}\n{note}".strip()
                    matched["instruction"] = f"{matched.get('instruction') or ''}\n{note}".strip()
                    _log(f"AUTO_TRANSCRIBE_VOICE msg_id={msg_id} chars={len(transcript)}")
        except Exception as exc:
            _log(f"WARN auto_transcribe_voice failed msg_id={msg_id}: {exc}")

    return matched


def poll_once(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    db_path: Path = DEFAULT_INBOX_DB,
    now: Optional[float] = None,
    poster: Callable[[Dict[str, Any], Dict[str, Any]], Tuple[bool, int, str]] = post_webhook,
    bridge_client: Any = None,
    control_replier: Optional[Callable[[str, str], bool]] = None,
    media_enricher: Optional[Callable[[Dict[str, Any], Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """执行一次增量扫描 + 规则匹配 + 本人快捷控制 + 媒体自动增强 + 入队 + 3-游标唤醒。"""
    now_ts = time.time() if now is None else now
    _, cfg = ensure_config(state_dir)
    cursor_path = state_dir / "cursor.json"
    push_state_path = state_dir / "lane-push-state.json"

    last_id = init_scan_cursor(cursor_path, db_path)
    push_state = load_json(push_state_path) or {}
    ai_sent = load_recent_ai_sent(state_dir, now=now_ts)

    events = fetch_new_inbox_events(db_path, last_id)
    contact_names = _load_contact_names_cached() if (events and cfg.get("enrich_contact_names", True)) else {}
    matched_count = 0
    control_count = 0
    new_last_id = last_id
    state_dirty = False

    for ev in events:
        ev_id = int(ev["id"])
        if ev_id > new_last_id:
            new_last_id = ev_id
        if contact_names:
            ev["chat_name"] = _resolve_display_name(ev.get("chat_id", ""), ev.get("chat_name", ""), contact_names)
            ev["sender_nickname"] = _resolve_display_name(
                ev.get("user_id", ""), ev.get("sender_nickname", ""), contact_names
            )
        # 优先拦截本人微信内快捷控制指令（如 `ai 加白名单`/`ai 静音`/`ai 暂停监听`/`ai 监听状态`）
        ctrl = execute_owner_control_command(
            ev,
            state_dir,
            cfg,
            contact_names=contact_names,
            ai_sent_entries=ai_sent,
            bridge_client=bridge_client,
            replier=control_replier,
        )
        if ctrl is not None:
            control_count += 1
            continue
        matched = match_inbox_event(ev, cfg, ai_sent)
        if matched is None:
            continue
        if media_enricher is not None:
            matched = media_enricher(matched, ev, cfg)
        else:
            matched = enrich_matched_item_media(matched, ev, cfg, bridge_client=bridge_client)
        lane_name = matched["lane"]
        lp = lane_paths(state_dir, lane_name, cfg)
        st = push_state.setdefault(lane_name, {})
        prev_q = max(int(st.get("latest_queued_id") or 0), read_processed_cursor(lp["processed_cursor_file"]))
        queue_id = max(ev_id, prev_q + 1)
        matched["source_inbox_id"] = ev_id
        matched["id"] = queue_id
        append_jsonl_bounded(lp["queue_file"], matched)
        st["latest_queued_id"] = queue_id
        st["last_queued_ts"] = now_ts
        state_dirty = True
        matched_count += 1
        _log(
            f"QUEUED id={queue_id} (inbox={ev_id}) lane={lane_name} rule={matched['rule_name']} "
            f"chat={matched['chat_id']}({matched['chat_name']}) prompt={matched['prompt'][:80]!r}"
        )

    if new_last_id > last_id:
        save_json_atomic(
            cursor_path,
            {"last_id": new_last_id, "updated_at": datetime.now().isoformat(timespec="seconds")},
        )

    proactive_queued = evaluate_proactive_slots(
        state_dir=state_dir,
        db_path=db_path,
        cfg=cfg,
        push_state=push_state,
        now_ts=now_ts,
    )
    if proactive_queued > 0:
        state_dirty = True

    if state_dirty:
        save_json_atomic(push_state_path, push_state)

    actions = flush_lane_wakeups(
        state_dir,
        cfg,
        push_state,
        push_state_path,
        now_ts,
        poster=poster,
    )
    return {
        "scanned": len(events),
        "matched": matched_count,
        "controlled": control_count,
        "cursor": new_last_id,
        "actions": actions,
    }


def run_daemon_loop(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    db_path: Path = DEFAULT_INBOX_DB,
    interval: float = 1.5,
    once: bool = False,
) -> int:
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    _ensure_private_dir(state_dir)
    lock_path = state_dir / "daemon.lock"
    lock_fh = open(lock_path, "w", encoding="utf-8")
    try:
        acquire_file_lock(lock_fh, exclusive=True, blocking=False)
    except OSError:
        _log("Another wechat-inbox-daemon instance is already running; exiting.")
        lock_fh.close()
        return 0
    lock_fh.write(f"{os.getpid()}\n")
    lock_fh.flush()

    try:
        ensure_config(state_dir)
        _log(f"Starting wechat-inbox-daemon pid={os.getpid()} state_dir={state_dir} db={db_path}")
        if once:
            res = poll_once(state_dir=state_dir, db_path=db_path)
            _log(f"poll_once result={res}")
            return 0

        while not _STOP_REQUESTED:
            try:
                poll_once(state_dir=state_dir, db_path=db_path)
            except Exception as exc:
                _log(f"ERROR poll_once failed: {exc}")
            time.sleep(max(0.3, float(interval)))
        _log("wechat-inbox-daemon stopped cleanly.")
        return 0
    finally:
        release_file_lock(lock_fh)
        lock_fh.close()
