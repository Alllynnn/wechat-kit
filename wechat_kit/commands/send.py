"""主动发送消息 — 通过本地 OneBot Bridge 发私聊/群聊文本与语音"""

from __future__ import annotations

import base64
from datetime import datetime
import os
import random
import re
import sqlite3
import sys
import time

import click

from ..core.bridge_client import BridgeError
from ..core.contacts import get_contact_names, get_contact_nicknames, get_group_members, get_self_username
from ..core.gui_sender import (
    GuiSendError,
    clear_pending_at_meta,
    read_last_revoke_result,
    send_wechat_media_gui,
    should_use_gui_for_media,
    write_pending_at_meta,
    write_pending_filename_meta,
    write_pending_revoke_meta,
)
from ..core.inbox_daemon import DEFAULT_INBOX_DB, record_ai_sent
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


def _resolve_search_name(app, target_input: str, target_id: str, explicit_search_name: str | None = None) -> str:
    if explicit_search_name and explicit_search_name.strip():
        return explicit_search_name.strip()
    if target_id == "filehelper":
        return "文件传输助手"
    # 若用户输入本身就是中文群名/备注（非 wxid_ / @chatroom），优先使用
    if target_input and not target_input.startswith("wxid_") and not target_input.endswith("@chatroom"):
        return target_input.strip()
    try:
        app.ensure_db()
        names = get_contact_names(app.cache, app.decrypted_dir)
        display = names.get(target_id)
        if display:
            return str(display)
    except Exception:
        pass
    return target_input or target_id


_INLINE_AT_WXID_RE = re.compile(r"@(wxid_[A-Za-z0-9_-]+)")


def _load_at_name_maps(app, target_id: str, is_group: bool) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """加载微信原生 @ 昵称映射：优先 群昵称(group_nickname) -> 对方微信昵称(nick_name)，不暴露私下备注(remark)。

    返回: (contact_nicknames, group_at_names, group_lookup_by_name)
    """
    contact_nicknames: dict[str, str] = {}
    group_at_names: dict[str, str] = {}
    group_lookup: dict[str, str] = {}
    try:
        app.ensure_db()
        contact_nicknames = get_contact_nicknames(app.cache, app.decrypted_dir) or {}
        if is_group and target_id.endswith("@chatroom"):
            ginfo = get_group_members(target_id, app.cache, app.decrypted_dir) or {}
            for m in ginfo.get("members") or []:
                uname = str(m.get("username") or "").strip()
                if not uname:
                    continue
                g_nick = str(m.get("group_nickname") or "").strip()
                nick = str(m.get("nick_name") or "").strip()
                remark = str(m.get("remark") or "").strip()
                # 严格遵循微信原生群聊 @（长按头像）优先级：群昵称 > 微信昵称，绝不优先用私下 remark
                at_name = g_nick or nick
                if at_name and at_name != uname and not at_name.startswith("wxid_"):
                    group_at_names[uname] = at_name
                # 允许调用方用群昵称 / 微信昵称 / 备注名任一方式指定 --at 目标
                for alias in (g_nick, nick, remark):
                    if alias:
                        group_lookup.setdefault(alias.lower(), uname)
    except Exception:
        pass
    return contact_nicknames, group_at_names, group_lookup


def _lookup_display_name(
    wxid: str,
    raw_input: str,
    contact_nicknames: dict[str, str],
    group_at_names: dict[str, str],
) -> str:
    """按微信原生群聊长按头像 @ 规则解析显示名：群昵称 > 微信昵称（不暴露私下备注）。"""
    for mapping in (group_at_names, contact_nicknames):
        name = str(mapping.get(wxid) or "").strip()
        if name and name != wxid and not name.startswith("wxid_"):
            return name
    raw = str(raw_input or "").strip()
    if raw and not raw.startswith("wxid_") and not raw.endswith("@chatroom"):
        return raw
    return ""


