"""微信收发文件 / 图片接口单元测试（media_receiver + gui_sender + CLI）。"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from click.testing import CliRunner

from wechat_kit.core.gui_sender import (
    GuiSendError,
    materialize_media_source,
    should_use_gui_for_media,
    write_pending_filename_meta,
)
from wechat_kit.core.media_receiver import (
    _safe_copy_to_out_dir,
    find_file_on_disk,
    parse_appmsg_file_xml,
)
from wechat_kit.main import cli


class WeChatMediaFileIOTests(unittest.TestCase):
    def test_parse_appmsg_file_xml_extracts_metadata_and_blocks_xxe(self):
        xml = """
        <msg>
          <appmsg appid="" sdkver="0">
            <title>季度汇报.pptx</title>
            <type>6</type>
            <appattach>
              <totallen>2048000</totallen>
              <fileext>pptx</fileext>
            </appattach>
            <md5>ABCDEF123456</md5>
          </appmsg>
        </msg>
        """
        meta = parse_appmsg_file_xml(xml)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["app_type"], 6)
        self.assertEqual(meta["title"], "季度汇报.pptx")
        self.assertEqual(meta["file_ext"], "pptx")
        self.assertEqual(meta["total_len"], 2048000)
        self.assertEqual(meta["md5"], "abcdef123456")

        # Reject DOCTYPE / ENTITY payloads
        unsafe = '<!DOCTYPE foo [<!ENTITY xxe "bad">]><msg><appmsg><title>&xxe;</title></appmsg></msg>'
        self.assertIsNone(parse_appmsg_file_xml(unsafe))

    def test_find_file_on_disk_hardlink_and_month_scan_and_safe_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "wechat_account"
            month_dir = base / "msg" / "file" / "2026-12"
            month_dir.mkdir(parents=True)
            f1 = month_dir / "方案.pdf"
            f1.write_bytes(b"%PDF-1.4 sample")

            # Fallback month scan finds exact file
            found = find_file_on_disk(str(base), "方案.pdf")
            self.assertEqual(found, str(f1))

            # Hardlink DB match by md5
            hdb = root / "hardlink.db"
            con = sqlite3.connect(hdb)
            con.execute("CREATE TABLE dir2id (rowid INTEGER PRIMARY KEY, username TEXT)")
            con.execute(
                "CREATE TABLE file_hardlink_info_v4 (md5 TEXT, file_name TEXT, file_size INTEGER, modify_time INTEGER, dir1 INTEGER, dir2 INTEGER)"
            )
            con.execute("INSERT INTO dir2id (rowid, username) VALUES (1, '2026-12')")
            con.execute(
                "INSERT INTO file_hardlink_info_v4 VALUES ('deadbeef', '方案.pdf', 15, 1797150000, 1, 1)"
            )
            con.commit()
            con.close()

            found2 = find_file_on_disk(str(base), "", md5="DEADBEEF", hardlink_db_path=str(hdb))
            self.assertEqual(found2, str(f1))

            # Safe copy prevents path traversal & handles name collisions
            out_dir = root / "out"
            copied1 = _safe_copy_to_out_dir(str(f1), str(out_dir), preferred_name="../evil/方案.pdf")
            self.assertEqual(Path(copied1).parent, out_dir.resolve())
            self.assertEqual(Path(copied1).name, "方案.pdf")
            copied2 = _safe_copy_to_out_dir(str(f1), str(out_dir), preferred_name="方案.pdf")
            self.assertEqual(Path(copied2).name, "方案_1.pdf")

    def test_materialize_media_source_and_r3_mode_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / "demo.txt"
            local.write_text("hello", encoding="utf-8")

            p1, c1 = materialize_media_source(str(local))
            self.assertEqual(p1, str(local))
            self.assertIsNone(c1)

            p2, c2 = materialize_media_source(local.as_uri())
            self.assertEqual(p2, str(local))
            self.assertIsNone(c2)

            b64 = base64.b64encode(b"abc123").decode("ascii")
            p3, c3 = materialize_media_source(f"base64://{b64}", default_name="sample.bin")
            try:
                self.assertTrue(os.path.isfile(p3))
                self.assertEqual(Path(p3).read_bytes(), b"abc123")
            finally:
                if c3:
                    import shutil

                    shutil.rmtree(c3, ignore_errors=True)

            conf_r3 = root / "r3.json"
            conf_r3.write_text(json.dumps({"req2bufSendMode": "r3"}), encoding="utf-8")
            self.assertTrue(should_use_gui_for_media(str(conf_r3)))

            conf_r3_media = root / "r3_media.json"
            meta_file = root / "pending_filename.json"
            conf_r3_media.write_text(
                json.dumps({"req2bufSendMode": "r3", "r3MediaSend": "true", "r3MediaMetaPath": str(meta_file)}),
                encoding="utf-8",
            )
            self.assertFalse(should_use_gui_for_media(str(conf_r3_media)))

            written = write_pending_filename_meta(str(conf_r3_media), "filehelper", str(local))
            self.assertEqual(written, str(meta_file))
            meta_obj = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(meta_obj["receiver"], "filehelper")
            self.assertEqual(meta_obj["name"], "demo.txt")
            self.assertEqual(meta_obj["ext"], "txt")
            self.assertEqual(meta_obj["size"], 5)

            conf_c2 = root / "c2.json"
            conf_c2.write_text(json.dumps({"req2bufSendMode": "C2"}), encoding="utf-8")
            self.assertFalse(should_use_gui_for_media(str(conf_c2)))

    def test_send_file_cli_dry_run_and_gui_screen_locked_error(self):
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "deck.pptx"
            sample.write_bytes(b"PK\x03\x04fake")
            hook_conf = root / "4_2_1_9_mac.json"
            hook_conf.write_text(json.dumps({"req2bufSendMode": "r3", "r3MediaSend": "true"}), encoding="utf-8")
            env = {"WECHAT_KIT_HOOK_CONF": str(hook_conf)}

            res = runner.invoke(cli, ["send-file", "filehelper", str(sample), "--dry-run"], env=env)
            self.assertEqual(res.exit_code, 0, res.output)
            payload = json.loads(res.output)
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["target_id"], "filehelper")
            self.assertEqual(payload["search_name"], "文件传输助手")
            self.assertEqual(payload["mode"], "bridge")

            with mock.patch(
                "wechat_kit.commands.send.send_wechat_media_gui",
                side_effect=GuiSendError("Mac 当前处于锁屏状态", code="screen_locked", detail={"screen_locked": True}),
            ):
                res2 = runner.invoke(cli, ["send-file", "filehelper", str(sample), "--mode", "gui"], env=env)
                self.assertNotEqual(res2.exit_code, 0)
                err_payload = json.loads(res2.output)
                self.assertFalse(err_payload["ok"])
                self.assertEqual(err_payload["code"], "screen_locked")

    def test_group_at_resolves_display_name_and_never_exposes_wxid(self):
        from wechat_kit.commands.send import _format_at_mentions_for_text
        from wechat_kit.core.contacts import parse_chatroom_group_nicknames

        # Verify ext_buffer protobuf parser extracts group_nickname (field 1 -> field 1=wxid, field 2=group_nickname)
        def pb_str(fnum, s):
            b = s.encode("utf-8")
            return bytes([(fnum << 3) | 2, len(b)]) + b

        m1 = pb_str(1, "wxid_a") + pb_str(2, "群里自定昵称")
        m2 = pb_str(1, "wxid_b")  # no group nickname
        ext_buf = bytes([0x0A, len(m1)]) + m1 + bytes([0x0A, len(m2)]) + m2
        parsed = parse_chatroom_group_nicknames(ext_buf)
        self.assertEqual(parsed, {"wxid_a": "群里自定昵称"})

        # Native WeChat priority: group_nickname > nick_name, NEVER leaking private remark
        contact_nicknames = {"wxid_member_one": "....", "wxid_member_two": "小明", "wxid_a": "原昵称"}
        group_at_names = {"wxid_a": "群里自定昵称", "wxid_member_one": "...."}

        # Case 1: passing remark "老王" or wxid still emits 对方自己的昵称 "....", NOT private remark "老王"
        clean, wxids, nmap = _format_at_mentions_for_text(
            "在的！先说结论",
            [("老王", "wxid_member_one")],
            contact_names=contact_nicknames,
            group_member_names=group_at_names,
        )
        self.assertEqual(clean, "@....\u2005在的！先说结论")
        self.assertEqual(wxids, ["wxid_member_one"])
        self.assertEqual(nmap, {"wxid_member_one": "...."})
        self.assertNotIn("wxid_", clean)
        self.assertNotIn("老王", clean)

        # Case 2: group_nickname beats nick_name; inline @wxid_xxx also rewritten cleanly
        clean2, wxids2, _ = _format_at_mentions_for_text(
            "@wxid_a 看看，@wxid_member_two 也看一下",
            [("备注A", "wxid_a")],
            contact_names=contact_nicknames,
            group_member_names=group_at_names,
        )
        self.assertEqual(clean2, "@群里自定昵称 看看，@小明 也看一下")
        self.assertEqual(wxids2, ["wxid_a", "wxid_member_two"])
        self.assertNotIn("wxid_", clean2)
        self.assertNotIn("备注A", clean2)

    def test_reply_revoke_video_voice_cli_dry_run(self):
        import struct
        import wave

        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. wx reply --dry-run
            r_reply = runner.invoke(
                cli,
                [
                    "reply",
                    "filehelper",
                    "9876543210",
                    "收到，马上处理",
                    "--refer-sender",
                    "wxid_abc",
                    "--refer-name",
                    "小明",
                    "--refer-content",
                    "请看这份文件",
                    "--dry-run",
                ],
            )
            self.assertEqual(r_reply.exit_code, 0, r_reply.output)
            p_reply = json.loads(r_reply.output)
            self.assertTrue(p_reply["dry_run"])
            self.assertEqual(p_reply["target_id"], "filehelper")
            self.assertEqual(p_reply["refer_msg_id"], "9876543210")
            self.assertEqual(p_reply["refer_display_name"], "小明")
            self.assertEqual(p_reply["text"], "收到，马上处理")

            # 2. wx revoke --dry-run + non-self rejection
            r_rev = runner.invoke(cli, ["revoke", "filehelper", "9876543210", "--dry-run"])
            self.assertEqual(r_rev.exit_code, 0, r_rev.output)
            p_rev = json.loads(r_rev.output)
            self.assertEqual(p_rev["svr_new_msg_id"], "9876543210")

            with mock.patch(
                "wechat_kit.commands.send._lookup_inbox_message",
                return_value={"message_id": "9876543210", "is_self": 0, "user_id": "wxid_other", "event_time": ""},
            ):
                r_rev_err = runner.invoke(cli, ["revoke", "filehelper", "9876543210", "--dry-run"])
                self.assertNotEqual(r_rev_err.exit_code, 0)
                r_rev_force = runner.invoke(cli, ["revoke", "filehelper", "9876543210", "--force", "--dry-run"])
                self.assertEqual(r_rev_force.exit_code, 0, r_rev_force.output)

            # 3. wx send-video --dry-run uses headless bridge
            hook_conf = root / "4_2_1_9_mac.json"
            hook_conf.write_text(json.dumps({"req2bufSendMode": "r3", "r3MediaSend": "true"}), encoding="utf-8")
            mp4 = root / "clip.mp4"
            mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            r_vid = runner.invoke(
                cli,
                ["send-video", "filehelper", str(mp4), "--dry-run"],
                env={"WECHAT_KIT_HOOK_CONF": str(hook_conf)},
            )
            self.assertEqual(r_vid.exit_code, 0, r_vid.output)
            p_vid = json.loads(r_vid.output)
            self.assertEqual(p_vid["type"], "video")
            self.assertEqual(p_vid["mode"], "bridge")

            # 4. wx send-voice --dry-run auto-converts WAV and computes duration_ms
            if shutil.which("ffmpeg"):
                wav_path = root / "sample.wav"
                with wave.open(str(wav_path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(struct.pack("<" + "h" * 16000, *([0] * 16000)))
                r_voice = runner.invoke(cli, ["send-voice", "filehelper", str(wav_path), "--dry-run"])
                self.assertEqual(r_voice.exit_code, 0, r_voice.output)
                p_voice = json.loads(r_voice.output)
                self.assertTrue(p_voice["dry_run"])
                self.assertGreaterEqual(p_voice["duration_ms"], 1000)
                self.assertGreater(p_voice["pcm_bytes"], 30000)

    @unittest.skipUnless(
        importlib.util.find_spec("pilk") is not None and shutil.which("ffmpeg") is not None,
        "requires optional pilk and ffmpeg",
    )
    def test_silk_encode_decode_roundtrip(self):
        import math
        import struct
        import pilk
        from wechat_kit.core.voice_transcribe import decode_audio_to_pcm16k, is_silk_file

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pcm_path = root / "tone.pcm"
            silk_path = root / "voice.aud"
            # 0.5s 440Hz tone at 24kHz mono s16le
            samples = [int(8000 * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(12000)]
            pcm_path.write_bytes(struct.pack("<" + "h" * len(samples), *samples))
            pilk.encode(str(pcm_path), str(silk_path), pcm_rate=24000, tencent=True)
            self.assertTrue(is_silk_file(str(silk_path)))
            decoded_16k = decode_audio_to_pcm16k(str(silk_path))
            # 0.5s @ 16kHz * 2 bytes ≈ 16000 bytes
            self.assertGreater(len(decoded_16k), 12000)


if __name__ == "__main__":
    unittest.main()
