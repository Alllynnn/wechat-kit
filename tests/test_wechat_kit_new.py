"""Unit tests for new wechat-kit commands, parsers, and bridge client."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from wechat_kit.commands.biz import parse_biz_xml
from wechat_kit.commands.biz_read import parse_wechat_article_html
from wechat_kit.commands.files import resolve_hardlink_path
from wechat_kit.commands.finder import parse_finder_feed_xml
from wechat_kit.commands.mp import _parse_msg_list_payload
from wechat_kit.commands.sns_local import parse_sns_xml
from wechat_kit.core.bridge_client import BridgeClient
from wechat_kit.core.channels_client import ChannelsClient, summarize_channel_feed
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

    def test_parse_wechat_article_html_and_captcha_detection(self):
        sample_html = """
        <html><head>
          <meta property="og:title" content="测试公众号标题">
          <meta property="og:description" content="摘要文本">
        </head><body>
          <h1 id="activity-name">测试公众号标题</h1>
          <a id="js_name">AI 研究社</a>
          <script>var ct = "1765001234";</script>
          <div id="js_content" class="rich_media_content">
            <h2>第一部分</h2>
            <p>这是正文第一段。</p>
            <img data-src="https://mmbiz.qpic.cn/img1.jpg" />
          </div>
        </body></html>
        """
        art = parse_wechat_article_html(sample_html, url="https://mp.weixin.qq.com/s/test")
        self.assertEqual(art["title"], "测试公众号标题")
        self.assertEqual(art["account_name"], "AI 研究社")
        self.assertEqual(art["image_count"], 1)
        self.assertIn("## 第一部分", art["content_markdown"])
        self.assertIn("这是正文第一段。", art["content_markdown"])

        with self.assertRaises(RuntimeError):
            parse_wechat_article_html("<html>环境异常，请完成验证 wappoc_appmsgcaptcha</html>")

        # Picture-note (小绿书) format without JsDecode wrapper
        pic_html = """
        <html><head><meta property="og:title" content="图文测试"></head><body>
        <script>
          nick_name: '测试号',
          content_noencode: '第一行\\x0a\\x0a第二行',
          cdn_url: 'https://mmbiz.qpic.cn/pic1.jpg',
        </script></body></html>
        """
        pic_art = parse_wechat_article_html(pic_html, url="https://mp.weixin.qq.com/s/pic")
        self.assertEqual(pic_art["account_name"], "测试号")
        self.assertIn("第二行", pic_art["content_markdown"])
        self.assertEqual(pic_art["image_count"], 1)

    def test_parse_finder_feed_xml(self):
        xml = """
        <msg><appmsg><finderFeed>
          <objectId>147000001</objectId>
          <objectNonceId>nonce_abc</objectNonceId>
          <feedType>4</feedType>
          <nickname>科技博主</nickname>
          <username>v2_author@finder</username>
          <desc>最新模型实测视频</desc>
          <mediaList><media>
            <coverUrl>https://finder.example/cover.jpg</coverUrl>
            <url>https://finder.example/video.mp4</url>
            <videoPlayDuration>45</videoPlayDuration>
          </media></mediaList>
        </finderFeed></appmsg></msg>
        """
        parsed = parse_finder_feed_xml(xml)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["object_id"], "147000001")
        self.assertEqual(parsed["author"], "科技博主")
        self.assertEqual(parsed["duration_sec"], 45)
        self.assertEqual(parsed["cover_url"], "https://finder.example/cover.jpg")

    def test_resolve_hardlink_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = os.path.join(tmp, "msg", "file", "2026-12", "report.pdf")
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "wb") as f:
                f.write(b"%PDF")
            resolved = resolve_hardlink_path(tmp, "file", "2026-12", "0", "report.pdf")
            self.assertEqual(resolved, fp)

    def test_send_media_and_pat_dry_run(self):
        runner = CliRunner()
        r1 = runner.invoke(cli, ["send-image", "wxid_demo", "/tmp/a.png", "--dry-run"])
        self.assertEqual(r1.exit_code, 0, r1.output)
        self.assertEqual(json.loads(r1.output)["target_id"], "wxid_demo")

        r2 = runner.invoke(cli, ["pat", "123@chatroom", "--member", "wxid_bob", "--dry-run"])
        self.assertEqual(r2.exit_code, 0, r2.output)
        self.assertEqual(json.loads(r2.output)["member_id"], "wxid_bob")

    def test_channels_author_pagination_and_download(self):
        client = ChannelsClient(base_url="http://127.0.0.1:2022")
        page1 = {
            "code": 0,
            "data": {
                "data": {
                    "object": [
                        {
                            "id": "1001",
                            "objectNonceId": "n1",
                            "createtime": 1765000001,
                            "contact": {"username": "v2_demo@finder", "nickname": "示例博主"},
                            "objectDesc": {
                                "description": "视频一",
                                "media": [{"videoPlayLen": 12, "fileSize": 1000, "decodeKey": "k1"}],
                            },
                        }
                    ],
                    "lastBuffer": "cursor_2",
                    "continueFlag": 1,
                }
            },
        }
        page2 = {
            "code": 0,
            "data": {
                "data": {
                    "object": [
                        {
                            "id": "1002",
                            "objectNonceId": "n2",
                            "createtime": 1765000002,
                            "contact": {"username": "v2_demo@finder", "nickname": "示例博主"},
                            "objectDesc": {
                                "description": "视频二",
                                "media": [{"videoPlayLen": 30, "fileSize": 2000, "decodeKey": "k2"}],
                            },
                        }
                    ],
                    "lastBuffer": "",
                    "continueFlag": 0,
                }
            },
        }
        with patch.object(client, "_request", side_effect=[page1, page2]):
            res = client.fetch_all_author_feeds("v2_demo@finder", limit=0, delay=0)
        self.assertEqual(res["pages_fetched"], 2)
        self.assertEqual(res["total"], 2)
        self.assertEqual([f["id"] for f in res["feeds"]], ["1001", "1002"])
        self.assertTrue(res["feeds"][0]["has_decode_key"])

    def test_mp_msg_list_parser(self):
        payload = {
            "code": 0,
            "data": {
                "can_msg_continue": 1,
                "next_offset": 10,
                "general_msg_list": json.dumps(
                    {
                        "list": [
                            {
                                "comm_msg_info": {"datetime": 1765001234},
                                "app_msg_ext_info": {
                                    "title": "头条文章",
                                    "content_url": "http://mp.weixin.qq.com/s?a=1&amp;b=2",
                                    "multi_app_msg_item_list": [
                                        {"title": "次条文章", "content_url": "http://mp.weixin.qq.com/s?c=3"}
                                    ],
                                },
                            }
                        ]
                    }
                ),
            },
        }
        arts, next_off, can_cont = _parse_msg_list_payload(payload)
        self.assertEqual(len(arts), 2)
        self.assertEqual(arts[0]["url"], "http://mp.weixin.qq.com/s?a=1&b=2")
        self.assertEqual(arts[1]["title"], "次条文章")
        self.assertEqual(next_off, 10)
        self.assertTrue(can_cont)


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
