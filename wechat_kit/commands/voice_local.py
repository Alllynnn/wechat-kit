"""本地历史语音检索与导出 — 解析 message/media_0.db (SILK v3)"""

from __future__ import annotations

import datetime
import os
import sqlite3
import sys

import click

from ..core.contacts import get_contact_names
from ..output.formatter import output_json, output_text


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


@click.command("voice-local")
@click.option("--chat", "-c", default=None, help="按联系人/群聊名称模糊过滤")
@click.option("--export", "export_svr_id", default=None, help="按 svr_id 导出原始 .silk 语音文件")
@click.option("--output", "-o", "output_path", default=None, help="导出文件路径（与 --export 配合）")
@click.option("--limit", "-n", type=int, default=30, help="最多返回条数（默认 30）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def voice_local(app, chat, export_svr_id, output_path, limit, fmt):
    """查询或导出本地历史语音消息（message/media_0.db，SILK v3 格式）。"""
    app.ensure_db()
    db_path = app.cache.get("message/media_0.db")
    if not db_path:
        click.echo("未找到 message/media_0.db 或对应密钥，请先运行 `wx init`。", err=True)
        sys.exit(1)

    names = get_contact_names(app.cache, app.decrypted_dir)
    conn = sqlite3.connect(db_path)
    try:
        id_to_user = {
            r[0]: r[1] for r in conn.execute("SELECT rowid, user_name FROM Name2Id").fetchall()
        }

        if export_svr_id:
            row = conn.execute(
                "SELECT chat_name_id, create_time, svr_id, voice_data FROM VoiceInfo WHERE svr_id = ? LIMIT 1",
                (int(export_svr_id),),
            ).fetchone()
            if not row or not row[3]:
                click.echo(f"未找到 svr_id={export_svr_id} 对应的语音数据。", err=True)
                sys.exit(1)
            out_file = os.path.abspath(
                os.path.expanduser(output_path or f"voice_{export_svr_id}.silk")
            )
            os.makedirs(os.path.dirname(out_file), exist_ok=True)
            data = bytes(row[3])
            with open(out_file, "wb") as f:
                f.write(data)
            uname = id_to_user.get(row[0], str(row[0]))
            output_json(
                {
                    "ok": True,
                    "svr_id": str(row[2]),
                    "chat_id": uname,
                    "chat_name": names.get(uname, uname),
                    "time": _fmt_ts(row[1] or 0),
                    "bytes": len(data),
                    "format": "silk_v3" if b"SILK_V3" in data[:16] else "raw",
                    "path": out_file,
                }
            )
            return

        chat_lower = chat.lower() if chat else None
        rows = conn.execute(
            "SELECT chat_name_id, create_time, local_id, svr_id, length(voice_data) "
            "FROM VoiceInfo ORDER BY create_time DESC"
        ).fetchall()

        results = []
        for cid, ct, lid, svrid, size in rows:
            uname = id_to_user.get(cid, str(cid))
            display = names.get(uname, uname)
            if chat_lower and chat_lower not in display.lower() and chat_lower not in uname.lower():
                continue
            results.append(
                {
                    "svr_id": str(svrid),
                    "local_id": lid,
                    "chat_id": uname,
                    "chat_name": display,
                    "bytes": size or 0,
                    "timestamp": ct or 0,
                    "time": _fmt_ts(ct or 0),
                }
            )
            if len(results) >= limit:
                break
    finally:
        conn.close()

    if fmt == "json":
        output_json(results)
    else:
        if not results:
            output_text("暂无匹配的本地语音记录。")
            return
        lines = [
            f"[{r['time']}] {r['chat_name']} | svr_id={r['svr_id']} ({r['bytes']}B)"
            for r in results
        ]
        output_text("\n".join(lines))
