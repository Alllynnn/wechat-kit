"""AstrBot <-> WeChat 反向 WS 桥接单元测试：ID 映射、严格门禁、OneBot 消息段解析与暂停保护。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from click.testing import CliRunner

from wechat_kit.core.astrbot_bridge import (
    DEFAULT_BRIDGE_CONFIG,
    IdMapper,
    build_onebot_message_event,
    extract_message_parts,
    handle_onebot_action,
    should_forward_event,
)
from wechat_kit.main import cli


class _FakeBridgeClient:
    def __init__(self) -> None:
        self.sent_text = []
        self.sent_images = []

    def send_message(self, target_id: str, text: str, *, is_group: bool = False):
        self.sent_text.append((target_id, text, is_group))
        return {"data": {"message_id": "wx-msg-1"}}

    def send_image(self, target_id: str, file_spec: str, *, is_group: bool = False):
        self.sent_images.append((target_id, file_spec, is_group))
        return {"data": {"message_id": "wx-img-1"}}


class AstrBotBridgeTests(unittest.TestCase):
    def test_id_mapper_persists_stable_bidirectional_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "id_map.json"
            m1 = IdMapper(p)
            i1 = m1.to_int("wxid_alice", "Alice")
            i2 = m1.to_int("12345@chatroom", "陪聊群")
            self.assertEqual(m1.to_int("wxid_alice"), i1)
            self.assertNotEqual(i1, i2)

            m2 = IdMapper(p)
            self.assertEqual(m2.to_wxid(i1), "wxid_alice")
            self.assertEqual(m2.to_wxid(i2), "12345@chatroom")
            self.assertEqual(m2.name_for("wxid_alice"), "Alice")

    def test_should_forward_enforces_paused_allowlist_and_self_guard(self):
        base = {
            "id": 1,
            "observed_at": "2026-12-08T10:00:01Z",
            "event_time": "2026-12-08T10:00:00Z",
            "message_id": "m1",
            "chat_id": "wxid_friend",
            "chat_name": "Friend",
            "is_self": False,
            "content": "在吗",
        }
        # Default config is PAUSED (enabled=False)
        self.assertFalse(should_forward_event(base, dict(DEFAULT_BRIDGE_CONFIG)))

        active = {**DEFAULT_BRIDGE_CONFIG, "enabled": True, "allowed_chats": ["wxid_friend"]}
        self.assertTrue(should_forward_event(base, active))
        # Unallowlisted chat blocked
        self.assertFalse(should_forward_event({**base, "chat_id": "wxid_stranger"}, active))
        # Self-sent blocked by default
        self.assertFalse(should_forward_event({**base, "is_self": True}, active))
        # Self-sent allowed only if explicitly in allow_self_chats (e.g. filehelper)
        filehelper_cfg = {
            **active,
            "allowed_chats": ["filehelper"],
            "allow_self_chats": ["filehelper"],
        }
        self.assertTrue(
            should_forward_event({**base, "chat_id": "filehelper", "is_self": True}, filehelper_cfg)
        )

    def test_extract_message_parts_handles_segments_and_cq_codes(self):
        segs = [
            {"type": "text", "data": {"text": "你好呀"}},
            {"type": "image", "data": {"file": "file:///tmp/a.png"}},
            {"type": "text", "data": {"text": "晚安"}},
        ]
        self.assertEqual(
            extract_message_parts(segs),
            [
                {"kind": "text", "value": "你好呀"},
                {"kind": "image", "value": "file:///tmp/a.png"},
                {"kind": "text", "value": "晚安"},
            ],
        )
        cq = "早安[CQ:image,file=https://example.com/1.jpg]吃饭了吗"
        self.assertEqual(
            extract_message_parts(cq),
            [
                {"kind": "text", "value": "早安"},
                {"kind": "image", "value": "https://example.com/1.jpg"},
                {"kind": "text", "value": "吃饭了吗"},
            ],
        )

    def test_handle_onebot_action_blocks_when_paused_and_sends_when_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            id_map = IdMapper(root / "id_map.json")
            uid = id_map.to_int("wxid_target", "Target")
            client = _FakeBridgeClient()

            # Paused -> blocked!
            paused_cfg = {**DEFAULT_BRIDGE_CONFIG, "enabled": False, "allowed_chats": ["wxid_target"]}
            r_blocked = handle_onebot_action(
                "send_private_msg",
                {"user_id": uid, "message": [{"type": "text", "data": {"text": "hello"}}]},
                cfg=paused_cfg,
                id_map=id_map,
                bridge_client=client,
                inbox_daemon_dir=root / "inbox",
            )
            self.assertEqual(r_blocked["retcode"], 1403)
            self.assertEqual(len(client.sent_text), 0)

            # Active + allowlisted -> sent!
            active_cfg = {**DEFAULT_BRIDGE_CONFIG, "enabled": True, "allowed_chats": ["wxid_target"]}
            r_ok = handle_onebot_action(
                "send_private_msg",
                {"user_id": uid, "message": [{"type": "text", "data": {"text": "今天过得怎么样"}}]},
                cfg=active_cfg,
                id_map=id_map,
                bridge_client=client,
                inbox_daemon_dir=root / "inbox",
            )
            self.assertEqual(r_ok["retcode"], 0)
            self.assertEqual(client.sent_text, [("wxid_target", "今天过得怎么样", False)])

            # OneBot event format check
            ob_ev = build_onebot_message_event(
                {
                    "id": 99,
                    "message_type": "private",
                    "chat_id": "wxid_target",
                    "chat_name": "Target",
                    "user_id": "wxid_target",
                    "sender_nickname": "Target",
                    "event_time": "2026-12-08T10:00:00Z",
                    "content": "测试消息",
                },
                cfg=active_cfg,
                id_map=id_map,
            )
            self.assertEqual(ob_ev["message_type"], "private")
            self.assertEqual(ob_ev["user_id"], uid)
            self.assertIsInstance(ob_ev["message"], list)

    def test_cli_pause_resume_and_allow_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "ab"
            db_path = Path(tmp) / "inbox.db"
            runner = CliRunner()
            r1 = runner.invoke(cli, ["astrbot", "--state-dir", str(state_dir), "--db-path", str(db_path), "init"])
            self.assertEqual(r1.exit_code, 0, r1.output)
            self.assertEqual(json.loads(r1.output)["config"]["enabled"], False)

            r2 = runner.invoke(
                cli,
                ["astrbot", "--state-dir", str(state_dir), "--db-path", str(db_path), "allow-chat", "wxid_demo"],
            )
            self.assertEqual(r2.exit_code, 0, r2.output)
            self.assertIn("wxid_demo", json.loads(r2.output)["allowed_chats"])

            r3 = runner.invoke(cli, ["astrbot", "--state-dir", str(state_dir), "--db-path", str(db_path), "resume"])
            self.assertEqual(r3.exit_code, 0, r3.output)
            self.assertEqual(json.loads(r3.output)["mode"], "ACTIVE")

            r4 = runner.invoke(cli, ["astrbot", "--state-dir", str(state_dir), "--db-path", str(db_path), "pause"])
            self.assertEqual(r4.exit_code, 0, r4.output)
            self.assertEqual(json.loads(r4.output)["mode"], "PAUSED")


if __name__ == "__main__":
    unittest.main()
