"""Official WeChat iLink / ClawBot protocol backend (cross-platform, zero-hook).

Protocol endpoints (default base: https://ilinkai.weixin.qq.com):
  - GET  /ilink/bot/get_bot_qrcode?bot_type=3
  - GET  /ilink/bot/get_qrcode_status?qrcode=<token>
  - POST /ilink/bot/getupdates     (long-poll ~35s; captures `context_token` per user)
  - POST /ilink/bot/sendmessage    (echoes latest `context_token`)
  - POST /ilink/bot/sendtyping
  - POST /ilink/bot/getuploadurl   (AES-128-ECB encrypted CDN upload)
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from ..core.platform_compat import safe_chmod
from .base import ProtocolBackend

DEFAULT_ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_ILINK_CDN_URL = "https://novac2c.cdn.weixin.qq.com/c2c"


def generate_wechat_uin_header() -> str:
    """Generate X-WECHAT-UIN header (base64-encoded random unsigned 32-bit integer)."""
    val = secrets.randbelow(2**32)
    return base64.b64encode(str(val).encode("ascii")).decode("ascii")


def aes128_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt bytes using AES-128-ECB with PKCS7 padding (iLink CDN media format)."""
    if len(key) != 16:
        raise ValueError("AES-128 key must be exactly 16 bytes")
    cipher = AES.new(key, AES.MODE_ECB)
    return cipher.encrypt(pad(plaintext, AES.block_size))


