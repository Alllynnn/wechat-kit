"""Unit tests for new wechat-kit commands, parsers, and bridge client."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from wechat_kit.commands.biz import parse_biz_xml
from wechat_kit.commands.sns_local import parse_sns_xml
from wechat_kit.core.bridge_client import BridgeClient
from wechat_kit.main import cli


class TestParsers(unittest.TestCase):
    def test_parse_biz_xml_mmreader(self):
        xml = """
        <msg><appmsg><mmreader><category>
          <item>
            <title>AI 周报第 1 期</title>
            <digest>本周要闻</digest>
            <url>https://mp.weixin.qq.com/s/example1</url>
            <pub_time>1765000000</pub_time>
          </item>
          <item>
            <title>AI 周报第 2 期</title>
            <url>https://mp.weixin.qq.com/s/example2</url>
          </item>
        </category></mmreader></appmsg></msg>
        """
        arts = parse_biz_xml(xml, fallback_time=1765000100)
        self.assertEqual(len(arts), 2)
        self.assertEqual(arts[0]["title"], "AI 周报第 1 期")
        self.assertEqual(arts[0]["pub_time"], 1765000000)
        self.assertEqual(arts[1]["pub_time"], 1765000100)

    def test_parse_sns_xml_data_item(self):
        xml = """
        <SnsDataItem>
          <TimelineObject>
            <id>14700000000000000001</id>
            <username>wxid_tester</username>
            <createTime>1765001234</createTime>
            <contentDesc>今天天气不错</contentDesc>
            <location city="北京" poiName="朝阳公园"/>
            <ContentObject>
              <title>分享标题</title>
              <contentUrl>https://example.com</contentUrl>
              <mediaList><media/><media/></mediaList>
            </ContentObject>
          </TimelineObject>
        </SnsDataItem>
        """
        parsed = parse_sns_xml(xml)
        self.assertEqual(parsed["id"], "14700000000000000001")
        self.assertEqual(parsed["author_id"], "wxid_tester")
        self.assertEqual(parsed["create_time"], 1765001234)
        self.assertEqual(parsed["text"], "今天天气不错")
        self.assertEqual(parsed["location"], "北京 · 朝阳公园")
        self.assertEqual(parsed["media_count"], 2)


class TestBridgeClientAndCLI(unittest.TestCase):
    def test_send_dry_run_private_and_group(self):
        runner = CliRunner()
        res = runner.invoke(cli, ["send", "wxid_demo123", "hello", "--dry-run"])
        self.assertEqual(res.exit_code, 0, res.output)
        payload = json.loads(res.output)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["target_id"], "wxid_demo123")
        self.assertEqual(payload["chat_type"], "private")

        res2 = runner.invoke(
            cli,
            ["send", "12345@chatroom", "hi all", "--at", "wxid_bob", "--dry-run"],
        )
        self.assertEqual(res2.exit_code, 0, res2.output)
        payload2 = json.loads(res2.output)
        self.assertEqual(payload2["chat_type"], "group")
        self.assertEqual(payload2["at"], ["wxid_bob"])

    def test_bridge_client_payload_shape(self):
        client = BridgeClient(base_url="http://127.0.0.1:58080", token="T")
        captured = {}

        def fake_request(method, path, payload=None, **kwargs):
            captured["method"] = method
            captured["path"] = path
            captured["payload"] = payload
            return {"status": "ok"}

        with patch.object(client, "_request", side_effect=fake_request):
            client.send_message("999@chatroom", "test", at_users=["wxid_1"])
        self.assertEqual(captured["path"], "/send_group_msg")
        self.assertEqual(captured["payload"]["group_id"], "999@chatroom")
        self.assertEqual(captured["payload"]["message"][0], {"type": "at", "data": {"qq": "wxid_1"}})
        self.assertEqual(captured["payload"]["message"][1], {"type": "text", "data": {"text": "test"}})

    def test_archive_command_reads_recalls(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = os.path.join(tmp, "recalls.jsonl")
            with open(rec_path, "w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "local_time": "12:00:00",
                            "group_id": "100@chatroom",
                            "group_name": "测试群",
                            "sender_nickname": "Alice",
                            "recalled_content": "手滑撤回",
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            runner = CliRunner()
            with patch.dict(os.environ, {"WECHAT_KIT_ARCHIVE_DIR": tmp}):
                res = runner.invoke(cli, ["archive", "--recalls", "--format", "text"])
            self.assertEqual(res.exit_code, 0, res.output)
            self.assertIn("[撤回]", res.output)
            self.assertIn("手滑撤回", res.output)


if __name__ == "__main__":
    unittest.main()
