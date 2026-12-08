"""本地 wx_channels_download 代理/API 服务管理"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time

import click

from ..output.formatter import output_json, output_text


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _find_channels_pid(binary_path: str) -> int | None:
    res = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
    base = os.path.basename(binary_path)
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and (binary_path in parts[1] or f"/{base}" in parts[1]):
            if "wechat_kit" in parts[1] or "wx channels" in parts[1]:
                continue
            try:
                return int(parts[0])
            except ValueError:
                pass
    return None


def _cert_trusted() -> bool:
    res = subprocess.run(
        ["security", "find-certificate", "-c", "wx_channels_download"],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        return True
    res2 = subprocess.run(
        ["security", "find-certificate", "-c", "SunnyNet"],
        capture_output=True,
        text=True,
    )
    return res2.returncode == 0


_CLASH_SNIPPET = """// Clash Verge / Mihomo Global Extend Script（与现有 7897 代理零冲突）
function main(config, profileName) {
  config["proxy-groups"] = config["proxy-groups"] || [];
  config["proxies"] = config["proxies"] || [];
  config["rules"] = config["rules"] || [];

  config["proxy-groups"].unshift({
    name: "ChannelsDownload",
    type: "fallback",
    proxies: ["channels_download", "DIRECT"],
    interval: 5
  });
  config["proxies"].unshift({
    name: "channels_download",
    type: "http",
    server: "127.0.0.1",
    port: 2023
  });
  config["rules"].unshift(
    "PROCESS-NAME,wx_video_download,DIRECT",
    "DOMAIN-SUFFIX,qq.com,ChannelsDownload"
  );
  return config;
}
"""


@click.group("channels")
def channels():
    """管理本地视频号/公众号下载引擎（wx_channels_download sidecar）。"""


@channels.command("status")
@click.option("--format", "fmt", type=click.Choice(["json", "text"]), default="json")
@click.pass_obj
def channels_status(app, fmt):
    """检查 wx_video_download 进程、API(2022)、代理(2023)与证书状态。"""
    s = app.channels_settings
    bin_path = s["channels_bin"]
    pid = _find_channels_pid(bin_path)
    api_up = app.channels.is_listening()
    proxy_up = _port_open("127.0.0.1", int(s["channels_proxy_port"]))
    cert_ok = _cert_trusted()

    data = {
        "channels_bin": bin_path,
        "installed": os.path.isfile(bin_path) and os.access(bin_path, os.X_OK),
        "config_path": s["channels_config"],
        "running_pid": pid,
        "api_url": s["channels_url"],
        "api_listening": api_up,
        "proxy_addr": f"127.0.0.1:{s['channels_proxy_port']}",
        "proxy_listening": proxy_up,
        "root_cert_present": cert_ok,
    }
    if fmt == "json":
        output_json(data)
    else:
        lines = [
            f"Binary: {bin_path} ({'installed' if data['installed'] else 'MISSING'})",
            f"Process: PID={pid or 'not running'}",
            f"API ({data['api_url']}): {'UP' if api_up else 'DOWN'}",
            f"Proxy ({data['proxy_addr']}): {'UP' if proxy_up else 'DOWN'}",
            f"Root CA Cert: {'installed' if cert_ok else 'not installed yet'}",
        ]
        output_text("\n".join(lines))


@channels.command("start")
@click.option("--foreground", is_flag=True, help="前台运行（首次安装证书/调试时推荐）")
@click.pass_obj
def channels_start(app, foreground):
    """启动本地 wx_video_download 服务（API 2022 + 代理 2023）。"""
    s = app.channels_settings
    bin_path = s["channels_bin"]
    cfg_path = s["channels_config"]
    if not os.path.isfile(bin_path):
        click.echo(f"未找到 wx_video_download 二进制: {bin_path}", err=True)
        sys.exit(1)

    existing = _find_channels_pid(bin_path)
    if existing:
        output_json({"ok": True, "already_running": True, "pid": existing})
        return

    workdir = os.path.dirname(bin_path)
    cmd = [bin_path, "-c", cfg_path, "--workdir", workdir]
    if foreground:
        os.chdir(workdir)
        os.execv(bin_path, cmd)

    log_dir = os.path.join(app.bridge_settings["runtime_dir"], "runtime", "logs")
    os.makedirs(log_dir, exist_ok=True)
    out_log = os.path.join(log_dir, "wx-channels.stdout.log")
    err_log = os.path.join(log_dir, "wx-channels.stderr.log")

    with open(out_log, "ab") as fout, open(err_log, "ab") as ferr:
        proc = subprocess.Popen(
            cmd,
            cwd=workdir,
            stdout=fout,
            stderr=ferr,
            start_new_session=True,
        )

    time.sleep(1.5)
    alive = proc.poll() is None
    output_json(
        {
            "ok": alive,
            "pid": proc.pid if alive else None,
            "exit_code": proc.returncode,
            "api_listening": app.channels.is_listening(),
            "stdout_log": out_log,
            "stderr_log": err_log,
        }
    )
    if not alive:
        sys.exit(1)


@channels.command("stop")
@click.pass_obj
def channels_stop(app):
    """停止本地 wx_video_download 服务。"""
    pid = _find_channels_pid(app.channels_settings["channels_bin"])
    if not pid:
        output_json({"ok": True, "stopped": False, "reason": "not running"})
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    output_json({"ok": True, "stopped": True, "pid": pid})


@channels.command("logs")
@click.option("--stderr", is_flag=True, help="查看 stderr")
@click.option("--lines", "-n", type=int, default=40)
@click.pass_obj
def channels_logs(app, stderr, lines):
    """查看 wx_video_download 运行日志。"""
    fname = "wx-channels.stderr.log" if stderr else "wx-channels.stdout.log"
    path = os.path.join(app.bridge_settings["runtime_dir"], "runtime", "logs", fname)
    if not os.path.exists(path):
        click.echo(f"日志文件不存在: {path}", err=True)
        sys.exit(1)
    with open(path, encoding="utf-8", errors="replace") as f:
        output_text("".join(f.readlines()[-lines:]))


@channels.command("clash-snippet")
def channels_clash_snippet():
    """打印与 Clash 协同的路由脚本（不修改系统代理，仅转发 qq.com 到 127.0.0.1:2023）。"""
    output_text(_CLASH_SNIPPET)
