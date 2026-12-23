"""Bridge HTTP client for local OneBot / Frida bridge (default http://127.0.0.1:58080)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class BridgeError(RuntimeError):
    """Raised when the local OneBot bridge is unreachable or returns an error."""

    def __init__(self, message: str, status_code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class BridgeClient:
    """Thin zero-dependency HTTP client for the local OneBot bridge."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:58080",
        token: str = "MuseBot",
        timeout: float = 30.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        auth: bool = True,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method.upper() == "POST":
            data = b"{}"
            headers["Content-Type"] = "application/json"
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return {"ok": True}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return {"ok": True, "raw": raw}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace").strip()
            parsed: Any = raw
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                pass
            detail = parsed.get("error") or parsed.get("message") if isinstance(parsed, dict) else raw
            raise BridgeError(
                f"Bridge HTTP {exc.code} on {path}: {detail or exc.reason}",
                status_code=exc.code,
                payload=parsed,
            ) from exc
        except urllib.error.URLError as exc:
            raise BridgeError(
                f"无法连接本地 OneBot bridge ({self.base_url}): {exc.reason}。"
                "请先运行 `wx bridge status` 检查服务和 WeChat-Chatter 是否已登录。"
            ) from exc

    # ---- Messaging ----

    def send_message(
        self,
        target_id: str,
        text: str,
        *,
        is_group: bool | None = None,
        at_users: list[str] | None = None,
    ) -> Any:
        group = is_group if is_group is not None else target_id.endswith("@chatroom")
        segments: list[dict[str, Any]] = []
        for wxid in at_users or []:
            segments.append({"type": "at", "data": {"qq": wxid}})
        if text:
            segments.append({"type": "text", "data": {"text": text}})

        if group:
            path = "/send_group_msg"
            body = {"group_id": target_id, "message": segments}
        else:
            path = "/send_private_msg"
            body = {"user_id": target_id, "message": segments}
        return self._request("POST", path, body, timeout=65.0)

    def send_voice(
        self,
        target_id: str,
        pcm16k_b64: str,
        duration_ms: int,
        *,
        is_group: bool | None = None,
    ) -> Any:
        group = is_group if is_group is not None else target_id.endswith("@chatroom")
        segments = [{"type": "voice", "data": {"pcm16k": pcm16k_b64, "duration_ms": duration_ms}}]
        if group:
            return self._request("POST", "/send_group_msg", {"group_id": target_id, "message": segments}, timeout=65.0)
        return self._request("POST", "/send_private_msg", {"user_id": target_id, "message": segments}, timeout=65.0)

    def send_media(
        self,
        target_id: str,
        media_type: str,
        file_spec: str,
        *,
        is_group: bool | None = None,
    ) -> Any:
        """Send image / file / video via OneBot bridge (supports file://, base64://, or http(s)://)."""
        group = is_group if is_group is not None else target_id.endswith("@chatroom")
        segments = [{"type": media_type, "data": {"file": file_spec}}]
        if group:
            return self._request("POST", "/send_group_msg", {"group_id": target_id, "message": segments}, timeout=90.0)
        return self._request("POST", "/send_private_msg", {"user_id": target_id, "message": segments}, timeout=90.0)

    def send_reply(
        self,
        target_id: str,
        text: str,
        *,
        refer_msg_id: str,
        refer_sender: str,
        refer_msg_type: int = 1,
        refer_create_time_ms: int = 0,
        refer_display_name: str = "",
        refer_content: str = "",
        refer_msgsource: str = "",
        is_group: bool | None = None,
    ) -> Any:
        """Send a WeChat quoted reply (引用回复, appmsg type=57) via OneBot bridge."""
        group = is_group if is_group is not None else target_id.endswith("@chatroom")
        seg_type = {1: "text", 3: "image", 43: "video", 49: "file"}.get(int(refer_msg_type or 1), "text")
        refer_seg: dict[str, Any] = {"type": seg_type, "data": {"text": refer_content} if seg_type == "text" else {}}
        reply_msg: dict[str, Any] = {
            "message_id": str(refer_msg_id),
            "user_id": str(refer_sender),
            "group_id": target_id if group else "",
            "time": int(refer_create_time_ms or 0),
            "msg_resource": str(refer_msgsource or ""),
            "sender": {
                "user_id": str(refer_sender),
                "nickname": str(refer_display_name or refer_sender),
            },
            "message": [refer_seg],
        }
        segments = [{"type": "reply", "data": {"text": text, "reply_message": reply_msg}}]
        if group:
            return self._request("POST", "/send_group_msg", {"group_id": target_id, "message": segments}, timeout=65.0)
        return self._request("POST", "/send_private_msg", {"user_id": target_id, "message": segments}, timeout=65.0)

    def send_pat(
        self,
        target_id: str,
        *,
        member_id: str = "",
        is_group: bool | None = None,
    ) -> Any:
        """Send a WeChat pat (拍一拍) to a friend or group member (requires r3PatSend=true)."""
        group = is_group if is_group is not None else target_id.endswith("@chatroom")
        if group:
            segments = [{"type": "pat", "data": {"qq": member_id}}]
            return self._request("POST", "/send_group_msg", {"group_id": target_id, "message": segments}, timeout=30.0)
        segments = [{"type": "pat", "data": {"qq": member_id or target_id}}]
        return self._request("POST", "/send_private_msg", {"user_id": target_id, "message": segments}, timeout=30.0)

    # ---- Inbound media ----

    def fetch_image(self, message_id: str) -> Any:
        return self._request("POST", "/fetch_image", {"message_id": str(message_id)}, timeout=60.0)

    def fetch_voice(self, message_id: str, file_types: list[int] | None = None) -> Any:
        body: dict[str, Any] = {"message_id": str(message_id)}
        if file_types:
            body["file_types"] = file_types
        return self._request("POST", "/fetch_voice", body, timeout=60.0)

    def voice_status(self) -> Any:
        return self._request("GET", "/voice_status", None, timeout=15.0)

    # ---- Moments (SNS) ----

    def sns_status(self) -> Any:
        return self._request("POST", "/sns/status", {}, timeout=15.0)

    def sns_timeline(
        self,
        *,
        limit: int = 20,
        refresh: bool = False,
        max_id: str = "",
        first_page_md5: str = "",
        session: str = "",
    ) -> Any:
        body: dict[str, Any] = {"limit": limit, "refresh": refresh}
        if max_id:
            body["max_id"] = max_id
        if first_page_md5:
            body["first_page_md5"] = first_page_md5
        if session:
            body["session"] = session
        return self._request("POST", "/sns/timeline", body, timeout=30.0)

    def sns_sync(self, wait_ms: int = 0) -> Any:
        return self._request("POST", "/sns/sync", {"wait_ms": wait_ms}, timeout=30.0)

    def sns_detail(self, post_id: str) -> Any:
        return self._request("POST", "/sns/detail", {"post_id": str(post_id)}, timeout=30.0)

    def sns_media(self, post_id: str, media_index: int = 0, variant: str = "full") -> Any:
        return self._request(
            "POST",
            "/sns/media",
            {"post_id": str(post_id), "media_index": media_index, "variant": variant},
            timeout=60.0,
        )

    def sns_post(
        self,
        text: str,
        *,
        visibility: str = "public",
        visible_user_ids: list[str] | None = None,
        confirm: bool = True,
    ) -> Any:
        body: dict[str, Any] = {
            "text": text,
            "visibility": visibility,
            "confirm": confirm,
        }
        if visible_user_ids:
            body["visible_user_ids"] = visible_user_ids
        return self._request("POST", "/sns/post", body, timeout=30.0)

    def sns_comment(
        self,
        post_id: str,
        text: str,
        *,
        reply_comment_id: str = "",
        confirm: bool = True,
    ) -> Any:
        body: dict[str, Any] = {
            "post_id": str(post_id),
            "text": text,
            "confirm": confirm,
        }
        if reply_comment_id:
            body["reply_comment_id"] = str(reply_comment_id)
        return self._request("POST", "/sns/comment", body, timeout=30.0)

    def sns_like(self, post_id: str, *, confirm: bool = True) -> Any:
        return self._request(
            "POST",
            "/sns/like",
            {"post_id": str(post_id), "confirm": confirm},
            timeout=30.0,
        )

    # ---- Health / Debug ----

    def is_listening(self) -> bool:
        """Check whether the local bridge TCP port is accepting connections."""
        import socket
        from urllib.parse import urlparse

        parsed = urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False
