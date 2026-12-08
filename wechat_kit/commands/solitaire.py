"""群接龙只读查询 — 解析本地 solitaire/solitaire.db"""

from __future__ import annotations

import datetime
import hashlib
import re
import sqlite3
import sys

import click

from ..core.contacts import get_contact_names
from ..output.formatter import output_json, output_text

_SOLITAIRE_TABLE_RE = re.compile(r"^Solitaire_([0-9a-fA-F]{32})$")


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


@click.command("solitaire")
@click.option("--chat", "-c", default=None, help="按群聊名称或 @chatroom 过滤")
@click.option("--limit", "-n", type=int, default=20, help="最多返回条数（默认 20）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def solitaire(app, chat, limit, fmt):
    """查询本地群接龙记录（solitaire/solitaire.db）。"""
    app.ensure_db()
    db_path = app.cache.get("solitaire/solitaire.db")
    if not db_path:
        click.echo("未找到 solitaire/solitaire.db 或对应密钥，请先运行 `wx init`。", err=True)
        sys.exit(1)

    names = get_contact_names(app.cache, app.decrypted_dir)
    hash_to_chat: dict[str, tuple[str, str]] = {}
    for uname, display in names.items():
        h = hashlib.md5(uname.encode("utf-8")).hexdigest().lower()
        hash_to_chat[h] = (uname, display)

    chat_lower = chat.lower() if chat else None
    conn = sqlite3.connect(db_path)
    items: list[dict] = []
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        for tbl in tables:
            m = _SOLITAIRE_TABLE_RE.match(tbl)
            if not m:
                continue
            h = m.group(1).lower()
            group_id, group_name = hash_to_chat.get(h, (h, h))
            if chat_lower and chat_lower not in group_name.lower() and chat_lower not in group_id.lower():
                continue
            try:
                rows = conn.execute(
                    f'SELECT header, footer, content, solitaire_string, active_time '
                    f'FROM "{tbl}" ORDER BY active_time DESC LIMIT ?',
                    (limit,),
                ).fetchall()
            except sqlite3.OperationalError:
                continue
            for header, footer, content, sol_str, active_time in rows:
                items.append(
                    {
                        "group_id": group_id,
                        "group_name": group_name,
                        "header": header or "",
                        "footer": footer or "",
                        "content": content or sol_str or "",
                        "active_time": active_time or 0,
                        "time": _fmt_ts(active_time or 0),
                    }
                )
    finally:
        conn.close()

    items.sort(key=lambda x: x["active_time"], reverse=True)
    items = items[:limit]

    if fmt == "json":
        output_json(items)
    else:
        if not items:
            output_text("暂无群接龙记录。")
            return
        lines = []
        for it in items:
            lines.append(f"=== [{it['time']}] {it['group_name']} ===")
            lines.append(it["content"])
        output_text("\n\n".join(lines))
