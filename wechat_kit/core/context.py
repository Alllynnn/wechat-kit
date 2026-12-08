"""应用上下文 — 单例持有配置、本地 DB 缓存、密钥与 Bridge 客户端"""

import atexit
import json
import os

from .bridge_client import BridgeClient
from .channels_client import ChannelsClient
from .config import STATE_DIR, load_bridge_settings, load_channels_settings, load_config
from .db_cache import DBCache
from .key_utils import strip_key_metadata
from .messages import find_msg_db_keys


class AppContext:
    """每次 CLI 调用初始化一次，被所有命令共享。"""

    def __init__(self, config_path=None, *, require_db: bool = True):
        self.config_path = config_path
        self.bridge_settings = load_bridge_settings(config_path)
        self.bridge = BridgeClient(
            base_url=self.bridge_settings["bridge_url"],
            token=self.bridge_settings["bridge_token"],
        )
        self.channels_settings = load_channels_settings(config_path)
        self.channels = ChannelsClient(
            base_url=self.channels_settings["channels_url"],
            token=self.channels_settings["channels_token"],
        )

        self.cfg = dict(self.bridge_settings)
        self.db_dir = ""
        self.decrypted_dir = ""
        self.keys_file = ""
        self.all_keys = {}
        self.cache = None
        self.msg_db_keys = []
        self._db_ready = False

        if require_db:
            self.ensure_db()

    def ensure_db(self):
        """按需加载本地 SQLCipher 数据库配置和密钥。"""
        if self._db_ready:
            return
        self.cfg = load_config(self.config_path)
        self.db_dir = self.cfg["db_dir"]
        self.decrypted_dir = self.cfg["decrypted_dir"]
        self.keys_file = self.cfg["keys_file"]

        if not os.path.exists(self.keys_file):
            raise FileNotFoundError(
                f"密钥文件不存在: {self.keys_file}\n"
                "请运行: wx init"
            )

        with open(self.keys_file, encoding="utf-8") as f:
            self.all_keys = strip_key_metadata(json.load(f))

        self.cache = DBCache(self.all_keys, self.db_dir)
        atexit.register(self.cache.cleanup)
        self.msg_db_keys = find_msg_db_keys(self.all_keys)
        os.makedirs(STATE_DIR, exist_ok=True)
        self._db_ready = True

    def try_resolve_username(self, target: str) -> str | None:
        """尝试用本地通讯录把昵称/备注/群名解析为 wxid 或 @chatroom。"""
        if not target:
            return None
        if target.startswith("wxid_") or target.endswith("@chatroom") or target in ("filehelper", "weixin"):
            return target
        try:
            self.ensure_db()
            from .contacts import resolve_username
            return resolve_username(target, self.cache, self.decrypted_dir)
        except Exception:
            return None

    def display_name_fn(self, username, names):
        from .contacts import display_name_for_username
        return display_name_for_username(username, names, self.db_dir, self.cache, self.decrypted_dir)
