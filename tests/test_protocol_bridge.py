"""Unit tests for cross-platform protocol bridges (Official iLink + iPad Pad adapters + platform_compat)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import urllib.request
from pathlib import Path

from click.testing import CliRunner

from wechat_kit.core import platform_compat
from wechat_kit.core.bridge_client import BridgeClient
from wechat_kit.main import cli
from wechat_kit.protocol.base import ProtocolBridgeServer
from wechat_kit.protocol.ilink import (
    ILinkProtocolBackend,
    aes128_ecb_decrypt,
    aes128_ecb_encrypt,
    generate_wechat_uin_header,
)
from wechat_kit.protocol.inbox_store import InboxStore
from wechat_kit.protocol.pad import PadProtocolBackend


class _FakeHTTPResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, *args) -> None:
        return None


class TestPlatformCompatAndInboxStore(unittest.TestCase):
    def test_cross_platform_file_lock_and_inbox_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_file = root / "test.lock"
            with lock_file.open("w", encoding="utf-8") as fh:
                with platform_compat.file_lock(fh, exclusive=True, blocking=False):
                    fh.write("locked\n")

            store = InboxStore(root / "inbox.db")
            rid1 = store.insert_event(
                {
                    "message_id": "m-100",
                    "chat_id": "user_001",
                    "chat_name": "Alice",
                    "content": "hello protocol",
                    "event_time": "2026-12-24T10:00:00+00:00",
                }
            )
            rid2 = store.insert_event(
                {
                    "message_id": "m-100",
                    "chat_id": "user_001",
                    "chat_name": "Alice",
                    "content": "hello protocol",
                    "event_time": "2026-12-24T10:00:00+00:00",
                }
            )
            self.assertIsNotNone(rid1)
            self.assertIsNone(rid2)
            self.assertEqual(store.count_events(), 1)


class TestILinkProtocolBackend(unittest.TestCase):
    def test_aes128_ecb_roundtrip_and_uin_header(self) -> None:
        key = b"0123456789abcdef"
        plain = b"hello wechat ilink cdn media payload"
        ct = aes128_ecb_encrypt(plain, key)
        self.assertNotEqual(ct, plain)
        self.assertEqual(aes128_ecb_decrypt(ct, key), plain)
        self.assertTrue(len(generate_wechat_uin_header()) >= 4)

    def test_ilink_qr_login_poll_and_send_echoes_context_token(self) -> None:
        calls = []

        def fake_opener(req, timeout=20.0):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls.append((req.get_method(), req.full_url, dict(req.header_items()), body))
            if "get_bot_qrcode" in req.full_url:
                return _FakeHTTPResp({"qrcode": "qr-abc", "qrcode_img_content": "https://ilink.invalid/qr"})
            if "get_qrcode_status" in req.full_url:
                return _FakeHTTPResp({"status": "confirmed", "bot_token": "tok-ilink-123", "ilink_bot_id": "bot-1"})
            if req.full_url.endswith("/ilink/bot/getupdates"):
                return _FakeHTTPResp(
                    {
                        "get_updates_buf": "cursor-2",
                        "msgs": [
                            {
                                "message_id": "il-99",
                                "from_user_id": "u_alice",
                                "to_user_id": "bot-1",
                                "context_token": "ctx-secret-xyz",
                                "create_time_ms": 1766541600000,
                                "item_list": [{"type": 1, "text_item": {"text": "ping from wechat"}}],
                            }
                        ],
                    }
                )
            if req.full_url.endswith("/ilink/bot/sendmessage"):
                return _FakeHTTPResp({"ret": 0})
            raise RuntimeError(f"unexpected url: {req.full_url}")

        with tempfile.TemporaryDirectory() as td:
            backend = ILinkProtocolBackend(state_dir=Path(td), http_opener=fake_opener)
            qr = backend.get_bot_qrcode()
            self.assertEqual(qr["qrcode"], "qr-abc")
            st = backend.get_qrcode_status("qr-abc")
            self.assertEqual(st["status"], "confirmed")
            self.assertTrue(backend.get_status()["logged_in"])

            events = backend.poll_updates_once()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["chat_id"], "u_alice")
            self.assertEqual(events[0]["content"], "ping from wechat")
            self.assertEqual(backend.get_context_token("u_alice"), "ctx-secret-xyz")

            send_res = backend.send_text("u_alice", "pong!")
            self.assertTrue(send_res["ok"])
            last_call = calls[-1]
            self.assertTrue(last_call[1].endswith("/ilink/bot/sendmessage"))
            self.assertEqual(last_call[3]["msg"]["context_token"], "ctx-secret-xyz")
            self.assertEqual(last_call[3]["msg"]["item_list"][0]["text_item"]["text"], "pong!")


class TestPadProtocolBackendAndLiveHTTPBridge(unittest.TestCase):
    def test_gewechat_outbound_and_group_webhook_normalization(self) -> None:
        recorded = []

        def fake_opener(req, timeout=30.0):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            recorded.append((req.full_url, dict(req.header_items()), body))
            return _FakeHTTPResp({"ret": 200, "msg": "ok"})

        pad = PadProtocolBackend(
            profile="gewechat",
            base_url="http://127.0.0.1:2531",
            token="gewe-tok-demo",
            app_id="app-demo-1",
            self_wxid="wxid_self_demo",
            http_opener=fake_opener,
        )
        pad.send_text("123456@chatroom", "hello team", is_group=True, at_users=["wxid_bob"])
        self.assertEqual(recorded[-1][0], "http://127.0.0.1:2531/v2/api/message/postText")
        self.assertEqual(recorded[-1][2]["ats"], "wxid_bob")
        self.assertEqual(recorded[-1][1].get("X-gewe-token"), "gewe-tok-demo")

        pad.send_media("wxid_alice", "image", "https://example.invalid/a.png")
        self.assertEqual(recorded[-1][0], "http://127.0.0.1:2531/v2/api/message/postImage")

        # Normalize inbound GeWeChat group webhook with "sender:\ncontent" prefix
        events = pad.handle_inbound_webhook(
            {
                "appId": "app-demo-1",
                "type": 1,
                "data": {
                    "msgId": "8801",
                    "createTime": 1766541600,
                    "fromWxid": {"string": "123456@chatroom"},
                    "toWxid": {"string": "wxid_self_demo"},
                    "roomWxid": {"string": "123456@chatroom"},
                    "msgType": 1,
                    "content": {"string": "wxid_bob:\n#ai check status"},
                },
            }
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["message_type"], "group")
        self.assertEqual(events[0]["chat_id"], "123456@chatroom")
        self.assertEqual(events[0]["user_id"], "wxid_bob")
        self.assertEqual(events[0]["content"], "#ai check status")
        self.assertFalse(events[0]["is_self"])

    def test_wechatpadpro_outbound_profile(self) -> None:
        recorded = []

        def fake_opener(req, timeout=30.0):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            recorded.append((req.full_url, body))
            return _FakeHTTPResp({"Code": 200})

        pad = PadProtocolBackend(
            profile="wechatpadpro",
            base_url="http://127.0.0.1:8080",
            token="padpro-key",
            http_opener=fake_opener,
        )
        pad.send_text("wxid_target", "hi padpro")
        self.assertIn("/message/SendTextMessage?key=padpro-key", recorded[-1][0])
        self.assertEqual(recorded[-1][1]["MsgItem"][0]["TextContent"], "hi padpro")

    def test_protocol_bridge_server_e2e_with_bridge_client_and_webhook(self) -> None:
        sent_log = []

        def fake_opener(req, timeout=30.0):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            sent_log.append((req.full_url, body))
            return _FakeHTTPResp({"ret": 200})

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "inbox.db"
            store = InboxStore(db_path)
            backend = PadProtocolBackend(
                profile="gewechat",
                base_url="http://127.0.0.1:2531",
                token="tok",
                app_id="app1",
                http_opener=fake_opener,
            )
            server = ProtocolBridgeServer(
                backend,
                store,
                host="127.0.0.1",
                port=0,
                token="test-bridge-tok",
            )
            host, port = server.start(background=True)
            try:
                client = BridgeClient(base_url=f"http://{host}:{port}", token="test-bridge-tok")
                res = client.send_message("wxid_alice", "hello via BridgeClient")
                self.assertEqual(res["retcode"], 0)
                self.assertEqual(sent_log[-1][1]["content"], "hello via BridgeClient")

                # Push inbound webhook to /webhook/pad -> persists into inbox.db
                wh_payload = json.dumps(
                    {
                        "type": 1,
                        "data": {
                            "msgId": "wh-1",
                            "fromWxid": {"string": "wxid_alice"},
                            "toWxid": {"string": "wxid_self"},
                            "msgType": 1,
                            "content": {"string": "hi from webhook"},
                        },
                    }
                ).encode("utf-8")
                wh_req = urllib.request.Request(
                    f"http://{host}:{port}/webhook/pad",
                    data=wh_payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(wh_req, timeout=5) as resp:
                    wh_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(wh_res["ok"])
                self.assertEqual(wh_res["inserted"], 1)

                con = sqlite3.connect(str(db_path))
                row = con.execute("SELECT chat_id, content FROM inbox_events WHERE message_id = 'wh-1'").fetchone()
                con.close()
                self.assertEqual(row, ("wxid_alice", "hi from webhook"))
            finally:
                server.stop()

    def test_protocol_cli_init_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runner = CliRunner()
            r1 = runner.invoke(cli, ["protocol", "--state-dir", td, "init", "--backend", "gewechat", "--pad-url", "http://127.0.0.1:2531"])
            self.assertEqual(r1.exit_code, 0, r1.output)
            r2 = runner.invoke(cli, ["protocol", "--state-dir", td, "status"])
            self.assertEqual(r2.exit_code, 0, r2.output)
            st = json.loads(r2.output)
            self.assertEqual(st["backend"], "pad:gewechat")
            self.assertTrue(st["config_exists"])


if __name__ == "__main__":
    unittest.main()
