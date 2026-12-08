"""公众号 / 服务号推送文章查询 — 解析本地 message/biz_message_0.db"""

from __future__ import annotations

import datetime
import hashlib
import sqlite3
import sys
import xml.etree.ElementTree as ET

import click
import zstandard

from ..core.contacts import get_contact_names
from ..output.formatter import output_json, output_text

_ZSTD = zstandard.ZstdDecompressor()
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _decompress_content(val, ct) -> str:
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


def _xml_text(elem: ET.Element | None, tag: str) -> str:
    if elem is None:
        return ""
    child = elem.find(tag)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def parse_biz_xml(xml_text: str, *, fallback_time: int = 0) -> list[dict]:
    """从公众号消息 XML 中提取文章条目列表。"""
    if not xml_text or "<" not in xml_text:
        return []
    start = xml_text.find("<")
    try:
        root = ET.fromstring(xml_text[start:])
    except ET.ParseError:
        return []

    articles: list[dict] = []
    for item in root.findall(".//mmreader/category/item"):
        title = _xml_text(item, "title")
        url = _xml_text(item, "url") or _xml_text(item, "shorturl") or _xml_text(item, "longurl")
        digest = _xml_text(item, "digest")
        pub_raw = _xml_text(item, "pub_time")
        pub_ts = int(pub_raw) if pub_raw.isdigit() else fallback_time
        if title or url:
            articles.append(
                {
                    "title": title,
                    "digest": digest,
                    "url": url,
                    "pub_time": pub_ts,
                }
            )

    if not articles:
        appmsg = root.find(".//appmsg")
        if appmsg is not None:
            title = _xml_text(appmsg, "title")
            url = _xml_text(appmsg, "url")
            des = _xml_text(appmsg, "des")
            if title or url:
                articles.append(
                    {
                        "title": title,
                        "digest": des,
                        "url": url,
                        "pub_time": fallback_time,
                    }
                )
    return articles


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


@click.command("biz")
@click.option("--account", "-a", default=None, help="按公众号名称或 gh_ ID 模糊过滤")
@click.option("--query", "-q", default=None, help="按文章标题/摘要关键词过滤")
@click.option("--days", "-d", type=int, default=None, help="仅查看最近 N 天的推送")
@click.option("--limit", "-n", type=int, default=30, help="最多返回条数（默认 30）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def biz(app, account, query, days, limit, fmt):
    """查询本地公众号 / 服务号推送文章与链接（biz_message_0.db）。"""
    app.ensure_db()
    db_path = app.cache.get("message/biz_message_0.db")
    if not db_path:
        click.echo("未找到 message/biz_message_0.db 或对应密钥，请先运行 `wx init`。", err=True)
        sys.exit(1)

    names = get_contact_names(app.cache, app.decrypted_dir)
    min_ts = 0
    if days is not None and days > 0:
        min_ts = int((datetime.datetime.now() - datetime.timedelta(days=days)).timestamp())

    account_lower = account.lower() if account else None
    query_lower = query.lower() if query else None

    conn = sqlite3.connect(db_path)
    results: list[dict] = []
    try:
        hash_to_user: dict[str, str] = {}
        try:
            for (uname,) in conn.execute("SELECT user_name FROM Name2Id").fetchall():
                if uname:
                    h = hashlib.md5(uname.encode("utf-8")).hexdigest()
                    hash_to_user[h] = uname
        except sqlite3.OperationalError:
            pass

        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ).fetchall()
        ]

        for tbl in tables:
            h = tbl[4:]
            uname = hash_to_user.get(h, h)
            display = names.get(uname, uname)
            if account_lower and account_lower not in display.lower() and account_lower not in uname.lower():
                continue

            sql = f'SELECT create_time, WCDB_CT_message_content, message_content FROM "{tbl}"'
            params: list = []
            if min_ts > 0:
                sql += " WHERE create_time >= ?"
                params.append(min_ts)
            sql += " ORDER BY create_time DESC LIMIT 30"

            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                continue

            for create_time, ct, content in rows:
                xml_str = _decompress_content(content, ct)
                for art in parse_biz_xml(xml_str, fallback_time=create_time or 0):
                    if query_lower:
                        hay = f"{art['title']} {art['digest']} {display}".lower()
                        if query_lower not in hay:
                            continue
                    ts = art["pub_time"] or create_time or 0
                    results.append(
                        {
                            "account_id": uname,
                            "account_name": display,
                            "title": art["title"],
                            "digest": art["digest"],
                            "url": art["url"],
                            "timestamp": ts,
                            "time": _fmt_ts(ts),
                        }
                    )
    finally:
        conn.close()

    results.sort(key=lambda x: x["timestamp"], reverse=True)
    results = results[:limit]

    if fmt == "json":
        output_json(results)
    else:
        if not results:
            output_text("暂无匹配的公众号推送。")
            return
        lines = []
        for item in results:
            lines.append(f"[{item['time']}] {item['account_name']} | {item['title']}")
            if item["url"]:
                lines.append(f"  {item['url']}")
        output_text("\n".join(lines))
