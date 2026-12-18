"""Loopback tests for the Teleimager environment. No real device is opened."""
import asyncio
import unittest
from unittest.mock import patch

try:
    import cv2
    import numpy as np
    import zmq.asyncio
    from aiohttp.test_utils import TestClient, TestServer
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
except ImportError as exc:
    raise unittest.SkipTest("Run with the Teleimager interpreter") from exc

from teleop_web import scene_relay as relay


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_latest_frame_at_source_size_and_cleanup(self):
        with zmq.asyncio.Context.instance().socket(zmq.PUB) as pub:
            port = pub.bind_to_random_port("tcp://127.0.0.1")
            track = relay.CameraTrack(port)
            try:
                dark, light = [cv2.imencode(".jpg", np.full((1080, 1920, 3), x, np.uint8))[1].tobytes()
                               for x in (0, 200)]
                # Warm the subscription before testing a consumer that stalls.
                for _ in range(20):
                    await pub.send(dark)
                    await asyncio.sleep(.04)
                    if track.available.is_set():
                        break
                first = await track.recv()
                for _ in range(4):
                    await pub.send(dark)
                await pub.send(light)
                # Wait for actual delivery without consuming the track. A slow
                # sender must skip every dark frame queued during this pause.
                for _ in range(40):
                    if track.latest and track.latest[1] == light:
                        break
                    await asyncio.sleep(.01)
                latest = await track.recv()
                self.assertEqual((latest.width, latest.height), (1920, 1080))
                self.assertGreater(latest.pts, first.pts)
                self.assertGreater(latest.to_ndarray(format="gray").mean(), 150)
            finally:
                track.stop()
            self.assertTrue(track.sub.closed)

    @patch.object(relay.codecs, "H264Encoder", relay.PreviewEncoder)
    async def test_h264_offer_reads_configured_jpeg_only(self):
        with zmq.asyncio.Context.instance().socket(zmq.PUB) as pub:
            port = pub.bind_to_random_port("tcp://127.0.0.1")
            cfg = {"head_camera": dict(type="opencv", enable_zmq=True, zmq_port=port)}
            frame = cv2.imencode(".jpg", np.zeros((1080, 1920, 3), np.uint8))[1].tobytes()

            async def publish():
                while True:
                    await pub.send(frame)
                    await asyncio.sleep(1/30)

            pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            task = asyncio.create_task(publish())
            try:
                video = pc.addTransceiver("video", direction="recvonly")
                await pc.setLocalDescription(await pc.createOffer())
                body = dict(type="offer", sdp=pc.localDescription.sdp, codec="h264", port=1)
                async with TestClient(TestServer(relay.make_app())) as client:
                    with patch.object(relay, "_config", return_value=cfg):
                        self.assertEqual((await client.post("/offer/unknown", json=body)).status, 503)
                        r = await client.post("/offer/head_camera", json=body)
                        self.assertEqual(r.status, 200)
                        answer = await r.json()
                    self.assertNotIn(" typ srflx", answer["sdp"])
                    self.assertIn("rtx/90000", answer["sdp"].lower())
                    await pc.setRemoteDescription(RTCSessionDescription(**answer))
                    f = await asyncio.wait_for(video.receiver.track.recv(), 6)
                    self.assertEqual((f.width, f.height), (1920, 1080))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await pc.close()