def _format_at_mentions_for_text(
    text: str,
    explicit_at: list[tuple[str, str]],
    *,
    contact_names: dict[str, str],
    group_member_names: dict[str, str],
) -> tuple[str, list[str], dict[str, str]]:
    """将正文中的 @wxid_... 和 --at 参数统一规范为 @真实显示名，绝不向微信正文输出原始 wxid。"""
    all_wxids: list[str] = []
    name_map: dict[str, str] = {}

    def _add_wxid(wxid: str, dname: str) -> None:
        if wxid and wxid not in all_wxids:
            all_wxids.append(wxid)
        if wxid and dname:
            name_map[wxid] = dname

    # 1. 替换正文中误传入的 @wxid_...
    def _replace_inline(match: re.Match[str]) -> str:
        wxid = match.group(1)
        dname = _lookup_display_name(wxid, "", contact_names, group_member_names)
        _add_wxid(wxid, dname)
        if dname:
            return f"@{dname}"
        return ""

    cleaned = _INLINE_AT_WXID_RE.sub(_replace_inline, text or "")
    cleaned = re.sub(r"^[ \t\u2005]+", "", cleaned) if text != cleaned else cleaned

    # 2. 拼接显式 --at 成员的 @显示名\u2005（若正文开头尚未包含该 @显示名）
    prefixes: list[str] = []
    for raw_member, wxid in explicit_at:
        dname = _lookup_display_name(wxid, raw_member, contact_names, group_member_names)
        _add_wxid(wxid, dname)
        if not dname:
            continue
        already = (
            cleaned.startswith(f"@{dname}\u2005")
            or cleaned.startswith(f"@{dname} ")
            or cleaned.startswith(f"@{dname}，")
            or cleaned.startswith(f"@{dname},")
            or cleaned == f"@{dname}"
        )
        if not already and f"@{dname}\u2005" not in prefixes:
            prefixes.append(f"@{dname}\u2005")

    if prefixes:
        cleaned = "".join(prefixes) + cleaned

    return cleaned, all_wxids, name_map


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

    need_names = bool(at_targets) or bool(_INLINE_AT_WXID_RE.search(text or ""))
    contact_nicknames, group_at_names, group_lookup = (
        _load_at_name_maps(app, target_id, is_group) if need_names else ({}, {}, {})
    )

    explicit_at: list[tuple[str, str]] = []
    for member in at_targets:
        m_str = str(member or "").strip()
        if is_group and m_str.lower() in group_lookup:
            explicit_at.append((m_str, group_lookup[m_str.lower()]))
        else:
            explicit_at.append((m_str, _resolve_target(app, m_str)))

    if split_bubbles:
        normalized = text.replace("|||", "\n")
        raw_chunks = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
        if not raw_chunks:
            raw_chunks = [text]
    else:
        raw_chunks = [text]

    chunks: list[str] = []
    chunk_at_users: list[list[str]] = []
    chunk_at_names: list[dict[str, str]] = []
    for idx, raw_chunk in enumerate(raw_chunks):
        c_text, c_wxids, c_names = _format_at_mentions_for_text(
            raw_chunk,
            explicit_at if idx == 0 else [],
            contact_names=contact_nicknames,
            group_member_names=group_at_names,
        )
        chunks.append(c_text)
        chunk_at_users.append(c_wxids)
        chunk_at_names.append(c_names)

    resolved_at = chunk_at_users[0] if chunk_at_users else []
    resolved_at_names = chunk_at_names[0] if chunk_at_names else {}

    if dry_run:
        preview = {
            "dry_run": True,
            "target_input": target,
            "target_id": target_id,
            "chat_type": "group" if is_group else "private",
            "at": resolved_at,
            "at_names": resolved_at_names,
            "split": split_bubbles,
            "chunks": chunks,
            "text": chunks[0] if len(chunks) == 1 else "\n".join(chunks),
        }
        output_json(preview)
        return

    conf_path = app.bridge_settings.get("wechat_conf", "")
    responses = []
    lo = max(0.0, float(delay_min))
    hi = max(lo, float(delay_max))
    for idx, chunk in enumerate(chunks):
        if idx > 0 and hi > 0:
            time.sleep(random.uniform(lo, hi))
        if is_group and chunk_at_users[idx]:
            write_pending_at_meta(
                conf_path,
                target_id,
                chunk_at_users[idx],
                chunk_at_names[idx],
                content=chunk,
            )
        elif is_group:
            clear_pending_at_meta(conf_path)
        try:
            # 不传 onebot 原生 type="at" 段（WeChat 4.2.x 下 onebot 的 userID2NicknameMap
            # 缓存为原始 wxid，会导致正文拼接 "@wxid_xxx"）；改为由上方直接拼接 "@真实显示名\u2005"
            # 并通过 pending_at_meta.json 交由底层 R3 文本补丁注入 <atuserlist>。
            resp = app.bridge.send_message(
                target_id,
                chunk,
                is_group=is_group,
                at_users=[],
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
        "at": resolved_at,
        "at_names": resolved_at_names,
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
@click.option("--duration-ms", type=int, default=0, help="语音时长（毫秒，默认 0=按音频实际时长自动计算，最低 1000ms）")
@click.option(
    "--type",
    "chat_type",
    type=click.Choice(["auto", "private", "group"]),
    default="auto",
)
@click.option("--dry-run", is_flag=True, help="仅解析目标与转换音频元数据，不实际发送")
@click.pass_obj
def send_voice(app, target, audio_file, duration_ms, chat_type, dry_run):
    """发送语音消息（自动兼容 MP3/M4A/WAV/AIFF/SILK/PCM 并转为 16k 单声道 PCM，锁屏可用）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")
    abs_audio = os.path.abspath(os.path.expanduser(audio_file))
    ext = os.path.splitext(abs_audio)[1].lower()

    if ext in (".pcm", ".raw"):
        with open(abs_audio, "rb") as f:
            pcm_bytes = f.read()
    else:
        from ..core.voice_transcribe import decode_audio_to_pcm16k

        try:
            pcm_bytes = decode_audio_to_pcm16k(abs_audio)
        except Exception as exc:
            click.echo(f"音频转码 16k PCM 失败: {exc}", err=True)
            sys.exit(1)

    effective_ms = int(duration_ms) if int(duration_ms or 0) > 0 else max(1000, int(round(len(pcm_bytes) / 32.0)))

    if dry_run:
        output_json(
            {
                "dry_run": True,
                "target_id": target_id,
                "chat_type": "group" if is_group else "private",
                "source": abs_audio,
                "pcm_bytes": len(pcm_bytes),
                "duration_ms": effective_ms,
            }
        )
        return

    pcm_b64 = base64.b64encode(pcm_bytes).decode("ascii")
    try:
        resp = app.bridge.send_voice(target_id, pcm_b64, effective_ms, is_group=is_group)
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    record_ai_sent(target_id, "[语音]", only_if_initialized=True)
    output_json(
        {
            "ok": True,
            "channel": "bridge",
            "headless": True,
            "target_id": target_id,
            "duration_ms": effective_ms,
            "pcm_bytes": len(pcm_bytes),
            "response": resp,
        }
    )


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


def _dispatch_media_send(
    app,
    *,
    media_type: str,
    target: str,
    source: str,
    chat_type: str,
    mode: str,
    search_name: str | None,
    caption: str | None,
    verify_header: bool,
    dry_run: bool,
) -> None:
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")
    resolved_search = _resolve_search_name(app, target, target_id, search_name)
    conf_path = app.bridge_settings.get("wechat_conf", "")
    wechat_app = app.bridge_settings.get("wechat_app") or os.environ.get("WECHAT_KIT_APP") or "/Applications/WeChat-Chatter.app"
    use_gui_auto = should_use_gui_for_media(conf_path)
    chosen_mode = ("gui" if use_gui_auto else "bridge") if mode == "auto" else mode

    if dry_run:
        output_json(
            {
                "dry_run": True,
                "type": media_type,
                "target_input": target,
                "target_id": target_id,
                "search_name": resolved_search,
                "chat_type": "group" if is_group else "private",
                "mode": chosen_mode,
                "verify_header": verify_header,
                "caption": caption or "",
                "source": source,
            }
        )
        return

    caption_resp = None
    if caption and caption.strip():
        try:
            caption_resp = app.bridge.send_message(target_id, caption.strip(), is_group=is_group)
            record_ai_sent(target_id, caption.strip(), only_if_initialized=True)
        except BridgeError:
            caption_resp = None

    if chosen_mode == "bridge":
        local_meta_path = ""
        if source.startswith("file://"):
            from urllib.parse import unquote, urlparse
            local_meta_path = unquote(urlparse(source).path)
        elif not source.startswith(("http://", "https://", "base64://")):
            local_meta_path = os.path.abspath(os.path.expanduser(source))

        file_spec = _to_file_spec(source, prefer_base64=True)
        if media_type == "file" and local_meta_path and os.path.isfile(local_meta_path):
            write_pending_filename_meta(conf_path, target_id, local_meta_path)
        try:
            resp = app.bridge.send_media(target_id, media_type, file_spec, is_group=is_group)
            fname = os.path.basename(local_meta_path) if local_meta_path and os.path.isfile(local_meta_path) else ""
            fsize = os.path.getsize(local_meta_path) if local_meta_path and os.path.isfile(local_meta_path) else None
            record_ai_sent(
                target_id,
                f"[文件: {fname}]" if (media_type == "file" and fname) else f"[{media_type}]",
                only_if_initialized=True,
            )
            output_json(
                {
                    "ok": True,
                    "channel": "bridge",
                    "headless": True,
                    "target_id": target_id,
                    "type": media_type,
                    "file_name": fname,
                    "file_size": fsize,
                    "caption_sent": caption_resp is not None,
                    "response": resp,
                }
            )
            return
        except BridgeError as exc:
            if mode == "bridge":
                click.echo(str(exc), err=True)
                sys.exit(1)
            # auto 模式下 Bridge 媒体发送失败时自动降级到桌面粘贴发送

    try:
        gui_res = send_wechat_media_gui(
            target_id,
            resolved_search,
            source,
            wechat_app=wechat_app,
            verify_header=verify_header,
        )
    except GuiSendError as exc:
        output_json(
            {
                "ok": False,
                "channel": "gui_paste",
                "type": media_type,
                "target_id": target_id,
                "search_name": resolved_search,
                "code": exc.code,
                "error": str(exc),
                "detail": exc.detail,
            }
        )
        sys.exit(1)

    gui_res["type"] = media_type
    if caption and caption.strip():
        gui_res["caption_sent"] = caption_resp is not None
    output_json(gui_res)


@click.command("send-image")
@click.argument("target")
@click.argument("image_source")
@click.option("--type", "chat_type", type=click.Choice(["auto", "private", "group"]), default="auto")
@click.option("--mode", type=click.Choice(["auto", "gui", "bridge"]), default="auto", show_default=True, help="发送通道：auto 自动适配（r3MediaSend=true 时走底层无头通道），也可强制 gui 或 bridge")
@click.option("--search-name", default=None, help="桌面端搜索会话使用的显示名称（默认自动从通讯录解析）")
@click.option("--caption", default=None, help="可选：发送图片前同步发送一条文字附言")
@click.option("--verify-header/--no-verify-header", default=True, show_default=True, help="发送前用 macOS Vision OCR 校验打开的微信会话标题防误发")
@click.option("--dry-run", is_flag=True, help="仅校验参数与目标解析，不实际发送")
@click.pass_obj
def send_image(app, target, image_source, chat_type, mode, search_name, caption, verify_header, dry_run):
    """发送图片消息（支持本地路径、file://、base64:// 或 http(s):// URL，R3 底层无头锁屏直发，异常自动降级桌面通道）。"""
    _dispatch_media_send(
        app,
        media_type="image",
        target=target,
        source=image_source,
        chat_type=chat_type,
        mode=mode,
        search_name=search_name,
        caption=caption,
        verify_header=verify_header,
        dry_run=dry_run,
    )


@click.command("send-file")
@click.argument("target")
@click.argument("file_source")
@click.option("--type", "chat_type", type=click.Choice(["auto", "private", "group"]), default="auto")
@click.option("--mode", type=click.Choice(["auto", "gui", "bridge"]), default="auto", show_default=True, help="发送通道：auto 自动适配（r3MediaSend=true 时走底层无头通道），也可强制 gui 或 bridge")
@click.option("--search-name", default=None, help="桌面端搜索会话使用的显示名称（默认自动从通讯录解析）")
@click.option("--caption", default=None, help="可选：发送文件前同步发送一条文字附言")
@click.option("--verify-header/--no-verify-header", default=True, show_default=True, help="发送前用 macOS Vision OCR 校验打开的微信会话标题防误发")
@click.option("--dry-run", is_flag=True, help="仅校验参数与目标解析，不实际发送")
@click.pass_obj
def send_file(app, target, file_source, chat_type, mode, search_name, caption, verify_header, dry_run):
    """发送文件消息（支持 PPTX/PDF/DOCX/HTML/ZIP 等任意本地文件或 URL，R3 底层无头锁屏直发并保留原文件名）。"""
    _dispatch_media_send(
        app,
        media_type="file",
        target=target,
        source=file_source,
        chat_type=chat_type,
        mode=mode,
        search_name=search_name,
        caption=caption,
        verify_header=verify_header,
        dry_run=dry_run,
    )


@click.command("send-video")
@click.argument("target")
@click.argument("video_source")
@click.option("--type", "chat_type", type=click.Choice(["auto", "private", "group"]), default="auto")
@click.option("--mode", type=click.Choice(["auto", "gui", "bridge"]), default="auto", show_default=True, help="发送通道：auto 自动适配（r3MediaSend=true 时走底层无头 uploadvideo），也可强制 gui 或 bridge")
@click.option("--search-name", default=None, help="桌面端搜索会话使用的显示名称（默认自动从通讯录解析）")
@click.option("--caption", default=None, help="可选：发送视频前同步发送一条文字附言")
@click.option("--verify-header/--no-verify-header", default=True, show_default=True, help="发送前用 macOS Vision OCR 校验打开的微信会话标题防误发")
@click.option("--dry-run", is_flag=True, help="仅校验参数与目标解析，不实际发送")
@click.pass_obj
def send_video(app, target, video_source, chat_type, mode, search_name, caption, verify_header, dry_run):
    """发送视频消息（支持本地 mp4 路径或 URL，R3 底层无头 uploadvideo 锁屏直发，异常自动降级桌面通道）。"""
    _dispatch_media_send(
        app,
        media_type="video",
        target=target,
        source=video_source,
        chat_type=chat_type,
        mode=mode,
        search_name=search_name,
        caption=caption,
        verify_header=verify_header,
        dry_run=dry_run,
    )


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


def _lookup_inbox_message(message_id: str, chat_id: str = "") -> dict | None:
    mid = str(message_id or "").strip()
    if not mid:
        return None
    try:
        if not DEFAULT_INBOX_DB.is_file():
            return None
        con = sqlite3.connect(f"file:{DEFAULT_INBOX_DB}?mode=ro", uri=True, timeout=3.0)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute(
                """
                SELECT id, message_id, chat_id, user_id, sender_nickname, is_self,
                       msg_type, event_time, content
                FROM inbox_events
                WHERE message_id = ? OR (CAST(id AS TEXT) = ? AND (? = '' OR chat_id = ?))
                ORDER BY id DESC LIMIT 1
                """,
                (mid, mid, chat_id, chat_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            con.close()
    except Exception:
        return None


def _iso_to_ms(iso_str: str) -> int:
    raw = str(iso_str or "").strip()
    if not raw:
        return int(time.time() * 1000)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except Exception:
        return int(time.time() * 1000)


@click.command("reply")
@click.argument("target")
@click.argument("message_id")
@click.argument("text")
@click.option("--type", "chat_type", type=click.Choice(["auto", "private", "group"]), default="auto")
@click.option("--refer-sender", default="", help="可选：覆盖被引用消息发送者 wxid（默认自动从 inbox.db 查找）")
@click.option("--refer-name", default="", help="可选：覆盖被引用消息显示昵称（默认自动按群昵称→微信昵称解析）")
@click.option("--refer-content", default="", help="可选：覆盖被引用消息正文")
@click.option("--refer-msg-type", type=int, default=0, help="可选：被引用消息类型 (1=文本 3=图片 43=视频 49=文件)")
@click.option("--dry-run", is_flag=True, help="仅解析引用元数据与目标，不实际发送")
@click.pass_obj
def reply(app, target, message_id, text, chat_type, refer_sender, refer_name, refer_content, refer_msg_type, dry_run):
    """引用回复指定消息（底层无头 sendappmsg type=57，锁屏可用）。"""
    target_id = _resolve_target(app, target)
    is_group = target_id.endswith("@chatroom") if chat_type == "auto" else (chat_type == "group")

    rec = _lookup_inbox_message(message_id, target_id)
    real_msg_id = str((rec or {}).get("message_id") or message_id).strip()
    sender_wxid = refer_sender.strip() or str((rec or {}).get("user_id") or "").strip()
    content_txt = refer_content if refer_content else str((rec or {}).get("content") or "")
    mtype = refer_msg_type or int((rec or {}).get("msg_type") or 1)
    create_ms = _iso_to_ms(str((rec or {}).get("event_time") or ""))

    contact_nicks, group_at_names, _ = _load_at_name_maps(app, target_id, is_group)
    display_name = refer_name.strip()
    if not display_name and sender_wxid:
        display_name = _lookup_display_name(sender_wxid, str((rec or {}).get("sender_nickname") or ""), contact_nicks, group_at_names)
    if not display_name:
        display_name = sender_wxid or "消息"

    clean_text, _, _ = _format_at_mentions_for_text(
        text,
        [],
        contact_names=contact_nicks,
        group_member_names=group_at_names,
    )

    if dry_run:
        output_json(
            {
                "dry_run": True,
                "target_id": target_id,
                "chat_type": "group" if is_group else "private",
                "refer_msg_id": real_msg_id,
                "refer_sender": sender_wxid,
                "refer_display_name": display_name,
                "refer_msg_type": mtype,
                "refer_create_time_ms": create_ms,
                "refer_content": content_txt,
                "text": clean_text,
            }
        )
        return

    try:
        resp = app.bridge.send_reply(
            target_id,
            clean_text,
            refer_msg_id=real_msg_id,
            refer_sender=sender_wxid,
            refer_msg_type=mtype,
            refer_create_time_ms=create_ms,
            refer_display_name=display_name,
            refer_content=content_txt,
            is_group=is_group,
        )
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    record_ai_sent(target_id, clean_text, only_if_initialized=True)
    output_json(
        {
            "ok": True,
            "channel": "bridge",
            "headless": True,
            "target_id": target_id,
            "refer_msg_id": real_msg_id,
            "refer_display_name": display_name,
            "text": clean_text,
            "response": resp,
        }
    )


@click.command("revoke")
@click.argument("target")
@click.argument("message_id")
@click.option("--client-msg-id", default="", help="可选：自定义 clientMsgId")
@click.option("--force", is_flag=True, help="跳过 is_self 检查强制发起撤回请求")
@click.option("--dry-run", is_flag=True, help="仅校验参数与目标解析，不实际撤回")
@click.pass_obj
def revoke(app, target, message_id, client_msg_id, force, dry_run):
    """撤回自己刚发送的消息（底层无头 revokemsg 0x252，锁屏可用，仅支持 2 分钟内本人消息）。"""
    target_id = _resolve_target(app, target)
    rec = _lookup_inbox_message(message_id, target_id)
    if rec and not rec.get("is_self") and not force:
        click.echo("仅支持撤回自己发送的消息（如需强制尝试请传 --force）。", err=True)
        sys.exit(1)

    real_msg_id = str((rec or {}).get("message_id") or message_id).strip()
    create_sec = int(_iso_to_ms(str((rec or {}).get("event_time") or "")) / 1000)
    self_wxid = ""
    try:
        app.ensure_db()
        self_wxid = get_self_username(app.db_dir, app.cache, app.decrypted_dir) or ""
    except Exception:
        self_wxid = ""
    if not self_wxid and rec and rec.get("is_self"):
        self_wxid = str(rec.get("user_id") or "")

    if dry_run:
        output_json(
            {
                "dry_run": True,
                "target_id": target_id,
                "from_user": self_wxid,
                "svr_new_msg_id": real_msg_id,
                "create_time": create_sec,
            }
        )
        return

    conf_path = app.bridge_settings.get("wechat_conf", "")
    ts_ms = int(time.time() * 1000)
    meta_res = write_pending_revoke_meta(
        conf_path,
        from_user=self_wxid,
        to_user=target_id,
        svr_new_msg_id=real_msg_id,
        client_msg_id=client_msg_id,
        create_time=create_sec,
        ts_ms=ts_ms,
    )
    if not meta_res:
        click.echo("无法写入撤回元数据（缺少 r3MediaMetaPath 配置）。", err=True)
        sys.exit(1)

    _, token_ts = meta_res
    sentinel = f"__wx_cmd__:revoke:{token_ts}"
    try:
        resp = app.bridge.send_message("filehelper", sentinel, is_group=False, at_users=[])
    except BridgeError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    srv_res = read_last_revoke_result(conf_path, after_ts_ms=token_ts, timeout_secs=4.0)
    output_json(
        {
            "ok": bool(srv_res.get("ok", True)) if srv_res else True,
            "target_id": target_id,
            "svr_new_msg_id": real_msg_id,
            "bridge_response": resp,
            "server_result": srv_res,
        }
    )
