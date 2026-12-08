"""HTTP client for the local wx_channels_download sidecar (default http://127.0.0.1:2022)."""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class ChannelsError(RuntimeError):
    """Raised when the wx_channels_download API is unreachable or returns an error."""

    def __init__(self, message: str, code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.code = code
        self.payload = payload


def _extract_inner_data(resp: Any) -> dict[str, Any]:
    """Unwrap {code, msg, data: {errCode, data: {...}}} or {code, msg, data: {...}}."""
    if not isinstance(resp, dict):
        return {}
    outer = resp.get("data")
    if isinstance(outer, dict):
        if isinstance(outer.get("data"), dict):
            return outer["data"]
        return outer
    return resp


def summarize_channel_feed(obj: dict[str, Any]) -> dict[str, Any]:
    """Normalize a raw Finder feed object into a compact, agent-friendly dict."""
    contact = obj.get("contact") if isinstance(obj.get("contact"), dict) else {}
    desc_obj = obj.get("objectDesc") if isinstance(obj.get("objectDesc"), dict) else {}
    media_list = desc_obj.get("media") if isinstance(desc_obj.get("media"), list) else []
    first = media_list[0] if media_list and isinstance(media_list[0], dict) else {}

    specs = first.get("spec") if isinstance(first.get("spec"), list) else []
    max_spec = specs[0] if specs and isinstance(specs[0], dict) else {}
    duration_sec = first.get("videoPlayLen") or (
        int(max_spec.get("durationMs", 0) / 1000) if max_spec.get("durationMs") else 0
    )

    create_ts = int(obj.get("createtime") or obj.get("createTime") or 0)
    return {
        "id": str(obj.get("id") or ""),
        "nonce_id": str(obj.get("objectNonceId") or ""),
        "author": str(contact.get("nickname") or ""),
        "author_username": str(contact.get("username") or ""),
        "description": str(desc_obj.get("description") or "").strip(),
        "create_time": create_ts,
        "duration_sec": int(duration_sec or 0),
        "file_size": int(first.get("fileSize") or 0),
        "width": int(first.get("width") or 0),
        "height": int(first.get("height") or 0),
        "like_count": int(obj.get("likeCount") or 0),
        "comment_count": int(obj.get("commentCount") or 0),
        "forward_count": int(obj.get("forwardCount") or 0),
        "fav_count": int(obj.get("favCount") or 0),
        "cover_url": str(first.get("coverUrl") or first.get("thumbUrl") or ""),
        "has_decode_key": bool(first.get("decodeKey")),
        "media_count": len(media_list),
    }


class ChannelsClient:
    """Zero-dependency REST client for local wx_channels_download API."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:2022",
        token: str = "",
        timeout: float = 30.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def is_listening(self) -> bool:
        parsed = urllib.parse.urlparse(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        query_items = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        if self.token and "token" not in query_items:
            query_items["token"] = self.token
        qs = urllib.parse.urlencode(query_items)
        url = f"{self.base_url}{path}" + (f"?{qs}" if qs else "")

        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                parsed = json.loads(raw) if raw else {"code": 0, "data": {}}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace").strip()
            raise ChannelsError(f"Channels API HTTP {exc.code} on {path}: {raw}", code=exc.code) from exc
        except urllib.error.URLError as exc:
            raise ChannelsError(
                f"无法连接本地视频号/公众号服务 ({self.base_url}): {exc.reason}。"
                "请先运行 `wx channels status` 或 `wx channels start`。"
            ) from exc
        except json.JSONDecodeError as exc:
            raise ChannelsError(f"Channels API 返回非 JSON 响应: {exc}") from exc

        if isinstance(parsed, dict):
            code = parsed.get("code")
            if code not in (None, 0):
                msg = parsed.get("msg") or "未知错误"
                if "socket" in str(msg).lower() or "初始化" in str(msg):
                    msg = (
                        f"{msg}。请在 Mac 微信里打开一次「视频号」页面（或刷新一下）"
                        "并确认代理已接入 127.0.0.1:2023。"
                    )
                raise ChannelsError(f"Channels API 错误 ({code}): {msg}", code=code, payload=parsed)
        return parsed

    # ---- Channels (视频号) ----

    def search_contacts(self, keyword: str, next_marker: str = "") -> dict[str, Any]:
        resp = self._request(
            "GET",
            "/api/channels/contact/search",
            params={"keyword": keyword, "next_marker": next_marker},
        )
        inner = _extract_inner_data(resp)
        raw_list = inner.get("infoList") or inner.get("list") or []
        contacts = []
        for entry in raw_list:
            c = entry.get("contact") if isinstance(entry, dict) and isinstance(entry.get("contact"), dict) else entry
            if not isinstance(c, dict):
                continue
            contacts.append(
                {
                    "username": str(c.get("username") or ""),
                    "nickname": str(c.get("nickname") or ""),
                    "signature": str(c.get("signature") or ""),
                    "head_url": str(c.get("headUrl") or ""),
                }
            )
        return {
            "contacts": contacts,
            "next_marker": str(inner.get("lastBuff") or inner.get("lastBuffer") or ""),
            "continue_flag": int(inner.get("continueFlag") or 0),
        }

    def contact_feed_list(self, username: str, next_marker: str = "") -> dict[str, Any]:
        resp = self._request(
            "GET",
            "/api/channels/contact/feed/list",
            params={"username": username, "next_marker": next_marker},
        )
        inner = _extract_inner_data(resp)
        objects = inner.get("object") or inner.get("list") or []
        return {
            "raw_objects": objects,
            "feeds": [summarize_channel_feed(o) for o in objects if isinstance(o, dict)],
            "next_marker": str(inner.get("lastBuffer") or ""),
            "continue_flag": int(inner.get("continueFlag") if inner.get("continueFlag") is not None else (1 if inner.get("lastBuffer") else 0)),
        }

    def fetch_all_author_feeds(
        self,
        username: str,
        *,
        limit: int = 0,
        max_pages: int = 50,
        delay: float = 0.6,
    ) -> dict[str, Any]:
        """Paginate through a creator's entire profile feed."""
        seen_ids: set[str] = set()
        raw_objects: list[dict[str, Any]] = []
        feeds: list[dict[str, Any]] = []
        marker = ""
        pages = 0

        while pages < max_pages:
            page_res = self.contact_feed_list(username, next_marker=marker)
            pages += 1
            batch_raw = page_res["raw_objects"]
            added = 0
            for obj in batch_raw:
                if not isinstance(obj, dict):
                    continue
                fid = str(obj.get("id") or "")
                if fid and fid in seen_ids:
                    continue
                if fid:
                    seen_ids.add(fid)
                raw_objects.append(obj)
                feeds.append(summarize_channel_feed(obj))
                added += 1
                if limit > 0 and len(feeds) >= limit:
                    break

            if limit > 0 and len(feeds) >= limit:
                break
            next_marker = page_res["next_marker"]
            if not next_marker or next_marker == marker or page_res["continue_flag"] == 0 or added == 0:
                break
            marker = next_marker
            if delay > 0:
                time.sleep(delay)

        return {
            "username": username,
            "pages_fetched": pages,
            "total": len(feeds),
            "feeds": feeds,
            "raw_objects": raw_objects,
        }

    def feed_profile(self, oid: str, nid: str = "") -> dict[str, Any]:
        return self._request("GET", "/api/channels/feed/profile", params={"oid": oid, "nid": nid})

    def feed_comments(self, oid: str, nid: str = "", next_marker: str = "") -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/channels/feed/comment/list",
            params={"oid": oid, "nid": nid, "next_marker": next_marker},
        )

    def live_replays(self, username: str, next_marker: str = "") -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/channels/live/replay/list",
            params={"username": username, "next_marker": next_marker},
        )

    # ---- Download Tasks ----

    def create_download_tasks(
        self,
        raw_objects: list[dict[str, Any]],
        *,
        download_dir: str = "",
        existing_action: str = "skip",
    ) -> dict[str, Any]:
        items = []
        for obj in raw_objects:
            entry: dict[str, Any] = {
                "platform": "wxchannels",
                "content": obj,
                "config": {"existing_action": existing_action},
            }
            if download_dir:
                entry["download_dir"] = download_dir
            items.append(entry)
        return self._request(
            "POST",
            "/api/v1/download_task/create",
            payload={"objects": items},
            timeout=60.0,
        )

    def list_download_tasks(self, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/download_task/list",
            params={"page": page, "page_size": page_size},
        )

    # ---- Official Accounts (MP) ----

    def mp_list(self, keyword: str = "", page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/mp/list",
            params={"keyword": keyword, "page": page, "page_size": page_size},
        )

    def mp_msg_list(self, biz: str, offset: int = 0, count: int = 10) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/mp/msg/list",
            params={"biz": biz, "offset": offset, "count": count},
        )

    def mp_article_list(self, biz: str) -> dict[str, Any]:
        return self._request("GET", "/api/mp/article/list", params={"biz": biz})
