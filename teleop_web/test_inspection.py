"""Hardware-free protocol and lifecycle checks for the inspection workspace."""
import io
import json
import socket
import struct
import sys
import time
import unittest
from unittest.mock import Mock, patch

from hand_web.adapters.brainco import BraincoAdapter
from teleop_web.inspection import Inspection, acoustic_settings, mjpeg_frames
from teleop_web.k8t import K8T, command, crc, encode, packets, telemetry


class RevoTests(unittest.TestCase):
    @patch("hand_web.adapters.brainco.BraincoHandSDK")
    def test_two_ports_and_side_specific_commands(self, sdk):
        left, right = Mock(), Mock()
        sdk.side_effect = [left, right]
        for name, item in (("left", left), ("right", right)):
            item.status.return_value = {"connected": True, "hands": {name: {"online": True, "positions": [.2]*6}}}
        pair = BraincoAdapter()
        self.assertTrue(pair.connect("h2_pair", {})["ok"])
        for i, call in enumerate(sdk.call_args_list):
            self.assertTrue(call.kwargs["port"].endswith(f"if0{i}-port0"))
            self.assertEqual(call.kwargs["slave_id"], 126+i)
            self.assertTrue(call.kwargs["strict_port"])
        self.assertEqual(len(pair.status()["hands"]), 2)
        pair.command("right", [.3]*6, 700)
        left.command.assert_not_called()
        right.command.assert_called_once_with("right", [.3]*6, 700)
        left.stop.side_effect = RuntimeError("left failure")
        with self.assertRaises(RuntimeError):
            pair.stop()
        right.stop.assert_called_once()
        pair.disconnect()
        left.disconnect.assert_called_once()
        right.disconnect.assert_called_once()

    @patch("hand_web.adapters.brainco.BraincoHandSDK")
    def test_partial_connection(self, sdk):
        left, right = Mock(), Mock()
        sdk.side_effect = [left, right]
        left.connect.side_effect = OSError("offline")
        right.status.return_value = {"connected": True, "hands": {"right": {"online": True, "positions": [.2]*6}}}
        pair = BraincoAdapter()
        pair.connect("h2_pair", {})
        self.assertFalse(pair.status()["hands"]["left"]["online"])
        self.assertTrue(pair.status()["hands"]["right"]["online"])
        with self.assertRaises(RuntimeError):
            pair.command("left", [.1]*6, 500)
        right.command.assert_not_called()
        pair.disconnect()


    @patch("hand_web.adapters.brainco.BraincoHandSDK")
    def test_reconnect_only_missing_hand(self, sdk):
        from pathlib import Path
        from hand_web.core.service import HandControlService

        service = HandControlService(Path(__file__).parents[1] / "hand_web/config.json")
        first, right, replacement = Mock(), Mock(), Mock()
        sdk.side_effect = [first, right, replacement]
        for name, item in (("left", first), ("right", right), ("left", replacement)):
            item.status.return_value = {"connected": True, "hands": {name: {"online": True, "positions": [.2]*6}}}
        args = {"device_id": "brainco_revo2", "transport": "h2_pair"}
        service.connect(args)
        self.assertFalse(service.status()["partial"])
        first.status.return_value = {"connected": False, "error": "timeout"}
        self.assertTrue(service.status()["partial"])
        self.assertEqual(sdk.call_count, 2)
        self.assertTrue(service.connect(args)["reused"])
        self.assertFalse(service.status()["partial"])
        self.assertFalse(service.status()["error"])
        first.disconnect.assert_called_once()
        right.disconnect.assert_not_called()
        self.assertEqual(sdk.call_count, 3)
        self.assertEqual(sdk.call_args.kwargs["side"], "left")
        for hand in (first, right, replacement):
            hand.command.assert_not_called()
        service.disconnect()


