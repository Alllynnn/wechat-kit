"""自定义表情包与表情商店列表查询 — 解析 emoticon/emoticon.db"""

from __future__ import annotations

import sqlite3
import sys

import click

from ..output.formatter import output_json, output_text


@click.command("emoticons")
@click.option("--packs", is_flag=True, help="列出已安装的表情商店专辑")
@click.option("--query", "-q", default=None, help="按名称/文案/md5 模糊过滤")
@click.option("--limit", "-n", type=int, default=30, help="最多返回条数（默认 30）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def emoticons(app, packs, query, limit, fmt):
    """查询本地自定义表情包与表情专辑（emoticon/emoticon.db）。"""
    app.ensure_db()
    db_path = app.cache.get("emoticon/emoticon.db")
    if not db_path:
        click.echo("未找到 emoticon/emoticon.db 或对应密钥，请先运行 `wx init`。", err=True)
        sys.exit(1)

    query_lower = query.lower() if query else None
    conn = sqlite3.connect(db_path)
    items: list[dict] = []
    try:
        if packs:
            rows = conn.execute(
                "SELECT package_id_, package_name_, author_, introduction_, install_time_ "
                "FROM kStoreEmoticonPackageTable ORDER BY sort_order_ ASC"
            ).fetchall()
            for pid, pname, author, intro, itime in rows:
                if query_lower and query_lower not in f"{pname or ''} {author or ''} {intro or ''}".lower():
                    continue
                items.append(
                    {
                        "package_id": pid or "",
                        "name": pname or "",
                        "author": author or "",
                        "introduction": intro or "",
                        "install_time": itime or 0,
                    }
                )
        else:
            rows = conn.execute(
                "SELECT md5, caption, product_id, cdn_url, thumb_url, extern_url "
                "FROM kNonStoreEmoticonTable"
            ).fetchall()
            for md5, caption, prod, cdn, thumb, ext in rows:
                if query_lower and query_lower not in f"{caption or ''} {md5 or ''} {prod or ''}".lower():
                    continue
                items.append(
                    {
                        "md5": md5 or "",
                        "caption": caption or "",
                        "product_id": prod or "",
                        "cdn_url": cdn or ext or "",
                        "thumb_url": thumb or "",
                    }
                )
    finally:
        conn.close()

    items = items[:limit]

    if fmt == "json":
        output_json(items)
    else:
        if not items:
            output_text("暂无匹配的表情包。")
            return
        if packs:
            lines = [f"{x['name']} ({x['author'] or '未知作者'}) - {x['package_id']}" for x in items]
        else:
            lines = [f"{x['md5']} | {x['caption'] or '[无文案]'} | {x['cdn_url'][:60]}" for x in items]
        output_text("\n".join(lines))
