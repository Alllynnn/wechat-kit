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

    def test_owner_fage_ai_summon_and_casual_mention_guard(self):
        cfg = dict(DEFAULT_CONFIG)
        cfg["allowed_chats"] = ["*"]
        cfg["prefixes"] = ["发个 ai", "发个ai", "发给 ai", "发给ai", "#ai", "/ai", "@ai", "ai:", "ai：", "ai"]
        base = {
            "id": 50,
            "observed_at": "2026-12-13T00:10:02Z",
            "event_time": "2026-12-13T00:10:00Z",
            "local_time": "08:10:00",
            "message_id": "m-fage-1",
            "message_type": "group",
            "chat_id": "12345@chatroom",
            "chat_name": "项目沟通群",
            "user_id": "wxid_owner",
            "sender_nickname": "Owner",
            "is_self": True,
        }
        # Various natural "发个 AI" forms across any chat
        for text, expected_prompt in [
            ("发个 AI 帮我查下项目进度", "帮我查下项目进度"),
            ("发个AI，把昨天会议纪要整理一下", "把昨天会议纪要整理一下"),
            ("发个AI帮我记个待办", "帮我记个待办"),
            ("发给 AI 总结一下这个群", "总结一下这个群"),
            ("ai 帮我看看服务器状态", "帮我看看服务器状态"),
            ("ai帮我查一下今天日程", "帮我查一下今天日程"),
            ("ai的帮我总结一下", "的帮我总结一下"),
            ("ai 的 查下服务状态", "的 查下服务状态"),
            ("@张三\u2005ai 帮我回复一下他", "帮我回复一下他"),
        ]:
            m = match_inbox_event({**base, "content": text}, cfg)
            self.assertIsNotNone(m, f"expected match for {text!r}")
            self.assertEqual(m["matched_by"], "owner_ai_summon")
            self.assertEqual(m["prompt"], expected_prompt)
            self.assertTrue(m["auto_reply_allowed"])

        # Casual mentions must NOT trigger
        for casual in [
            "ai写的太像机器人了",
            "ai 好像不太对劲",
            "ai 太强了",
            "Open AI 刚发了新模型",
            "#airpods 耳机",
            "airpod 到货了",
            "ai.com 域名很贵",
            "ai-agent 架构不错",
        ]:
            self.assertIsNone(match_inbox_event({**base, "content": casual}, cfg), f"unexpected match for {casual!r}")

    def test_inbound_listen_private_and_group_mentions_with_safety_boundaries(self):
        cfg = dict(DEFAULT_CONFIG)
        cfg["allowed_chats"] = ["*"]
        cfg["inbound_listen"] = {
            "enabled": True,
            "lane": "default",
            "listen_private": True,
            "listen_group_mentions": True,
            "owner_wxid": "wxid_owner_demo",
            "mention_names": ["Owner", "owner", "王五"],
            "always_watch_chats": [],
            "ignore_chats": ["ignored@chatroom"],
            "auto_reply_chats": ["vip_group@chatroom"],
            "decision_gate": {"enabled": True, "fail_open": True},
        }
        base = {
            "id": 60,
            "observed_at": "2026-12-13T00:20:02Z",
            "event_time": "2026-12-13T00:20:00Z",
            "local_time": "08:20:00",
            "message_id": "m-in-1",
            "is_self": False,
        }

        # 1. System / official accounts are skipped
        self.assertIsNone(
            match_inbox_event(
                {**base, "message_type": "private", "chat_id": "gh_12345", "content": "你有新的账单通知"},
                cfg,
                inbound_gate_fn=lambda _ev, _gc: (True, "llm", "ok"),
            )
        )
        # 2. Pure emoji / short ack skipped before LLM
        self.assertIsNone(
            match_inbox_event(
                {**base, "message_type": "private", "chat_id": "wxid_friend1", "content": "收到"},
                cfg,
                inbound_gate_fn=lambda _ev, _gc: (True, "llm", "should_not_call"),
            )
        )
        self.assertIsNone(
            match_inbox_event(
                {**base, "message_type": "private", "chat_id": "wxid_friend1", "content": "[动画表情]"},
                cfg,
                inbound_gate_fn=lambda _ev, _gc: (True, "llm", "should_not_call"),
            )
        )
        # 3. Private message passes LLM gate -> auto_reply_allowed=False by default
        m_priv = match_inbox_event(
            {**base, "message_type": "private", "chat_id": "wxid_friend1", "chat_name": "张三", "content": "明天下午两点方便对一下方案吗？"},
            cfg,
            inbound_gate_fn=lambda _ev, _gc: (True, "llm", "约会议时间"),
        )
        self.assertIsNotNone(m_priv)
        self.assertEqual(m_priv["matched_by"], "wechat_inbound_private")
        self.assertFalse(m_priv["auto_reply_allowed"])
        self.assertEqual(m_priv["gate_layer"], "llm")

        # 4. Private message rejected by LLM gate
        self.assertIsNone(
            match_inbox_event(
                {**base, "message_type": "private", "chat_id": "wxid_friend1", "content": "哈哈哈笑死我了"},
                cfg,
                inbound_gate_fn=lambda _ev, _gc: (False, "llm", "闲聊"),
            )
        )

        # 5. Group chat without @owner is skipped
        self.assertIsNone(
            match_inbox_event(
                {**base, "message_type": "group", "chat_id": "normal@chatroom", "content": "大家中午吃什么", "mentions": []},
                cfg,
            )
        )
        # 6. Group chat with @Owner triggers (auto_reply_allowed=False for normal group, True for auto_reply_chats)
        m_grp = match_inbox_event(
            {**base, "message_type": "group", "chat_id": "normal@chatroom", "content": "@Owner 这个接口文档发我一下", "mentions": []},
            cfg,
        )
        self.assertIsNotNone(m_grp)
        self.assertEqual(m_grp["matched_by"], "wechat_inbound_group_mention")
        self.assertFalse(m_grp["auto_reply_allowed"])

        m_vip = match_inbox_event(
            {
                **base,
                "message_type": "group",
                "chat_id": "vip_group@chatroom",
                "content": "帮忙看下报错",
                "mentions": [{"wxid": "wxid_owner_demo"}],
            },
            cfg,
        )
        self.assertIsNotNone(m_vip)
        self.assertTrue(m_vip["auto_reply_allowed"])

    def test_inbound_gate_503_smart_heuristic_fallback(self):
        import urllib.error
        from unittest import mock
        from wechat_kit.core.inbox_daemon import _llm_gate_wechat_inbound

        gate_cfg = {
            "enabled": True,
            "api_key": "test-key",
            "base_url": "https://example.invalid/v1",
            "model": "gemini-decision-1",
            "fail_open": True,
            "smart_fallback": True,
            "retry_delay_secs": 0.0,
        }
        err_503 = urllib.error.HTTPError(
            "https://example.invalid/v1/chat/completions", 503, "Service Unavailable", {}, None
        )
        with mock.patch("urllib.request.urlopen", side_effect=err_503):
            # Casual short private chatter should be filtered instead of spamming master control
            for casual in ("回家路上了", "我去", "刚吃完饭", "到家啦"):
                ok, layer, reason = _llm_gate_wechat_inbound(
                    {"chat_id": "wxid_friend_demo", "chat_name": "好友A", "content": casual, "message_type": "private"},
                    gate_cfg,
                )
                self.assertFalse(ok, f"expected casual filtered for {casual!r}")
                self.assertEqual(layer, "fallback_heuristic")
                self.assertIn("casual_filtered", reason)

            # Questions, work requests, and media should pass even during 503 outage
            for important in (
                {"content": "明天几点开会？", "msg_type": 1},
                {"content": "帮我看一下这份报告", "msg_type": 1},
                {"content": "[语音]", "msg_type": 34, "message_types": ["voice"]},
                {"content": "[图片]", "msg_type": 3, "message_types": ["image"]},
                {"content": "[引用 张三: \"进度\"] 我发你了", "msg_type": 49},
            ):
                ok, layer, _ = _llm_gate_wechat_inbound(
                    {"chat_id": "wxid_colleague", "chat_name": "同事", "message_type": "private", **important},
                    gate_cfg,
                )
                self.assertTrue(ok, f"expected important passed for {important!r}")
                self.assertEqual(layer, "fallback_heuristic")

    def test_owner_control_commands_and_cli_mute(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            db_path = root / "inbox.db"
            con = _create_inbox_db(db_path)

            cfg_path, cfg = ensure_config(state_dir)
            cfg["allowed_chats"] = ["*"]
            cfg["prefixes"] = ["发个 ai", "#ai", "ai"]
            cfg["enrich_contact_names"] = False
            cfg["inbound_listen"] = {
                "enabled": True,
                "lane": "default",
                "listen_private": True,
                "listen_group_mentions": True,
                "owner_wxid": "wxid_owner",
                "mention_names": ["Owner"],
                "always_watch_chats": [],
                "ignore_chats": [],
                "auto_reply_chats": [],
            }
            save_json_atomic(cfg_path, cfg)

            posted = []
            replied = []

            def fake_poster(wcfg, payload):
                posted.append(payload)
                return True, 200, "ok"

            def fake_replier(chat_id, text):
                replied.append((chat_id, text))
                return True

            # Cold start
            poll_once(state_dir=state_dir, db_path=db_path, now=3000.0, poster=fake_poster, control_replier=fake_replier)

            # 1. Owner says `ai 加白名单` in a group -> adds group to auto_reply_chats without waking webhook
            _insert_row(con, message_id="c1", chat_id="2009@chatroom", chat_name="测试群", is_self=1, content="ai 加白名单")
            _insert_row(con, message_id="c2", chat_id="filehelper", chat_name="文件传输助手", is_self=1, content="ai 静音 好友A")
            _insert_row(con, message_id="c3", chat_id="filehelper", chat_name="文件传输助手", is_self=1, content="ai 监听状态")
            _insert_row(con, message_id="c4", chat_id="filehelper", chat_name="文件传输助手", is_self=1, content="ai 暂停监听")
            res = poll_once(
                state_dir=state_dir, db_path=db_path, now=3005.0, poster=fake_poster, control_replier=fake_replier
            )
            self.assertEqual(res["controlled"], 4)
            self.assertEqual(res["matched"], 0)
            self.assertEqual(len(posted), 0)
            self.assertEqual(len(replied), 4)
            self.assertIn("白名单", replied[0][1])
            self.assertIn("静音", replied[1][1])
            self.assertIn("微信监听状态：开启", replied[2][1])
            self.assertIn("已暂停", replied[3][1])

            _, updated = ensure_config(state_dir)
            self.assertIn("2009@chatroom", updated["inbound_listen"]["auto_reply_chats"])
            self.assertIn("好友A", updated["inbound_listen"]["ignore_chats"])
            self.assertFalse(updated["inbound_listen"]["enabled"])

            # 2. CLI commands mute-chat / unmute-chat / auto-reply
            runner = CliRunner()
            r_m = runner.invoke(cli, ["daemon", "--state-dir", str(state_dir), "--db-path", str(db_path), "mute-chat", "wxid_noisy"])
            self.assertEqual(r_m.exit_code, 0, r_m.output)
            self.assertIn("wxid_noisy", json.loads(r_m.output)["ignore_chats"])

            r_u = runner.invoke(cli, ["daemon", "--state-dir", str(state_dir), "--db-path", str(db_path), "unmute-chat", "wxid_noisy"])
            self.assertEqual(r_u.exit_code, 0, r_u.output)
            self.assertNotIn("wxid_noisy", json.loads(r_u.output)["ignore_chats"])

            r_ar = runner.invoke(
                cli, ["daemon", "--state-dir", str(state_dir), "--db-path", str(db_path), "auto-reply", "2009@chatroom", "--off"]
            )
            self.assertEqual(r_ar.exit_code, 0, r_ar.output)
            self.assertNotIn("2009@chatroom", json.loads(r_ar.output)["auto_reply_chats"])
            con.close()

    def test_auto_fetch_image_and_auto_transcribe_voice_enrichment(self):
        from unittest import mock
        from wechat_kit.core.inbox_daemon import enrich_matched_item_media

        class FakeBridge:
            def fetch_image(self, message_id):
                return {"ok": True, "data": {"path": f"/tmp/img_{message_id}.jpg"}}

        cfg = {"auto_enrich_media": True, "inbound_listen": {"auto_fetch_images": True, "auto_transcribe_voice": True}}

        # 1. Image auto-fetch
        m_img = {"message_id": "img100", "content": "[图片]", "prompt": "[图片]", "instruction": "[图片]", "message_types": ["image"]}
        ev_img = {"message_id": "img100", "msg_type": 3, "content": "[图片]", "message_types": ["image"]}
        out_img = enrich_matched_item_media(m_img, ev_img, cfg, bridge_client=FakeBridge())
        self.assertEqual(out_img["local_media_path"], "/tmp/img_img100.jpg")
        self.assertIn("/tmp/img_img100.jpg", out_img["prompt"])

        # 2. Voice auto-transcribe
        m_v = {"message_id": "v200", "content": "[语音]", "prompt": "[语音]", "instruction": "[语音]", "message_types": ["voice"]}
        ev_v = {"message_id": "v200", "msg_type": 34, "content": "[语音]", "message_types": ["voice"]}
        with mock.patch(
            "wechat_kit.core.voice_transcribe.transcribe_wechat_voice_message",
            return_value={"ok": True, "path": "/tmp/v200.aud", "text": "明天上午十点开会"},
        ):
            out_v = enrich_matched_item_media(m_v, ev_v, cfg, bridge_client=FakeBridge())
        self.assertEqual(out_v["voice_transcript"], "明天上午十点开会")
        self.assertEqual(out_v["local_media_path"], "/tmp/v200.aud")
        self.assertIn("[语音转文字]: 明天上午十点开会", out_v["prompt"])


    def test_notify_non_whitelist_disabled_blocks_reminders_but_keeps_whitelist_and_owner_summon(self):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg["allowed_chats"] = ["*"]
        cfg["prefixes"] = ["#ai", "ai"]
        cfg["inbound_listen"] = {
            "enabled": True,
            "notify_non_whitelist": False,
            "lane": "default",
            "listen_private": True,
            "listen_group_mentions": True,
            "owner_wxid": "wxid_owner",
            "mention_names": ["Owner"],
            "always_watch_chats": [],
            "ignore_chats": [],
            "auto_reply_chats": ["vip_group@chatroom", "wxid_vip_friend"],
            "decision_gate": {"enabled": True},
        }
        gate_calls = []

        def fake_gate(ev, gate_cfg):
            gate_calls.append(ev["id"])
            return True, "llm", "substantive"

        # 1. Non-whitelist private message -> silently dropped, gate NOT called
        ev_priv = {
            "id": 901,
            "chat_id": "wxid_friend_demo",
            "chat_name": "好友A",
            "message_type": "private",
            "user_id": "wxid_friend_demo",
            "sender_nickname": "好友A",
            "is_self": False,
            "message_id": "m901",
            "content": "等我看看时间",
            "event_time": "2026-12-16T02:40:20.000Z",
            "observed_at": "2026-12-16T02:40:21.000Z",
        }
        self.assertIsNone(match_inbox_event(ev_priv, cfg, inbound_gate_fn=fake_gate))
        self.assertEqual(gate_calls, [])

        # 2. Non-whitelist group @Owner -> silently dropped
        ev_grp = dict(ev_priv, id=902, chat_id="normal@chatroom", chat_name="普通群", message_type="group", content="@Owner 帮看下")
        self.assertIsNone(match_inbox_event(ev_grp, cfg, inbound_gate_fn=fake_gate))

        # 3. Whitelist private chat -> still matched with auto_reply_allowed=True
        ev_wl_priv = dict(ev_priv, id=903, chat_id="wxid_vip_friend", chat_name="重要联系人", content="帮我查下天气")
        m_wl_priv = match_inbox_event(ev_wl_priv, cfg, inbound_gate_fn=fake_gate)
        self.assertIsNotNone(m_wl_priv)
        self.assertTrue(m_wl_priv["auto_reply_allowed"])
        self.assertEqual(gate_calls, [903])

        # 4. Whitelist group @Owner -> still matched with auto_reply_allowed=True
        ev_wl_grp = dict(ev_priv, id=904, chat_id="vip_group@chatroom", chat_name="项目交流群", message_type="group", content="@Owner 晚上看什么")
        m_wl_grp = match_inbox_event(ev_wl_grp, cfg, inbound_gate_fn=fake_gate)
        self.assertIsNotNone(m_wl_grp)
        self.assertTrue(m_wl_grp["auto_reply_allowed"])

        # 5. Owner active AI summon in any chat -> still matched
        ev_self = dict(ev_priv, id=905, is_self=True, content="ai 帮我查下日程")
        m_self = match_inbox_event(ev_self, cfg, inbound_gate_fn=fake_gate)
        self.assertIsNotNone(m_self)
        self.assertEqual(m_self["matched_by"], "owner_ai_summon")

        # 6. Owner control commands toggle notify_non_whitelist
        from wechat_kit.core.inbox_daemon import execute_owner_control_command
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            cfg_copy = json.loads(json.dumps(cfg))
            cfg_copy["inbound_listen"]["notify_non_whitelist"] = True
            replies = []
            res_off = execute_owner_control_command(
                dict(ev_self, id=906, content="ai 关闭提醒"),
                state_dir,
                cfg_copy,
                replier=lambda cid, txt: replies.append((cid, txt)) or True,
            )
            self.assertIsNotNone(res_off)
            self.assertEqual(res_off["action"], "disable_notify")
            self.assertFalse(cfg_copy["inbound_listen"]["notify_non_whitelist"])
            res_on = execute_owner_control_command(
                dict(ev_self, id=907, content="ai 开启提醒"),
                state_dir,
                cfg_copy,
                replier=lambda cid, txt: replies.append((cid, txt)) or True,
            )
            self.assertIsNotNone(res_on)
            self.assertEqual(res_on["action"], "enable_notify")
            self.assertTrue(cfg_copy["inbound_listen"]["notify_non_whitelist"])

if __name__ == "__main__":
    unittest.main()
