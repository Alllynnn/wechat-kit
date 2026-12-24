"""跨平台协议桥接 CLI（wx protocol）：内置官方 iLink 协议 + iPad 协议适配桥（GeWeChat / WeChatPadPro）。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

import click

from ..core.config import USER_HOME, load_bridge_settings
from ..core.platform_compat import safe_chmod
from ..protocol.base import ProtocolBackend, ProtocolBridgeServer
from ..protocol.ilink import DEFAULT_ILINK_BASE_URL, ILinkProtocolBackend
from ..protocol.inbox_store import InboxStore
from ..protocol.pad import PadProtocolBackend

DEFAULT_PROTOCOL_DIR = Path(
    os.environ.get("WECHAT_KIT_PROTOCOL_DIR") or (Path(USER_HOME) / ".wechat-kit" / "protocol")
).expanduser()


def _config_path(state_dir: Path) -> Path:
    return state_dir / "config.json"


def load_protocol_config(state_dir: Path = DEFAULT_PROTOCOL_DIR) -> Dict[str, Any]:
    path = _config_path(state_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {
        "version": 1,
        "backend": "ilink",
        "listen_host": "127.0.0.1",
        "listen_port": 58080,
        "bridge_token": os.environ.get("WECHAT_KIT_TOKEN", "MuseBot"),
        "inbox_db": str(Path(USER_HOME) / ".wechat-kit" / "runtime" / "inbox.db"),
        "ilink": {
            "base_url": DEFAULT_ILINK_BASE_URL,
            "poll_timeout_secs": 38.0,
        },
        "pad": {
            "profile": "gewechat",
            "base_url": "http://127.0.0.1:2531",
            "token_env": "WECHAT_PAD_TOKEN",
            "app_id": "",
            "self_wxid": "",
            "webhook_path": "/webhook/pad",
            "custom_endpoints": {},
        },
    }


def save_protocol_config(cfg: Dict[str, Any], state_dir: Path = DEFAULT_PROTOCOL_DIR) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = _config_path(state_dir)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    safe_chmod(path, 0o600)
    return path


def build_protocol_backend(
    cfg: Dict[str, Any],
    *,
    backend_override: str = "",
    state_dir: Path = DEFAULT_PROTOCOL_DIR,
) -> ProtocolBackend:
    choice = str(backend_override or cfg.get("backend") or "ilink").strip().lower()
    if choice == "ilink":
        icfg = cfg.get("ilink") if isinstance(cfg.get("ilink"), dict) else {}
        bot_token = os.environ.get("WECHAT_ILINK_BOT_TOKEN") or str(icfg.get("bot_token") or "")
        return ILinkProtocolBackend(
            base_url=str(icfg.get("base_url") or DEFAULT_ILINK_BASE_URL),
            bot_token=bot_token,
            state_dir=state_dir,
            poll_timeout_secs=float(icfg.get("poll_timeout_secs") or 38.0),
        )

    pcfg = cfg.get("pad") if isinstance(cfg.get("pad"), dict) else {}
    profile = choice if choice in ("gewechat", "wechatpadpro") else str(pcfg.get("profile") or "gewechat")
    token_env = str(pcfg.get("token_env") or "WECHAT_PAD_TOKEN").strip()
    token = os.environ.get(token_env) or str(pcfg.get("token") or "")
    return PadProtocolBackend(
        profile=profile,
        base_url=str(pcfg.get("base_url") or "http://127.0.0.1:2531"),
        token=token,
        app_id=str(pcfg.get("app_id") or ""),
        self_wxid=str(pcfg.get("self_wxid") or ""),
        custom_endpoints=pcfg.get("custom_endpoints") if isinstance(pcfg.get("custom_endpoints"), dict) else None,
    )


@click.group("protocol")
@click.option(
    "--state-dir",
    default=str(DEFAULT_PROTOCOL_DIR),
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="协议桥接配置与会话目录",
)
@click.pass_context
def protocol(ctx, state_dir: Path) -> None:
    """跨平台微信协议桥接（官方 iLink 零风控内置 + iPad 协议 GeWeChat/WeChatPadPro 适配）。"""
    ctx.ensure_object(dict)
    ctx.obj = {"state_dir": state_dir}


@protocol.command("init")
@click.option(
    "--backend",
    type=click.Choice(["ilink", "gewechat", "wechatpadpro"], case_sensitive=False),
    default="ilink",
    show_default=True,
    help="协议后端类型",
)
@click.option("--pad-url", default="", help="iPad 协议服务端地址（如 http://127.0.0.1:2531）")
@click.option("--pad-app-id", default="", help="GeWeChat appId（可选）")
@click.option("--self-wxid", default="", help="本机微信 wxid（用于区分自己发出的消息）")
@click.option("--port", default=58080, show_default=True, type=int, help="本地 OneBot 兼容桥接端口")
@click.option("--force", is_flag=True, default=False, help="覆盖已有配置")
@click.pass_context
def protocol_init(
    ctx,
    backend: str,
    pad_url: str,
    pad_app_id: str,
    self_wxid: str,
    port: int,
    force: bool,
) -> None:
    """初始化跨平台协议桥接配置（~/.wechat-kit/protocol/config.json）。"""
    state_dir: Path = ctx.obj["state_dir"]
    cfg_file = _config_path(state_dir)
    if cfg_file.is_file() and not force:
        click.echo(f"配置已存在：{cfg_file}（加 --force 可覆盖）")
        return

    cfg = load_protocol_config(state_dir)
    if backend in ("gewechat", "wechatpadpro"):
        cfg["backend"] = "pad"
        cfg["pad"]["profile"] = backend
        if pad_url:
            cfg["pad"]["base_url"] = pad_url
        if pad_app_id:
            cfg["pad"]["app_id"] = pad_app_id
        if self_wxid:
            cfg["pad"]["self_wxid"] = self_wxid
    else:
        cfg["backend"] = "ilink"
    cfg["listen_port"] = int(port)
    saved = save_protocol_config(cfg, state_dir)
    click.echo(f"已生成协议桥接配置：{saved}")
    click.echo(f"  后端模式 : {cfg['backend']}" + (f" ({cfg['pad']['profile']})" if cfg["backend"] == "pad" else ""))
    click.echo(f"  监听端口 : http://{cfg['listen_host']}:{cfg['listen_port']}")
    if cfg["backend"] == "ilink":
        click.echo("下一步：运行 `wx protocol login` 扫码登录官方 iLink，然后运行 `wx protocol serve`。")
    else:
        click.echo("下一步：设置环境变量 WECHAT_PAD_TOKEN，配置协议端 Webhook 指向本机 /webhook/pad，再运行 `wx protocol serve`。")


@protocol.command("login")
@click.option("--backend", default="", help="覆盖配置中的后端（ilink / gewechat / wechatpadpro）")
@click.option("--timeout", "timeout_secs", default=180, show_default=True, type=int, help="扫码等待超时秒数")
@click.option("--json", "as_json", is_flag=True, default=False, help="输出 JSON")
@click.pass_context
def protocol_login(ctx, backend: str, timeout_secs: int, as_json: bool) -> None:
    """触发扫码登录（官方 iLink 自动轮询保存 bot_token；iPad 协议转发获取登录二维码）。"""
    state_dir: Path = ctx.obj["state_dir"]
    cfg = load_protocol_config(state_dir)
    adapter = build_protocol_backend(cfg, backend_override=backend, state_dir=state_dir)

    if isinstance(adapter, ILinkProtocolBackend):
        qr = adapter.get_bot_qrcode(bot_type=3)
        qrcode = str(qr.get("qrcode") or "")
        qr_url = str(qr.get("qrcode_img_content") or qr.get("qrcode_url") or "")
        if not qrcode:
            click.echo(json.dumps({"ok": False, "error": "failed to fetch iLink QR code", "response": qr}, ensure_ascii=False))
            raise SystemExit(1)
        if not as_json:
            click.echo("请使用微信扫描下方链接对应的二维码完成官方 iLink 登录：")
            click.echo(f"  QR URL : {qr_url or qrcode}")
            click.echo("正在等待手机确认...")
        deadline = time.time() + max(15, int(timeout_secs))
        last_status = ""
        while time.time() < deadline:
            st = adapter.get_qrcode_status(qrcode)
            cur = str(st.get("status") or "").lower()
            if cur != last_status and not as_json:
                click.echo(f"  扫码状态: {cur or 'waiting'}")
                last_status = cur
            if cur == "confirmed":
                out = {"ok": True, "backend": "ilink", "status": "confirmed", "session_file": str(adapter.session_file)}
                click.echo(json.dumps(out, ensure_ascii=False, indent=2) if as_json else f"登录成功！会话已安全保存至 {adapter.session_file}")
                return
            if cur in ("expired", "cancelled", "failed"):
                click.echo(json.dumps({"ok": False, "status": cur, "response": st}, ensure_ascii=False))
                raise SystemExit(1)
            time.sleep(2.0)
        click.echo(json.dumps({"ok": False, "error": "login timeout"}, ensure_ascii=False))
        raise SystemExit(1)

    if isinstance(adapter, PadProtocolBackend):
        res = adapter.get_login_qrcode()
        click.echo(json.dumps({"ok": True, "backend": adapter.backend_name, "response": res}, ensure_ascii=False, indent=2))
        return


@protocol.command("status")
@click.option("--backend", default="", help="指定检查的后端（ilink / gewechat / wechatpadpro）")
@click.pass_context
def protocol_status(ctx, backend: str) -> None:
    """查看协议桥接配置与登录状态。"""
    state_dir: Path = ctx.obj["state_dir"]
    cfg = load_protocol_config(state_dir)
    adapter = build_protocol_backend(cfg, backend_override=backend, state_dir=state_dir)
    st = adapter.get_status()
    st["config_file"] = str(_config_path(state_dir))
    st["config_exists"] = _config_path(state_dir).is_file()
    st["listen"] = f"http://{cfg.get('listen_host', '127.0.0.1')}:{cfg.get('listen_port', 58080)}"
    st["inbox_db"] = str(cfg.get("inbox_db") or "")
    click.echo(json.dumps(st, ensure_ascii=False, indent=2))


@protocol.command("serve")
@click.option("--backend", default="", help="覆盖配置中的后端（ilink / gewechat / wechatpadpro）")
@click.option("--host", default="", help="本地监听地址（默认 127.0.0.1）")
@click.option("--port", default=0, type=int, help="本地监听端口（默认 58080）")
@click.option("--db-path", default="", help="入站 SQLite inbox.db 路径")
@click.pass_context
def protocol_serve(ctx, backend: str, host: str, port: int, db_path: str) -> None:
    """启动跨平台协议桥接服务（提供兼容 OneBot 的本地 HTTP API + 写入 inbox.db）。"""
    state_dir: Path = ctx.obj["state_dir"]
    cfg = load_protocol_config(state_dir)
    adapter = build_protocol_backend(cfg, backend_override=backend, state_dir=state_dir)
    eff_host = host or str(cfg.get("listen_host") or "127.0.0.1")
    eff_port = int(port or cfg.get("listen_port") or 58080)
    eff_db = db_path or str(cfg.get("inbox_db") or (Path(USER_HOME) / ".wechat-kit" / "runtime" / "inbox.db"))
    token = str(cfg.get("bridge_token") or load_bridge_settings().get("bridge_token") or "MuseBot")
    webhook_path = str((cfg.get("pad") or {}).get("webhook_path") or "/webhook/pad")

    store = InboxStore(eff_db)
    server = ProtocolBridgeServer(
        adapter,
        store,
        host=eff_host,
        port=eff_port,
        token=token,
        webhook_path=webhook_path,
    )
    click.echo(f"==> wechat-kit protocol bridge starting: backend={adapter.backend_name}")
    click.echo(f"    OneBot HTTP API : http://{eff_host}:{eff_port}")
    if isinstance(adapter, PadProtocolBackend):
        click.echo(f"    Pad Webhook URL : http://{eff_host}:{eff_port}{webhook_path}")
    click.echo(f"    SQLite inbox.db : {eff_db}")
    server.start(background=False)
