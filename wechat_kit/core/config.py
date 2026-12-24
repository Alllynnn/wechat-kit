"""配置加载 — 兼容 ~/.wechat-kit/ 与 ~/.wechat-cli/ 配置，以及本地 Bridge 设置"""

import glob as glob_mod
import json
import os
import platform
import sys

_SYSTEM = platform.system().lower()

if _SYSTEM == "linux":
    _DEFAULT_PROCESS = "wechat"
elif _SYSTEM == "darwin":
    _DEFAULT_PROCESS = "WeChat"
else:
    _DEFAULT_PROCESS = "Weixin.exe"

# sudo 初始化仍使用调用用户的目录，避免把配置写入 root 的主目录。
USER_HOME = os.path.expanduser("~")
STATE_OWNER = None
if _SYSTEM == "darwin" and os.geteuid() == 0 and os.environ.get("SUDO_USER"):
    import pwd
    user = pwd.getpwnam(os.environ["SUDO_USER"])
    USER_HOME = user.pw_dir
    STATE_OWNER = (user.pw_uid, user.pw_gid)

# 主状态目录优先使用 ~/.wechat-kit，若尚未初始化但存在 ~/.wechat-cli 则无缝沿用
_PRIMARY_STATE_DIR = os.path.join(USER_HOME, ".wechat-kit")
_LEGACY_STATE_DIR = os.path.join(USER_HOME, ".wechat-cli")
STATE_DIR = (
    _PRIMARY_STATE_DIR
    if os.path.exists(os.path.join(_PRIMARY_STATE_DIR, "config.json"))
    or not os.path.exists(_LEGACY_STATE_DIR)
    else _LEGACY_STATE_DIR
)
CONFIG_FILE = os.path.join(STATE_DIR, "config.json")
KEYS_FILE = os.path.join(STATE_DIR, "all_keys.json")


def _choose_candidate(candidates):
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        if not sys.stdin.isatty():
            return candidates[0]
        print("[!] 检测到多个微信数据目录:")
        for i, c in enumerate(candidates, 1):
            print(f"    {i}. {c}")
        print("    0. 跳过")
        try:
            while True:
                choice = input(f"请选择 [0-{len(candidates)}]: ").strip()
                if choice == "0":
                    return None
                if choice.isdigit() and 1 <= int(choice) <= len(candidates):
                    return candidates[int(choice) - 1]
                print("    无效输入")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
    return None


def _auto_detect_db_dir_windows():
    appdata = os.environ.get("APPDATA", "")
    config_dir = os.path.join(appdata, "Tencent", "xwechat", "config")
    if not os.path.isdir(config_dir):
        return None
    data_roots = []
    for ini_file in glob_mod.glob(os.path.join(config_dir, "*.ini")):
        try:
            content = None
            for enc in ("utf-8", "gbk"):
                try:
                    with open(ini_file, "r", encoding=enc) as f:
                        content = f.read(1024).strip()
                    break
                except UnicodeDecodeError:
                    continue
            if not content or any(c in content for c in "\n\r\x00"):
                continue
            if os.path.isdir(content):
                data_roots.append(content)
        except OSError:
            continue
    seen = set()
    candidates = []
    for root in data_roots:
        pattern = os.path.join(root, "xwechat_files", "*", "db_storage")
        for match in glob_mod.glob(pattern):
            normalized = os.path.normcase(os.path.normpath(match))
            if os.path.isdir(match) and normalized not in seen:
                seen.add(normalized)
                candidates.append(match)
    return _choose_candidate(candidates)


