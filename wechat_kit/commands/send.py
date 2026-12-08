"""主动发送消息 — 通过本地 OneBot Bridge 发私聊/群聊文本与语音"""

from __future__ import annotations

import base64
import os
import sys

import click

from ..core.bridge_client import BridgeError
from ..output.formatter import output_json, output_text


def _resolve_target(app, target: str) -> str:
    resolved = app.try_resolve_username(target)
    if resolved:
        return resolved
    click.echo(
        f"无法把目标 '{target}' 解析为 wxid 或 @chatroom。请传完整 wxid/群ID，或先运行 `wx contacts --query \"{target}\"`。",
        err=True,
    )
    sys.exit(1)


@click.command("send")
@click.argument("target")
@click.argument("text")
@click.option(
    "--type",
    "chat_type",
    type=click.Choice(["auto", "private", "group"]),
    default="auto",
    help="会话类型（默认按 @chatroom 自动识别）",
)
@click.option("--at", "at_targets", multiple=True, help="群聊 @ 成员（可多次传入，支持昵称/备注或 wxid）")
@click.option("--dry-run", is_flag=True, help="仅解析目标并输出将发送的 JSON，不实际发送")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def send(app, target, text, chat_type, at_targets, dry_run, fmt):
    """发送文本消息（支持按好友备注/昵称/群名自动解析，或直接传 wxid/@chatroom）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")

    resolved_at = []
    for member in at_targets:
        resolved_at.append(_resolve_target(app, member))

    if dry_run:
        preview = {
            "dry_run": True,
            "target_input": target,
            "target_id": target_id,
            "chat_type": "group" if is_group else "private",
            "at": resolved_at,
            "text": text,
        }
        output_json(preview)
        return

    try:
        resp = app.bridge.send_message(target_id, text, is_group=is_group, at_users=resolved_at)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    result = {
        "ok": True,
        "target_id": target_id,
        "chat_type": "group" if is_group else "private",
        "response": resp,
    }
    if fmt == "json":
        output_json(result)
    else:
        output_text(f"已发送到 {target_id}")


@click.command("send-voice")
@click.argument("target")
@click.argument("audio_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--duration-ms", type=int, default=2000, help="语音时长（毫秒，默认 2000）")
@click.option(
    "--type",
    "chat_type",
    type=click.Choice(["auto", "private", "group"]),
    default="auto",
)
@click.pass_obj
def send_voice(app, target, audio_file, duration_ms, chat_type):
    """发送语音消息（传入 16k 单声道 s16le PCM 或 16k WAV，需开启 r3VoiceSend）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")

    with open(os.path.abspath(audio_file), "rb") as f:
        raw = f.read()
    pcm_b64 = base64.b64encode(raw).decode("ascii")

    try:
        resp = app.bridge.send_voice(target_id, pcm_b64, duration_ms, is_group=is_group)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    output_json({"ok": True, "target_id": target_id, "duration_ms": duration_ms, "response": resp})
