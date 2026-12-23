"""入站媒体按需拉取 — 文件 / 图片 / 语音统一接收与通道诊断"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import click

from ..core.bridge_client import BridgeError
from ..core.gui_sender import probe_gui_send_status, should_use_gui_for_media
from ..core.media_receiver import fetch_wechat_file
from ..core.voice_transcribe import transcribe_audio_file, transcribe_wechat_voice_message
from ..output.formatter import output_json


@click.command("fetch-file")
@click.option("--message-id", "-m", default=None, help="指定入站消息 message_id（支持文件/图片/语音）")
@click.option("--chat", "-c", default=None, help="按会话名称、备注或 wxid/@chatroom 查找最新附件")
@click.option("--query", "-q", default=None, help="按文件名关键词过滤")
@click.option("--ext", default=None, help="按扩展名过滤，例如 pdf / pptx / docx / xlsx")
@click.option(
    "--kind",
    "-k",
    type=click.Choice(["file", "image", "video", "voice", "all"]),
    default="file",
    show_default=True,
    help="附件类型",
)
@click.option("--out-dir", "-o", default=None, help="可选：将已落盘附件复制到指定本地目录（如 /tmp/wx-media）")
@click.pass_obj
def fetch_file(app, message_id, chat, query, ext, kind, out_dir):
    """统一接收/定位微信聊天文件、图片、视频或语音，返回可读本地路径。"""
    res = fetch_wechat_file(
        app,
        message_id=message_id,
        chat=chat,
        query=query,
        ext=ext,
        kind=kind,
        out_dir=out_dir,
    )
    output_json(res)
    if not res.get("ok"):
        sys.exit(1)


@click.command("media-status")
@click.pass_obj
def media_status(app):
    """查看微信收发文件/图片通道诊断状态（Bridge 模式、锁屏态、辅助功能与录屏校验权限）。"""
    conf_path = app.bridge_settings.get("wechat_conf", "")
    wechat_app = app.bridge_settings.get("wechat_app") or os.environ.get("WECHAT_KIT_APP") or "/Applications/WeChat-Chatter.app"
    r3_mode = should_use_gui_for_media(conf_path)
    bridge_listening = app.bridge.is_listening()
    try:
        gui_probe = probe_gui_send_status(wechat_app)
    except Exception as exc:
        gui_probe = {"ok": False, "code": "probe_failed", "message": str(exc)}

    req2buf_mode = ""
    if conf_path and os.path.isfile(conf_path):
        try:
            req2buf_mode = str(json.loads(Path(conf_path).read_text(encoding="utf-8")).get("req2bufSendMode") or "")
        except Exception:
            pass

    output_json(
        {
            "receive": {
                "file_local_db": True,
                "image_bridge_fetch": bridge_listening,
                "voice_bridge_fetch": bridge_listening,
            },
            "send": {
                "bridge_listening": bridge_listening,
                "bridge_mode": req2buf_mode,
                "bridge_media_supported": not r3_mode,
                "recommended_channel": "gui_paste" if r3_mode else "bridge",
                "gui_probe": gui_probe,
            },
        }
    )


@click.command("fetch-image")
@click.argument("message_id")
@click.pass_obj
def fetch_image(app, message_id):
    """按 message_id 下载/解密入站聊天图片到本地并返回文件路径。"""
    try:
        resp = app.bridge.fetch_image(message_id)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json(resp)


@click.command("fetch-voice")
@click.argument("message_id")
@click.option("--file-type", "file_types", type=int, multiple=True, help="可选，覆盖 triggerDownload 的 fileType")
@click.pass_obj
def fetch_voice(app, message_id, file_types):
    """按 message_id 下载入站聊天语音到本地。"""
    try:
        resp = app.bridge.fetch_voice(message_id, list(file_types) if file_types else None)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json(resp)


@click.command("voice-status")
@click.pass_obj
def voice_status(app):
    """查看本地 OneBot bridge 语音收发通道诊断状态。"""
    try:
        resp = app.bridge.voice_status()
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json(resp)


@click.command("transcribe-voice")
@click.argument("source")
@click.option("--language", "-l", default="zh", show_default=True, help="识别语言（默认 zh，传空自动检测）")
@click.pass_obj
def transcribe_voice(app, source, language):
    """离线将微信语音消息（传入 message_id）或本地 SILK/WAV/MP3 文件转写为文字。"""
    expanded = os.path.abspath(os.path.expanduser(source))
    if os.path.isfile(expanded):
        try:
            res = transcribe_audio_file(expanded, language=language)
        except Exception as exc:
            output_json({"ok": False, "path": expanded, "error": str(exc)})
            sys.exit(1)
    else:
        res = transcribe_wechat_voice_message(app, source, language=language)
    output_json(res)
    if not res.get("ok"):
        sys.exit(1)
