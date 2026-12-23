"""微信入站文件 / 图片 / 视频 / 语音统一接收与定位引擎。"""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import shutil
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bridge_client import BridgeError
from .contacts import get_contact_names
from .inbox_daemon import DEFAULT_INBOX_DB
from .messages import _find_msg_tables_for_user, _split_msg_type, decompress_content

_XML_UNSAFE_RE = re.compile(r"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_HARDLINK_TABLES = {
    "file": ("file_hardlink_info_v4", "file"),
    "image": ("image_hardlink_info_v4", "attach"),
    "video": ("video_hardlink_info_v4", "video"),
}


def format_size(size: int) -> str:
    n = int(size or 0)
    if n < 1024:
        return f"{n}B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f}KB"
    return f"{n / (1024 * 1024):.1f}MB"


def format_ts(ts: int) -> str:
    if not ts:
        return ""
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def parse_appmsg_file_xml(xml_text: str) -> Optional[Dict[str, Any]]:
    """安全解析微信 <appmsg> XML，提取文件名、扩展名、大小、md5 与类型。"""
    raw = str(xml_text or "").strip()
    if not raw or "<appmsg" not in raw:
        return None
    idx = raw.find("<msg")
    if idx < 0:
        idx = raw.find("<appmsg")
    snippet = raw[idx : idx + 24000] if idx >= 0 else raw[:24000]
    if _XML_UNSAFE_RE.search(snippet):
        return None
    try:
        root = ET.fromstring(snippet)
    except ET.ParseError:
        return None
    appmsg = root if root.tag == "appmsg" else root.find(".//appmsg")
    if appmsg is None:
        return None

    def _txt(node: Optional[ET.Element], path: str) -> str:
        if node is None:
            return ""
        el = node.find(path)
        return (el.text or "").strip() if el is not None and el.text else ""

    app_type_raw = _txt(appmsg, "type")
    try:
        app_type = int(app_type_raw) if app_type_raw else 0
    except ValueError:
        app_type = 0
    title = _txt(appmsg, "title")
    attach = appmsg.find("appattach")
    total_len_raw = _txt(attach, "totallen")
    try:
        total_len = int(total_len_raw) if total_len_raw else 0
    except ValueError:
        total_len = 0
    file_ext = _txt(attach, "fileext").lstrip(".").lower()
    if not file_ext and title and "." in title:
        file_ext = os.path.splitext(title)[1].lstrip(".").lower()
    md5 = _txt(appmsg, "md5").lower() or _txt(attach, "md5").lower()
    return {
        "app_type": app_type,
        "title": title,
        "file_ext": file_ext,
        "total_len": total_len,
        "md5": md5,
    }


def _resolve_hardlink_disk_path(base_dir: str, kind: str, dir1: str, dir2: str, file_name: str) -> str:
    sub = _HARDLINK_TABLES[kind][1]
    candidates = []
    if kind == "image":
        candidates.extend(
            [
                os.path.join(base_dir, "msg", "attach", dir1, dir2, "Img", file_name),
                os.path.join(base_dir, "msg", "attach", dir1, dir2, file_name),
                os.path.join(base_dir, "msg", "attach", dir1, file_name),
            ]
        )
    else:
        candidates.extend(
            [
                os.path.join(base_dir, "msg", sub, dir1, file_name),
                os.path.join(base_dir, "msg", sub, dir1, dir2, file_name),
                os.path.join(base_dir, "msg", sub, dir2, file_name),
            ]
        )
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return candidates[0] if candidates else ""


