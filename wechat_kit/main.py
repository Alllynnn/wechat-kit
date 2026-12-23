"""wechat-kit (wx) 统一入口 — 本地只读全库查询 + 实时 OneBot Bridge 主动交互"""

import sys

import click

from . import __version__
from .core.context import AppContext

_BRIDGE_ONLY_COMMANDS = {
    "init",
    "version",
    "doctor",
    "setup-bridge",
    "protocol",
    "bridge",
    "channels",
    "mp",
    "finder",
    "send",
    "reply",
    "revoke",
    "send-voice",
    "send-image",
    "send-file",
    "send-video",
    "pat",
    "fetch-image",
    "fetch-voice",
    "transcribe-voice",
    "media-status",
    "voice-status",
    "sns",
    "archive",
    "biz-read",
    "daemon",
    "astrbot",
    "companion",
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
      wx unread / new-messages               # 未读会话 / 增量新消息
      wx history "AI交流群" --limit 20       # 查看历史消息
      wx search "关键词" --chat "AI交流群"   # 全文搜索消息
      wx contacts / members / favorites      # 通讯录 / 群成员 / 收藏夹
      wx files --kind file --exists-only     # 检索本地落盘的文件/图片/视频路径
      wx biz --days 7 --limit 20             # 查询公众号/服务号推送文章列表
      wx biz-read "<mp.weixin.qq.com URL>"   # 抓取公众号文章正文并转 Markdown
      wx finder list [--source chat|fav|sns] # 视频号聚合检索（支持 download 封面/媒体）
      wx voice-local [--export <svr_id>]     # 本地历史语音检索与 SILK 导出
      wx emoticons [--packs]                 # 自定义表情包与商店专辑
      wx sns-local / solitaire / stats / export

    \b
    实时 Hook / 主动交互（OneBot Bridge 127.0.0.1:58080）:
      wx bridge status | toggle              # 查看微信、Bridge、开关与 LaunchAgent 状态
      wx send / send-image / send-file / send-video / send-voice / pat
      wx fetch-image / fetch-voice / voice-status
      wx sns status | timeline | sync | detail | media | post | comment | like
      wx archive [--recalls]                 # 实时群归档与防撤回记录
    """
    if ctx.invoked_subcommand in ("init", "version", "doctor", "setup-bridge", "protocol"):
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

# ---- 2. 新增本地只读库 & 内容解析命令 ----
from .commands.biz import biz
from .commands.biz_read import biz_read
from .commands.emoticons import emoticons
from .commands.files import files
from .commands.finder import finder
from .commands.sns_local import sns_local
from .commands.solitaire import solitaire
from .commands.voice_local import voice_local

# ---- 3. 新增实时 Bridge、Channels/MP Sidecar 与归档命令 ----
from .commands.archive import archive
from .commands.astrbot import astrbot
from .commands.bridge import bridge
from .commands.channels import channels
from .commands.companion import companion
from .commands.daemon import daemon
from .commands.doctor import doctor
from .commands.media import fetch_file, fetch_image, fetch_voice, media_status, transcribe_voice, voice_status
from .commands.mp import mp
from .commands.protocol import protocol
from .commands.send import pat, reply, revoke, send, send_file, send_image, send_video, send_voice
from .commands.setup_bridge import setup_bridge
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
    files,
    biz,
    biz_read,
    finder,
    voice_local,
    emoticons,
    sns_local,
    solitaire,
    send,
    reply,
    revoke,
    send_image,
    send_file,
    send_video,
    send_voice,
    pat,
    fetch_file,
    fetch_image,
    fetch_voice,
    transcribe_voice,
    media_status,
    voice_status,
    sns,
    bridge,
    setup_bridge,
    protocol,
    doctor,
    channels,
    mp,
    archive,
    daemon,
    astrbot,
    companion,
):
    cli.add_command(_cmd)


if __name__ == "__main__":
    cli()
