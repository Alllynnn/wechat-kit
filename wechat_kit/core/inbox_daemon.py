"""WeChat -> Local AI Webhook Daemon 核心引擎（SQLite inbox.db + 规则触发 + 3-游标防并发防重唤醒）。"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import signal
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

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


def load_recent_ai_sent(state_dir: Path, *, now: Optional[float] = None, window_secs: float = 240.0) -> List[Dict[str, Any]]:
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


def _strip_matching_prefix(text: str, prefixes: List[str]) -> Optional[Tuple[str, str]]:
    stripped = (text or "").strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    for raw_prefix in prefixes:
        prefix = str(raw_prefix or "").strip()
        if not prefix:
            continue
        pl = prefix.lower()
        if not lowered.startswith(pl):
            continue
        rest = stripped[len(prefix) :]
        # 若前缀本身以字母/数字结尾，要求后面是空白、冒号、换行或字符串结束，避免 `#air` 误命中 `#ai`
        if prefix[-1].isalnum() and rest and not (rest[0].isspace() or rest[0] in (":", "：", ",", "，")):
            continue
        cleaned = rest.lstrip(" \t\r\n:：,，")
        return prefix, cleaned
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


def match_inbox_event(
    ev: Dict[str, Any],
    cfg: Dict[str, Any],
    ai_sent_entries: Optional[List[Dict[str, Any]]] = None,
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
        )

    # 4. 内置默认：本人 `#ai ...` 召唤（仅允许在 allowed_chats 中触发，默认 filehelper）
    if bool(cfg.get("require_self", True)) and not is_self:
        return None
    if not _chat_matches(ev, allowed_chats):
        return None

    prefixes = [str(p) for p in (cfg.get("prefixes") or DEFAULT_CONFIG["prefixes"])]
    res = _strip_matching_prefix(content, prefixes)
    if res is None:
        return None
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
    )


def _build_queue_item(
    ev: Dict[str, Any],
    *,
    lane: str,
    matched_by: str,
    rule_name: str,
    matched_prefix: str,
    prompt: str,
    instruction: str,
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
        "prompt": prompt,
        "instruction": instruction,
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


def poll_once(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    db_path: Path = DEFAULT_INBOX_DB,
    now: Optional[float] = None,
    poster: Callable[[Dict[str, Any], Dict[str, Any]], Tuple[bool, int, str]] = post_webhook,
) -> Dict[str, Any]:
    """执行一次增量扫描 + 规则匹配 + 入队 + 3-游标唤醒。"""
    now_ts = time.time() if now is None else now
    _, cfg = ensure_config(state_dir)
    cursor_path = state_dir / "cursor.json"
    push_state_path = state_dir / "lane-push-state.json"

    last_id = init_scan_cursor(cursor_path, db_path)
    push_state = load_json(push_state_path) or {}
    ai_sent = load_recent_ai_sent(state_dir, now=now_ts)

    events = fetch_new_inbox_events(db_path, last_id)
    matched_count = 0
    new_last_id = last_id
    state_dirty = False

    for ev in events:
        ev_id = int(ev["id"])
        if ev_id > new_last_id:
            new_last_id = ev_id
        matched = match_inbox_event(ev, cfg, ai_sent)
        if matched is None:
            continue
        lane_name = matched["lane"]
        lp = lane_paths(state_dir, lane_name, cfg)
        append_jsonl_bounded(lp["queue_file"], matched)
        st = push_state.setdefault(lane_name, {})
        st["latest_queued_id"] = max(int(st.get("latest_queued_id") or 0), ev_id)
        st["last_queued_ts"] = now_ts
        state_dirty = True
        matched_count += 1
        _log(
            f"QUEUED id={ev_id} lane={lane_name} rule={matched['rule_name']} "
            f"chat={matched['chat_id']}({matched['chat_name']}) prompt={matched['prompt'][:80]!r}"
        )

    if new_last_id > last_id:
        save_json_atomic(
            cursor_path,
            {"last_id": new_last_id, "updated_at": datetime.now().isoformat(timespec="seconds")},
        )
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
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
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
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()
