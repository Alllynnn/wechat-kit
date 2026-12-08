"""主动发送消息 — 通过本地 OneBot Bridge 发私聊/群聊文本与语音"""

from __future__ import annotations

import base64
import os
import random
import sys
import time

import click

from ..core.bridge_client import BridgeError
from ..core.inbox_daemon import record_ai_sent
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
@click.option("--split", "split_bubbles", is_flag=True, help="按换行符拆分为多条短气泡并模拟打字间隔逐条发送")
@click.option("--delay-min", type=float, default=1.2, show_default=True, help="--split 最小气泡间隔秒数")
@click.option("--delay-max", type=float, default=2.8, show_default=True, help="--split 最大气泡间隔秒数")
@click.option("--dry-run", is_flag=True, help="仅解析目标并输出将发送的 JSON，不实际发送")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def send(app, target, text, chat_type, at_targets, split_bubbles, delay_min, delay_max, dry_run, fmt):
    """发送文本消息（支持按好友备注/昵称/群名自动解析，或直接传 wxid/@chatroom）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")

    resolved_at = []
    for member in at_targets:
        resolved_at.append(_resolve_target(app, member))

    if split_bubbles:
        normalized = text.replace("|||", "\n")
        chunks = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
        if not chunks:
            chunks = [text]
    else:
        chunks = [text]

    if dry_run:
        preview = {
            "dry_run": True,
            "target_input": target,
            "target_id": target_id,
            "chat_type": "group" if is_group else "private",
            "at": resolved_at,
            "split": split_bubbles,
            "chunks": chunks,
            "text": text,
        }
        output_json(preview)
        return

    responses = []
    lo = max(0.0, float(delay_min))
    hi = max(lo, float(delay_max))
    for idx, chunk in enumerate(chunks):
        if idx > 0 and hi > 0:
            time.sleep(random.uniform(lo, hi))
        try:
            resp = app.bridge.send_message(
                target_id,
                chunk,
                is_group=is_group,
                at_users=resolved_at if idx == 0 else [],
            )
        except BridgeError as exc:
            click.echo(str(exc), err=True)
            sys.exit(1)

        sent_msg_id = ""
        if isinstance(resp, dict):
            data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
            sent_msg_id = str(data.get("message_id") or data.get("msg_id") or "")
        record_ai_sent(target_id, chunk, message_id=sent_msg_id, only_if_initialized=True)
        responses.append(resp)

    result = {
        "ok": True,
        "target_id": target_id,
        "chat_type": "group" if is_group else "private",
        "sent_count": len(chunks),
        "response": responses[-1] if len(responses) == 1 else responses,
    }
    if fmt == "json":
        output_json(result)
    else:
        output_text(f"已发送到 {target_id}（{len(chunks)} 条）")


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


def _to_file_spec(source: str, *, prefer_base64: bool = True) -> str:
    if source.startswith(("http://", "https://", "base64://", "file://")):
        return source
    abs_path = os.path.abspath(os.path.expanduser(source))
    if not os.path.isfile(abs_path):
        click.echo(f"本地文件不存在: {abs_path}", err=True)
        sys.exit(1)
    if prefer_base64:
        with open(abs_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"base64://{b64}"
    return f"file://{abs_path}"


@click.command("send-image")
@click.argument("target")
@click.argument("image_source")
@click.option("--type", "chat_type", type=click.Choice(["auto", "private", "group"]), default="auto")
@click.option("--dry-run", is_flag=True, help="仅校验参数与目标解析，不实际发送")
@click.pass_obj
def send_image(app, target, image_source, chat_type, dry_run):
    """发送图片消息（支持本地图片路径、file://、base64:// 或 http(s):// URL）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")
    if dry_run:
        output_json(
            {
                "dry_run": True,
                "target_id": target_id,
                "chat_type": "group" if is_group else "private",
                "image_source": image_source,
            }
        )
        return
    file_spec = _to_file_spec(image_source, prefer_base64=True)
    try:
        resp = app.bridge.send_media(target_id, "image", file_spec, is_group=is_group)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json({"ok": True, "target_id": target_id, "type": "image", "response": resp})


@click.command("send-file")
@click.argument("target")
@click.argument("file_source")
@click.option("--type", "chat_type", type=click.Choice(["auto", "private", "group"]), default="auto")
@click.option("--dry-run", is_flag=True, help="仅校验参数与目标解析，不实际发送")
@click.pass_obj
def send_file(app, target, file_source, chat_type, dry_run):
    """发送文件消息（支持本地路径或 URL，走 bridge send_file_simple 通道）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")
    if dry_run:
        output_json(
            {
                "dry_run": True,
                "target_id": target_id,
                "chat_type": "group" if is_group else "private",
                "file_source": file_source,
            }
        )
        return
    file_spec = _to_file_spec(file_source, prefer_base64=False)
    try:
        resp = app.bridge.send_media(target_id, "file", file_spec, is_group=is_group)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json({"ok": True, "target_id": target_id, "type": "file", "response": resp})


@click.command("send-video")
@click.argument("target")
@click.argument("video_source")
@click.option("--type", "chat_type", type=click.Choice(["auto", "private", "group"]), default="auto")
@click.option("--dry-run", is_flag=True, help="仅校验参数与目标解析，不实际发送")
@click.pass_obj
def send_video(app, target, video_source, chat_type, dry_run):
    """发送视频消息（支持本地 mp4 路径或 URL）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")
    if dry_run:
        output_json(
            {
                "dry_run": True,
                "target_id": target_id,
                "chat_type": "group" if is_group else "private",
                "video_source": video_source,
            }
        )
        return
    file_spec = _to_file_spec(video_source, prefer_base64=False)
    try:
        resp = app.bridge.send_media(target_id, "video", file_spec, is_group=is_group)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json({"ok": True, "target_id": target_id, "type": "video", "response": resp})


@click.command("pat")
@click.argument("target")
@click.option("--member", default="", help="群聊拍一拍时的目标群成员（支持昵称/备注或 wxid）")
@click.option("--dry-run", is_flag=True, help="仅校验目标解析，不实际发送")
@click.pass_obj
def pat(app, target, member, dry_run):
    """发送拍一拍（需在 4_2_1_9_mac.json 开启 r3PatSend=true）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom")
    member_id = _resolve_target(app, member) if member else ("" if is_group else target_id)
    if is_group and not member_id:
        click.echo("群聊拍一拍需要通过 `--member` 指定要拍的群成员。", err=True)
        sys.exit(1)
    if dry_run:
        output_json({"dry_run": True, "target_id": target_id, "member_id": member_id, "is_group": is_group})
        return
    try:
        resp = app.bridge.send_pat(target_id, member_id=member_id, is_group=is_group)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    output_json({"ok": True, "target_id": target_id, "member_id": member_id, "response": resp})
