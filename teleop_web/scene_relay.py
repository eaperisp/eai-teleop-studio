"""H2 LAN preview relay. Run with the Teleimager interpreter, not the robot SDK."""
from __future__ import annotations

import asyncio
import fractions
import logging
import time

import av
import zmq
import zmq.asyncio
from aiohttp import web
from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCRtpSender, RTCSessionDescription, codecs
from aiortc.mediastreams import MediaStreamError

from .scene import LOOPBACK, RELAY_PORT, SceneUnavailable, _config, sources

LOG = logging.getLogger(__name__)


class PreviewEncoder(codecs.H264Encoder):
    """Bound x264 concurrency and keyframe bursts when several cameras are visible."""

    def _encode_frame(self, frame, force_keyframe):
        rate = self.target_bitrate
        if (not self.codec or self.codec.width != frame.width or self.codec.height != frame.height
                or abs(rate - self.codec.bit_rate) > self.codec.bit_rate * .1):
            encoder = av.CodecContext.create("libx264", "w")
            encoder.width, encoder.height = frame.width, frame.height
            encoder.pix_fmt = "yuv420p"
            encoder.bit_rate = rate
            encoder.thread_count = 2
            encoder.framerate = fractions.Fraction(30, 1)
            encoder.time_base = frame.time_base
            encoder.profile = "Baseline"
            encoder.options = {
                "preset": "veryfast", "tune": "zerolatency",
                "maxrate": str(rate), "bufsize": str(rate // 3),
                "g": "60",
            }
            self.codec = encoder
            force_keyframe = True
        # Keep aiortc's packetization, RTCP bitrate feedback and keyframe handling.
        yield from super()._encode_frame(frame, force_keyframe)


class CameraTrack(MediaStreamTrack):
    """Each viewer has one latest-only JPEG subscription. No camera device is opened."""
    kind = "video"

    def __init__(self, port):
        super().__init__()
        self.decoder = av.CodecContext.create("mjpeg", "r")
        self.decoder.thread_count = 1
        self.sub = zmq.asyncio.Context.instance().socket(zmq.SUB)
        self.sub.linger = 0
        self.sub.setsockopt(zmq.RCVTIMEO, 3000)
        self.sub.setsockopt(zmq.CONFLATE, 1)
        self.sub.setsockopt(zmq.SUBSCRIBE, b"")
        self.sub.connect(f"tcp://{LOOPBACK}:{port}")
        self.started = time.monotonic_ns()
        self.latest = None
        self.available = asyncio.Event()
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        # Keep draining the socket even if the encoder is blocked. In particular,
        # pending libzmq notifications must not leave a previously readable frame
        # at the front when a stalled viewer resumes.
        try:
            while self.readyState == "live":
                data = await self.sub.recv()
                self.latest = (time.monotonic_ns(), data)
                self.available.set()
        except zmq.ZMQError:
            self.stop()

    def decode(self, data):
        frame, = self.decoder.decode(av.Packet(data))
        return frame.reformat(format="yuv420p")

    async def recv(self):
        try:
            while True:
                await self.available.wait()
                if self.readyState != "live":
                    raise MediaStreamError
                self.available.clear()
                stamp, data = self.latest
                if time.monotonic_ns() - stamp < 200_000_000:
                    break
            frame = await asyncio.to_thread(self.decode, data)
        except (ValueError, av.error.FFmpegError) as exc:
            self.stop()
            raise MediaStreamError from exc
        frame.pts = (stamp - self.started) * 90000 // 1_000_000_000
        frame.time_base = fractions.Fraction(1, 90000)
        return frame

    def stop(self):
        if self.readyState == "ended":
            return
        self.reader.cancel()
        self.latest = None
        self.available.set()
        if not self.sub.closed:
            self.sub.close()
        super().stop()


def camera_port(name):
    # Resolve identifiers again here. Neither the HTTP body nor a browser chooses a port.
    for item in sources(_config(), {}):
        if item["name"] == name and item["zmq_port"]:
            return item["zmq_port"]
    raise SceneUnavailable("No local JPEG source")


class Relay:
    def __init__(self):
        self.peers = {}

    async def close(self, app):
        for track in tuple(self.peers.values()):
            track.stop()
        await asyncio.gather(*(pc.close() for pc in tuple(self.peers)))

    async def offer(self, request):
        payload = await request.json()
        if not isinstance(payload, dict) or payload.get("type") != "offer" or not isinstance(payload.get("sdp"), str):
            raise web.HTTPBadRequest()
        codec = payload.get("codec", "h264")
        if codec not in ("h264", "vp8"):
            raise web.HTTPBadRequest()
        try:
            port = await asyncio.to_thread(camera_port, request.match_info["name"])
        except SceneUnavailable:
            raise web.HTTPServiceUnavailable() from None
        if len(self.peers) >= 12:
            raise web.HTTPServiceUnavailable()

        track = CameraTrack(port)
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.peers[pc] = track
        loop = asyncio.get_running_loop()
        deadline = loop.call_later(18, lambda: asyncio.create_task(pc.close()))

        @pc.on("connectionstatechange")
        async def state_changed():
            if pc.connectionState == "failed":
                await pc.close()
            if pc.connectionState in ("connected", "closed"):
                deadline.cancel()
            if pc.connectionState == "closed":
                track.stop()
                self.peers.pop(pc, None)

        try:
            sender = pc.addTransceiver(track, direction="sendonly")
            capabilities = RTCRtpSender.getCapabilities("video")
            # Keep RTX alongside the selected codec so receivers can repair a lost
            # fragment without waiting for a complete new keyframe.
            sender.setCodecPreferences([c for c in capabilities.codecs
                                        if c.mimeType.lower() in ("video/" + codec, "video/rtx")])
            await pc.setRemoteDescription(RTCSessionDescription(sdp=payload["sdp"], type="offer"))
            await pc.setLocalDescription(await pc.createAnswer())
            return web.json_response({"type": "answer", "sdp": pc.localDescription.sdp},
                                     headers={"Cache-Control": "no-store"})
        except asyncio.CancelledError:
            await pc.close()
            raise
        except Exception as exc:
            await pc.close()
            LOG.warning("Preview connection failed for %s (%s)", request.match_info["name"], type(exc).__name__)
            raise web.HTTPBadRequest() from None


def make_app():
    app = web.Application(client_max_size=131072)
    relay = Relay()
    app.router.add_post("/offer/{name}", relay.offer)
    app.on_shutdown.append(relay.close)
    return app


if __name__ == "__main__":
    # aiortc's encoder factory has no per-peer options. This process is dedicated
    # to previews, so this does not affect the camera or the recording services.
    codecs.H264Encoder = PreviewEncoder
    web.run_app(make_app(), host=LOOPBACK, port=RELAY_PORT, access_log=None, shutdown_timeout=3)
