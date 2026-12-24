"""一键安装或从源码编译 macOS OneBot/Frida Bridge（wx setup-bridge）。"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import click

from ..core.config import USER_HOME, load_bridge_settings

DEFAULT_BRIDGE_REPO = os.environ.get("WECHAT_KIT_BRIDGE_REPO", "Alllynnn/wechat-kit")
DEFAULT_ARCHIVE_NAME = "wechat-kit-bridge-macos-arm64.tar.gz"
DEFAULT_CHECKSUM_NAME = "SHA256SUMS.txt"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sha256sums(text: str, filename: str) -> Optional[str]:
    """Extract expected sha256 hex digest for `filename` from standard SHA256SUMS.txt."""
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        digest = parts[0].strip().lower()
        target = parts[-1].lstrip("*").strip()
        if target == filename or Path(target).name == filename:
            if len(digest) == 64:
                return digest
    return None


def detect_wechat_bundle_version(wechat_app: str) -> Optional[str]:
    """Read WeChatBundleVersion from macOS WeChat.app Info.plist (best-effort)."""
    if platform.system() != "Darwin":
        return None
    app_path = Path(wechat_app).expanduser()
    plist = app_path / "Contents" / "Info.plist"
    if not plist.is_file():
        return None
    try:
        proc = subprocess.run(
            ["defaults", "read", str(app_path / "Contents" / "Info"), "WeChatBundleVersion"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        ver = (proc.stdout or "").strip()
        return ver or None
    except Exception:
        return None


def version_to_table_filename(version: str) -> str:
    parts = [p.strip() for p in str(version or "").split(".") if p.strip()]
    if not parts:
        return "4_2_1_9_mac.json"
    return f"{'_'.join(parts)}_mac.json"


def resolve_release_assets(
    repo: str,
    tag: str = "",
    archive_name: str = DEFAULT_ARCHIVE_NAME,
    checksum_name: str = DEFAULT_CHECKSUM_NAME,
    http_opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, str]:
    """Resolve download URLs for the bridge tarball and optional SHA256SUMS.txt from GitHub Releases."""
    opener = http_opener or urllib.request.urlopen
    api_url = (
        f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
        if tag
        else f"https://api.github.com/repos/{repo}/releases/latest"
    )
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "wechat-kit-setup-bridge/1.0",
        },
    )
    with opener(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))

    assets = data.get("assets") if isinstance(data, dict) else []
    archive_url = ""
    checksum_url = ""
    for asset in assets or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if name == archive_name:
            archive_url = url
        elif name == checksum_name:
            checksum_url = url
    if not archive_url:
        raise RuntimeError(
            f"Release {data.get('tag_name') or tag or 'latest'} in {repo} does not contain asset '{archive_name}'."
        )
    return {
        "tag": str(data.get("tag_name") or tag or "latest"),
        "archive_url": archive_url,
        "checksum_url": checksum_url,
    }


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract tar.gz into `dest_dir` preventing path traversal."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            target = (dest_dir / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise RuntimeError(f"Unsafe tar member path rejected: {member.name}")
        if sys.version_info >= (3, 12):
            tf.extractall(dest_dir, filter="data")
        else:
            tf.extractall(dest_dir)
    pkg_root = dest_dir / "wechat-kit-bridge"
    return pkg_root if pkg_root.is_dir() else dest_dir


def install_bridge_from_directory(
    src_dir: Path,
    install_dir: Path,
    *,
    wechat_version: str = "4.2.1.9",
    enable_r3_send: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    """Install onebot binary, script.js, version tables, and GPL-3.0 notices into `install_dir`."""
    onebot_src = src_dir / "onebot"
    script_src = src_dir / "script.js"
    if not onebot_src.is_file():
        raise FileNotFoundError(f"Missing compiled bridge binary: {onebot_src}")
    if not script_src.is_file():
        raise FileNotFoundError(f"Missing bridge hook script: {script_src}")

    install_dir.mkdir(parents=True, exist_ok=True)
    versions_dst = install_dir / "versions"
    versions_dst.mkdir(parents=True, exist_ok=True)

    onebot_dst = install_dir / "onebot"
    script_dst = install_dir / "script.js"
    shutil.copy2(onebot_src, onebot_dst)
    onebot_dst.chmod(onebot_dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    shutil.copy2(script_src, script_dst)

    copied_versions = []
    src_versions = src_dir / "versions"
    if src_versions.is_dir():
        for jf in sorted(src_versions.glob("*.json")):
            shutil.copy2(jf, versions_dst / jf.name)
            copied_versions.append(jf.name)

    for notice_name in ("LICENSE", "NOTICE", "ThirdPartyNotices.txt", "BRIDGE-NOTICE"):
        nf = src_dir / notice_name
        if nf.is_file():
            shutil.copy2(nf, install_dir / notice_name)
    src_licenses = src_dir / "LICENSES"
    if src_licenses.is_dir():
        dst_licenses = install_dir / "LICENSES"
        dst_licenses.mkdir(parents=True, exist_ok=True)
        for lf in src_licenses.iterdir():
            if lf.is_file():
                shutil.copy2(lf, dst_licenses / lf.name)

    # Select or render active WeChat version config
    table_name = version_to_table_filename(wechat_version)
    active_conf = install_dir / table_name
    if not active_conf.is_file() or force:
        candidate = versions_dst / table_name
        if not candidate.is_file():
            candidate = versions_dst / "4_2_1_9_mac.template.json"
        if not candidate.is_file():
            candidate = versions_dst / "4_2_1_9_mac.json"
        if candidate.is_file():
            cfg_data = json.loads(candidate.read_text(encoding="utf-8"))
            if enable_r3_send:
                cfg_data["enableSend"] = "true"
                cfg_data["req2bufSendMode"] = "r3"
            active_conf.write_text(json.dumps(cfg_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "install_dir": str(install_dir),
        "onebot_bin": str(onebot_dst),
        "script_js": str(script_dst),
        "active_conf": str(active_conf),
        "wechat_version": wechat_version,
        "available_versions": copied_versions,
    }


def _download_file(url: str, dest: Path, http_opener: Optional[Callable[..., Any]] = None) -> None:
    opener = http_opener or urllib.request.urlopen
    req = urllib.request.Request(url, headers={"User-Agent": "wechat-kit-setup-bridge/1.0"})
    with opener(req, timeout=120) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


@click.command("setup-bridge")
@click.option(
    "--from-source",
    is_flag=True,
    default=False,
    help="从仓库内 bridge/ Go+Frida 源码本地编译（需要 macOS arm64 + Xcode CLT）",
)
@click.option(
    "--archive",
    "archive_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="从本地预编译 tar.gz 包安装（离线模式）",
)
@click.option(
    "--repo",
    default=DEFAULT_BRIDGE_REPO,
    show_default=True,
    help="GitHub Release 仓库（owner/repo）",
)
@click.option(
    "--tag",
    default="",
    help="指定 Release Tag（默认 latest）",
)
@click.option(
    "--install-dir",
    default=None,
    type=click.Path(file_okay=False, path_type=Path),
    help="目标安装目录（默认 ~/.wechat-kit/runtime/bridge）",
)
@click.option(
    "--wechat-version",
    default="",
    help="目标微信版本表（默认自动检测已安装微信，否则 4.2.1.9）",
)
@click.option(
    "--skip-checksum",
    is_flag=True,
    default=False,
    help="跳过 SHA256SUMS.txt 校验（不推荐）",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="覆盖已存在的版本表配置文件",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="输出 JSON 结果")
@click.pass_context
def setup_bridge(
    ctx,
    from_source: bool,
    archive_path: Optional[Path],
    repo: str,
    tag: str,
    install_dir: Optional[Path],
    wechat_version: str,
    skip_checksum: bool,
    force: bool,
    as_json: bool,
) -> None:
    """一键下载预编译 Release 或从 bridge/ 源码编译安装 OneBot/Frida Bridge。"""
    bridge_cfg = load_bridge_settings()
    target_dir = install_dir or (Path(USER_HOME) / ".wechat-kit" / "runtime" / "bridge")
    detected_ver = wechat_version.strip() or detect_wechat_bundle_version(bridge_cfg["wechat_app"]) or "4.2.1.9"

    try:
        if from_source:
            root = _repo_root()
            build_script = root / "scripts" / "build_bridge.sh"
            if not build_script.is_file():
                raise FileNotFoundError(
                    f"未找到源码构建脚本 {build_script}；请先 git clone 完整仓库后重试。"
                )
            if not as_json:
                click.echo(f"==> 正在从 {root / 'bridge'} 编译 Go+Frida Bridge (macOS arm64)...")
            subprocess.run(["bash", str(build_script)], check=True, cwd=str(root))
            with tempfile.TemporaryDirectory() as td:
                stage = Path(td)
                src_bridge = root / "bridge"
                shutil.copy2(src_bridge / "onebot", stage / "onebot")
                shutil.copy2(src_bridge / "script.js", stage / "script.js")
                if (src_bridge / "versions").is_dir():
                    shutil.copytree(src_bridge / "versions", stage / "versions")
                for n in ("LICENSE", "NOTICE", "ThirdPartyNotices.txt"):
                    if (root / n).is_file():
                        shutil.copy2(root / n, stage / n)
                if (root / "LICENSES").is_dir():
                    shutil.copytree(root / "LICENSES", stage / "LICENSES")
                res = install_bridge_from_directory(
                    stage,
                    target_dir,
                    wechat_version=detected_ver,
                    force=force,
                )
            res["source"] = "from_source"
        elif archive_path is not None:
            with tempfile.TemporaryDirectory() as td:
                extracted = _safe_extract_tar(archive_path, Path(td))
                res = install_bridge_from_directory(
                    extracted,
                    target_dir,
                    wechat_version=detected_ver,
                    force=force,
                )
            res["source"] = f"local_archive:{archive_path}"
        else:
            if not as_json:
                click.echo(f"==> 正在从 GitHub Releases ({repo} @ {tag or 'latest'}) 获取预编译 Bridge...")
            rel = resolve_release_assets(repo=repo, tag=tag)
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                tar_file = td_path / DEFAULT_ARCHIVE_NAME
                _download_file(rel["archive_url"], tar_file)
                if not skip_checksum and rel.get("checksum_url"):
                    sums_file = td_path / DEFAULT_CHECKSUM_NAME
                    _download_file(rel["checksum_url"], sums_file)
                    want = parse_sha256sums(sums_file.read_text(encoding="utf-8", errors="ignore"), DEFAULT_ARCHIVE_NAME)
                    if want:
                        got = _sha256_file(tar_file)
                        if got.lower() != want.lower():
                            raise RuntimeError(f"SHA256 校验失败：期望 {want}，实际 {got}")
                extracted = _safe_extract_tar(tar_file, td_path / "extracted")
                res = install_bridge_from_directory(
                    extracted,
                    target_dir,
                    wechat_version=detected_ver,
                    force=force,
                )
            res["source"] = f"github_release:{repo}@{rel['tag']}"
    except Exception as exc:
        if as_json:
            click.echo(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            click.echo(f"安装 Bridge 失败: {exc}", err=True)
        raise SystemExit(1)

    if as_json:
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        click.echo("Bridge 安装完成：")
        click.echo(f"  来源   : {res['source']}")
        click.echo(f"  二进制 : {res['onebot_bin']}")
        click.echo(f"  脚本   : {res['script_js']}")
        click.echo(f"  版本表 : {res['active_conf']} (微信 {res['wechat_version']})")
        click.echo("下一步：运行 `wx doctor` 检查完整运行环境。")
