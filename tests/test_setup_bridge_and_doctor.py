"""Unit tests for `wx setup-bridge`, `wx doctor`, and universal runtime path resolution."""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from click.testing import CliRunner

from wechat_kit.commands import doctor as doctor_cmd
from wechat_kit.commands import setup_bridge as setup_bridge_cmd
from wechat_kit.core import config as wk_config
from wechat_kit.main import cli


class TestSetupBridgeAndDoctor(unittest.TestCase):
    def test_parse_sha256sums_and_version_table_name(self) -> None:
        digest = "a" * 64
        sums = f"{digest}  wechat-kit-bridge-macos-arm64.tar.gz\n"
        self.assertEqual(
            setup_bridge_cmd.parse_sha256sums(sums, "wechat-kit-bridge-macos-arm64.tar.gz"),
            digest,
        )
        self.assertIsNone(setup_bridge_cmd.parse_sha256sums(sums, "other.tar.gz"))
        self.assertEqual(setup_bridge_cmd.version_to_table_filename("4.2.1.12"), "4_2_1_12_mac.json")
        self.assertEqual(setup_bridge_cmd.version_to_table_filename("4.2.1.9"), "4_2_1_9_mac.json")

    def test_setup_bridge_from_local_archive_installs_and_enables_r3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "wechat-kit-bridge"
            (pkg / "versions").mkdir(parents=True)
            (pkg / "LICENSES").mkdir(parents=True)
            (pkg / "onebot").write_text("#!/bin/sh\necho onebot\n", encoding="utf-8")
            (pkg / "script.js").write_text("// hook\n", encoding="utf-8")
            (pkg / "LICENSE").write_text("GPL-3.0\n", encoding="utf-8")
            (pkg / "NOTICE").write_text("NOTICE\n", encoding="utf-8")
            (pkg / "LICENSES" / "MIT.txt").write_text("MIT\n", encoding="utf-8")
            (pkg / "versions" / "4_2_1_12_mac.json").write_text(
                json.dumps({"enableSend": "false", "req2bufSendMode": "off", "hookVerified": "true"}),
                encoding="utf-8",
            )

            tar_path = root / "wechat-kit-bridge-macos-arm64.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tf:
                tf.add(pkg, arcname="wechat-kit-bridge")

            install_dir = root / "installed-bridge"
            runner = CliRunner()
            res = runner.invoke(
                cli,
                [
                    "setup-bridge",
                    "--archive",
                    str(tar_path),
                    "--install-dir",
                    str(install_dir),
                    "--wechat-version",
                    "4.2.1.12",
                    "--json",
                ],
            )
            self.assertEqual(res.exit_code, 0, res.output)
            payload = json.loads(res.output)
            self.assertTrue(payload["ok"])
            self.assertTrue((install_dir / "onebot").is_file())
            self.assertTrue(os.access(install_dir / "onebot", os.X_OK))
            self.assertTrue((install_dir / "script.js").is_file())
            self.assertTrue((install_dir / "LICENSE").is_file())
            self.assertTrue((install_dir / "LICENSES" / "MIT.txt").is_file())
            conf = json.loads((install_dir / "4_2_1_12_mac.json").read_text(encoding="utf-8"))
            self.assertEqual(conf["enableSend"], "true")
            self.assertEqual(conf["req2bufSendMode"], "r3")

    def test_resolve_release_assets_and_checksum_verification(self) -> None:
        class _FakeResp:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        release_json = json.dumps(
            {
                "tag_name": "v0.2.0-bridge",
                "assets": [
                    {
                        "name": "wechat-kit-bridge-macos-arm64.tar.gz",
                        "browser_download_url": "https://example.invalid/bridge.tar.gz",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
                    },
                ],
            }
        ).encode("utf-8")

        assets = setup_bridge_cmd.resolve_release_assets(
            repo="Alllynnn/wechat-kit",
            tag="v0.2.0-bridge",
            http_opener=lambda req, timeout=20: _FakeResp(release_json),
        )
        self.assertEqual(assets["tag"], "v0.2.0-bridge")
        self.assertEqual(assets["archive_url"], "https://example.invalid/bridge.tar.gz")
        self.assertEqual(assets["checksum_url"], "https://example.invalid/SHA256SUMS.txt")

    def test_doctor_command_json_reports_bridge_source_ready(self) -> None:
        runner = CliRunner()
        with mock.patch.object(doctor_cmd, "_check_bridge_http", return_value=False):
            res = runner.invoke(cli, ["doctor", "--json"])
        self.assertEqual(res.exit_code, 0, res.output)
        data = json.loads(res.output)
        self.assertTrue(data["ok"])
        by_name = {c["name"]: c for c in data["checks"]}
        self.assertIn("Python runtime", by_name)
        self.assertTrue(by_name["Integrated Go+Frida Bridge source"]["ok"])

    def test_config_default_runtime_prefers_universal_dir_when_legacy_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(wk_config, "USER_HOME", td), mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WECHAT_KIT_RUNTIME_DIR", None)
                os.environ.pop("WECHAT_KIT_HOOK_CONF", None)
                settings = wk_config.load_bridge_settings(config_path=os.path.join(td, "missing.json"))
                self.assertEqual(settings["runtime_dir"], os.path.join(td, ".wechat-kit", "runtime"))
                self.assertEqual(
                    settings["wechat_conf"],
                    os.path.join(td, ".wechat-kit", "runtime", "bridge", "4_2_1_9_mac.json"),
                )


if __name__ == "__main__":
    unittest.main()