def find_file_on_disk(
    wechat_base_dir: str,
    file_name: str = "",
    *,
    md5: str = "",
    create_time: int = 0,
    hardlink_db_path: Optional[str] = None,
    kind: str = "file",
) -> Optional[str]:
    """按 hardlink.db（md5 / 文件名）与本地 msg/file/<YYYY-MM> 目录查找微信落盘文件。"""
    base = str(wechat_base_dir or "").strip()
    if not base:
        return None
    md5_l = str(md5 or "").strip().lower()
    fname_clean = os.path.basename(str(file_name or "").strip())

    # 1. 优先查 hardlink.db（精确 md5 或文件名）
    if hardlink_db_path and os.path.isfile(hardlink_db_path) and kind in _HARDLINK_TABLES:
        tbl = _HARDLINK_TABLES[kind][0]
        conn = sqlite3.connect(hardlink_db_path)
        try:
            d2i = {r[0]: r[1] for r in conn.execute("SELECT rowid, username FROM dir2id").fetchall()}
            rows = []
            if md5_l:
                rows = conn.execute(
                    f"SELECT file_name, dir1, dir2 FROM {tbl} WHERE lower(md5) = ? ORDER BY modify_time DESC LIMIT 5",
                    (md5_l,),
                ).fetchall()
            if not rows and fname_clean:
                rows = conn.execute(
                    f"SELECT file_name, dir1, dir2 FROM {tbl} WHERE file_name = ? ORDER BY modify_time DESC LIMIT 5",
                    (fname_clean,),
                ).fetchall()
            for r_fname, d1, d2 in rows:
                d1s = d2i.get(d1, str(d1))
                d2s = d2i.get(d2, str(d2))
                cand = _resolve_hardlink_disk_path(base, kind, d1s, d2s, r_fname or fname_clean)
                if cand and os.path.isfile(cand):
                    return cand
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    # 2. 直接扫描本地 msg/file/<YYYY-MM>/（兼容微信刚接收还没刷进 hardlink.db 或重名后缀 foo(1).ext）
    if fname_clean and kind == "file":
        msg_file_root = Path(base) / "msg" / "file"
        if msg_file_root.is_dir():
            month_dirs = sorted([d for d in msg_file_root.iterdir() if d.is_dir()], reverse=True)
            if create_time > 0:
                ym = datetime.datetime.fromtimestamp(int(create_time)).strftime("%Y-%m")
                month_dirs.sort(key=lambda d: (0 if d.name == ym else 1, d.name), reverse=False)
            stem, ext = os.path.splitext(fname_clean)
            for mdir in month_dirs[:6]:
                exact = mdir / fname_clean
                if exact.is_file():
                    return str(exact)
                # 兼容微信自动去重命名（如 报告(1).pdf）
                for child in mdir.iterdir():
                    if not child.is_file():
                        continue
                    if child.name == fname_clean:
                        return str(child)
                    if ext and child.suffix.lower() == ext.lower() and child.stem.startswith(f"{stem}("):
                        return str(child)

    return None


def _safe_copy_to_out_dir(src_path: str, out_dir: str, preferred_name: str = "") -> str:
    dest_dir = Path(out_dir).expanduser().resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    raw_name = os.path.basename(preferred_name or os.path.basename(src_path)) or "wechat_file"
    safe_name = re.sub(r"[/\\\x00]", "_", raw_name)
    dest = dest_dir / safe_name
    if dest.exists() and os.path.abspath(str(dest)) != os.path.abspath(src_path):
        stem, ext = os.path.splitext(safe_name)
        idx = 1
        while (dest_dir / f"{stem}_{idx}{ext}").exists():
            idx += 1
        dest = dest_dir / f"{stem}_{idx}{ext}"
    if os.path.abspath(str(dest)) != os.path.abspath(src_path):
        shutil.copy2(src_path, dest)
    return str(dest)


