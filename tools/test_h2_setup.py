"""Deployment checks. Wi-Fi commands are mocked; no USB camera is opened."""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import check_h2_webrtc as rtc
from scripts import h2_wifi as wifi


class WebRTCSetupTests(unittest.TestCase):
    def test_server_extra_matches_compatibility_check(self):
        config = Path(__file__).resolve().parents[1] / "teleop/teleimager/pyproject.toml"
        server = config.read_text(encoding="utf-8").split("server = [", 1)[1].split("]", 1)[0]
        for package, wanted in rtc.TESTED.items():
            self.assertIn(f"{package}=={wanted}; python_version >= '3.10'", server)

    def test_reject_incompatible_chrome_stack_before_handshake(self):
        versions = dict(rtc.TESTED, cryptography="51.0.1", pyOpenSSL="26.5.1")
        with patch.object(rtc, "version", side_effect=versions.__getitem__):
            with self.assertRaisesRegex(RuntimeError, "cryptography=51.0.1.*pyOpenSSL=26.5.1"):
                rtc.check_stack()

    @unittest.skipUnless(importlib.util.find_spec("aiortc"), "needs Teleimager server environment")
    def test_decode_synthetic_frame(self):
        import asyncio
        asyncio.run(rtc.probe())


class WifiSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / wifi.CONF.name
        self.rows = "eth0:ethernet\nwlan7:wifi\np2p-dev-wlan7:wifi-p2p\nwlan8:wifi"
        self.value = "default"
        self.commands = []
        self.use_iw = True
        for p in (
            patch.object(wifi, "CONF", self.path),
            patch.object(wifi.subprocess, "call", return_value=0),
            patch.object(wifi.shutil, "which", side_effect=lambda name: name != "iw" or self.use_iw),
            patch.object(wifi, "run", side_effect=self.command),
        ):
            p.start()
            self.addCleanup(p.stop)

    def command(self, *args):
        cmd = " ".join(args)
        self.commands.append(cmd)
        if cmd.endswith("device status"):
            return self.rows
        if cmd == "NetworkManager --print-config":
            return self.path.read_text()
        if cmd == "nmcli general reload conf":
            return ""
        if "GENERAL.CON-UUID" in cmd:
            return {"wlan7": "uuid7", "wlan8": "--"}[args[-1]]
        if cmd == "nmcli -g 802-11-wireless.powersave connection show uuid uuid7":
            return self.value
        if cmd == "nmcli connection modify uuid uuid7 802-11-wireless.powersave 2":
            self.value = "disable"
            return ""
        if cmd in ("iw dev wlan7 set power_save off", "iwconfig wlan7 power off"):
            return ""
        if cmd == "iw dev wlan7 get power_save":
            return "Power save: off"
        if cmd == "iwconfig wlan7":
            return "Power Management:off"
        self.fail(f"unexpected command: {cmd}")

    def test_active_profile_only_and_idempotent_reinstall(self):
        wifi.configure()
        wifi.configure()
        self.assertEqual(self.path.read_text(), "[connection]\nwifi.powersave=2\n")
        self.assertEqual(sum("connection modify" in c for c in self.commands), 1)
        self.assertIn("iw dev wlan7 set power_save off", self.commands)

    def test_iwconfig_fallback_and_read_only_check(self):
        self.use_iw = False
        wifi.configure()
        self.assertIn("iwconfig wlan7 power off", self.commands)
        self.commands.clear()
        wifi.configure(check=True)
        self.assertFalse(any("modify" in c or "reload" in c or "power off" in c
                             for c in self.commands))
        self.value = "enable"
        with self.assertRaisesRegex(RuntimeError, "profile"):
            wifi.configure(check=True)

    def test_wired_only_skips_changes(self):
        self.rows = "enp1s0:ethernet\nlo:loopback"
        wifi.configure()
        self.assertFalse(self.path.exists())

    def test_preserve_existing_file(self):
        self.path.write_text("[connection]\nwifi.powersave=3\n")
        with self.assertRaisesRegex(RuntimeError, "conflicting"):
            wifi.configure()
        self.assertIn("powersave=3", self.path.read_text())