def _auto_detect_db_dir_linux():
    seen = set()
    candidates = []
    search_roots = [os.path.expanduser("~/Documents/xwechat_files")]
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        import pwd
        try:
            sudo_home = pwd.getpwnam(sudo_user).pw_dir
        except KeyError:
            sudo_home = None
        if sudo_home:
            fallback = os.path.join(sudo_home, "Documents", "xwechat_files")
            if fallback not in search_roots:
                search_roots.append(fallback)
    for root in search_roots:
        if not os.path.isdir(root):
            continue
        pattern = os.path.join(root, "*", "db_storage")
        for match in glob_mod.glob(pattern):
            normalized = os.path.normcase(os.path.normpath(match))
            if os.path.isdir(match) and normalized not in seen:
                seen.add(normalized)
                candidates.append(match)
    old_path = os.path.expanduser("~/.local/share/weixin/data/db_storage")
    if os.path.isdir(old_path):
        normalized = os.path.normcase(os.path.normpath(old_path))
        if normalized not in seen:
            candidates.append(old_path)

    def _mtime(path):
        msg_dir = os.path.join(path, "message")
        target = msg_dir if os.path.isdir(msg_dir) else path
        try:
            return os.path.getmtime(target)
        except OSError:
            return 0
    candidates.sort(key=_mtime, reverse=True)
    return _choose_candidate(candidates)


def _auto_detect_db_dir_macos():
    base = os.path.join(USER_HOME, "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files")
    if not os.path.isdir(base):
        return None
    seen = set()
    candidates = []
    pattern = os.path.join(base, "*", "db_storage")
    for match in glob_mod.glob(pattern):
        normalized = os.path.normcase(os.path.normpath(match))
        if os.path.isdir(match) and normalized not in seen:
            seen.add(normalized)
            candidates.append(match)
    return _choose_candidate(candidates)


def auto_detect_db_dir():
    if _SYSTEM == "windows":
        return _auto_detect_db_dir_windows()
    if _SYSTEM == "linux":
        return _auto_detect_db_dir_linux()
    if _SYSTEM == "darwin":
        return _auto_detect_db_dir_macos()
    return None


def _read_raw_config(config_path=None):
    if config_path is None:
        config_path = CONFIG_FILE
    cfg = {}
    if os.path.exists(config_path):
        try:
            with open(config_path, encoding="utf-8") as f:
                cfg = json.load(f)
        except json.JSONDecodeError:
            cfg = {}
    return cfg, config_path


def load_bridge_settings(config_path=None):
    """加载本地 OneBot bridge 运行时配置（不强依赖 db_dir/all_keys.json）。"""
    cfg, _ = _read_raw_config(config_path)
    universal_runtime = os.path.join(USER_HOME, ".wechat-kit", "runtime")
    legacy_runtime = os.path.join(USER_HOME, "Documents", "mac", "wechat_chatter")
    if os.path.isdir(os.path.join(universal_runtime, "bridge")):
        default_runtime = universal_runtime
    elif os.path.isdir(legacy_runtime):
        default_runtime = legacy_runtime
    else:
        default_runtime = universal_runtime

    runtime_dir = os.environ.get("WECHAT_KIT_RUNTIME_DIR") or cfg.get("runtime_dir") or default_runtime
    runtime_dir = os.path.expanduser(runtime_dir)

    bridge_url = (
        os.environ.get("WECHAT_KIT_BRIDGE_URL")
        or cfg.get("bridge_url")
        or "http://127.0.0.1:58080"
    )
    bridge_token = (
        os.environ.get("WECHAT_KIT_TOKEN")
        or os.environ.get("ONEBOT_TOKEN")
        or cfg.get("bridge_token")
        or "MuseBot"
    )
    archive_dir = (
        os.environ.get("WECHAT_KIT_ARCHIVE_DIR")
        or cfg.get("archive_dir")
        or os.path.join(runtime_dir, "runtime", "group-messages")
    )
    universal_conf = os.path.join(runtime_dir, "bridge", "4_2_1_9_mac.json")
    legacy_conf = os.path.join(runtime_dir, "dist", "v4.2.5-bridge", "wechat_version", "4_2_1_9_mac.json")
    default_conf = (
        universal_conf
        if os.path.isfile(universal_conf) or not os.path.isfile(legacy_conf)
        else legacy_conf
    )
    wechat_conf = (
        os.environ.get("WECHAT_KIT_HOOK_CONF")
        or cfg.get("wechat_conf")
        or default_conf
    )
    wechat_app = (
        os.environ.get("WECHAT_KIT_APP")
        or cfg.get("wechat_app")
        or "/Applications/WeChat-Chatter.app"
    )

    return {
        "bridge_url": bridge_url,
        "bridge_token": bridge_token,
        "runtime_dir": runtime_dir,
        "archive_dir": os.path.expanduser(archive_dir),
        "wechat_conf": os.path.expanduser(wechat_conf),
        "wechat_app": os.path.expanduser(wechat_app),
    }


