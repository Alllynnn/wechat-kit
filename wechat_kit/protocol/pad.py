"""Universal iPad Protocol adapter (GeWeChat & WeChatPadPro compatible).

Translates standard OneBot HTTP calls (`wx send`, `wx send-image`, `wx send-file`)
to self-hosted Pad protocol APIs and normalizes inbound Pad webhooks into `inbox.db`.
Cross-platform across Windows, Linux, and macOS (zero desktop client hook required).
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .base import ProtocolBackend


def _extract_wx_str(val: Any) -> str:
    """Extract string from GeWeChat's `{"string": "..."}` wrapper or plain str."""
    if isinstance(val, dict):
        return str(val.get("string") or val.get("str") or "").strip()
    return str(val or "").strip()


class PadProtocolBackend(ProtocolBackend):
    """Adapter for self-hosted WeChat iPad protocol servers (`gewechat` / `wechatpadpro`)."""

    def __init__(
        self,
        *,
        profile: str = "gewechat",
        base_url: str = "http://127.0.0.1:2531",
        token: str = "",
        app_id: str = "",
        self_wxid: str = "",
        custom_endpoints: Optional[Dict[str, str]] = None,
        http_opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.profile = str(profile or "gewechat").strip().lower()
        if self.profile not in ("gewechat", "wechatpadpro", "custom"):
            self.profile = "gewechat"
        self.backend_name = f"pad:{self.profile}"
        self.base_url = str(base_url or "http://127.0.0.1:2531").strip().rstrip("/")
        self.token = str(token or "").strip()
        self.app_id = str(app_id or "").strip()
        self.self_wxid = str(self_wxid or "").strip()
        self.custom_endpoints = dict(custom_endpoints or {})
        self._http_opener = http_opener or urllib.request.urlopen

    def _endpoint(self, key: str, default_path: str) -> str:
        return str(self.custom_endpoints.get(key) or default_path)

    def _headers(self) -> Dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "wechat-kit-pad-adapter/1.0",
        }
        if self.token:
            if self.profile == "gewechat":
                hdrs["X-GEWE-TOKEN"] = self.token
            else:
                hdrs["Authorization"] = f"Bearer {self.token}"
                hdrs["X-API-KEY"] = self.token
        return hdrs

    def _post_json(self, path: str, payload: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        if self.profile == "wechatpadpro" and self.token and "key=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}key={urllib.parse.quote(self.token)}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        with self._http_opener(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {"raw": parsed}

    # ---- QR Login Helpers ----

    def get_login_qrcode(self) -> Dict[str, Any]:
        if self.profile == "gewechat":
            path = self._endpoint("login_qr", "/v2/api/login/getLoginQrCode")
            return self._post_json(path, {"appId": self.app_id})
        path = self._endpoint("login_qr", "/login/GetLoginQrCodeNew")
        return self._post_json(path, {"Check": False})

    def check_login_status(self, uuid: str = "") -> Dict[str, Any]:
        if self.profile == "gewechat":
            path = self._endpoint("login_check", "/v2/api/login/checkLogin")
            return self._post_json(path, {"appId": self.app_id, "uuid": uuid})
        path = self._endpoint("login_check", "/login/CheckLoginStatus")
        return self._post_json(path, {"uuid": uuid})

    # ---- Outbound Messaging ----

    def send_text(
        self,
        target_id: str,
        text: str,
        *,
        is_group: bool = False,
        at_users: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if self.profile == "gewechat":
            path = self._endpoint("send_text", "/v2/api/message/postText")
            payload: Dict[str, Any] = {
                "appId": self.app_id,
                "toWxid": str(target_id),
                "content": str(text),
            }
            if at_users:
                payload["ats"] = ",".join(str(u) for u in at_users if u)
            res = self._post_json(path, payload)
            return {"ok": True, "backend": self.backend_name, "response": res}

        # WeChatPadPro / custom profile
        path = self._endpoint("send_text", "/message/SendTextMessage")
        msg_item: Dict[str, Any] = {
            "ToUserName": str(target_id),
            "TextContent": str(text),
            "MsgType": 1,
        }
        if at_users:
            msg_item["AtWxIDList"] = [str(u) for u in at_users if u]
        res = self._post_json(path, {"MsgItem": [msg_item]})
        return {"ok": True, "backend": self.backend_name, "response": res}

    def send_media(
        self,
        target_id: str,
        media_type: str,
        file_spec: str,
        *,
        is_group: bool = False,
    ) -> Dict[str, Any]:
        mtype = str(media_type or "").strip().lower()
        if self.profile == "gewechat":
            if mtype == "image":
                path = self._endpoint("send_image", "/v2/api/message/postImage")
                res = self._post_json(path, {"appId": self.app_id, "toWxid": str(target_id), "imgUrl": file_spec})
                return {"ok": True, "backend": self.backend_name, "response": res}
            if mtype == "file":
                path = self._endpoint("send_file", "/v2/api/message/postFile")
                res = self._post_json(
                    path,
                    {"appId": self.app_id, "toWxid": str(target_id), "fileUrl": file_spec, "fileName": file_spec.rsplit("/", 1)[-1]},
                )
                return {"ok": True, "backend": self.backend_name, "response": res}
            if mtype == "video":
                path = self._endpoint("send_video", "/v2/api/message/postVideo")
                res = self._post_json(path, {"appId": self.app_id, "toWxid": str(target_id), "videoUrl": file_spec})
                return {"ok": True, "backend": self.backend_name, "response": res}
            raise NotImplementedError(f"gewechat profile does not support media type '{mtype}'")

        # WeChatPadPro profile
        if mtype == "image":
            path = self._endpoint("send_image", "/message/SendImageMessage")
            res = self._post_json(
                path,
                {"MsgItem": [{"ToUserName": str(target_id), "ImageContent": file_spec, "MsgType": 3}]},
            )
            return {"ok": True, "backend": self.backend_name, "response": res}
        raise NotImplementedError(f"{self.backend_name} does not support media type '{mtype}'")

    # ---- Inbound Webhook Normalization ----

    def handle_inbound_webhook(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Normalize GeWeChat or WeChatPadPro inbound webhook JSON into `inbox_events` rows."""
        if not isinstance(payload, dict):
            return []
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if not isinstance(data, dict):
            return []

        from_wxid = _extract_wx_str(data.get("fromWxid") or data.get("FromUserName") or data.get("from_wxid"))
        to_wxid = _extract_wx_str(data.get("toWxid") or data.get("ToUserName") or data.get("to_wxid"))
        room_wxid = _extract_wx_str(data.get("roomWxid") or data.get("room_wxid"))
        raw_content = _extract_wx_str(data.get("content") or data.get("Content"))
        msg_id = str(data.get("newMsgId") or data.get("msgId") or data.get("MsgId") or data.get("message_id") or "").strip()
        msg_type_int = int(data.get("msgType") or data.get("MsgType") or payload.get("type") or 1)

        if not from_wxid and not room_wxid:
            return []

        is_group = bool(room_wxid.endswith("@chatroom") or from_wxid.endswith("@chatroom") or to_wxid.endswith("@chatroom"))
        if room_wxid.endswith("@chatroom"):
            chat_id = room_wxid
        elif from_wxid.endswith("@chatroom"):
            chat_id = from_wxid
        elif to_wxid.endswith("@chatroom"):
            chat_id = to_wxid
        else:
            chat_id = to_wxid if (self.self_wxid and from_wxid == self.self_wxid) else from_wxid

        sender_wxid = from_wxid
        content = raw_content
        # In group chats, WeChat Pad protocols often prefix content with "<sender_wxid>:\n<text>"
        if is_group and ":\n" in content:
            prefix, rest = content.split(":\n", 1)
            if prefix and len(prefix) <= 64 and " " not in prefix:
                sender_wxid = prefix.strip()
                content = rest

        is_self = bool(self.self_wxid and sender_wxid == self.self_wxid)
        if not is_group and is_self and to_wxid:
            chat_id = to_wxid

        # Map WeChat numeric msgType to message_types tags
        mtype_map = {
            1: ("text", content),
            3: ("image", content or "[图片]"),
            34: ("voice", content or "[语音]"),
            43: ("video", content or "[视频]"),
            49: ("file", content or "[链接/文件]"),
        }
        mtag, display_content = mtype_map.get(msg_type_int, ("text", content))

        ts_raw = data.get("createTime") or data.get("CreateTime") or 0
        try:
            ts_val = float(ts_raw)
            if ts_val > 10_000_000_000:
                ts_val /= 1000.0
            dt = datetime.fromtimestamp(ts_val, tz=timezone.utc) if ts_val > 0 else datetime.now(timezone.utc)
        except Exception:
            dt = datetime.now(timezone.utc)

        return [
            {
                "message_id": msg_id or f"pad-{int(dt.timestamp() * 1000)}",
                "message_type": "group" if is_group else "private",
                "msg_type": msg_type_int,
                "chat_id": chat_id,
                "chat_name": str(data.get("roomName") or data.get("chatName") or chat_id),
                "from_wxid": from_wxid,
                "to_wxid": to_wxid,
                "user_id": sender_wxid,
                "sender_nickname": str(data.get("senderNickname") or data.get("pushContent") or sender_wxid),
                "is_self": is_self,
                "mentions": [],
                "content": display_content,
                "message_types": [mtag],
                "event_time": dt.isoformat(timespec="seconds"),
                "local_time": dt.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
            }
        ]

    def get_status(self) -> Dict[str, Any]:
        return {
            "ok": bool(self.base_url),
            "backend": self.backend_name,
            "profile": self.profile,
            "base_url": self.base_url,
            "app_id_configured": bool(self.app_id),
            "token_configured": bool(self.token),
        }
