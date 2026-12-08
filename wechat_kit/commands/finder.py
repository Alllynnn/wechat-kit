"""视频号（WeChat Channels / Finder）本地聚合检索与封面/媒体下载"""

from __future__ import annotations

import datetime
import hashlib
import os
import sqlite3
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

import click
import zstandard

from ..core.contacts import get_contact_names
from ..output.formatter import output_json, output_text

_ZSTD = zstandard.ZstdDecompressor()
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_FINDER_LOCAL_TYPE = (51 << 32) | 49  # 219043332145


def _decompress(val, ct) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        if ct == 4 or val[:4] == _ZSTD_MAGIC:
            try:
                return _ZSTD.decompress(val).decode("utf-8", errors="replace")
            except Exception:
                return ""
        return val.decode("utf-8", errors="replace")
    return str(val)


def _xml_text(elem: ET.Element | None, path: str) -> str:
    if elem is None:
        return ""
    child = elem.find(path)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def parse_finder_feed_xml(xml_text: str) -> dict | None:
    """从任意包含 <finderFeed>...</finderFeed> 的 XML 中提取视频号元数据。"""
    if not xml_text or "<finderFeed>" not in xml_text:
        return None
    start = xml_text.find("<finderFeed>")
    end = xml_text.find("</finderFeed>", start)
    if end == -1:
        return None
    snippet = xml_text[start : end + len("</finderFeed>")]
    try:
        root = ET.fromstring(snippet)
    except ET.ParseError:
        return None

    media_nodes = root.findall("mediaList/media")
    first_media = media_nodes[0] if media_nodes else None
    dur_raw = _xml_text(first_media, "videoPlayDuration")
    duration_sec = int(dur_raw) if dur_raw.isdigit() else 0

    cover_url = _xml_text(first_media, "coverUrl") or _xml_text(first_media, "thumbUrl")
    media_url = _xml_text(first_media, "url")

    return {
        "object_id": _xml_text(root, "objectId"),
        "nonce_id": _xml_text(root, "objectNonceId"),
        "feed_type": _xml_text(root, "feedType"),
        "author": _xml_text(root, "nickname"),
        "author_username": _xml_text(root, "username"),
        "desc": _xml_text(root, "desc"),
        "media_count": len(media_nodes),
        "duration_sec": duration_sec,
        "cover_url": cover_url,
        "media_url": media_url,
    }


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _collect_finder_items(app, source: str) -> list[dict]:
    names = get_contact_names(app.cache, app.decrypted_dir)
    hash_to_chat: dict[str, tuple[str, str]] = {}
    for uname, display in names.items():
        h = hashlib.md5(uname.encode("utf-8")).hexdigest().lower()
        hash_to_chat[h] = (uname, display)

    items: list[dict] = []

    # 1. Chat messages (message_*.db)
    if source in ("all", "chat"):
        msg_dbs = app.msg_db_keys or ["message/message_0.db"]
        for rel in msg_dbs:
            db_path = app.cache.get(rel)
            if not db_path:
                continue
            conn = sqlite3.connect(db_path)
            try:
                tables = [
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                    ).fetchall()
                ]
                for tbl in tables:
                    h = tbl[4:].lower()
                    chat_id, chat_name = hash_to_chat.get(h, (h, h))
                    try:
                        rows = conn.execute(
                            f'SELECT create_time, WCDB_CT_message_content, message_content '
                            f'FROM "{tbl}" WHERE local_type IN (?, 49) ORDER BY create_time DESC',
                            (_FINDER_LOCAL_TYPE,),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        continue
                    for ct, wct, mc in rows:
                        txt = _decompress(mc, wct)
                        parsed = parse_finder_feed_xml(txt)
                        if not parsed:
                            continue
                        parsed.update(
                            {
                                "source": "chat",
                                "chat_id": chat_id,
                                "chat_name": chat_name,
                                "timestamp": ct or 0,
                                "time": _fmt_ts(ct or 0),
                            }
                        )
                        items.append(parsed)
            finally:
                conn.close()

    # 2. Favorites (favorite/favorite.db)
    if source in ("all", "favorite"):
        fav_path = app.cache.get("favorite/favorite.db")
        if fav_path:
            conn = sqlite3.connect(fav_path)
            try:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(fav_db_item)").fetchall()]
                xml_col = "xml" if "xml" in cols else ("content" if "content" in cols else None)
                if xml_col:
                    rows = conn.execute(
                        f"SELECT update_time, {xml_col} FROM fav_db_item ORDER BY update_time DESC"
                    ).fetchall()
                    for ut, content in rows:
                        txt = _decompress(content, None)
                        parsed = parse_finder_feed_xml(txt)
                        if not parsed:
                            continue
                        parsed.update(
                            {
                                "source": "favorite",
                                "chat_id": "",
                                "chat_name": "微信收藏",
                                "timestamp": ut or 0,
                                "time": _fmt_ts(ut or 0),
                            }
                        )
                        items.append(parsed)
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()

    # 3. Local Moments (sns/sns.db)
    if source in ("all", "sns"):
        sns_path = app.cache.get("sns/sns.db")
        if sns_path:
            conn = sqlite3.connect(sns_path)
            try:
                rows = conn.execute("SELECT user_name, content FROM SnsTimeLine").fetchall()
                for uname, content in rows:
                    txt = content or ""
                    parsed = parse_finder_feed_xml(txt)
                    if not parsed:
                        continue
                    ct = 0
                    if "<createTime>" in txt:
                        s = txt.find("<createTime>") + len("<createTime>")
                        e = txt.find("</createTime>", s)
                        if e != -1 and txt[s:e].strip().isdigit():
                            ct = int(txt[s:e].strip())
                    parsed.update(
                        {
                            "source": "sns",
                            "chat_id": uname or "",
                            "chat_name": f"朋友圈 · {names.get(uname or '', uname or '')}",
                            "timestamp": ct,
                            "time": _fmt_ts(ct),
                        }
                    )
                    items.append(parsed)
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()

    items.sort(key=lambda x: x["timestamp"], reverse=True)
    return items


@click.group("finder")
def finder():
    """视频号（Finder）本地聚合查询与资源导出（覆盖聊天分享、收藏夹与朋友圈）。"""


@finder.command("list")
@click.option(
    "--source",
    "-s",
    type=click.Choice(["all", "chat", "favorite", "sns"]),
    default="all",
    help="数据来源（默认 all）",
)
@click.option("--chat", "-c", default=None, help="按群名/联系人模糊过滤")
@click.option("--author", "-a", default=None, help="按视频号博主昵称模糊过滤")
@click.option("--query", "-q", default=None, help="按视频标题/简介关键词过滤")
@click.option("--limit", "-n", type=int, default=30, help="最多返回条数（默认 30）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def finder_list(app, source, chat, author, query, limit, fmt):
    """列出聊天、收藏夹和朋友圈中出现过的视频号卡片与元数据。"""
    app.ensure_db()
    items = _collect_finder_items(app, source)

    chat_lower = chat.lower() if chat else None
    author_lower = author.lower() if author else None
    query_lower = query.lower() if query else None

    filtered = []
    for it in items:
        if chat_lower and chat_lower not in it["chat_name"].lower() and chat_lower not in it["chat_id"].lower():
            continue
        if author_lower and author_lower not in it["author"].lower():
            continue
        if query_lower:
            hay = f"{it['desc']} {it['author']} {it['chat_name']}".lower()
            if query_lower not in hay:
                continue
        filtered.append(it)

    filtered = filtered[:limit]

    if fmt == "json":
        output_json(filtered)
    else:
        if not filtered:
            output_text("暂无匹配的视频号记录。")
            return
        lines = []
        for it in filtered:
            dur = f" {it['duration_sec']}s" if it["duration_sec"] else ""
            lines.append(
                f"[{it['time']}] [{it['source']}] {it['chat_name']} | @{it['author']}{dur} (id={it['object_id']})"
            )
            if it["desc"]:
                lines.append(f"  {it['desc']}")
        output_text("\n".join(lines))


@finder.command("download")
@click.argument("object_id")
@click.option("--kind", type=click.Choice(["cover", "media"]), default="cover", help="下载封面图或媒体链接")
@click.option("--output", "-o", "output_path", required=True, help="保存文件路径")
@click.pass_obj
def finder_download(app, object_id, kind, output_path):
    """按 object_id 下载视频号卡片中的封面图或媒体文件。"""
    app.ensure_db()
    items = _collect_finder_items(app, "all")
    match = next((it for it in items if it.get("object_id") == str(object_id)), None)
    if not match:
        click.echo(f"未找到 object_id={object_id} 对应的视频号记录。", err=True)
        sys.exit(1)

    url = match["cover_url"] if kind == "cover" else (match["media_url"] or match["cover_url"])
    if not url:
        click.echo(f"该视频号记录缺少可下载的 {kind} URL。", err=True)
        sys.exit(1)

    abs_path = os.path.abspath(os.path.expanduser(output_path))
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
    except urllib.error.URLError as exc:
        click.echo(f"下载失败: {exc}", err=True)
        sys.exit(1)

    with open(abs_path, "wb") as f:
        f.write(data)
    output_json(
        {
            "ok": True,
            "object_id": object_id,
            "kind": kind,
            "bytes": len(data),
            "path": abs_path,
        }
    )
