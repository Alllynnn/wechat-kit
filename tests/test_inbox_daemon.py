"""wechat-inbox-daemon 单元测试：规则匹配、防循环、历史回放保护、3-游标合并唤醒与 HMAC 签名。"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from click.testing import CliRunner

from wechat_kit.core.inbox_daemon import (
    DEFAULT_CONFIG,
    ack_processed_cursor,
    build_daily_proactive_plan,
    ensure_config,
    evaluate_proactive_slots,
    match_inbox_event,
    poll_once,
    read_pending_items,
    record_ai_sent,
    save_json_atomic,
    sign_webhook_payload,
)
from wechat_kit.main import cli


def _create_inbox_db(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE inbox_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedupe_key TEXT UNIQUE,
            observed_at TEXT NOT NULL,
            event_time TEXT NOT NULL,
            local_time TEXT NOT NULL,
            message_id TEXT NOT NULL,
            message_type TEXT NOT NULL,
            msg_type INTEGER NOT NULL DEFAULT 0,
            chat_id TEXT NOT NULL,
            chat_name TEXT NOT NULL DEFAULT '',
            from_wxid TEXT NOT NULL DEFAULT '',
            to_wxid TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            sender_nickname TEXT NOT NULL DEFAULT '',
            is_self INTEGER NOT NULL DEFAULT 0,
            mentions_json TEXT NOT NULL DEFAULT '[]',
            content TEXT NOT NULL DEFAULT '',
            message_types_json TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    con.commit()
    return con


def _insert_row(con: sqlite3.Connection, **overrides) -> int:
    row = {
        "dedupe_key": None,
        "observed_at": "2026-12-08T10:00:01+00:00",
        "event_time": "2026-12-08T10:00:00+00:00",
        "local_time": "18:00:00",
        "message_id": "m1",
        "message_type": "private",
        "msg_type": 1,
        "chat_id": "filehelper",
        "chat_name": "文件传输助手",
        "from_wxid": "wxid_owner",
        "to_wxid": "filehelper",
        "user_id": "wxid_owner",
        "sender_nickname": "me",
        "is_self": 1,
        "mentions_json": "[]",
        "content": "#ai 帮我查一下今天消息",
        "message_types_json": '["text"]',
    }
    row.update(overrides)
    cur = con.execute(
        """
        INSERT INTO inbox_events (
            dedupe_key, observed_at, event_time, local_time, message_id, message_type,
            msg_type, chat_id, chat_name, from_wxid, to_wxid, user_id, sender_nickname,
            is_self, mentions_json, content, message_types_json
        ) VALUES (
            :dedupe_key, :observed_at, :event_time, :local_time, :message_id, :message_type,
            :msg_type, :chat_id, :chat_name, :from_wxid, :to_wxid, :user_id, :sender_nickname,
            :is_self, :mentions_json, :content, :message_types_json
        )
        """,
        row,
    )
    con.commit()
    return int(cur.lastrowid)


class InboxDaemonTests(unittest.TestCase):
    def test_owner_ai_summon_in_filehelper(self):
        cfg = dict(DEFAULT_CONFIG)
        ev = {
            "id": 10,
            "observed_at": "2026-12-08T10:00:02Z",
            "event_time": "2026-12-08T10:00:00Z",
            "local_time": "18:00:00",
            "message_id": "1001",
            "message_type": "private",
            "chat_id": "filehelper",
            "chat_name": "文件传输助手",
            "user_id": "wxid_me",
            "sender_nickname": "me",
            "is_self": True,
            "content": "#ai 明天上午10点提醒我开会",
        }
        matched = match_inbox_event(ev, cfg)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["lane"], "default")
        self.assertEqual(matched["matched_by"], "owner_ai_summon")
        self.assertEqual(matched["prompt"], "明天上午10点提醒我开会")

    def test_rejects_unallowlisted_chat_and_non_self_and_prefix_boundary(self):
        cfg = dict(DEFAULT_CONFIG)
        base = {
            "id": 11,
            "observed_at": "2026-12-08T10:00:02Z",
            "event_time": "2026-12-08T10:00:00Z",
            "message_id": "1002",
            "chat_id": "filehelper",
            "is_self": True,
            "content": "#ai 测试",
        }
        # Unallowlisted chat
        self.assertIsNone(match_inbox_event({**base, "chat_id": "random@chatroom"}, cfg))
        # Non-self message
        self.assertIsNone(match_inbox_event({**base, "is_self": False}, cfg))
        # Prefix boundary (#air should not trigger #ai)
        self.assertIsNone(match_inbox_event({**base, "content": "#airpods 评测"}, cfg))
        # Historical replay (> 180s)
        self.assertIsNone(
            match_inbox_event(
                {**base, "event_time": "2026-12-08T09:00:00Z", "observed_at": "2026-12-08T10:00:00Z"},
                cfg,
            )
        )

    def test_anti_loop_guard_blocks_ai_replies_and_recorded_sends(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            ensure_config(state_dir)
            cfg = dict(DEFAULT_CONFIG)
            record_ai_sent("filehelper", "#ai 这是AI复述的回执", message_id="m-ai-1", state_dir=state_dir)

            # Prefix guard
            self.assertIsNone(
                match_inbox_event(
                    {
                        "id": 1,
                        "observed_at": "2026-12-08T10:00:01Z",
                        "event_time": "2026-12-08T10:00:00Z",
                        "message_id": "m-other",
                        "chat_id": "filehelper",
                        "is_self": True,
                        "content": "[AI] 已完成任务",
                    },
                    cfg,
                )
            )

            # Content fingerprint guard even if message_id differs
            from wechat_kit.core.inbox_daemon import load_recent_ai_sent

            sent = load_recent_ai_sent(state_dir)
            self.assertIsNone(
                match_inbox_event(
                    {
                        "id": 2,
                        "observed_at": "2026-12-08T10:00:01Z",
                        "event_time": "2026-12-08T10:00:00Z",
                        "message_id": "m-reassigned",
                        "chat_id": "filehelper",
                        "is_self": True,
                        "content": "#ai 这是AI复述的回执",
                    },
                    cfg,
                    sent,
                )
            )

    def test_custom_prompt_rule_matches_and_renders_template(self):
        cfg = dict(DEFAULT_CONFIG)
        cfg["rules"] = [
            {
                "name": "daily_digest",
                "enabled": True,
                "chats": ["team@chatroom"],
                "require_self": False,
                "keywords": ["故障", "告警"],
                "prompt_template": "收到群[{chat_name}]中{sender}的告警：{content}，请立即排查",
                "lane": "ops",
            }
        ]
        ev = {
            "id": 20,
            "observed_at": "2026-12-08T10:00:01Z",
            "event_time": "2026-12-08T10:00:00Z",
            "message_id": "m20",
            "chat_id": "team@chatroom",
            "chat_name": "运维群",
            "sender_nickname": "值班员",
            "is_self": False,
            "content": "线上接口告警 502",
        }
        matched = match_inbox_event(ev, cfg)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["lane"], "ops")
        self.assertEqual(matched["rule_name"], "daily_digest")
        self.assertIn("收到群[运维群]中值班员的告警：线上接口告警 502", matched["instruction"])

    def test_hmac_signing_matches_expected_sha256(self):
        payload = {"kind": "wechat_inbox_events", "lane": "default", "latest_queued_id": 7}
        body, digest = sign_webhook_payload("top-secret-key", payload)
        expected = hmac.new(b"top-secret-key", body, hashlib.sha256).hexdigest()
        self.assertEqual(digest, expected)
        self.assertEqual(json.loads(body.decode("utf-8")), payload)

    def test_poll_once_three_cursor_coalescing_and_ack_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            db_path = root / "inbox.db"
            con = _create_inbox_db(db_path)

            # Seed an old row before daemon starts -> cold start must skip it
            old_id = _insert_row(con, message_id="old1", content="#ai 历史旧指令")

            ensure_config(state_dir)
            save_json_atomic(
                state_dir / "webhook.json",
                {
                    "webhook_url": "https://example.invalid/hook",
                    "secret": "test-secret",
                    "signature_header": "x-wechat-inbox-sig",
                    "signature_prefix": "sha256=",
                },
            )

            posted = []

            def fake_poster(wcfg, payload):
                posted.append((wcfg, payload))
                return True, 200, "ok"

            # 1. Cold start initializes cursor to old_id, sends 0 webhooks
            r0 = poll_once(state_dir=state_dir, db_path=db_path, now=1000.0, poster=fake_poster)
            self.assertEqual(r0["cursor"], old_id)
            self.assertEqual(len(posted), 0)

            # 2. First live #ai message -> enqueues & posts 1 webhook
            id1 = _insert_row(con, message_id="m1", content="#ai 第一条任务")
            r1 = poll_once(state_dir=state_dir, db_path=db_path, now=1005.0, poster=fake_poster)
            self.assertEqual(r1["matched"], 1)
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0][1]["latest_queued_id"], id1)

            # 3. Second live #ai message while first is still un-acked -> COALESCED (still 1 webhook)
            id2 = _insert_row(con, message_id="m2", content="#ai 第二条任务")
            r2 = poll_once(state_dir=state_dir, db_path=db_path, now=1010.0, poster=fake_poster)
            self.assertEqual(r2["matched"], 1)
            self.assertEqual(len(posted), 1)
            self.assertEqual(r2["actions"][0]["action"], "coalesced")

            # Pending should contain both id1 and id2
            pending = read_pending_items(state_dir)
            self.assertEqual([x["id"] for x in pending["items"]], [id1, id2])

            # 4. AI acks id1 -> id2 is still pending and now ready_for_next isn't met until >= last_pushed_id (id1),
            # wait: processed_id (id1) >= last_pushed_id (id1) IS True! So next poll immediately pushes id2!
            ack_processed_cursor(state_dir, id1)
            r3 = poll_once(state_dir=state_dir, db_path=db_path, now=1012.0, poster=fake_poster)
            self.assertEqual(len(posted), 2)
            self.assertEqual(posted[1][1]["latest_queued_id"], id2)
            self.assertEqual(posted[1][1]["processed_id"], id1)

            # 5. AI acks id2 -> caught up cleanly, no more webhooks
            ack_processed_cursor(state_dir, id2)
            r4 = poll_once(state_dir=state_dir, db_path=db_path, now=1020.0, poster=fake_poster)
            self.assertEqual(len(posted), 2)
            self.assertEqual(read_pending_items(state_dir)["count"], 0)
            con.close()

    def test_cli_daemon_rule_and_allow_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "daemon-state"
            db_path = Path(tmp) / "inbox.db"
            runner = CliRunner()

            res_init = runner.invoke(
                cli,
                ["daemon", "--state-dir", str(state_dir), "--db-path", str(db_path), "init"],
            )
            self.assertEqual(res_init.exit_code, 0, res_init.output)

            res_allow = runner.invoke(
                cli,
                ["daemon", "--state-dir", str(state_dir), "--db-path", str(db_path), "allow-chat", "123@chatroom"],
            )
            self.assertEqual(res_allow.exit_code, 0, res_allow.output)
            self.assertIn("123@chatroom", json.loads(res_allow.output)["allowed_chats"])

            res_rule = runner.invoke(
                cli,
                [
                    "daemon",
                    "--state-dir",
                    str(state_dir),
                    "--db-path",
                    str(db_path),
                    "rule",
                    "add",
                    "--name",
                    "summary",
                    "--prefix",
                    "#总结",
                    "--prompt",
                    "请总结：{prompt}",
                ],
            )
            self.assertEqual(res_rule.exit_code, 0, res_rule.output)
            self.assertEqual(json.loads(res_rule.output)["total_rules"], 1)

    def test_companion_lane_debounce_ignore_self_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            db_path = root / "inbox.db"
            con = _create_inbox_db(db_path)
            runner = CliRunner()

            r_init = runner.invoke(cli, ["companion", "--state-dir", str(state_dir), "init"])
            self.assertEqual(r_init.exit_code, 0, r_init.output)
            self.assertEqual(json.loads(r_init.output)["mode"], "PAUSED")

            r_allow = runner.invoke(
                cli, ["companion", "--state-dir", str(state_dir), "allow-chat", "wxid_friend"]
            )
            self.assertEqual(r_allow.exit_code, 0, r_allow.output)

            r_resume = runner.invoke(cli, ["companion", "--state-dir", str(state_dir), "resume"])
            self.assertEqual(r_resume.exit_code, 0, r_resume.output)
            self.assertEqual(json.loads(r_resume.output)["mode"], "ACTIVE")

            save_json_atomic(
                state_dir / "webhook-companion.json",
                {
                    "webhook_url": "https://example.invalid/companion",
                    "secret": "comp-secret",
                    "signature_header": "x-wechat-companion-sig",
                    "signature_prefix": "sha256=",
                    "webhook_kind": "wechat_companion_events",
                },
            )

            posted = []

            def fake_poster(wcfg, payload):
                posted.append(payload)
                return True, 200, "ok"

            # Cold start
            poll_once(state_dir=state_dir, db_path=db_path, now=2000.0, poster=fake_poster)

            # Self-sent message to friend must be ignored (ignore_self=True)
            _insert_row(con, message_id="s1", chat_id="wxid_friend", is_self=1, content="我发的")
            r_self = poll_once(state_dir=state_dir, db_path=db_path, now=2001.0, poster=fake_poster)
            self.assertEqual(r_self["matched"], 0)

            # Friend sends 2 rapid messages -> debounced for 4.0s
            _insert_row(con, message_id="f1", chat_id="wxid_friend", is_self=0, content="在吗")
            r_f1 = poll_once(state_dir=state_dir, db_path=db_path, now=2002.0, poster=fake_poster)
            self.assertEqual(r_f1["matched"], 1)
            self.assertEqual(len(posted), 0)
            self.assertEqual(r_f1["actions"][0]["action"], "debouncing")

            _insert_row(con, message_id="f2", chat_id="wxid_friend", is_self=0, content="今晚吃啥")
            poll_once(state_dir=state_dir, db_path=db_path, now=2004.0, poster=fake_poster)
            self.assertEqual(len(posted), 0)

            # After 4s debounce window -> fires 1 merged webhook!
            poll_once(state_dir=state_dir, db_path=db_path, now=2008.5, poster=fake_poster)
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0]["kind"], "wechat_companion_events")
            self.assertEqual(posted[0]["lane"], "companion")

            # Verify wx send --split --dry-run splits bubbles cleanly
            r_split = runner.invoke(cli, ["send", "wxid_friend", "第一句\n第二句", "--split", "--dry-run"])
            self.assertEqual(r_split.exit_code, 0, r_split.output)
            self.assertEqual(json.loads(r_split.output)["chunks"], ["第一句", "第二句"])
            con.close()

    def test_proactive_daily_plan_cooldown_and_monotonic_queue_ids(self):
        import random
        from datetime import datetime, timezone

        plan = build_daily_proactive_plan(
            {
                "morning_window": "08:15-09:15",
                "goodnight_window": "22:45-23:45",
                "random_window": "11:30-20:30",
                "random_count": 2,
            },
            "2026-12-08",
            rng=random.Random(42),
        )
        self.assertEqual(len(plan["slots"]), 4)
        kinds = [s["kind"] for s in plan["slots"]]
        self.assertIn("morning", kinds)
        self.assertIn("goodnight", kinds)
        self.assertEqual(kinds.count("random_checkin"), 2)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            db_path = root / "inbox.db"
            con = _create_inbox_db(db_path)
            runner = CliRunner()

            self.assertEqual(runner.invoke(cli, ["companion", "--state-dir", str(state_dir), "init"]).exit_code, 0)
            self.assertEqual(
                runner.invoke(cli, ["companion", "--state-dir", str(state_dir), "allow-chat", "wxid_friend"]).exit_code,
                0,
            )
            self.assertEqual(runner.invoke(cli, ["companion", "--state-dir", str(state_dir), "resume"]).exit_code, 0)
            self.assertEqual(
                runner.invoke(cli, ["companion", "--state-dir", str(state_dir), "proactive", "enable"]).exit_code, 0
            )
            self.assertEqual(
                runner.invoke(
                    cli,
                    [
                        "companion",
                        "--state-dir",
                        str(state_dir),
                        "proactive",
                        "config",
                        "--morning",
                        "08:30-08:30",
                        "--goodnight",
                        "23:00-23:00",
                        "--random-count",
                        "0",
                    ],
                ).exit_code,
                0,
            )

            _, cfg = ensure_config(state_dir)
            push_state = {}
            # 2026-12-08 08:31 Asia/Shanghai == 2026-12-08 00:31 UTC
            morning_ts = datetime(2026, 12, 8, 0, 31, 0, tzinfo=timezone.utc).timestamp()
            n1 = evaluate_proactive_slots(
                state_dir=state_dir, db_path=db_path, cfg=cfg, push_state=push_state, now_ts=morning_ts
            )
            self.assertEqual(n1, 1)
            # Re-evaluating 1 minute later must NOT double-fire
            n2 = evaluate_proactive_slots(
                state_dir=state_dir, db_path=db_path, cfg=cfg, push_state=push_state, now_ts=morning_ts + 60
            )
            self.assertEqual(n2, 0)

            pending = read_pending_items(state_dir, lane="companion", cfg=cfg)
            self.assertEqual(pending["count"], 1)
            self.assertEqual(pending["items"][0]["matched_by"], "proactive")
            self.assertEqual(pending["items"][0]["slot_kind"], "morning")
            con.close()


if __name__ == "__main__":
    unittest.main()
