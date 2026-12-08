"""公众号在线历史文章抓取（通过 wx_channels_download /api/mp/*）"""

from __future__ import annotations

import datetime
import json
import sys
import time

import click

from ..core.channels_client import ChannelsError
from ..output.formatter import output_json, output_text


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _parse_msg_list_payload(resp: dict) -> tuple[list[dict], int, bool]:
    data = resp.get("data") if isinstance(resp, dict) else {}
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]

    raw_list = data.get("general_msg_list") if isinstance(data, dict) else None
    if isinstance(raw_list, str):
        try:
            raw_list = json.loads(raw_list)
        except json.JSONDecodeError:
            raw_list = {}
    msg_items = raw_list.get("list", []) if isinstance(raw_list, dict) else (raw_list if isinstance(raw_list, list) else [])

    articles: list[dict] = []
    for entry in msg_items:
        if not isinstance(entry, dict):
            continue
        comm = entry.get("comm_msg_info") or {}
        ext = entry.get("app_msg_ext_info") or {}
        dt = int(comm.get("datetime") or 0)

        def _add(item: dict):
            title = str(item.get("title") or "").strip()
            url = str(item.get("content_url") or "").replace("&amp;", "&").strip()
            if not title and not url:
                return
            articles.append(
                {
                    "title": title,
                    "digest": str(item.get("digest") or "").strip(),
                    "author": str(item.get("author") or "").strip(),
                    "url": url,
                    "cover": str(item.get("cover") or "").strip(),
                    "timestamp": dt,
                    "time": _fmt_ts(dt),
                }
            )

        _add(ext)
        for sub in ext.get("multi_app_msg_item_list") or []:
            if isinstance(sub, dict):
                _add(sub)

    next_offset = int(data.get("next_offset") or 0) if isinstance(data, dict) else 0
    can_continue = bool(data.get("can_msg_continue")) if isinstance(data, dict) else False
    return articles, next_offset, can_continue


@click.group("mp")
def mp():
    """公众号在线历史文章列表抓取（依赖本地 wx_channels_download 服务）。"""


@mp.command("list")
@click.option("--query", "-q", default="", help="按公众号名或 biz 过滤")
@click.option("--page", type=int, default=1)
@click.option("--limit", "-n", type=int, default=20)
@click.pass_obj
def mp_list(app, query, page, limit):
    """列出 wx_channels_download 已同步的公众号列表与 biz 标识。"""
    try:
        resp = app.channels.mp_list(keyword=query, page=page, page_size=limit)
    except ChannelsError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json(resp)


@mp.command("articles")
@click.argument("biz_or_name")
@click.option("--offset", type=int, default=0, help="起始偏移量")
@click.option("--count", type=int, default=10, help="每页消息数（默认 10）")
@click.option("--all", "fetch_all", is_flag=True, help="自动翻页拉取全部历史文章")
@click.option("--max-pages", type=int, default=20, help="--all 模式最大翻页数（默认 20）")
@click.option("--delay", type=float, default=1.0, help="翻页间隔秒数（默认 1.0）")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def mp_articles(app, biz_or_name, offset, count, fetch_all, max_pages, delay, fmt):
    """拉取指定公众号的历史文章列表（传 __biz 或公众号名）。"""
    biz = biz_or_name
    if not biz.endswith("==") and "==" not in biz:
        try:
            res = app.channels.mp_list(keyword=biz_or_name, page=1, page_size=10)
            data = res.get("data") or {}
            items = data.get("list") or (data if isinstance(data, list) else [])
            for item in items:
                if isinstance(item, dict) and item.get("biz"):
                    biz = item["biz"]
                    break
        except ChannelsError as exc:
            click.echo(str(exc), err=True)
            sys.exit(1)

    all_articles: list[dict] = []
    cur_offset = offset
    pages = 0
    while True:
        try:
            resp = app.channels.mp_msg_list(biz, offset=cur_offset, count=count)
        except ChannelsError as exc:
            click.echo(str(exc), err=True)
            sys.exit(1)
        batch, next_offset, can_continue = _parse_msg_list_payload(resp)
        all_articles.extend(batch)
        pages += 1
        if not fetch_all or not can_continue or pages >= max_pages or next_offset <= cur_offset:
            break
        cur_offset = next_offset
        if delay > 0:
            time.sleep(delay)

    if fmt == "json":
        output_json({"biz": biz, "pages": pages, "total": len(all_articles), "articles": all_articles})
    else:
        if not all_articles:
            output_text("暂无公众号文章。")
            return
        lines = []
        for a in all_articles:
            lines.append(f"[{a['time']}] {a['title']}")
            if a["url"]:
                lines.append(f"  {a['url']}")
        output_text("\n".join(lines))