def aes128_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt AES-128-ECB PKCS7-padded bytes."""
    if len(key) != 16:
        raise ValueError("AES-128 key must be exactly 16 bytes")
    cipher = AES.new(key, AES.MODE_ECB)
    return unpad(cipher.decrypt(ciphertext), AES.block_size)


class ILinkProtocolBackend(ProtocolBackend):
    """Pure-Python client & long-polling bridge for the official WeChat iLink Bot protocol."""

    backend_name = "ilink"

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_ILINK_BASE_URL,
        cdn_url: str = DEFAULT_ILINK_CDN_URL,
        bot_token: str = "",
        state_dir: Path | str | None = None,
        poll_timeout_secs: float = 38.0,
        http_opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.base_url = str(base_url or DEFAULT_ILINK_BASE_URL).strip().rstrip("/")
        self.cdn_url = str(cdn_url or DEFAULT_ILINK_CDN_URL).strip().rstrip("/")
        self.state_dir = Path(
            state_dir or (Path.home() / ".wechat-kit" / "protocol")
        ).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.session_file = self.state_dir / "ilink-session.json"
        self.context_file = self.state_dir / "ilink-context-tokens.json"
        self.poll_timeout_secs = max(5.0, float(poll_timeout_secs or 38.0))
        self._http_opener = http_opener or urllib.request.urlopen
        self._lock = threading.Lock()
        self._bot_token = str(bot_token or "").strip()
        self._sync_buf = ""
        self._context_tokens: Dict[str, str] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self.session_file.is_file():
            try:
                data = json.loads(self.session_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if not self._bot_token:
                        self._bot_token = str(data.get("bot_token") or "").strip()
                    self._sync_buf = str(data.get("sync_buf") or "")
            except Exception:
                pass
        if self.context_file.is_file():
            try:
                cdata = json.loads(self.context_file.read_text(encoding="utf-8"))
                if isinstance(cdata, dict):
                    self._context_tokens = {str(k): str(v) for k, v in cdata.items() if k and v}
            except Exception:
                pass

    def save_session(self, bot_token: Optional[str] = None, extra: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            if bot_token is not None:
                self._bot_token = str(bot_token).strip()
            payload: Dict[str, Any] = {
                "base_url": self.base_url,
                "bot_token": self._bot_token,
                "sync_buf": self._sync_buf,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            if extra:
                payload.update(extra)
            self.session_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            safe_chmod(self.session_file, 0o600)

    def _save_context_token(self, user_id: str, context_token: str) -> None:
        uid = str(user_id or "").strip()
        tok = str(context_token or "").strip()
        if not uid or not tok:
            return
        with self._lock:
            self._context_tokens[uid] = tok
            self.context_file.write_text(
                json.dumps(self._context_tokens, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            safe_chmod(self.context_file, 0o600)

    def get_context_token(self, user_id: str) -> str:
        with self._lock:
            return str(self._context_tokens.get(str(user_id or "").strip()) or "")

    def _headers(self, *, authenticated: bool = True) -> Dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-WECHAT-UIN": generate_wechat_uin_header(),
            "User-Agent": "wechat-kit-ilink/1.0",
        }
        if authenticated and self._bot_token:
            hdrs["AuthorizationType"] = "ilink_bot_token"
            hdrs["Authorization"] = f"Bearer {self._bot_token}"
        return hdrs

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        authenticated: bool = True,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(authenticated=authenticated),
            method=method.upper(),
        )
        with self._http_opener(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {"raw": parsed}

    # ---- QR Login ----

    def get_bot_qrcode(self, bot_type: int = 3) -> Dict[str, Any]:
        """Request a login QR code token & URL."""
        return self._request_json(
            "GET",
            f"/ilink/bot/get_bot_qrcode?bot_type={int(bot_type)}",
            authenticated=False,
            timeout=15.0,
        )

    def get_qrcode_status(self, qrcode: str) -> Dict[str, Any]:
        """Poll mobile QR scan status (`wait` -> `scaned` -> `confirmed`)."""
        q = urllib.parse.quote(str(qrcode or "").strip())
        res = self._request_json(
            "GET",
            f"/ilink/bot/get_qrcode_status?qrcode={q}",
            authenticated=False,
            timeout=20.0,
        )
        status = str(res.get("status") or "").strip().lower()
        token = str(res.get("bot_token") or res.get("token") or "").strip()
        if status == "confirmed" and token:
            self.save_session(
                bot_token=token,
                extra={
                    "ilink_bot_id": str(res.get("ilink_bot_id") or ""),
                    "ilink_user_id": str(res.get("ilink_user_id") or ""),
                },
            )
        return res

    # ---- Long-Polling Receive ----

    def normalize_ilink_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Normalize a single iLink `getupdates` message item into an `inbox_events` dict."""
        if not isinstance(msg, dict):
            return None
        from_user = str(msg.get("from_user_id") or msg.get("from_user") or msg.get("user_id") or "").strip()
        to_user = str(msg.get("to_user_id") or msg.get("to_user") or "").strip()
        msg_id = str(msg.get("message_id") or msg.get("msg_id") or msg.get("seq") or "").strip()
        ctx_tok = str(msg.get("context_token") or "").strip()
        if from_user and ctx_tok:
            self._save_context_token(from_user, ctx_tok)

        # Extract text & media tags from item_list or direct text field
        texts: List[str] = []
        mtypes: List[str] = []
        item_list = msg.get("item_list")
        if isinstance(item_list, list) and item_list:
            for item in item_list:
                if not isinstance(item, dict):
                    continue
                itype = int(item.get("type") or 0)
                if itype == 1 or "text_item" in item:
                    t = str((item.get("text_item") or {}).get("text") or item.get("text") or "").strip()
                    if t:
                        texts.append(t)
                        if "text" not in mtypes:
                            mtypes.append("text")
                elif itype == 2 or "image_item" in item:
                    texts.append("[图片]")
                    if "image" not in mtypes:
                        mtypes.append("image")
                elif itype == 3 or "voice_item" in item:
                    vt = str((item.get("voice_item") or {}).get("text") or "").strip()
                    texts.append(f"[语音] {vt}".strip() if vt else "[语音]")
                    if "voice" not in mtypes:
                        mtypes.append("voice")
                elif itype == 4 or "file_item" in item:
                    fname = str((item.get("file_item") or {}).get("file_name") or "").strip()
                    texts.append(f"[文件: {fname}]" if fname else "[文件]")
                    if "file" not in mtypes:
                        mtypes.append("file")
                elif itype == 5 or "video_item" in item:
                    texts.append("[视频]")
                    if "video" not in mtypes:
                        mtypes.append("video")
        else:
            raw_text = str(msg.get("text") or msg.get("content") or "").strip()
            if raw_text:
                texts.append(raw_text)
                mtypes.append("text")

        content = "\n".join(texts).strip()
        if not from_user and not content:
            return None
        if not mtypes:
            mtypes = ["text"]

        ts_raw = msg.get("create_time_ms") or msg.get("create_time") or 0
        try:
            ts_val = float(ts_raw)
            if ts_val > 10_000_000_000:
                ts_val /= 1000.0
            dt = datetime.fromtimestamp(ts_val, tz=timezone.utc) if ts_val > 0 else datetime.now(timezone.utc)
        except Exception:
            dt = datetime.now(timezone.utc)

        return {
            "message_id": msg_id or f"ilink-{int(time.time() * 1000)}",
            "message_type": "private",
            "msg_type": 1,
            "chat_id": from_user,
            "chat_name": str(msg.get("sender_nickname") or from_user),
            "from_wxid": from_user,
            "to_wxid": to_user,
            "user_id": from_user,
            "sender_nickname": str(msg.get("sender_nickname") or from_user),
            "is_self": False,
            "mentions": [],
            "content": content,
            "message_types": mtypes,
            "event_time": dt.isoformat(timespec="seconds"),
            "local_time": dt.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def poll_updates_once(self) -> List[Dict[str, Any]]:
        """Execute a single `/ilink/bot/getupdates` long-poll request."""
        if not self._bot_token:
            return []
        payload: Dict[str, Any] = {
            "get_updates_buf": self._sync_buf,
            "base_info": {"channel_version": "wechat-kit-1.0"},
        }
        res = self._request_json(
            "POST",
            "/ilink/bot/getupdates",
            payload,
            authenticated=True,
            timeout=self.poll_timeout_secs,
        )
        new_buf = res.get("get_updates_buf")
        if isinstance(new_buf, str) and new_buf and new_buf != self._sync_buf:
            self._sync_buf = new_buf
            self.save_session()

        raw_msgs = res.get("msgs")
        if not isinstance(raw_msgs, list):
            return []
        out: List[Dict[str, Any]] = []
        for m in raw_msgs:
            norm = self.normalize_ilink_message(m)
            if norm is not None:
                out.append(norm)
        return out

    def start_inbound_loop(
        self,
        on_event: Callable[[Dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> Optional[threading.Thread]:
        def _runner() -> None:
            backoff = 1.0
            while not stop_event.is_set():
                try:
                    events = self.poll_updates_once()
                    backoff = 1.0
                    for ev in events:
                        if stop_event.is_set():
                            break
                        on_event(ev)
                except Exception:
                    stop_event.wait(min(backoff, 30.0))
                    backoff = min(backoff * 2.0, 30.0)

        t = threading.Thread(target=_runner, name="ilink-long-poll", daemon=True)
        t.start()
        return t

    # ---- Outbound Send & Typing ----

    def send_typing(self, target_id: str, *, context_token: str = "", status: int = 1) -> Dict[str, Any]:
        ctx = str(context_token or self.get_context_token(target_id)).strip()
        payload = {
            "ilink_user_id": str(target_id),
            "typing_ticket": ctx,
            "status": int(status),
            "base_info": {"channel_version": "wechat-kit-1.0"},
        }
        return self._request_json("POST", "/ilink/bot/sendtyping", payload, authenticated=True, timeout=10.0)

    def send_text(
        self,
        target_id: str,
        text: str,
        *,
        is_group: bool = False,
        at_users: Optional[List[str]] = None,
        context_token: str = "",
    ) -> Dict[str, Any]:
        if not self._bot_token:
            raise RuntimeError("iLink bot_token not configured; run `wx protocol login --backend ilink` first.")
        ctx = str(context_token or self.get_context_token(target_id)).strip()
        client_id = f"wk-{int(time.time() * 1000)}-{secrets.token_hex(4)}"
        payload: Dict[str, Any] = {
            "msg": {
                "from_user_id": "",
                "to_user_id": str(target_id),
                "client_id": client_id,
                "message_type": 2,
                "message_state": 2,
                "context_token": ctx,
                "item_list": [
                    {
                        "type": 1,
                        "text_item": {"text": str(text)},
                    }
                ],
            },
            "base_info": {"channel_version": "wechat-kit-1.0"},
        }
        res = self._request_json("POST", "/ilink/bot/sendmessage", payload, authenticated=True, timeout=20.0)
        return {"ok": True, "backend": self.backend_name, "client_id": client_id, "response": res}

    def get_upload_url(self, file_size: int, media_type: int = 1, raw_file_md5: str = "") -> Dict[str, Any]:
        """Request a signed CDN upload URL from `/ilink/bot/getuploadurl`."""
        payload = {
            "filekey": secrets.token_hex(16),
            "media_type": int(media_type),
            "filesize": int(file_size),
            "rawsize": int(file_size),
            "rawfilemd5": str(raw_file_md5 or ""),
            "aeskey": secrets.token_hex(16),
            "base_info": {"channel_version": "wechat-kit-1.0"},
        }
        return self._request_json("POST", "/ilink/bot/getuploadurl", payload, authenticated=True, timeout=20.0)

    def get_status(self) -> Dict[str, Any]:
        return {
            "ok": bool(self._bot_token),
            "backend": self.backend_name,
            "base_url": self.base_url,
            "logged_in": bool(self._bot_token),
            "known_context_chats": len(self._context_tokens),
            "session_file": str(self.session_file),
        }