def _lookup_inbox_event_by_msg_id(message_id: str, inbox_db_path: Path = DEFAULT_INBOX_DB) -> Optional[Dict[str, Any]]:
    if not message_id:
        return None
    try:
        if not inbox_db_path.is_file():
            return None
    except OSError:
        return None
    con = sqlite3.connect(f"file:{inbox_db_path}?mode=ro", uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "SELECT * FROM inbox_events WHERE message_id = ? ORDER BY id DESC LIMIT 1",
            (str(message_id),),
        ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None
    finally:
        con.close()


def _query_chat_media_rows(
    app: Any,
    chat_id: str,
    *,
    kind: str = "file",
    limit: int = 30,
    target_server_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    tables = _find_msg_tables_for_user(chat_id, app.msg_db_keys, app.cache)
    if not tables:
        return []
    hardlink_db = app.cache.get("hardlink/hardlink.db")
    base_dir = str(app.cfg.get("wechat_base_dir") or "")
    names = get_contact_names(app.cache, app.decrypted_dir)
    chat_name = "文件传输助手" if chat_id == "filehelper" else names.get(chat_id, chat_id)

    results: List[Dict[str, Any]] = []
    for tbl in tables:
        conn = sqlite3.connect(tbl["db_path"])
        try:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info([{tbl['table_name']}])").fetchall()}
            svr_col = "server_id" if "server_id" in cols else ("local_id" if "local_id" in cols else "0")
            if target_server_id and "server_id" in cols:
                sql = (
                    f"SELECT local_id, {svr_col}, local_type, create_time, message_content, WCDB_CT_message_content "
                    f"FROM [{tbl['table_name']}] WHERE CAST(server_id AS TEXT) = ? ORDER BY create_time DESC LIMIT 5"
                )
                rows = conn.execute(sql, (str(target_server_id),)).fetchall()
            else:
                sql = (
                    f"SELECT local_id, {svr_col}, local_type, create_time, message_content, WCDB_CT_message_content "
                    f"FROM [{tbl['table_name']}] ORDER BY create_time DESC LIMIT ?"
                )
                rows = conn.execute(sql, (max(limit * 6, 80),)).fetchall()

            for local_id, svr_id, ltype, ctime, content_raw, ct in rows:
                base_type, sub_type = _split_msg_type(ltype)
                item_kind = ""
                if base_type == 49 and sub_type in (0, 6):
                    item_kind = "file"
                elif base_type == 3:
                    item_kind = "image"
                elif base_type == 43:
                    item_kind = "video"
                elif base_type == 34:
                    item_kind = "voice"
                else:
                    continue

                if kind != "all" and item_kind != kind:
                    continue

                text = decompress_content(content_raw, ct)
                # 群消息正文前面可能带 "wxid_xxx:\n<msg>..."
                if item_kind == "file":
                    meta = parse_appmsg_file_xml(text)
                    if not meta or meta.get("app_type") != 6:
                        continue
                    fname = meta["title"]
                    fext = meta["file_ext"]
                    fsize = meta["total_len"]
                    md5 = meta["md5"]
                    disk_path = find_file_on_disk(
                        base_dir, fname, md5=md5, create_time=int(ctime or 0), hardlink_db_path=hardlink_db, kind="file"
                    )
                    results.append(
                        {
                            "kind": "file",
                            "file_name": fname,
                            "file_ext": fext,
                            "file_size": fsize,
                            "size_human": format_size(fsize),
                            "md5": md5,
                            "path": disk_path or "",
                            "exists": bool(disk_path and os.path.isfile(disk_path)),
                            "chat_id": chat_id,
                            "chat_name": chat_name,
                            "message_id": str(svr_id or local_id),
                            "local_id": int(local_id or 0),
                            "create_time": int(ctime or 0),
                            "time": format_ts(int(ctime or 0)),
                        }
                    )
                else:
                    results.append(
                        {
                            "kind": item_kind,
                            "file_name": f"{item_kind}_{svr_id or local_id}",
                            "file_ext": "",
                            "file_size": 0,
                            "size_human": "",
                            "md5": "",
                            "path": "",
                            "exists": False,
                            "chat_id": chat_id,
                            "chat_name": chat_name,
                            "message_id": str(svr_id or local_id),
                            "local_id": int(local_id or 0),
                            "create_time": int(ctime or 0),
                            "time": format_ts(int(ctime or 0)),
                        }
                    )
                if len(results) >= limit:
                    break
        except sqlite3.OperationalError:
            continue
        finally:
            conn.close()
        if len(results) >= limit:
            break

    results.sort(key=lambda x: int(x.get("create_time") or 0), reverse=True)
    return results[:limit]


def _query_hardlink_latest(
    app: Any,
    *,
    kind: str = "file",
    query: Optional[str] = None,
    ext: Optional[str] = None,
    limit: int = 20,
    exists_only: bool = True,
) -> List[Dict[str, Any]]:
    hardlink_db = app.cache.get("hardlink/hardlink.db")
    if not hardlink_db:
        return []
    base_dir = str(app.cfg.get("wechat_base_dir") or "")
    names = get_contact_names(app.cache, app.decrypted_dir)
    hash_to_chat = {hashlib.md5(u.encode("utf-8")).hexdigest().lower(): (u, d) for u, d in names.items()}
    kinds = ["file", "image", "video"] if kind == "all" else ([kind] if kind in _HARDLINK_TABLES else ["file"])
    q_l = query.lower() if query else None
    ext_l = ext.lower().lstrip(".") if ext else None

    conn = sqlite3.connect(hardlink_db)
    out: List[Dict[str, Any]] = []
    try:
        d2i = {r[0]: r[1] for r in conn.execute("SELECT rowid, username FROM dir2id").fetchall()}
        for k in kinds:
            tbl = _HARDLINK_TABLES[k][0]
            try:
                rows = conn.execute(
                    f"SELECT md5, file_name, file_size, modify_time, dir1, dir2 FROM {tbl} ORDER BY modify_time DESC LIMIT 300"
                ).fetchall()
            except sqlite3.OperationalError:
                continue
            for md5, fname, fsize, mtime, d1, d2 in rows:
                fname = fname or ""
                if q_l and q_l not in fname.lower():
                    continue
                fext = os.path.splitext(fname)[1].lstrip(".").lower()
                if ext_l and fext != ext_l:
                    continue
                d1s = d2i.get(d1, str(d1))
                d2s = d2i.get(d2, str(d2))
                chat_id, chat_name = hash_to_chat.get(str(d1s).lower(), ("", ""))
                path = _resolve_hardlink_disk_path(base_dir, k, d1s, d2s, fname)
                exists = bool(path and os.path.isfile(path))
                if exists_only and not exists:
                    continue
                out.append(
                    {
                        "kind": k,
                        "file_name": fname,
                        "file_ext": fext,
                        "file_size": int(fsize or 0),
                        "size_human": format_size(int(fsize or 0)),
                        "md5": str(md5 or ""),
                        "path": path,
                        "exists": exists,
                        "chat_id": chat_id,
                        "chat_name": chat_name,
                        "message_id": "",
                        "create_time": int(mtime or 0),
                        "time": format_ts(int(mtime or 0)),
                    }
                )
    finally:
        conn.close()
    out.sort(key=lambda x: int(x.get("create_time") or 0), reverse=True)
    return out[:limit]


def fetch_wechat_file(
    app: Any,
    *,
    message_id: Optional[str] = None,
    chat: Optional[str] = None,
    query: Optional[str] = None,
    ext: Optional[str] = None,
    kind: str = "file",
    out_dir: Optional[str] = None,
    inbox_db_path: Path = DEFAULT_INBOX_DB,
) -> Dict[str, Any]:
    """统一接收/拉取微信聊天文件、图片、视频或语音，返回可读本地路径。"""
    app.ensure_db()

    resolved_chat = ""
    if chat:
        resolved_chat = app.try_resolve_username(chat) or chat

    inbox_row = _lookup_inbox_event_by_msg_id(message_id, inbox_db_path) if message_id else None
    if inbox_row and not resolved_chat:
        resolved_chat = str(inbox_row.get("chat_id") or "")

    # 1. 若通过 message_id 指定且属于图片/语音，支持直接走 bridge 按需拉取解密
    if message_id:
        inferred_kind = kind
        if inbox_row:
            mt = int(inbox_row.get("msg_type") or 0)
            if mt == 3:
                inferred_kind = "image"
            elif mt == 34:
                inferred_kind = "voice"
            elif mt == 43:
                inferred_kind = "video"
            elif mt == 49:
                inferred_kind = "file"

        if inferred_kind == "image":
            try:
                resp = app.bridge.fetch_image(str(message_id))
                data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else resp
                img_path = ""
                if isinstance(data, dict):
                    img_path = str(data.get("path") or data.get("file_path") or data.get("image_path") or "")
                exists = bool(img_path and os.path.isfile(img_path))
                copied = _safe_copy_to_out_dir(img_path, out_dir) if (exists and out_dir) else ""
                return {
                    "ok": exists,
                    "kind": "image",
                    "file_name": os.path.basename(img_path) if img_path else "",
                    "path": img_path,
                    "exists": exists,
                    "copied_to": copied,
                    "chat_id": resolved_chat,
                    "message_id": str(message_id),
                    "bridge_response": resp,
                }
            except BridgeError as exc:
                return {"ok": False, "kind": "image", "message_id": str(message_id), "error": str(exc)}

        if inferred_kind == "voice":
            try:
                resp = app.bridge.fetch_voice(str(message_id))
                data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else resp
                vpath = ""
                if isinstance(data, dict):
                    vpath = str(data.get("path") or data.get("file_path") or "")
                exists = bool(vpath and os.path.isfile(vpath))
                copied = _safe_copy_to_out_dir(vpath, out_dir) if (exists and out_dir) else ""
                return {
                    "ok": exists,
                    "kind": "voice",
                    "file_name": os.path.basename(vpath) if vpath else "",
                    "path": vpath,
                    "exists": exists,
                    "copied_to": copied,
                    "chat_id": resolved_chat,
                    "message_id": str(message_id),
                    "bridge_response": resp,
                }
            except BridgeError as exc:
                return {"ok": False, "kind": "voice", "message_id": str(message_id), "error": str(exc)}

    # 2. 按会话（或 message_id 反查到的会话）在 message_*.db 精确检索
    candidates: List[Dict[str, Any]] = []
    if resolved_chat:
        candidates = _query_chat_media_rows(
            app,
            resolved_chat,
            kind=kind,
            limit=30,
            target_server_id=str(message_id) if message_id else None,
        )
        if query:
            ql = query.lower()
            candidates = [c for c in candidates if ql in str(c.get("file_name") or "").lower()]
        if ext:
            el = ext.lower().lstrip(".")
            candidates = [c for c in candidates if str(c.get("file_ext") or "").lower() == el]

    # 3. 兜底查 hardlink.db（全局或未指定会话时）
    if not candidates:
        candidates = _query_hardlink_latest(app, kind=kind, query=query, ext=ext, limit=20, exists_only=True)

    if not candidates:
        return {
            "ok": False,
            "kind": kind,
            "chat_id": resolved_chat,
            "message_id": str(message_id or ""),
            "error": "未找到匹配的微信附件（若为刚收到的较大文件，请先在电脑端微信点击接收落盘）",
        }

    # 优先选磁盘上已存在的最新一条，其次返回最新一条元信息
    picked = next((c for c in candidates if c.get("exists")), candidates[0])
    result = dict(picked)

    # 若选中的是图片且磁盘未落盘，自动调用 bridge.fetch_image 补拉
    if result.get("kind") == "image" and not result.get("exists") and result.get("message_id"):
        try:
            resp = app.bridge.fetch_image(str(result["message_id"]))
            data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else resp
            img_path = str(data.get("path") or data.get("file_path") or "") if isinstance(data, dict) else ""
            if img_path and os.path.isfile(img_path):
                result["path"] = img_path
                result["exists"] = True
                result["file_name"] = os.path.basename(img_path)
        except BridgeError:
            pass

    if result.get("exists") and out_dir:
        result["copied_to"] = _safe_copy_to_out_dir(result["path"], out_dir, preferred_name=result.get("file_name", ""))
    else:
        result["copied_to"] = ""

    result["ok"] = bool(result.get("exists"))
    if not result["ok"]:
        result["note"] = "已解析到文件元信息，但文件尚未在电脑端微信下载落盘；请在桌面端微信点击接收后重试。"
    return result
