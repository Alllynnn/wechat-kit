"""Abstract ProtocolBackend and local OneBot-compatible HTTP bridge server."""

from __future__ import annotations

import abc
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

from .inbox_store import InboxStore


class ProtocolBackend(abc.ABC):
    """Unified interface implemented by Official iLink and iPad Pad protocol backends."""

    backend_name: str = "generic"

    @abc.abstractmethod
    def send_text(
        self,
        target_id: str,
        text: str,
        *,
        is_group: bool = False,
        at_users: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Send a plain text message (with optional group @mentions)."""

    def send_media(
        self,
        target_id: str,
        media_type: str,
        file_spec: str,
        *,
        is_group: bool = False,
    ) -> Dict[str, Any]:
        """Send image / file / video / voice via protocol backend."""
        raise NotImplementedError(f"{self.backend_name} backend does not support media type '{media_type}'")

    def handle_inbound_webhook(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Normalize an inbound HTTP webhook payload into zero or more inbox_events dicts."""
        return []

    def start_inbound_loop(
        self,
        on_event: Callable[[Dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> Optional[threading.Thread]:
        """Optional background pull loop (used by iLink long-polling)."""
        return None

    @abc.abstractmethod
    def get_status(self) -> Dict[str, Any]:
        """Return health & session metadata for `/get_status` and `wx protocol status`."""


def _parse_onebot_segments(message: Any) -> Tuple[str, List[str], List[Tuple[str, str]]]:
    """Parse OneBot v11 message segments into `(text, at_users, media_items)`."""
    if isinstance(message, str):
        return message, [], []
    if not isinstance(message, list):
        return str(message or ""), [], []
    texts: List[str] = []
    at_users: List[str] = []
    media_items: List[Tuple[str, str]] = []
    for seg in message:
        if isinstance(seg, str):
            texts.append(seg)
            continue
        if not isinstance(seg, dict):
            continue
        stype = str(seg.get("type") or "").strip().lower()
        data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if stype == "text":
            t = str(data.get("text") or "")
            if t:
                texts.append(t)
        elif stype == "at":
            qq = str(data.get("qq") or data.get("user_id") or "").strip()
            if qq:
                at_users.append(qq)
        elif stype in ("image", "file", "video", "voice", "record"):
            file_spec = str(data.get("file") or data.get("url") or data.get("pcm16k") or "").strip()
            if file_spec:
                media_items.append((stype, file_spec))
    return "".join(texts), at_users, media_items


class ProtocolBridgeServer:
    """Local OneBot-compatible HTTP bridge (`127.0.0.1:58080`) backed by any ProtocolBackend.

    Allows `wx send`, `wx send-image`, `wx send-file`, `wx daemon`, and `lark-doppel`
    to run identically on Windows, Linux, and macOS without a hooked desktop WeChat client.
    """

    def __init__(
        self,
        backend: ProtocolBackend,
        inbox_store: InboxStore,
        *,
        host: str = "127.0.0.1",
        port: int = 58080,
        token: str = "MuseBot",
        webhook_path: str = "/webhook/pad",
    ) -> None:
        self.backend = backend
        self.inbox_store = inbox_store
        self.host = host
        self.port = int(port)
        self.token = str(token or "")
        self.webhook_path = webhook_path
        self._stop_event = threading.Event()
        self._inbound_thread: Optional[threading.Thread] = None
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._server_thread: Optional[threading.Thread] = None

    def _check_auth(self, headers: Any) -> bool:
        if not self.token:
            return True
        auth = str(headers.get("Authorization") or "").strip()
        if auth == f"Bearer {self.token}" or auth == self.token:
            return True
        return False

    def _make_handler(self):
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> Dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 16 * 1024 * 1024))
                try:
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                    return data if isinstance(data, dict) else {}
                except json.JSONDecodeError:
                    return {}

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path in ("/get_status", "/health"):
                    st = bridge.backend.get_status()
                    st.setdefault("ok", True)
                    st["protocol_bridge"] = True
                    st["backend"] = bridge.backend.backend_name
                    st["inbox_events_count"] = bridge.inbox_store.count_events()
                    self._send_json(200, st)
                    return
                self._send_json(404, {"ok": False, "error": f"unknown endpoint: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == bridge.webhook_path:
                    payload = self._read_json()
                    try:
                        events = bridge.backend.handle_inbound_webhook(payload)
                        inserted = []
                        for ev in events:
                            rid = bridge.inbox_store.insert_event(ev)
                            if rid is not None:
                                inserted.append(rid)
                        self._send_json(
                            200,
                            {"ok": True, "received": len(events), "inserted": len(inserted), "ids": inserted},
                        )
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return

                if not bridge._check_auth(self.headers):
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return

                if path in ("/send_private_msg", "/send_group_msg"):
                    body = self._read_json()
                    is_group = path == "/send_group_msg"
                    target = str(body.get("group_id") if is_group else body.get("user_id") or "").strip()
                    if not target:
                        self._send_json(400, {"ok": False, "error": "missing user_id/group_id"})
                        return
                    text, at_users, media_items = _parse_onebot_segments(body.get("message"))
                    try:
                        results: List[Dict[str, Any]] = []
                        if text:
                            results.append(
                                bridge.backend.send_text(
                                    target,
                                    text,
                                    is_group=is_group,
                                    at_users=at_users or None,
                                )
                            )
                        for mtype, fspec in media_items:
                            results.append(
                                bridge.backend.send_media(target, mtype, fspec, is_group=is_group)
                            )
                        if not results:
                            self._send_json(400, {"ok": False, "error": "empty message payload"})
                            return
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "retcode": 0,
                                "data": results[0] if len(results) == 1 else {"results": results},
                            },
                        )
                    except NotImplementedError as exc:
                        self._send_json(501, {"ok": False, "error": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return

                self._send_json(404, {"ok": False, "error": f"unknown endpoint: {path}"})

        return _Handler

    def start(self, *, background: bool = False) -> Tuple[str, int]:
        self._stop_event.clear()
        self._inbound_thread = self.backend.start_inbound_loop(
            lambda ev: self.inbox_store.insert_event(ev),
            self._stop_event,
        )
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        bound_host, bound_port = self._httpd.server_address[:2]
        if background:
            self._server_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
            self._server_thread.start()
        else:
            try:
                self._httpd.serve_forever()
            finally:
                self.stop()
        return str(bound_host), int(bound_port)

    def stop(self) -> None:
        self._stop_event.set()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._server_thread is not None:
            self._server_thread.join(timeout=3.0)
            self._server_thread = None
        if self._inbound_thread is not None:
            self._inbound_thread.join(timeout=3.0)
            self._inbound_thread = None
