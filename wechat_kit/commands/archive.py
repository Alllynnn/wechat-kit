"""实时群聊归档与防撤回记录查询"""

from __future__ import annotations

import datetime
import json
import os

import click

from ..output.formatter import output_json, output_text


def _read_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    records = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


@click.command("archive")
@click.option(
    "--date",
    "date_str",
    default=None,
    help="归档日期 YYYY-MM-DD（默认今天，Asia/Shanghai）",
)
@click.option("--recalls", is_flag=True, help="查看防撤回记录（recalls.jsonl）")
@click.option("--group", "-g", default=None, help="按群名或 group_id 过滤")
@click.option("--query", "-q", default=None, help="按正文/发送者关键词过滤")
@click.option("--limit", "-n", type=int, default=50, help="最多返回最近 N 条（默认 50）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def archive(app, date_str, recalls, group, query, limit, fmt):
    """查看实时监听归档的群聊消息与防撤回记录。"""
    archive_dir = app.bridge_settings["archive_dir"]
    if recalls:
        target_file = os.path.join(archive_dir, "recalls.jsonl")
    else:
        if not date_str:
            tz = datetime.timezone(datetime.timedelta(hours=8))
            date_str = datetime.datetime.now(tz).strftime("%Y-%m-%d")
        target_file = os.path.join(archive_dir, f"{date_str}.jsonl")

    records = _read_jsonl(target_file)

    # 尝试加载本地通讯录补全旧归档里缺省的 group_name / sender_nickname
    contact_names: dict[str, str] = {}
    try:
        app.ensure_db()
        from ..core.contacts import get_contact_names
        contact_names = get_contact_names(app.cache, app.decrypted_dir)
    except Exception:
        pass

    group_lower = group.lower() if group else None
    query_lower = query.lower() if query else None

    filtered = []
    for rec in records:
        gid = rec.get("group_id", "")
        uid = rec.get("user_id", "")
        gname = rec.get("group_name") or contact_names.get(gid, gid)
        sname = rec.get("sender_nickname") or ""
        if not sname or sname == uid:
            sname = contact_names.get(uid, sname or uid)
        enriched = dict(rec)
        if gname:
            enriched["group_name"] = gname
        if sname:
            enriched["sender_name"] = sname

        if group_lower and group_lower not in gname.lower() and group_lower not in gid.lower():
            continue
        if query_lower:
            hay = f"{enriched.get('content', '')} {enriched.get('recalled_content', '')} {sname} {gname}".lower()
            if query_lower not in hay:
                continue
        filtered.append(enriched)

    filtered = filtered[-limit:] if limit > 0 else filtered

    if fmt == "json":
        output_json(filtered)
        return

    if not filtered:
        output_text("暂无匹配的归档记录。")
        return

    lines = []
    for r in filtered:
        t = r.get("local_time") or r.get("observed_at", "")
        g = r.get("group_name") or r.get("group_id") or "私聊"
        s = r.get("sender_name") or r.get("sender_nickname") or r.get("user_id") or "未知"
        if recalls:
            orig = r.get("recalled_content") or "[未命中原文缓存]"
            lines.append(f"[{t}] [撤回] {s} · {g}: {orig}")
        else:
            lines.append(f"[{t}] {s} · {g}: {r.get('content', '')}")
    output_text("\n".join(lines))
