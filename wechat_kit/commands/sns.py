"""朋友圈实时接口（通过本地 OneBot Bridge /sns/*）"""

from __future__ import annotations

import datetime
import sys

import click

from ..core.bridge_client import BridgeError
from ..output.formatter import output_json, output_text


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _call(fn):
    try:
        return fn()
    except BridgeError as exc:
        if exc.status_code == 404:
            click.echo(
                f"{exc}\n提示：请先运行 `wx bridge toggle --sns-enable true`（写操作另需 `--sns-write true`）并重启 bridge。",
                err=True,
            )
        else:
            click.echo(str(exc), err=True)
        sys.exit(1)


@click.group("sns")
def sns():
    """实时朋友圈读写接口（时间线、同步、详情、配图解密、发布、评论、点赞）。"""


@sns.command("status")
@click.pass_obj
def sns_status(app):
    """查看朋友圈通道、读/写句柄与配置就绪状态。"""
    output_json(_call(app.bridge.sns_status))


@sns.command("timeline")
@click.option("--limit", "-n", type=int, default=20, help="返回条数（默认 20）")
@click.option("--refresh", is_flag=True, help="触发原生首页刷新")
@click.option("--max-id", default="", help="翻页游标 max_id")
@click.option("--first-page-md5", default="", help="首页 md5 游标")
@click.option("--session", default="", help="会话游标")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def sns_timeline(app, limit, refresh, max_id, first_page_md5, session, fmt):
    """拉取朋友圈时间线。"""
    resp = _call(
        lambda: app.bridge.sns_timeline(
            limit=limit,
            refresh=refresh,
            max_id=max_id,
            first_page_md5=first_page_md5,
            session=session,
        )
    )
    if fmt == "json":
        output_json(resp)
        return
    posts = (resp.get("data") or resp).get("posts", []) if isinstance(resp, dict) else []
    if not posts:
        output_text("暂无朋友圈动态（可先在 WeChat-Chatter 打开一次朋友圈触发缓存/句柄）。")
        return
    lines = []
    for p in posts:
        t = _fmt_ts(p.get("create_time", 0))
        author = p.get("author_name") or p.get("author_id") or "未知"
        text = p.get("text") or "[无文字]"
        mc = len(p.get("media") or [])
        lines.append(
            f"[{t}] {author} (id={p.get('id')}, 赞={p.get('like_count', 0)}, 评={p.get('comment_count', 0)}, 图={mc}): {text}"
        )
    output_text("\n".join(lines))


@sns.command("sync")
@click.option("--wait-ms", type=int, default=0, help="等待同步毫秒数（默认 0）")
@click.pass_obj
def sns_sync(app, wait_ms):
    """增量同步朋友圈新动态与点赞/评论事件。"""
    output_json(_call(lambda: app.bridge.sns_sync(wait_ms=wait_ms)))


@sns.command("detail")
@click.argument("post_id")
@click.pass_obj
def sns_detail(app, post_id):
    """查询单条朋友圈详情。"""
    output_json(_call(lambda: app.bridge.sns_detail(post_id)))


@sns.command("media")
@click.argument("post_id")
@click.option("--index", "media_index", type=int, default=0, help="图片序号（从 0 开始）")
@click.option("--variant", type=click.Choice(["full", "thumb"]), default="full", help="原图或缩略图")
@click.pass_obj
def sns_media(app, post_id, media_index, variant):
    """下载并自动解密指定朋友圈配图，返回本地 file:// 路径。"""
    output_json(_call(lambda: app.bridge.sns_media(post_id, media_index=media_index, variant=variant)))


@sns.command("post")
@click.argument("text")
@click.option("--visibility", type=click.Choice(["public", "private", "partial"]), default="public")
@click.option("--visible-to", "visible_users", multiple=True, help="部分可见时的好友昵称/备注或 wxid")
@click.pass_obj
def sns_post(app, text, visibility, visible_users):
    """发布文字朋友圈（需开启 snsWrite 且捕获发布样本）。"""
    resolved = []
    for u in visible_users:
        resolved.append(app.try_resolve_username(u) or u)
    output_json(
        _call(
            lambda: app.bridge.sns_post(
                text,
                visibility=visibility,
                visible_user_ids=resolved or None,
                confirm=True,
            )
        )
    )


@sns.command("comment")
@click.argument("post_id")
@click.argument("text")
@click.option("--reply-to", "reply_comment_id", default="", help="回复指定 comment_id")
@click.pass_obj
def sns_comment(app, post_id, text, reply_comment_id):
    """评论朋友圈或回复指定评论（需开启 snsWrite）。"""
    output_json(
        _call(
            lambda: app.bridge.sns_comment(
                post_id,
                text,
                reply_comment_id=reply_comment_id,
                confirm=True,
            )
        )
    )


@sns.command("like")
@click.argument("post_id")
@click.pass_obj
def sns_like(app, post_id):
    """给指定朋友圈点赞（需开启 snsWrite）。"""
    output_json(_call(lambda: app.bridge.sns_like(post_id, confirm=True)))
