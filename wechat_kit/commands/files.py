"""本地微信附件/图片/视频检索 — 解析 hardlink/hardlink.db 并定位磁盘真实路径"""

from __future__ import annotations

import datetime
import hashlib
import os
import sqlite3
import sys

import click

from ..core.contacts import get_contact_names
from ..output.formatter import output_json, output_text

_TABLES = {
    "file": ("file_hardlink_info_v4", "file"),
    "image": ("image_hardlink_info_v4", "attach"),
    "video": ("video_hardlink_info_v4", "video"),
}


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def resolve_hardlink_path(base_dir: str, kind: str, dir1: str, dir2: str, file_name: str) -> str:
    """根据 hardlink.db 的 dir1/dir2/file_name 推导磁盘真实路径。"""
    sub = _TABLES[kind][1]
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
        if os.path.exists(cand):
            return cand
    return candidates[0] if candidates else ""


@click.command("files")
@click.option(
    "--kind",
    "-k",
    type=click.Choice(["all", "file", "image", "video"]),
    default="file",
    help="附件类型（默认 file，可选 image/video/all）",
)
@click.option("--chat", "-c", default=None, help="按会话名称或 hash 过滤（主要用于 image 附件）")
@click.option("--query", "-q", default=None, help="按文件名关键词过滤")
@click.option("--ext", default=None, help="按扩展名过滤，例如 pdf / md / xlsx / mp4")
@click.option("--exists-only", is_flag=True, help="仅返回当前磁盘上真实存在的文件")
@click.option("--limit", "-n", type=int, default=30, help="最多返回条数（默认 30）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def files(app, kind, chat, query, ext, exists_only, limit, fmt):
    """检索微信本地落盘的聊天文件、图片和视频路径（hardlink.db，只读无风控）。"""
    app.ensure_db()
    db_path = app.cache.get("hardlink/hardlink.db")
    if not db_path:
        click.echo("未找到 hardlink/hardlink.db 或对应密钥，请先运行 `wx init`。", err=True)
        sys.exit(1)

    base_dir = app.cfg["wechat_base_dir"]
    names = get_contact_names(app.cache, app.decrypted_dir)
    hash_to_chat: dict[str, tuple[str, str]] = {}
    for uname, display in names.items():
        h = hashlib.md5(uname.encode("utf-8")).hexdigest().lower()
        hash_to_chat[h] = (uname, display)

    kinds = ["file", "image", "video"] if kind == "all" else [kind]
    chat_lower = chat.lower() if chat else None
    query_lower = query.lower() if query else None
    ext_norm = ext.lower().lstrip(".") if ext else None

    conn = sqlite3.connect(db_path)
    results: list[dict] = []
    try:
        d2i = {r[0]: r[1] for r in conn.execute("SELECT rowid, username FROM dir2id").fetchall()}
        for k in kinds:
            tbl = _TABLES[k][0]
            try:
                rows = conn.execute(
                    f"SELECT md5, file_name, file_size, modify_time, dir1, dir2 "
                    f"FROM {tbl} ORDER BY modify_time DESC"
                ).fetchall()
            except sqlite3.OperationalError:
                continue

            for md5, fname, fsize, mtime, d1, d2 in rows:
                fname = fname or ""
                if query_lower and query_lower not in fname.lower():
                    continue
                if ext_norm:
                    f_ext = os.path.splitext(fname)[1].lower().lstrip(".")
                    if f_ext != ext_norm:
                        continue

                dir1_s = d2i.get(d1, str(d1))
                dir2_s = d2i.get(d2, str(d2))
                chat_id, chat_name = hash_to_chat.get(dir1_s.lower(), ("", ""))
                if chat_lower:
                    if not chat_name and chat_lower not in dir1_s.lower():
                        continue
                    if chat_name and chat_lower not in chat_name.lower() and chat_lower not in chat_id.lower():
                        continue

                disk_path = resolve_hardlink_path(base_dir, k, dir1_s, dir2_s, fname)
                exists = bool(disk_path and os.path.exists(disk_path))
                if exists_only and not exists:
                    continue

                results.append(
                    {
                        "kind": k,
                        "file_name": fname,
                        "file_size": fsize or 0,
                        "size_human": _fmt_size(fsize or 0),
                        "md5": md5 or "",
                        "chat_id": chat_id,
                        "chat_name": chat_name,
                        "modify_time": mtime or 0,
                        "time": _fmt_ts(mtime or 0),
                        "path": disk_path,
                        "exists": exists,
                    }
                )
    finally:
        conn.close()

    results.sort(key=lambda x: x["modify_time"], reverse=True)
    results = results[:limit]

    if fmt == "json":
        output_json(results)
    else:
        if not results:
            output_text("暂无匹配的本地附件。")
            return
        lines = []
        for r in results:
            chat_part = f" · {r['chat_name']}" if r["chat_name"] else ""
            status = "" if r["exists"] else " [已清理]"
            lines.append(f"[{r['time']}] [{r['kind']}] {r['file_name']} ({r['size_human']}){chat_part}{status}")
            lines.append(f"  {r['path']}")
        output_text("\n".join(lines))
