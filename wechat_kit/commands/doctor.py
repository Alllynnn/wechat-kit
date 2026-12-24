"""一键环境体检命令（wx doctor）：检查本地只读库、Go+Frida Bridge、监听脚本与可选依赖。"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import click

from ..core.config import CONFIG_FILE, KEYS_FILE, USER_HOME, load_bridge_settings
from .setup_bridge import detect_wechat_bundle_version


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _resolve_bridge_binary(bridge_cfg: Dict[str, str]) -> Path:
    explicit = os.environ.get("WECHAT_KIT_ONEBOT_BIN", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    runtime_dir = Path(bridge_cfg["runtime_dir"]).expanduser()
    candidates = [
        runtime_dir / "bridge" / "onebot",
        runtime_dir / "dist" / "v4.2.5-bridge" / "onebot" / "onebot",
        Path(USER_HOME) / ".wechat-kit" / "runtime" / "bridge" / "onebot",
        _repo_root() / "bridge" / "onebot",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return candidates[0]


def _check_bridge_http(bridge_url: str, timeout: float = 1.5) -> bool:
    url = f"{bridge_url.rstrip('/')}/get_status"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 500
    except Exception:
        return False


def collect_doctor_report(config_path: str | None = None) -> Dict[str, Any]:
    """Run non-destructive readiness checks across local read-only, bridge, listener, and optional stacks."""
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, *, required: bool = False, fix: str = "") -> None:
        status = "PASS" if ok else ("FAIL" if required else "WARN")
        entry: Dict[str, Any] = {
            "name": name,
            "status": status,
            "ok": ok,
            "required": required,
            "detail": detail,
        }
        if fix and not ok:
            entry["fix"] = fix
        checks.append(entry)

    # 1. Runtime & Python
    py_ok = sys.version_info >= (3, 10)
    add(
        "Python runtime",
        py_ok,
        f"{platform.system()} {platform.machine()} / Python {platform.python_version()}",
        required=True,
        fix="Upgrade to Python 3.10+",
    )

    # 2. Local SQLCipher read-only setup
    has_keys = Path(KEYS_FILE).is_file()
    has_cfg = Path(config_path or CONFIG_FILE).is_file()
    add(
        "Local read-only DB keys (wx init)",
        has_keys and has_cfg,
        f"config={'ok' if has_cfg else 'missing'}, keys={'ok' if has_keys else 'missing'}",
        required=False,
        fix="Run `wx init` while WeChat is logged in to extract SQLCipher keys.",
    )

    # 3. Bridge binary & script.js & version config
    bridge_cfg = load_bridge_settings(config_path)
    onebot_bin = _resolve_bridge_binary(bridge_cfg)
    onebot_ok = onebot_bin.is_file() and os.access(onebot_bin, os.X_OK)
    script_js = onebot_bin.parent / "script.js"
    conf_path = Path(bridge_cfg["wechat_conf"]).expanduser()
    add(
        "OneBot/Frida Bridge binary",
        onebot_ok and script_js.is_file(),
        f"bin={onebot_bin} ({'ok' if onebot_ok else 'missing'}), script.js={'ok' if script_js.is_file() else 'missing'}",
        required=False,
        fix="Run `wx setup-bridge` (download Release) or `wx setup-bridge --from-source` (build on macOS arm64).",
    )
    add(
        "WeChat hook version table",
        conf_path.is_file(),
        str(conf_path) if conf_path.is_file() else f"missing ({conf_path})",
        required=False,
        fix="Run `wx setup-bridge` to generate the matching macOS WeChat version JSON.",
    )

    # 4. macOS WeChat app check
    wechat_app = Path(bridge_cfg["wechat_app"]).expanduser()
    wechat_ver = detect_wechat_bundle_version(str(wechat_app))
    if platform.system() == "Darwin":
        add(
            "macOS WeChat app",
            wechat_app.exists(),
            f"{wechat_app} (version={wechat_ver or 'unknown'})" if wechat_app.exists() else f"not found at {wechat_app}",
            required=False,
            fix="Install compatible macOS WeChat (e.g. 4.2.1.9) or set WECHAT_KIT_APP=/Applications/WeChat.app.",
        )

    # 5. Live Bridge HTTP connectivity
    bridge_live = _check_bridge_http(bridge_cfg["bridge_url"])
    add(
        "Live Bridge HTTP endpoint",
        bridge_live,
        f"{bridge_cfg['bridge_url']} ({'reachable' if bridge_live else 'offline'})",
        required=False,
        fix="Start the bridge service (`wx bridge start` or `runtime/scripts/run-onebot-local.sh`).",
    )

    # 6. Node.js & real-time listener script
    node_bin = shutil.which("node")
    listener_js = _repo_root() / "runtime" / "scripts" / "group-message-listener.js"
    add(
        "Node.js & real-time listener",
        bool(node_bin) and listener_js.is_file(),
        f"node={node_bin or 'missing'}, listener={'ok' if listener_js.is_file() else 'missing'}",
        required=False,
        fix="Install Node.js 18+ to run `runtime/scripts/group-message-listener.js`.",
    )

    # 7. Optional voice transcription stack
    ffmpeg_bin = shutil.which("ffmpeg")
    has_whisper = importlib.util.find_spec("faster_whisper") is not None
    add(
        "Optional offline voice transcription",
        bool(ffmpeg_bin) and has_whisper,
        f"ffmpeg={'ok' if ffmpeg_bin else 'missing'}, faster-whisper={'ok' if has_whisper else 'missing'}",
        required=False,
        fix="Install `ffmpeg` and `pip install -e '.[voice]'` to enable `wx transcribe-voice`.",
    )

    # 8. Local Go+Frida source tree presence (Route B)
    bridge_src = _repo_root() / "bridge" / "go.mod"
    build_sh = _repo_root() / "scripts" / "build_bridge.sh"
    add(
        "Integrated Go+Frida Bridge source",
        bridge_src.is_file() and build_sh.is_file(),
        f"bridge/go.mod={'ok' if bridge_src.is_file() else 'missing'}, scripts/build_bridge.sh={'ok' if build_sh.is_file() else 'missing'}",
        required=False,
    )

    # 9. Cross-platform protocol bridge readiness (iLink + Pad)
    proto_cfg_file = Path(USER_HOME) / ".wechat-kit" / "protocol" / "config.json"
    add(
        "Cross-platform protocol bridge (iLink / Pad)",
        proto_cfg_file.is_file(),
        f"configured ({proto_cfg_file})" if proto_cfg_file.is_file() else "not initialized (optional on macOS; recommended on Windows/Linux)",
        required=False,
        fix="Run `wx protocol init --backend ilink` (or `gewechat` / `wechatpadpro`) and `wx protocol serve`.",
    )

    has_fail = any(c["status"] == "FAIL" for c in checks)
    return {
        "ok": not has_fail,
        "platform": f"{platform.system()}/{platform.machine()}",
        "checks": checks,
    }


@click.command("doctor")
@click.option("--json", "as_json", is_flag=True, default=False, help="以 JSON 格式输出体检结果")
@click.pass_context
def doctor(ctx, as_json: bool) -> None:
    """一键检查 wechat-kit 本地查库、Go+Frida Bridge 与监听环境就绪状态。"""
    cfg_path = ctx.parent.params.get("config_path") if ctx.parent else None
    report = collect_doctor_report(config_path=cfg_path)
    if as_json:
        click.echo(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report["ok"] else 1)

    click.echo("=== wechat-kit doctor ===\n")
    for c in report["checks"]:
        click.echo(f"[{c['status']}] {c['name']}: {c['detail']}")
        if c.get("fix"):
            click.echo(f"       -> {c['fix']}")
    click.echo("")
    if report["ok"]:
        click.echo("Summary: Core CLI ready. Address any WARN items above for optional real-time/voice modules.")
    else:
        click.echo("Summary: Fix FAIL items above and re-run `wx doctor`.")
        raise SystemExit(1)