class HubTests(unittest.TestCase):
    def test_port_status_with_and_without_child(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from teleop_web.inspection import usb_hubs
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub = root / "3-4"
            port = hub / "3-4:1.0" / "3-4-port2"
            port.mkdir(parents=True)
            (hub / "bDeviceClass").write_text("09")
            (port / "state").write_text("not attached")
            self.assertEqual(usb_hubs(root)[0]["ports"][0]["state"], "not attached")
            child = root / "3-4.2"
            child.mkdir()
            (child / "product").write_text("Test device")
            self.assertEqual(usb_hubs(root)[0]["ports"][0]["product"], "Test device")


class PointCloudTests(unittest.TestCase):
    def test_cloud_endian_padding_and_zero(self):
        import base64
        from teleop_web.lidar_preview import point_frame
        for endian in ('<','>'):
            raw = struct.pack(endian+'4f10x',1.25,-2,3,24) + bytes(26+8)
            m = dict(point_step=26,row_step=60,width=2,height=1,is_bigendian=endian=='>',
                     fields=[dict(name=v,offset=i*4,datatype=7,count=1) for i,v in enumerate(['x','y','z','intensity'])],
                     header=dict(frame_id='lidar_link',seq=90,stamp=dict(secs=12,nsecs=0)),
                     data=base64.b64encode(raw).decode('ascii'))
            cloud = point_frame(m)
            self.assertEqual(cloud['valid'],1)
            self.assertEqual(cloud['points_cm'],[[125,-200,300,24]])
            with self.assertRaises(ValueError):
                point_frame(dict(m,data=''))

    def test_stale_readings_hidden(self):
        from teleop_web.lidar_preview import LidarPreview
        p=LidarPreview()
        p.frame = dict(seq=1)
        p.imu = dict(angular_velocity=[1,2,3])
        p.last_cloud = p.last_imu = 100.
        self.assertTrue(p._snapshot(100.3)['live'])
        self.assertNotIn('seq',p._snapshot(103.))
        self.assertFalse(p._snapshot(103.)['imu'])


class ProtocolTests(unittest.TestCase):
    def test_aim_routes_to_reporting_controller_and_checks_actual_pose(self):
        for src, prefix in ((3, 0), (4, 0x020000)):
            with self.subTest(system=src):
                g = K8T("127.0.0.1")
                g.sock = Mock()
                g._receive(src, prefix | 1, bytes([0, 6, 29, 0, 0, 0, 0]))
                g.execute({"action": "aim", "pitch": -2, "yaw": 2})
                packet = g.sock.send.call_args.args[0]
                self.assertEqual(packet[2], src)
                self.assertEqual(packet[7:10], bytes.fromhex("12 00 00"))
                g._receive(7 - src, 0x010012, bytes(2))
                self.assertTrue(g.snapshot()["pending"])
                g._receive(src, 0x010012, bytes(2))
                self.assertEqual(g.snapshot()["aim"]["status"], "accepted")
                pose = struct.pack("<3h14x", 198, 0, -195)
                for sample in (pose, pose, bytes(20), pose, pose):
                    g._receive(src, prefix | 2, sample)
                    self.assertEqual(g.snapshot()["aim"]["status"], "accepted")
                g._receive(src, prefix | 2, pose)
                self.assertEqual(g.snapshot()["aim"]["status"], "reached")
                g.close()
                self.assertNotIn("aim", g.snapshot())

    def test_aim_timeout_and_rejection_do_not_resend(self):
        g = K8T("127.0.0.1")
        g.sock = Mock()
        g._receive(4, 0x020001, bytes([0, 6, 29, 0, 0, 0, 0]))
        payload = {"action": "aim", "pitch": 0, "yaw": 2}
        g.execute(payload)
        g._receive(4, 0x010012, b"\x01\x00")
        self.assertEqual(g.snapshot()["aim"]["status"], "rejected")
        g.execute(payload)
        g._receive(4, 0x010012, bytes(2))
        g.aim["started"] -= 9
        self.assertEqual(g.snapshot()["aim"]["status"], "timeout")
        self.assertEqual(g.sock.send.call_count, 2)
        g.close()

    def test_real_v3_report_prefix_and_ir_guard(self):
        g = K8T('127.0.0.1')
        g.sock = Mock()
        raw = bytes.fromhex('fd 07 01 01 5f 04 01 01 00 02 00 06 1d 00 00 00 00 1e 7f')
        for item in packets(raw):
            g._receive(*item)
        g._receive(4, 0x010100, bytes([0,0,0,14])+bytes(19))
        g._receive(4, 0x020004, bytes.fromhex('6201efff7e00') + bytes(28))
        self.assertTrue(g.snapshot()['ready'])
        self.assertEqual(g.snapshot()['temperature']['minimum'], -1.7)
        g._receive(4, 0x020001, bytes([0,6,4,0,0,0,0]))
        self.assertNotIn('temperature', g.snapshot())
        with self.assertRaisesRegex(ValueError, "自检"):
            g.execute({"action":"point", "x":960, "y":540})
        g.sock.send.assert_not_called()
        g.close()

    def test_clock_only_by_explicit_cli(self):
        g = K8T("127.0.0.1")
        g.sock = Mock()
        with self.assertRaises(ValueError):
            g.synchronize_clock(480)
        g._receive(4, 0x020001, bytes([0, 6, 29, 0, 0, 0, 0]))
        with self.assertRaises(ValueError):
            g.execute({"action":"sync"})
        with patch("teleop_web.k8t.time.time_ns", return_value=12345000000):
            g.synchronize_clock(480)
        sent = g.sock.send.call_args.args[0]
        self.assertEqual(sent[7:10], bytes.fromhex("0e0300"))
        self.assertEqual(struct.unpack("<Qii", sent[10:-2]), (12345, 480, 0))
        g._receive(4, 0x1030e, bytes(2))
        self.assertFalse(g.snapshot()["pending"])
        g.close()

    def test_crc_and_corrupted_datagram(self):
        self.assertEqual(crc(b"123456789"), 0x6f91)
        good = encode(1, 0x010317, bytes([0,0,1,2,3]), 5, source=4)
        self.assertEqual(list(packets(good[:-1])), [])
        self.assertEqual(list(packets(good[:-2]+b"XX"+good)), [(4,0x010317,bytes([0,0,1,2,3]))])
        self.assertEqual(list(packets(encode(3,4,b"x",1))), [])

    def test_payloads(self):
        self.assertEqual(command(dict(action="aim", pitch=-1.5,yaw=10)), (3,18,bytes.fromhex("01 96 00 01 e8 03 00")))
        self.assertEqual(command(dict(action="point",x=960,y=540))[2],bytes.fromhex("c0 03 1c 02 00"))
        self.assertEqual(command(dict(action="area",x=960,y=540,width=100,height=80))[2],
                         struct.pack("<4HB",100,80,960,540,0))
        self.assertEqual(command(dict(action="measure",enable=True))[2],bytes(2))
        self.assertEqual(command(dict(action="mode",mode="split"))[2],bytes([7,0]))

    def test_reject_bounds(self):
        for payload in [dict(action="aim",pitch=-91,yaw=0),dict(action="aim",pitch=0,yaw=121),
                        dict(action="point",x=300,y=90),dict(action="point",x=True,y=90),
                        dict(action="area",x=321,y=100,width=30,height=50),
                        dict(action="gain",gain=1.5),dict(action="measure",enable="false")]:
            with self.assertRaises(ValueError):
                command(payload)

    def test_signed_temperature(self):
        p=struct.pack("<5h8H8x",400,-35,220,260,213,512,513,410,400,740,530,666,222)
        t=telemetry(4,4,p)["temperature"]
        self.assertEqual((t["maximum"],t["minimum"],t["point"],t["mean"]),(40,-3.5,26,21.3))
        self.assertEqual(t["xy"],(666,222))
        self.assertEqual(telemetry(4,4,p[:-1]),{})
        self.assertEqual(telemetry(3,2,struct.pack("<3h14x", -123, 0, 550))["yaw"], -1.23)

    def test_failed_ir_self_test_hides_temperature(self):
        g = K8T("127.0.0.1")
        g.sock = Mock()
        g._receive(3, 1, bytes([0, 6, 4, 0, 0, 0, 0]))
        g._receive(4, 0x010100, bytes([0, 0, 0, 4]) + bytes(19))
        g._receive(4, 4, bytes(34))
        self.assertTrue(g.snapshot()["ready"])
        self.assertFalse(g.snapshot()["infrared_ok"])
        self.assertNotIn("temperature", g.snapshot())
        with self.assertRaisesRegex(ValueError, "自检"):
            g.execute({"action":"point", "x":960, "y":540})
        g.sock.send.assert_not_called()
        g.close()

    def test_udp_real_loopback(self):
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as peer:
            peer.bind(("127.0.0.1",0))
            peer.settimeout(2)
            g=K8T(*peer.getsockname())
            try:
                g.start()
                probe,addr=peer.recvfrom(512)
                self.assertEqual(probe[7:10],bytes.fromhex("17 03 00"))
                peer.recvfrom(512)
                point=dict(action="point",x=900,y=450)
                with self.assertRaises(ValueError):g.execute(point)
                def report(src,msg,p):
                    peer.sendto(encode(1,msg,p,9,source=src),addr)
                def wait_for(test):
                    for _ in range(80):
                        if test(g.snapshot()):return
                        time.sleep(.01)
                    self.fail(str(g.snapshot()))
                report(3,1,bytes([0,6,5,0,0,0,0]))
                wait_for(lambda s:s["ready"])
                with self.assertRaises(ValueError):g.execute(point)
                report(4,0x010100,bytes([0,0,0,4])+bytes(19))
                wait_for(lambda s:s.get("radiometric"))
                g.execute(point)
                self.assertEqual(peer.recvfrom(512)[0][7:10],bytes.fromhex("0f 01 00"))
                with self.assertRaises(ValueError):g.execute(point)
                report(4,0x01010f,bytes(2))
                wait_for(lambda s:not s["pending"])
                g.updated["model"]-=3
                self.assertFalse(g.snapshot()["ready"])
                with self.assertRaises(ValueError):g.execute(point)
            finally:
                g.close()

    def test_stream(self):
        jpeg=b"\xff\xd8xxx\xff\xd9"
        stream=io.BytesIO(b"junk"+jpeg+jpeg+b"\xff")
        self.assertEqual(len(list(mjpeg_frames(stream))),2)


class AcousticTests(unittest.TestCase):
    def test_acm_permissions_and_sdk_scan(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from teleop_web.des_worker import check_acm_access
        with TemporaryDirectory() as tmp, patch("teleop_web.des_worker.os.access") as access:
            root = Path(tmp)
            tty = root / "ttyACM2"
            (tty / "device").mkdir(parents=True)
            (tty / "product").write_text("Other USB hardware")
            check_acm_access(0, root)
            access.assert_not_called()
            (tty / "product").write_text("Acoustic imager\n")
            access.return_value = False
            with self.assertRaisesRegex(RuntimeError, r"无权读写 [/\\]dev[/\\]ttyACM2"):
                check_acm_access(1, root)
            access.return_value = True
            with self.assertRaisesRegex(RuntimeError, "SDK 枚举为 0"):
                check_acm_access(0, root)
            check_acm_access(1, root)

    def test_ranges(self):
        self.assertEqual(acoustic_settings({})["mains"],50)
        for p in [{"high":19},{"low":float("nan")},{"mains":40},{"range":20},{"high":101}]:
            with self.assertRaises(ValueError):acoustic_settings(p)

    def test_idle_cleanup(self):
        service=Inspection(idle=.1)
        from subprocess import Popen

        def fake_worker(cmd, **kwargs):
            return Popen([sys.executable, "-c", "import time;print('{}',flush=True);time.sleep(4)"], **kwargs)

        with patch("teleop_web.inspection.sdk_environment", return_value=None), \
             patch("teleop_web.inspection.subprocess.Popen", side_effect=fake_worker):
            try:
                service.request("acoustic",{"action":"start"})
                time.sleep(.9)
                self.assertFalse(service.request("acoustic")["running"])
            finally:service.close()

    def test_synthetic_display(self):
        try:
            from teleop_web.des_worker import Display, F, I, COLS, ROWS, read_frame
        except ImportError:
            self.skipTest("Requires the teleop runtime")
        d=Display()
        d.acousticImageSplLen=COLS*ROWS
        d.acousticImageSpl=(F*(COLS*ROWS))()
        d.acousticImageSpl[COLS*8+11]=42.5
        d.dischargeTypeNum=1
        d.dischargeType=(I*1)(1)
        d.prpdLen=3
        d.prpdX=(F*3)(0,90,180)
        d.prpdY=(F*3)(0,.25,-.3)
        frame=read_frame(d)
        self.assertEqual(frame["source"],[11,8])
        self.assertEqual(frame["peak"],42.5)
        self.assertEqual(frame["discharges"][0]["type"],1)
        self.assertEqual(len(frame["prpd"]),3)
        self.assertTrue(frame["jpeg"].startswith("/9j/"))
        json.dumps(frame,allow_nan=False)
        d.moduleErrCode=1
        with self.assertRaises(RuntimeError):read_frame(d)