def load_channels_settings(config_path=None):
    """加载本地 wx_channels_download 代理/API sidecar 配置。"""
    cfg, _ = _read_raw_config(config_path)
    bridge = load_bridge_settings(config_path)
    runtime_dir = bridge["runtime_dir"]

    channels_url = (
        os.environ.get("WECHAT_KIT_CHANNELS_URL")
        or cfg.get("channels_url")
        or "http://127.0.0.1:2022"
    )
    channels_token = (
        os.environ.get("WECHAT_KIT_CHANNELS_TOKEN")
        or cfg.get("channels_token")
        or ""
    )
    channels_proxy_port = int(
        os.environ.get("WECHAT_KIT_CHANNELS_PROXY_PORT")
        or cfg.get("channels_proxy_port")
        or 2023
    )
    default_dir = os.path.join(runtime_dir, "dist", "wx-channels-v261123")
    channels_bin = (
        os.environ.get("WECHAT_KIT_CHANNELS_BIN")
        or cfg.get("channels_bin")
        or os.path.join(default_dir, "wx_video_download")
    )
    channels_config = (
        os.environ.get("WECHAT_KIT_CHANNELS_CONFIG")
        or cfg.get("channels_config")
        or os.path.join(default_dir, "config.yaml")
    )
    return {
        "channels_url": channels_url,
        "channels_token": channels_token,
        "channels_proxy_port": channels_proxy_port,
        "channels_bin": os.path.expanduser(channels_bin),
        "channels_config": os.path.expanduser(channels_config),
    }


def load_config(config_path=None):
    """加载完整配置。默认从 ~/.wechat-kit/config.json 或 ~/.wechat-cli/config.json 读取。"""
    cfg, resolved_path = _read_raw_config(config_path)

    # db_dir 缺失时，自动检测
    db_dir = cfg.get("db_dir", "")
    if not db_dir:
        detected = auto_detect_db_dir()
        if detected:
            cfg["db_dir"] = detected
        else:
            raise FileNotFoundError(
                "未找到微信数据目录。\n"
                "请运行: wx init"
            )

    # 设置默认值
    state_dir = os.path.dirname(os.path.abspath(resolved_path))
    default_keys = os.path.join(state_dir, "all_keys.json")
    if not os.path.exists(default_keys):
        legacy_keys = os.path.join(_LEGACY_STATE_DIR, "all_keys.json")
        if os.path.exists(legacy_keys):
            default_keys = legacy_keys

    cfg.setdefault("keys_file", default_keys)
    cfg.setdefault("decrypted_dir", os.path.join(state_dir, "decrypted"))
    cfg.setdefault("decoded_image_dir", os.path.join(state_dir, "decoded_images"))
    cfg.setdefault("wechat_process", _DEFAULT_PROCESS)

    # 所有路径确保为绝对路径
    for key in ("db_dir", "keys_file", "decrypted_dir", "decoded_image_dir"):
        if key in cfg and not os.path.isabs(cfg[key]):
            cfg[key] = os.path.join(state_dir, cfg[key])

    # 推导微信数据根目录
    db_dir = cfg.get("db_dir", "")
    if db_dir and os.path.basename(db_dir) == "db_storage":
        cfg["wechat_base_dir"] = os.path.dirname(db_dir)
    else:
        cfg["wechat_base_dir"] = db_dir

    # 合并 bridge 运行时设置
    bridge = load_bridge_settings(resolved_path)
    cfg.update(bridge)

    return cfg
