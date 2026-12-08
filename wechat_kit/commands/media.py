"""入站媒体按需拉取 — 图片/语音下载与语音通道状态"""

from __future__ import annotations

import sys

import click

from ..core.bridge_client import BridgeError
from ..output.formatter import output_json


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
