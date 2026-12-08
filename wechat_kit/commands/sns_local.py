"""本地朋友圈只读查询 — 解析本地 sns/sns.db"""

from __future__ import annotations

import datetime
import sqlite3
import sys
import xml.etree.ElementTree as ET

import click

from ..core.contacts import get_contact_names
from ..output.formatter import output_json, output_text


def _xml_text(elem: ET.Element | None, path: str) -> str:
    if elem is None:
        return ""
    child = elem.find(path)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def parse_sns_xml(xml_text: str, *, fallback_tid: int = 0, fallback_user: str = "") -> dict:
    """解析 SnsTimeLine.content (<SnsDataItem><TimelineObject>...)。"""
    unsigned_tid = str(fallback_tid & 0xFFFFFFFFFFFFFFFF) if fallback_tid else ""
    base = {
        "id": unsigned_tid,
        "author_id": fallback_user,
        "create_time": 0,
        "text": "",
        "title": "",
        "url": "",
        "location": "",
        "media_count": 0,
    }
    if not xml_text or "<" not in xml_text:
        return base
    try:
        root = ET.fromstring(xml_text[xml_text.find("<") :])
    except ET.ParseError:
        return base

    tl = root.find("TimelineObject") if root.tag != "TimelineObject" else root
    if tl is None:
        return base

    post_id = _xml_text(tl, "id") or unsigned_tid
    author = _xml_text(tl, "username") or fallback_user
    ct_raw = _xml_text(tl, "createTime")
    create_time = int(ct_raw) if ct_raw.isdigit() else 0
    desc = _xml_text(tl, "contentDesc")

    loc_elem = tl.find("location")
    location = ""
    if loc_elem is not None:
        parts = [loc_elem.attrib.get("city", ""), loc_elem.attrib.get("poiName", "")]
        location = " · ".join(p for p in parts if p)

    co = tl.find("ContentObject")
    if co is None:
        co = tl.find("contentObject")
    title = _xml_text(co, "title")
    url = _xml_text(co, "contentUrl")
    media_nodes = co.findall("mediaList/media") if co is not None else []

    return {
        "id": post_id,
        "author_id": author,
        "create_time": create_time,
        "text": desc,
        "title": title,
        "url": url,
        "location": location,
        "media_count": len(media_nodes),
    }


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


@click.command("sns-local")
@click.option("--author", "-a", default=None, help="按发布者昵称/备注或 wxid 模糊过滤")
@click.option("--query", "-q", default=None, help="按正文/标题关键词过滤")
@click.option("--notifications", is_flag=True, help="查看本地朋友圈互动消息（点赞/评论通知）")
@click.option("--limit", "-n", type=int, default=20, help="最多返回条数（默认 20）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def sns_local(app, author, query, notifications, limit, fmt):
    """查询本地缓存的朋友圈动态与通知（sns/sns.db，只读无风控）。"""
    app.ensure_db()
    db_path = app.cache.get("sns/sns.db")
    if not db_path:
        click.echo("未找到 sns/sns.db 或对应密钥，请先运行 `wx init`。", err=True)
        sys.exit(1)

    names = get_contact_names(app.cache, app.decrypted_dir)
    conn = sqlite3.connect(db_path)
    try:
        if notifications:
            rows = []
            try:
                rows = conn.execute(
                    "SELECT create_time, type, feed_id, from_username, from_nickname, "
                    "to_username, to_nickname, content, is_unread "
                    "FROM SnsMessage_tmp3 ORDER BY create_time DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            except sqlite3.OperationalError:
                pass

            items = []
            for ct, mtype, feed_id, f_u, f_n, t_u, t_n, content, unread in rows:
                items.append(
                    {
                        "time": _fmt_ts(ct or 0),
                        "timestamp": ct or 0,
                        "type": mtype,
                        "feed_id": str((feed_id or 0) & 0xFFFFFFFFFFFFFFFF),
                        "from_id": f_u or "",
                        "from_name": f_n or names.get(f_u or "", f_u or ""),
                        "to_id": t_u or "",
                        "to_name": t_n or names.get(t_u or "", t_u or ""),
                        "content": content or "",
                        "is_unread": bool(unread),
                    }
                )

            if fmt == "json":
                output_json(items)
            else:
                if not items:
                    output_text("暂无本地朋友圈互动消息。")
                    return
                lines = [
                    f"[{x['time']}] {x['from_name']} -> {x['to_name'] or '-'}: {x['content'] or '[点赞/互动]'}"
                    for x in items
                ]
                output_text("\n".join(lines))
            return

        author_lower = author.lower() if author else None
        query_lower = query.lower() if query else None

        raw_rows = conn.execute(
            "SELECT tid, user_name, content FROM SnsTimeLine"
        ).fetchall()

        posts = []
        for tid, user_name, content in raw_rows:
            parsed = parse_sns_xml(content or "", fallback_tid=tid or 0, fallback_user=user_name or "")
            author_id = parsed["author_id"]
            author_name = names.get(author_id, author_id)
            if author_lower and author_lower not in author_name.lower() and author_lower not in author_id.lower():
                continue
            if query_lower:
                hay = f"{parsed['text']} {parsed['title']} {author_name}".lower()
                if query_lower not in hay:
                    continue
            parsed["author_name"] = author_name
            parsed["time"] = _fmt_ts(parsed["create_time"])
            posts.append(parsed)

        posts.sort(key=lambda x: x["create_time"], reverse=True)
        posts = posts[:limit]
    finally:
        conn.close()

    if fmt == "json":
        output_json(posts)
    else:
        if not posts:
            output_text("暂无匹配的本地朋友圈记录。")
            return
        lines = []
        for p in posts:
            body = p["text"] or p["title"] or "[图片/链接]"
            meta = f"({p['media_count']}图)" if p["media_count"] else ""
            lines.append(f"[{p['time']}] {p['author_name']} {meta}: {body}")
            if p["url"]:
                lines.append(f"  {p['url']}")
        output_text("\n".join(lines))
