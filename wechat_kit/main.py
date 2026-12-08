"""wechat-kit (wx) 统一入口 — 本地只读查库 + 实时 OneBot Bridge 主动交互"""

import sys

import click

from . import __version__
from .core.context import AppContext

_BRIDGE_ONLY_COMMANDS = {
    "init",
    "version",
    "bridge",
    "send",
    "send-voice",
    "fetch-image",
    "fetch-voice",
    "voice-status",
    "sns",
    "archive",
}


@click.group()
@click.version_option(version=__version__, prog_name="wx (wechat-kit)")
@click.option(
    "--config",
    "config_path",
    default=None,
    envvar="WECHAT_CLI_CONFIG",
    help="config.json 路径（默认自动查找 ~/.wechat-kit 或 ~/.wechat-cli）",
)
@click.pass_context
def cli(ctx, config_path):
    """WeChat Kit (wx) — 本地微信全库查询 + 实时 Hook 主动交互统一工具箱

    \b
    本地只读查库（SQLCipher，零风控）:
      wx init                                # 首次使用：提取密钥
      wx sessions --limit 10                 # 最近会话列表
      wx unread                              # 查看未读会话
      wx history "AI交流群" --limit 20       # 查看历史消息
      wx search "关键词" --chat "AI交流群"   # 全文搜索消息
      wx contacts --query "张"               # 搜索联系人/群
      wx members "AI交流群"                  # 查看群成员
      wx favorites --limit 20                # 查看微信收藏夹
      wx biz --days 7 --limit 20             # 查询公众号/服务号推送文章
      wx sns-local --limit 20                # 查询本地缓存朋友圈
      wx solitaire --limit 10                # 查询群接龙
      wx stats / export / new-messages       # 统计、导出与增量消息

    \b
    实时 Hook / 主动交互（OneBot Bridge 127.0.0.1:58080）:
      wx bridge status                       # 查看微信、Bridge、开关与 LaunchAgent 状态
      wx send "张三" "你好"                  # 按备注/昵称/群名或 wxid 发消息
      wx fetch-image <message_id>            # 下载入站图片（供多模态识图）
      wx fetch-voice <message_id>            # 下载入站语音（供转写）
      wx sns status / timeline / media       # 实时朋友圈读写与配图解密
      wx archive [--recalls]                 # 查看实时群归档与防撤回记录
    """
    if ctx.invoked_subcommand in ("init", "version"):
        return

    require_db = ctx.invoked_subcommand not in _BRIDGE_ONLY_COMMANDS
    try:
        ctx.obj = AppContext(config_path, require_db=require_db)
    except FileNotFoundError as e:
        click.echo(str(e), err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"初始化失败: {e}", err=True)
        sys.exit(1)


# ---- 1. 原有本地查库命令 ----
from .commands.contacts import contacts
from .commands.export import export
from .commands.favorites import favorites
from .commands.history import history
from .commands.init import init
from .commands.members import members
from .commands.new_messages import new_messages
from .commands.search import search
from .commands.sessions import sessions
from .commands.stats import stats
from .commands.unread import unread

# ---- 2. 新增本地只读库命令 ----
from .commands.biz import biz
from .commands.sns_local import sns_local
from .commands.solitaire import solitaire

# ---- 3. 新增实时 Bridge 与归档命令 ----
from .commands.archive import archive
from .commands.bridge import bridge
from .commands.media import fetch_image, fetch_voice, voice_status
from .commands.send import send, send_voice
from .commands.sns import sns

for _cmd in (
    init,
    sessions,
    unread,
    new_messages,
    history,
    search,
    contacts,
    members,
    favorites,
    stats,
    export,
    biz,
    sns_local,
    solitaire,
    send,
    send_voice,
    fetch_image,
    fetch_voice,
    voice_status,
    sns,
    bridge,
    archive,
):
    cli.add_command(_cmd)


if __name__ == "__main__":
    cli()
