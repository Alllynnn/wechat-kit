"""AstrBot <-> WeChat OneBot v11 反向 WebSocket 桥接引擎（基于 inbox.db + HTTP Bridge，零连接冲突）。"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import signal
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .bridge_client import BridgeClient, BridgeError
from .config import load_bridge_settings
from .inbox_daemon import (
    DEFAULT_INBOX_DB,
    DEFAULT_STATE_DIR as DEFAULT_INBOX_DAEMON_DIR,
    content_fingerprint,
    load_json,
    load_recent_ai_sent,
    record_ai_sent,
    save_json_atomic,
)

DEFAULT_ASTRBOT_BRIDGE_DIR = Path(
    os.environ.get("WECHAT_ASTRBOT_BRIDGE_DIR")
    or (Path.home() / ".config" / "wechat-astrbot-bridge")
)
DEFAULT_ASTRBOT_LOG_FILE = Path.home() / "Library" / "Logs" / "wechat-astrbot-bridge.log"
DEFAULT_ASTRBOT_WORKSPACE = Path(
    os.environ.get("ASTRBOT_WORKSPACE")
    or (Path.home() / "Documents" / "mac" / "astrbot-workspace")
)

DEFAULT_SELF_INT_ID = 1000000000
ID_START = 1000000001

DEFAULT_BRIDGE_CONFIG: Dict[str, Any] = {
    "version": 1,
    # 默认暂停，显式执行 `wx astrbot resume` 后才正式放行转发与自动回复
    "enabled": False,
    "ws_url": "ws://127.0.0.1:6199/ws",
    "ws_token": "",
    "self_int_id": DEFAULT_SELF_INT_ID,
    "bot_nickname": "WeChatBot",
    # 严格白名单：仅转发和允许回复这些 wxid / @chatroom（默认空，需显式添加）
    "allowed_chats": [],
    # 允许自己发消息触发的测试会话（例如 ["filehelper"]），其他会话默认严格忽略 is_self=True
    "allow_self_chats": [],
    # 同一会话连发多条短消息时的防抖合句窗口（秒）
    "debounce_secs": 3.0,
    # 历史回放拦截阈值（秒）
    "max_message_age_secs": 180,
    "poll_interval_secs": 0.8,
    "heartbeat_interval_secs": 30.0,
    "astrbot_webui_url": "http://127.0.0.1:6185",
}

_CQ_TAG_RE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)((?:,[^,\]]+=[^\]]*)*)\]")


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def ensure_bridge_config(state_dir: Path = DEFAULT_ASTRBOT_BRIDGE_DIR) -> Tuple[Path, Dict[str, Any]]:
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    cfg_path = state_dir / "config.json"
    existing = load_json(cfg_path)
    if existing is None:
        cfg = json.loads(json.dumps(DEFAULT_BRIDGE_CONFIG))
        save_json_atomic(cfg_path, cfg)
        return cfg_path, cfg
    merged = json.loads(json.dumps(DEFAULT_BRIDGE_CONFIG))
    merged.update(existing)
    return cfg_path, merged


class IdMapper:
    """持久化维护 WeChat wxid/@chatroom 与 OneBot v11 整数 ID 的稳定双向映射。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.wx_to_int: Dict[str, int] = {}
        self.int_to_wx: Dict[str, str] = {}
        self.names: Dict[str, str] = {}
        self.next_id: int = ID_START
        self._load()

    def _load(self) -> None:
        data = load_json(self.path)
        if not data:
            return
        self.wx_to_int = {str(k): int(v) for k, v in (data.get("wx_to_int") or {}).items()}
        self.int_to_wx = {str(v): str(k) for k, v in self.wx_to_int.items()}
        self.names = {str(k): str(v) for k, v in (data.get("names") or {}).items()}
        self.next_id = max(
            ID_START,
            int(data.get("next_id") or ID_START),
            max(self.wx_to_int.values(), default=ID_START - 1) + 1,
        )

    def _save(self) -> None:
        save_json_atomic(
            self.path,
            {
                "next_id": self.next_id,
                "wx_to_int": self.wx_to_int,
                "names": self.names,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
        )

    def to_int(self, wxid: str, display_name: str = "") -> int:
        key = str(wxid or "").strip()
        if not key:
            return 0
        dirty = False
        if key not in self.wx_to_int:
            assigned = self.next_id
            self.next_id += 1
            self.wx_to_int[key] = assigned
            self.int_to_wx[str(assigned)] = key
            dirty = True
        if display_name and display_name != key and self.names.get(key) != display_name:
            self.names[key] = display_name
            dirty = True
        if dirty:
            self._save()
        return self.wx_to_int[key]

    def to_wxid(self, int_id: Any) -> Optional[str]:
        raw = str(int_id or "").strip()
        if not raw:
            return None
        if raw in self.int_to_wx:
            return self.int_to_wx[raw]
        if raw in self.wx_to_int:
            return raw
        if raw.startswith("wxid_") or raw.endswith("@chatroom") or raw == "filehelper":
            return raw
        return None

    def name_for(self, wxid: str) -> str:
        return self.names.get(wxid, wxid)


def _unescape_cq(value: str) -> str:
    return (
        value.replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def extract_message_parts(message_param: Any) -> List[Dict[str, str]]:
    """把 OneBot v11 params.message（数组段或 CQ 码字符串）归一化为 text / image / record 列表。"""
    parts: List[Dict[str, str]] = []
    if isinstance(message_param, list):
        text_buf: List[str] = []

        def _flush_text() -> None:
            if text_buf:
                joined = "".join(text_buf).strip()
                text_buf.clear()
                if joined:
                    parts.append({"kind": "text", "value": joined})

        for seg in message_param:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "")
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if seg_type == "text":
                text_buf.append(str(data.get("text") or ""))
            elif seg_type == "image":
                _flush_text()
                src = str(data.get("file") or data.get("url") or "").strip()
                if src:
                    parts.append({"kind": "image", "value": src})
            elif seg_type in ("record", "voice"):
                _flush_text()
                src = str(data.get("file") or data.get("url") or "").strip()
                if src:
                    parts.append({"kind": "record", "value": src})
            elif seg_type == "face":
                text_buf.append("[表情]")
        _flush_text()
        return parts

    if isinstance(message_param, str):
        pos = 0
        text_buf = []

        def _flush_str_text() -> None:
            if text_buf:
                joined = "".join(text_buf).strip()
                text_buf.clear()
                if joined:
                    parts.append({"kind": "text", "value": joined})

        for m in _CQ_TAG_RE.finditer(message_param):
            if m.start() > pos:
                text_buf.append(_unescape_cq(message_param[pos : m.start()]))
            cq_type = m.group(1).lower()
            raw_kv = m.group(2) or ""
            kv: Dict[str, str] = {}
            for chunk in raw_kv.split(","):
                if "=" in chunk:
                    k, v = chunk.split("=", 1)
                    kv[k.strip()] = _unescape_cq(v)
            if cq_type == "image":
                _flush_str_text()
                src = (kv.get("file") or kv.get("url") or "").strip()
                if src:
                    parts.append({"kind": "image", "value": src})
            elif cq_type in ("record", "voice"):
                _flush_str_text()
                src = (kv.get("file") or kv.get("url") or "").strip()
                if src:
                    parts.append({"kind": "record", "value": src})
            pos = m.end()
        if pos < len(message_param):
            text_buf.append(_unescape_cq(message_param[pos:]))
        _flush_str_text()
        return parts

    return parts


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


def _chat_is_allowed(chat_id: str, chat_name: str, allowed: List[str]) -> bool:
    allowed_set = {str(x).strip() for x in allowed if str(x).strip()}
    if not allowed_set:
        return False
    return (chat_id in allowed_set) or (bool(chat_name) and chat_name in allowed_set)


def should_forward_event(
    ev: Dict[str, Any],
    cfg: Dict[str, Any],
    ai_sent_entries: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """严格门禁：判断是否应将 inbox_events 记录转发给 AstrBot。"""
    if not cfg.get("enabled", False):
        return False

    content = str(ev.get("content") or "").strip()
    if not content:
        return False

    # 1. 历史回放拦截
    max_age = float(cfg.get("max_message_age_secs") or 180)
    if max_age > 0:
        obs_ts = _parse_iso_ts(str(ev.get("observed_at") or ""))
        ev_ts = _parse_iso_ts(str(ev.get("event_time") or ""))
        if obs_ts is not None and ev_ts is not None:
            age = obs_ts - ev_ts
            if age > max_age or age < -300:
                return False

    chat_id = str(ev.get("chat_id") or "").strip()
    chat_name = str(ev.get("chat_name") or "").strip()
    if not _chat_is_allowed(chat_id, chat_name, cfg.get("allowed_chats") or []):
        return False

    # 2. 防自循环：默认严禁转发自己发的消息（除非在 allow_self_chats 明确开启如 filehelper 试聊）
    is_self = bool(ev.get("is_self"))
    allow_self_chats = [str(x).strip() for x in (cfg.get("allow_self_chats") or []) if str(x).strip()]
    if is_self and not _chat_is_allowed(chat_id, chat_name, allow_self_chats):
        return False

    # 3. 检查 AI 近期发送指纹（即使开启了 filehelper 自聊测试也不会死循环）
    msg_id = str(ev.get("message_id") or "")
    fp = content_fingerprint(content)
    for sent in ai_sent_entries or []:
        sent_mid = str(sent.get("message_id") or "")
        if msg_id and sent_mid and msg_id == sent_mid:
            return False
        if str(sent.get("chat_id") or "") == chat_id and str(sent.get("fingerprint") or "") == fp:
            return False

    return True


def build_onebot_message_event(
    ev: Dict[str, Any],
    *,
    cfg: Dict[str, Any],
    id_map: IdMapper,
) -> Dict[str, Any]:
    """构造 100% 符合 AstrBot aiocqhttp 规范的 OneBot v11 消息事件（array 格式 + 整数 ID）。"""
    self_int = int(cfg.get("self_int_id") or DEFAULT_SELF_INT_ID)
    is_group = str(ev.get("message_type") or "") == "group" or str(ev.get("chat_id") or "").endswith("@chatroom")
    chat_id = str(ev.get("chat_id") or "")
    chat_name = str(ev.get("chat_name") or "")
    sender_wxid = str(ev.get("user_id") or chat_id)
    sender_name = str(ev.get("sender_nickname") or chat_name or sender_wxid)
    text = str(ev.get("content") or "").strip()

    ev_ts = _parse_iso_ts(str(ev.get("event_time") or ""))
    unix_ts = int(ev_ts) if ev_ts is not None else int(time.time())
    msg_int_id = int(ev.get("id") or int(time.time() * 1000)) & 0x7FFFFFFF

    if is_group:
        group_int = id_map.to_int(chat_id, chat_name)
        user_int = id_map.to_int(sender_wxid, sender_name)
        return {
            "time": unix_ts,
            "self_id": self_int,
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "message_id": msg_int_id,
            "group_id": group_int,
            "group_name": chat_name or id_map.name_for(chat_id),
            "user_id": user_int,
            "anonymous": None,
            "message": [{"type": "text", "data": {"text": text}}],
            "raw_message": text,
            "font": 0,
            "sender": {
                "user_id": user_int,
                "nickname": sender_name,
                "card": sender_name,
                "role": "member",
            },
        }

    # 私聊场景：使用 chat_id 作为会话对端 ID（确保 filehelper 试聊时能原路回复到 filehelper）
    peer_int = id_map.to_int(chat_id, chat_name or sender_name)
    return {
        "time": unix_ts,
        "self_id": self_int,
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "message_id": msg_int_id,
        "user_id": peer_int,
        "message": [{"type": "text", "data": {"text": text}}],
        "raw_message": text,
        "font": 0,
        "sender": {
            "user_id": peer_int,
            "nickname": chat_name or sender_name,
        },
    }


def handle_onebot_action(
    action: str,
    params: Dict[str, Any],
    *,
    cfg: Dict[str, Any],
    id_map: IdMapper,
    bridge_client: BridgeClient,
    inbox_daemon_dir: Path = DEFAULT_INBOX_DAEMON_DIR,
) -> Dict[str, Any]:
    """处理 AstrBot 通过反向 WS 下发的 OneBot v11 API 调用。"""
    self_int = int(cfg.get("self_int_id") or DEFAULT_SELF_INT_ID)
    bot_nick = str(cfg.get("bot_nickname") or "WeChatBot")

    if action == "get_login_info":
        return {"status": "ok", "retcode": 0, "data": {"user_id": self_int, "nickname": bot_nick}}

    if action == "get_status":
        return {"status": "ok", "retcode": 0, "data": {"online": True, "good": True}}

    if action == "get_version_info":
        return {
            "status": "ok",
            "retcode": 0,
            "data": {"app_name": "wechat-kit-astrbot-bridge", "app_version": "0.1.0", "protocol_version": "v11"},
        }

    if action == "get_stranger_info":
        uid = params.get("user_id")
        wxid = id_map.to_wxid(uid) or str(uid)
        return {
            "status": "ok",
            "retcode": 0,
            "data": {"user_id": int(uid or 0), "nickname": id_map.name_for(wxid)},
        }

    if action == "get_group_info":
        gid = params.get("group_id")
        wxid = id_map.to_wxid(gid) or str(gid)
        return {
            "status": "ok",
            "retcode": 0,
            "data": {"group_id": int(gid or 0), "group_name": id_map.name_for(wxid), "member_count": 2},
        }

    if action == "get_friend_list":
        friends = []
        for wxid in cfg.get("allowed_chats") or []:
            if not str(wxid).endswith("@chatroom"):
                uid = id_map.to_int(wxid)
                friends.append({"user_id": uid, "nickname": id_map.name_for(wxid), "remark": id_map.name_for(wxid)})
        return {"status": "ok", "retcode": 0, "data": friends}

    if action == "get_group_list":
        groups = []
        for wxid in cfg.get("allowed_chats") or []:
            if str(wxid).endswith("@chatroom"):
                gid = id_map.to_int(wxid)
                groups.append({"group_id": gid, "group_name": id_map.name_for(wxid)})
        return {"status": "ok", "retcode": 0, "data": groups}

    if action in ("send_private_msg", "send_group_msg", "send_msg"):
        msg_type = str(params.get("message_type") or "")
        is_group = (action == "send_group_msg") or (msg_type == "group") or (
            action == "send_msg" and params.get("group_id") is not None
        )
        raw_target = params.get("group_id") if is_group else params.get("user_id")
        target_wxid = id_map.to_wxid(raw_target)
        if not target_wxid:
            _log(f"BLOCKED_SEND unknown target={raw_target!r}")
            return {"status": "failed", "retcode": 1404, "msg": f"unknown target {raw_target}"}

        # 双重安全门禁：暂停状态或不在白名单内一律拦截！
        if not cfg.get("enabled", False):
            _log(f"BLOCKED_SEND (bridge paused) target={target_wxid}")
            return {"status": "failed", "retcode": 1403, "msg": "bridge is paused"}
        if not _chat_is_allowed(target_wxid, id_map.name_for(target_wxid), cfg.get("allowed_chats") or []):
            _log(f"BLOCKED_SEND (not in allowed_chats) target={target_wxid}")
            return {"status": "failed", "retcode": 1403, "msg": "target not in allowed_chats"}

        parts = extract_message_parts(params.get("message"))
        if not parts:
            return {"status": "ok", "retcode": 0, "data": {"message_id": 0}}

        last_msg_id = int(time.time()) & 0x7FFFFFFF
        for part in parts:
            try:
                if part["kind"] == "text":
                    text_val = part["value"]
                    resp = bridge_client.send_message(target_wxid, text_val, is_group=is_group)
                    sent_mid = ""
                    if isinstance(resp, dict):
                        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                        sent_mid = str(data.get("message_id") or data.get("msg_id") or "")
                    # 同步登记到两处防自循环记录
                    record_ai_sent(target_wxid, text_val, message_id=sent_mid, state_dir=inbox_daemon_dir, only_if_initialized=False)
                    _log(f"SENT_TEXT target={target_wxid}({id_map.name_for(target_wxid)}) len={len(text_val)}")
                elif part["kind"] == "image":
                    bridge_client.send_image(target_wxid, part["value"], is_group=is_group)
                    _log(f"SENT_IMAGE target={target_wxid}")
            except BridgeError as exc:
                _log(f"ERROR bridge send failed target={target_wxid}: {exc}")
                return {"status": "failed", "retcode": 1500, "msg": str(exc)}

        return {"status": "ok", "retcode": 0, "data": {"message_id": last_msg_id}}

    # 未显式实现的非关键查询接口返回兼容空成功，避免插件报错
    return {"status": "ok", "retcode": 0, "data": {}}


def _init_cursor(cursor_path: Path, db_path: Path) -> int:
    data = load_json(cursor_path)
    if data and isinstance(data.get("last_id"), int):
        return int(data["last_id"])
    last_id = 0
    if db_path.is_file():
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            row = con.execute("SELECT COALESCE(MAX(id), 0) FROM inbox_events").fetchone()
            last_id = int(row[0] or 0) if row else 0
        except sqlite3.OperationalError:
            last_id = 0
        finally:
            con.close()
    save_json_atomic(
        cursor_path,
        {"last_id": last_id, "updated_at": datetime.now().isoformat(timespec="seconds")},
    )
    _log(f"Initialized AstrBot bridge scan cursor at inbox.db MAX(id)={last_id}")
    return last_id


def _fetch_inbox_rows(db_path: Path, after_id: int, limit: int = 100) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT id, observed_at, event_time, local_time, message_id, message_type,
                   msg_type, chat_id, chat_name, from_wxid, to_wxid, user_id,
                   sender_nickname, is_self, content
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
    out = []
    for r in rows:
        item = dict(r)
        item["is_self"] = bool(item.get("is_self"))
        out.append(item)
    return out


async def run_bridge_async(
    *,
    state_dir: Path = DEFAULT_ASTRBOT_BRIDGE_DIR,
    db_path: Path = DEFAULT_INBOX_DB,
    inbox_daemon_dir: Path = DEFAULT_INBOX_DAEMON_DIR,
) -> int:
    import websockets

    ensure_bridge_config(state_dir)
    id_map = IdMapper(state_dir / "id_map.json")
    cursor_path = state_dir / "cursor.json"
    bsettings = load_bridge_settings()
    bridge_client = BridgeClient(
        base_url=bsettings["bridge_url"],
        token=bsettings["bridge_token"],
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    last_id = _init_cursor(cursor_path, db_path)
    # 按 (chat_id, user_id) 暂存防抖合句缓冲：{key: {"events": [...], "deadline": float}}
    debounce_buf: Dict[Tuple[str, str], Dict[str, Any]] = {}
    backoff = 2.0

    while not stop_event.is_set():
        _, cfg = ensure_bridge_config(state_dir)
        ws_url = str(cfg.get("ws_url") or "ws://127.0.0.1:6199/ws").strip()
        ws_token = str(cfg.get("ws_token") or "").strip()
        self_int = int(cfg.get("self_int_id") or DEFAULT_SELF_INT_ID)
        headers = {
            "X-Self-ID": str(self_int),
            "X-Client-Role": "Universal",
        }
        if ws_token:
            headers["Authorization"] = f"Bearer {ws_token}"

        try:
            _log(
                f"Connecting to AstrBot Reverse-WS {ws_url} (self_id={self_int}, "
                f"enabled={cfg.get('enabled')}, allowed_chats={len(cfg.get('allowed_chats') or [])})"
            )
            async with websockets.connect(
                ws_url,
                additional_headers=headers,
                ping_interval=20,
                ping_timeout=20,
            ) as ws:
                backoff = 2.0
                _log("Connected to AstrBot Reverse-WS!")

                # 发送标准 OneBot v11 lifecycle connect 事件
                await ws.send(
                    json.dumps(
                        {
                            "time": int(time.time()),
                            "self_id": self_int,
                            "post_type": "meta_event",
                            "meta_event_type": "lifecycle",
                            "sub_type": "connect",
                        },
                        ensure_ascii=False,
                    )
                )

                async def _recv_loop() -> None:
                    async for raw in ws:
                        try:
                            req = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        action = str(req.get("action") or "")
                        params = req.get("params") if isinstance(req.get("params"), dict) else {}
                        echo = req.get("echo")
                        if not action:
                            continue
                        _, cur_cfg = ensure_bridge_config(state_dir)
                        resp = await asyncio.to_thread(
                            handle_onebot_action,
                            action,
                            params,
                            cfg=cur_cfg,
                            id_map=id_map,
                            bridge_client=bridge_client,
                            inbox_daemon_dir=inbox_daemon_dir,
                        )
                        if echo is not None:
                            resp["echo"] = echo
                        await ws.send(json.dumps(resp, ensure_ascii=False))

                async def _heartbeat_loop() -> None:
                    while not stop_event.is_set():
                        _, cur_cfg = ensure_bridge_config(state_dir)
                        hb_secs = max(10.0, float(cur_cfg.get("heartbeat_interval_secs") or 30.0))
                        await asyncio.sleep(hb_secs)
                        await ws.send(
                            json.dumps(
                                {
                                    "time": int(time.time()),
                                    "self_id": self_int,
                                    "post_type": "meta_event",
                                    "meta_event_type": "heartbeat",
                                    "status": {"online": True, "good": True},
                                    "interval": int(hb_secs * 1000),
                                },
                                ensure_ascii=False,
                            )
                        )

                async def _poll_loop() -> None:
                    nonlocal last_id
                    while not stop_event.is_set():
                        _, cur_cfg = ensure_bridge_config(state_dir)
                        poll_secs = max(0.3, float(cur_cfg.get("poll_interval_secs") or 0.8))
                        debounce_secs = max(0.0, float(cur_cfg.get("debounce_secs") or 3.0))
                        now_ts = time.time()

                        rows = _fetch_inbox_rows(db_path, last_id)
                        if rows:
                            ai_sent = load_recent_ai_sent(inbox_daemon_dir, now=now_ts)
                            for ev in rows:
                                ev_id = int(ev["id"])
                                if ev_id > last_id:
                                    last_id = ev_id
                                if not should_forward_event(ev, cur_cfg, ai_sent):
                                    continue
                                buf_key = (str(ev.get("chat_id") or ""), str(ev.get("user_id") or ""))
                                bucket = debounce_buf.setdefault(buf_key, {"events": [], "deadline": now_ts + debounce_secs})
                                bucket["events"].append(ev)
                                bucket["deadline"] = now_ts + debounce_secs
                            save_json_atomic(
                                cursor_path,
                                {"last_id": last_id, "updated_at": datetime.now().isoformat(timespec="seconds")},
                            )

                        # 派发到期防抖缓冲（将同人连发的多句短消息合并后发给 AstrBot）
                        ready_keys = [k for k, v in debounce_buf.items() if now_ts >= float(v["deadline"])]
                        for key in ready_keys:
                            bucket = debounce_buf.pop(key)
                            evs = bucket["events"]
                            if not evs:
                                continue
                            merged_ev = dict(evs[-1])
                            merged_ev["content"] = "\n".join(str(x.get("content") or "").strip() for x in evs if x.get("content"))
                            if not cur_cfg.get("enabled", False):
                                continue
                            ob_event = build_onebot_message_event(merged_ev, cfg=cur_cfg, id_map=id_map)
                            await ws.send(json.dumps(ob_event, ensure_ascii=False))
                            _log(
                                f"FORWARDED chat={merged_ev.get('chat_id')}({merged_ev.get('chat_name')}) "
                                f"merged={len(evs)} text={merged_ev['content'][:60]!r}"
                            )

                        await asyncio.sleep(poll_secs)

                tasks = [
                    asyncio.create_task(_recv_loop()),
                    asyncio.create_task(_heartbeat_loop()),
                    asyncio.create_task(_poll_loop()),
                    asyncio.create_task(stop_event.wait()),
                ]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                for task in done:
                    if task.exception() and not isinstance(task.exception(), asyncio.CancelledError):
                        raise task.exception()
        except Exception as exc:
            if stop_event.is_set():
                break
            _log(f"WARN AstrBot WS disconnected ({exc}); reconnecting in {backoff:.0f}s...")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(15.0, backoff * 1.5)

    _log("AstrBot WeChat bridge stopped cleanly.")
    return 0


def run_bridge_daemon(
    *,
    state_dir: Path = DEFAULT_ASTRBOT_BRIDGE_DIR,
    db_path: Path = DEFAULT_INBOX_DB,
    inbox_daemon_dir: Path = DEFAULT_INBOX_DAEMON_DIR,
) -> int:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_fh = open(state_dir / "bridge.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log("Another wechat-astrbot-bridge instance is already running; exiting.")
        lock_fh.close()
        return 0
    lock_fh.write(f"{os.getpid()}\n")
    lock_fh.flush()
    try:
        return asyncio.run(
            run_bridge_async(
                state_dir=state_dir,
                db_path=db_path,
                inbox_daemon_dir=inbox_daemon_dir,
            )
        )
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()
