# Copyright 2025 YuShu TECHNOLOGY CO.,LTD ("Unitree Robotics")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import logging_mp
logger_mp = logging_mp.getLogger(__name__)
logger_mp.setLevel(logging_mp.INFO)
import os
import argparse
from dataclasses import dataclass, field
from .modes import ModeStore, mode_settings, verify_frame
import re
from .configuration import config_port, load_config, resolve_config, validate_config
import glob
import cv2
import numpy as np
# uvc will be imported when needed
import yaml
import time
import threading
import signal
import functools
import subprocess
import platform
from .image_client import LatestQueue, TripleRingBuffer, ZMQ_PublisherManager, ZMQ_Responser
# webrtc dependencies
import asyncio
import json
import errno
import traceback
from aiohttp import web
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, MediaStreamTrack
from aiortc.rtcrtpsender import RTCRtpSender
from aiortc.contrib.media import MediaRelay
from aiortc.codecs import h264, vpx
import av
import ssl
from pathlib import Path
import queue
import fractions
from typing import Dict, Optional, Tuple, Any

# ========================================================
# cam_config_server.yaml path
# ========================================================
from pathlib import Path
CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "cam_config_server.yaml"
)
CONFIG_PATH = os.path.normpath(CONFIG_PATH)

# ========================================================
# certificate and key paths
# ========================================================
module_dir = Path(__file__).resolve().parent.parent.parent
default_cert = module_dir / "cert.pem"
default_key = module_dir / "key.pem"
env_cert = os.getenv("XR_TELEOP_CERT")
env_key = os.getenv("XR_TELEOP_KEY")
user_config_dir = Path.home() / ".config" / "xr_teleoperate"
user_cert = user_config_dir / "cert.pem"
user_key = user_config_dir / "key.pem"
CERT_PEM_PATH = Path(env_cert or (user_cert if user_cert.exists() else default_cert))
KEY_PEM_PATH = Path(env_key or (user_key if user_key.exists() else default_key))
CERT_PEM_PATH = CERT_PEM_PATH.resolve()
KEY_PEM_PATH = KEY_PEM_PATH.resolve()
WEBRTC_SCHEME = os.getenv("XR_TELEOP_WEBRTC_SCHEME", "https").strip().lower()
if WEBRTC_SCHEME not in {"http", "https"}:
    WEBRTC_SCHEME = "https"

# ========================================================
# libx264 for Jetson (Patch h264 Encoder)
# ========================================================
_GOP_LENGTH = 60
_DEFAULT_RATES = {codec: (codec.MIN_BITRATE, codec.DEFAULT_BITRATE, codec.MAX_BITRATE)
                  for codec in (h264, vpx)}


def _apply_webrtc_config(settings):
    """aiortc encoder limits are process-wide, shared by all WebRTC tracks."""
    global _GOP_LENGTH
    rates = settings.get("bitrate", {})
    _GOP_LENGTH = settings.get("gop_length", 60)
    for codec, defaults in _DEFAULT_RATES.items():
        low, initial, high = [rates.get(k, v) for k, v in zip(("min", "default", "max"), defaults)]
        if not low <= initial <= high:
            raise ValueError("Invalid WebRTC bitrate range including codec defaults")
        codec.MIN_BITRATE, codec.DEFAULT_BITRATE, codec.MAX_BITRATE = low, initial, high


def _browser_offer(params, user_agent):
    # aioice may not resolve Firefox's mDNS candidates on an isolated LAN.
    if "firefox" in user_agent.lower() and ".local" in params["sdp"]:
        return dict(params, sdp=re.sub(r"(?m)^a=end-of-candidates[ \t]*\r?\n", "", params["sdp"]))
    return params


def jetson_software_encode_frame(self, frame: av.VideoFrame, force_keyframe: bool):
    if self.codec and (frame.width != self.codec.width or frame.height != self.codec.height
                       or abs(self.target_bitrate - self.codec.bit_rate) > self.codec.bit_rate * 0.1):
        self.codec = None

    if self.codec is None:
        try:
            self.codec = av.CodecContext.create("libx264", "w")
            self.codec.width = frame.width
            self.codec.height = frame.height
            self.codec.bit_rate = self.target_bitrate
            self.codec.pix_fmt = "yuv420p"
            self.codec.framerate = fractions.Fraction(30, 1)
            # Retain the track's RTP clock even when changing capture FPS.
            self.codec.time_base = frame.time_base or fractions.Fraction(1, 90000)
        
            self.codec.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "threads": "1",
                "g": str(_GOP_LENGTH),
            }
            self.frame_count = 0
            force_keyframe = True
        except Exception as e:
            logger_mp.error(f"[H264 Patch] Initialization failed: {e}")
            return

    if not force_keyframe and hasattr(self, "frame_count") and self.frame_count % _GOP_LENGTH == 0:
        force_keyframe = True
    
    self.frame_count = self.frame_count + 1 if hasattr(self, "frame_count") else 1
    frame.pict_type = av.video.frame.PictureType.I if force_keyframe else av.video.frame.PictureType.NONE

    try:
        for packet in self.codec.encode(frame):
            data = bytes(packet)
            if data:
                yield from self._split_bitstream(data)
    except Exception as e:
        logger_mp.warning(f"[H264 Patch] Encode error: {e}")

h264.H264Encoder._encode_frame = jetson_software_encode_frame

# ========================================================
# Embed HTML and JS directly
# ========================================================
INDEX_HTML = """
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8"/>
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>WebRTC Stream</title>
    <style>
    html, body {
        width: 100%;
        height: 100%;
    }
    body {
        font-family: sans-serif; 
        background: #fff; 
        color: #000; 
        text-align: center; 
        margin: 0;
    }
    button { padding: 10px 20px; font-size: 16px; cursor: pointer; }
    video { width: 100%; max-width: 1280px; background: #000; margin-top: 10px; }
    body.embed { overflow: hidden; background: #000; }
    body.embed h1, body.embed > div:not(#media), body.embed button, body.embed audio { display: none !important; }
    body.embed #media { width: 100vw; height: 100vh; }
    body.embed video { display: block; width: 100%; height: 100%; max-width: none; margin: 0; object-fit: contain; }
    
    /* Title link style */
    h1 a {
        text-decoration: none;
        color: #000;
    }
    h1 a:hover {
        color: #555;
    }
    </style>
</head>
<body>
    <h1>
        <a href="https://github.com/unitreerobotics/teleimager" target="_blank">
            XR Teleoperation WebRTC Camera Stream
        </a>
    </h1>

    <div><a id="console" hidden>相机预览与设置</a></div>
    <button id="start" onclick="start()">Start</button>
    <button id="stop" style="display: none" onclick="stop()">Stop</button>
    
    <p id="status" role="status">Click Start to connect</p>
    <div id="media">
        <video id="video" autoplay playsinline muted></video>
        <audio id="audio" autoplay></audio>
    </div>
    
    <script src="client.js"></script>
</body>
</html>
"""

CLIENT_JS = """
var pc = null;
var videoTimeout = null;
function showStatus(message) {
    const status = document.getElementById('status');
    if (status) status.textContent = message;
}
const consolePort = Number('__CONSOLE_PORT__');
if (consolePort) {
    const link = document.getElementById('console');
    const destination = new URL('/', location.origin);
    destination.port = consolePort;
    link.href = destination.href;
    link.hidden = false;
}

function negotiate() {
    const connection = pc;
    connection.addTransceiver('video', { direction: 'recvonly' });
    return connection.createOffer().then((offer) => {
        return connection.setLocalDescription(offer);
    }).then(() => {
        return new Promise((resolve) => {
            if (connection.iceGatheringState === 'complete') {
                resolve();
            } else {
                const checkState = () => {
                    if (connection.iceGatheringState === 'complete') {
                        connection.removeEventListener('icegatheringstatechange', checkState);
                        resolve();
                    }
                };
                connection.addEventListener('icegatheringstatechange', checkState);
            }
        });
    }).then(() => {
        if (pc !== connection) throw new Error('Connection cancelled');
        var offer = connection.localDescription;
        return fetch('/offer', {
            body: JSON.stringify({
                sdp: offer.sdp,
                type: offer.type,
                codec: new URLSearchParams(location.search).get("codec") || undefined,
            }),
            headers: {
                'Content-Type': 'application/json'
            },
            method: 'POST'
        });
    }).then(async (response) => {
        const body = await response.text();
        let answer;
        try { answer = JSON.parse(body); } catch (_) {
            throw new Error('Video negotiation failed (HTTP ' + response.status + '): ' + body.slice(0, 200));
        }
        if (!response.ok) {
            throw new Error(answer.error || ('Video negotiation failed (HTTP ' + response.status + ')'));
        }
        if (!answer || answer.type !== 'answer' || typeof answer.sdp !== 'string') {
            throw new Error('Video server returned an invalid SDP answer');
        }
        return answer;
    }).then((answer) => {
        if (pc !== connection) throw new Error('Connection cancelled');
        return connection.setRemoteDescription(answer);
    }).catch((e) => {
        if (pc === connection) {
            stop();
            alert(e.message || String(e));
        }
    });
}

function start() {
    if (pc) {
        return;
    }
    var config = {
        sdpSemantics: 'unified-plan'
    };

    // Removed STUN server check logic completely

    pc = new RTCPeerConnection(config);
    const connection = pc;
    showStatus('Connecting to camera...');
    connection.addEventListener('connectionstatechange', () => {
        if (pc !== connection) return;
        if (connection.connectionState === 'failed') {
            stop();
            showStatus('Video connection failed (ICE/UDP). Click Start to retry.');
        } else if (connection.connectionState === 'disconnected') {
            showStatus('Video connection interrupted. Reconnecting...');
        } else if (connection.connectionState === 'connected') {
            showStatus('Connected; waiting for video frames...');
        }
    });
    const video = document.getElementById('video');
    video.onplaying = () => {
        if (pc !== connection) return;
        clearTimeout(videoTimeout);
        showStatus('Video playing');
    };
    videoTimeout = setTimeout(() => {
        if (pc !== connection || video.readyState >= 2) return;
        const state = connection.connectionState;
        stop();
        showStatus('No video after 25 seconds (state: ' + state + '). Click Start to retry.');
    }, 25000);

    pc.addEventListener('track', (evt) => {
        if (evt.track.kind == 'video') {
            document.getElementById('video').srcObject = evt.streams[0];
        } else {
            document.getElementById('audio').srcObject = evt.streams[0];
        }
    });

    document.getElementById('start').style.display = 'none';
    negotiate();
    document.getElementById('stop').style.display = 'inline-block';
}

function stop() {
    clearTimeout(videoTimeout);
    const video = document.getElementById('video');
    video.onplaying = null;
    video.srcObject = null;
    showStatus('Stopped');
    document.getElementById('stop').style.display = 'none';
    document.getElementById('start').style.display = 'inline-block';
    if (pc) {
        pc.close();
        pc = null;
    }
}

window.addEventListener('DOMContentLoaded', () => {
    const params = new URLSearchParams(window.location.search);
    const embedded = params.get('embed') === '1' || window.self !== window.top;
    if (embedded) {
        document.body.classList.add('embed');
    }
    if (params.get('autostart') === '1') {
        start();
    }
});
"""

# ========================================================
# WebRTC publish
# ========================================================
class BGRArrayVideoStreamTrack(MediaStreamTrack):
    """MediaStreamTrack exposing BGR ndarrays as av.VideoFrame (latest-frame semantics)."""
    kind = "video"

    def __init__(self):
        super().__init__()
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        self._start_time = None
        self._pts = 0

    async def recv(self) -> av.VideoFrame:
        # This will suspend execution until a frame is available
        # preventing CPU busy-waiting
        frame = await self._queue.get()
        return frame

    def push_frame(self, bgr_numpy: np.ndarray):
        if bgr_numpy is None:
            return

        # 1. Convert and calculate PTS immediately
        # MediaRelay requires consistent PTS to function correctly
        try:
            video_frame = av.VideoFrame.from_ndarray(bgr_numpy, format="bgr24")
            
            if self._start_time is None:
                self._start_time = time.monotonic()
                self._pts = 0
            else:
                # 90000 is the standard RTP clock rate for video
                # This ensures smooth playback
                self._pts = int((time.monotonic() - self._start_time) * 90000)
            
            video_frame.pts = self._pts
            video_frame.time_base = fractions.Fraction(1, 90000)
            
        except Exception as e:
            logger_mp.debug(f"Conversion failed: {e}")
            return

        # Called by this track's event loop. Never queue a callback per frame.
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(video_frame)


class GridPreviewTrack(MediaStreamTrack):
    """Scale a single viewer's unbuffered relay without touching the original feed."""
    kind = "video"

    def __init__(self, source):
        super().__init__()
        self.source = source
        self.next_frame = 0.0
        self.scaler = av.video.reformatter.VideoReformatter()

    async def recv(self):
        # Wait before pulling from the relay. It replaces frames while we wait.
        wait = self.next_frame - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        frame = await self.source.recv()
        self.next_frame = time.monotonic() + 1 / 15
        if frame.width <= 640:
            return frame
        height = max(2, round(frame.height * 320 / frame.width) * 2)
        preview = self.scaler.reformat(frame, width=640, height=height, format="yuv420p")
        preview.pts, preview.time_base = frame.pts, frame.time_base
        return preview

    def stop(self):
        self.source.stop()
        super().stop()


class WebRTC_PublisherThread(threading.Thread):
    """
    Runs aiohttp + aiortc in a separate THREAD (not Process).
    This enables shared memory and removes Pickling overhead.
    """
    def __init__(self, port: int, host: str = "0.0.0.0", codec_pref: str = None):
        super().__init__(daemon=True)
        self._host = host
        self._port = port
        self._codec_pref = codec_pref
        self._app = web.Application()
        self._runner: Optional[web.AppRunner] = None
        self._pcs = set()
        self._start_event = threading.Event()
        self._stop_event = threading.Event()
        self._frame_queue = LatestQueue()
        self._last_frame = 0.0
        self._error = None

        self._bgr_track: Optional[BGRArrayVideoStreamTrack] = None
        self._relay: Optional[MediaRelay] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # register routes
        self._app.router.add_get("/", self._index)
        self._app.router.add_get("/healthz", self._health)
        self._app.router.add_get("/client.js", self._javascript)
        self._app.router.add_post("/offer", self._offer)

        self._app.router.add_options("/", self._options)
        self._app.router.add_options("/client.js", self._options)
        self._app.router.add_options("/offer", self._options)

    async def _health(self, request):
        age = time.monotonic() - self._last_frame
        fresh = bool(self._last_frame and age < 2.0)
        return web.json_response({"ready": fresh, "age_ms": round(age * 1000) if self._last_frame else None},
                                 status=200 if fresh else 503)

    async def _index(self, request: web.Request) -> web.Response:
        return web.Response(content_type="text/html", text=INDEX_HTML)
    
    async def _javascript(self, request: web.Request) -> web.Response:
        return web.Response(content_type="application/javascript", text=CLIENT_JS.replace(
            "__CONSOLE_PORT__", str(int(os.getenv("TELEIMAGER_CONSOLE_PORT", "0")))))

    async def _options(self, request):
        return web.Response(
            status=200,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
            }
        )

    async def _offer(self, request: web.Request) -> web.Response:
        headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}
        try:
            params = await request.json()
        except (ValueError, UnicodeDecodeError):
            return web.json_response({"error": "Request body must be valid JSON"}, status=400, headers=headers)
        if (not isinstance(params, dict) or params.get("type") != "offer"
                or not isinstance(params.get("sdp"), str) or not params["sdp"].strip()):
            return web.json_response({"error": "A non-empty SDP offer is required"}, status=400, headers=headers)

        if params.get("codec") is not None and (
            not isinstance(params["codec"], str) or params["codec"].lower() not in ("vp8", "h264")
        ):
            return web.json_response({"error": "codec must be vp8 or h264"}, status=400, headers=headers)
        agent = getattr(request, "headers", {}).get("User-Agent", "")
        if agent:
            params = _browser_offer(params, agent)
        # The H2 LAN preview can connect directly without waiting for public STUN.
        if params.get("preview") in ("grid", "single"):
            pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        else:
            pc = RTCPeerConnection()
        self._pcs.add(pc)
        started = asyncio.get_running_loop().time()
        logger_mp.info(f"[WebRTC] Offer on port {self._port} from {getattr(request, 'remote', 'unknown')}; mDNS={'.local' in params['sdp']}")
        try:
            response = await asyncio.wait_for(self._create_answer(pc, params), timeout=30)
            logger_mp.info(f"[WebRTC] Answer ready on port {self._port} in {asyncio.get_running_loop().time() - started:.2f}s")
            return response
        except asyncio.CancelledError:
            await self._cleanup_pc(pc)
            raise
        except Exception as exc:
            await self._cleanup_pc(pc)
            logger_mp.error(f"[WebRTC] Offer failed on port {self._port}: {traceback.format_exc()}")
            status = 500
            message = "Video negotiation failed; check the camera service log"
            if isinstance(exc, OSError) and exc.errno in (errno.ENODEV, errno.ENETUNREACH):
                status = 503
                message = ("WebRTC network interface / mDNS multicast is unavailable. "
                           "Check the route to 224.0.0.251 on the camera server.")
            elif isinstance(exc, asyncio.TimeoutError):
                status = 504
                message = "Video negotiation timed out; check the camera server network"
            return web.json_response({"error": message}, status=status, headers=headers)

    async def _create_answer(self, pc, params) -> web.Response:
        offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

        # Share the source frames between browser connections.
        if self._bgr_track and self._relay:
            try:
                relayed_track = self._relay.subscribe(self._bgr_track, buffered=False)
                if params.get("preview") == "grid":
                    relayed_track = GridPreviewTrack(relayed_track)
                transceiver = pc.addTransceiver(relayed_track, direction="sendonly")
                capabilities = RTCRtpSender.getCapabilities("video")
                pref = (params.get("codec") or self._codec_pref or "h264").lower()
                choices = [c for c in capabilities.codecs if c.mimeType.lower() == "video/" + pref]
                if choices:
                    transceiver.setCodecPreferences(choices)
                    logger_mp.info(f"[WebRTC] Preferred {pref} for port:{self._port}")
            except Exception as exc:
                raise RuntimeError("Relay subscription failed") from exc

        @pc.on("connectionstatechange")
        async def on_connectionstatechange():
            logger_mp.info(f"[WebRTC] port={self._port} connection={pc.connectionState} ice={pc.iceConnectionState}")
            if pc.connectionState in ["failed", "closed"]:
                await self._cleanup_pc(pc)

        await pc.setRemoteDescription(offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        return web.Response(
            content_type="application/json",
            text=json.dumps({"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}),
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
            }
        )

    async def _cleanup_pc(self, pc):
        self._pcs.discard(pc)
        try:
            await pc.close()
        except: pass

    def wait_for_start(self, timeout=1.0):
        ready = self._start_event.wait(timeout=timeout)
        if self._error:
            raise ConnectionError(str(self._error)) from self._error
        return ready

    def run(self):
        # Create a new Event Loop for this thread
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        
        async def _main():
            self._runner = web.AppRunner(self._app)
            await self._runner.setup()
            
            # Init Track and Relay inside the loop
            self._bgr_track = BGRArrayVideoStreamTrack()
            self._relay = MediaRelay()

            if WEBRTC_SCHEME == "https":
                ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ssl_context.load_cert_chain(CERT_PEM_PATH, KEY_PEM_PATH)
            else:
                ssl_context = None
            site = web.TCPSite(self._runner, self._host, self._port, ssl_context=ssl_context)
            await site.start()
            logger_mp.info(f"[WebRTC] {WEBRTC_SCHEME}://{self._host}:{self._port} started")
            self._start_event.set()
            
            # Frame Pushing Loop
            while not self._stop_event.is_set():
                try:
                    stamp, frame = self._frame_queue.get_nowait()
                    self._last_frame = stamp
                    if self._pcs and time.monotonic() - stamp < 2.0:
                        if isinstance(frame, bytes):
                            frame = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
                        self._bgr_track.push_frame(frame)
                except queue.Empty:
                    pass
                except cv2.error as exc:
                    logger_mp.warning(f"WebRTC frame decode failed: {exc}")
                await asyncio.sleep(0.005)

        try:
            self._loop.run_until_complete(_main())
        except Exception as e:
            self._error = e
            self._start_event.set()
            logger_mp.error(f"WebRTC Thread Error: {e}")
        finally:
            async def shutdown():
                for pc in list(self._pcs):
                    await self._cleanup_pc(pc)
                if self._runner:
                    await self._runner.cleanup()
                pending = asyncio.all_tasks() - {asyncio.current_task()}
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

            try:
                self._loop.run_until_complete(shutdown())
            finally:
                self._loop.close()

    def send(self, data):
        self._frame_queue.put_nowait((time.monotonic(), data))

    def stop(self):
        self._stop_event.set()
        self.join(timeout=1.0)


# ========================================================
# WebRTC Manager
# ========================================================
class WebRTC_PublisherManager:
    """Manages WebRTC_PublisherThreads."""
    _instance: Optional["WebRTC_PublisherManager"] = None
    _publisher_threads: Dict[Tuple[str, int], WebRTC_PublisherThread] = {}
    _lock = threading.Lock()
    _running = True

    def __init__(self):
        self._publisher_threads = {}

    @classmethod
    def get_instance(cls) -> "WebRTC_PublisherManager":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def _create_publisher(self, port: int, host: str, codec_pref: str):
        t = WebRTC_PublisherThread(port, host, codec_pref)
        t.start()
        if not t.wait_for_start(timeout=10.0):  # Increase timeout to 10 seconds
             raise ConnectionError("Publisher failed to start (Timeout)")
        return t

    def _get_publisher(self, port, host, codec_pref):
        key = (host, port)
        with self._lock:
            if key not in self._publisher_threads or not self._publisher_threads[key].is_alive():
                self._publisher_threads[key] = self._create_publisher(port, host, codec_pref)
            return self._publisher_threads[key]

    def publish(self, data: Any, port: int, host: str = "0.0.0.0", codec_pref: str = None) -> None:
        if not self._running: return
        try:
            pub = self._get_publisher(port, host, codec_pref)
            pub.send(data)
        except Exception as e:
            logger_mp.error(f"Unexpected error in publish: {e}")
            pass

    def close(self) -> None:
        self._running = False
        with self._lock:
            for key, pub in list(self._publisher_threads.items()):
                try:
                    pub.stop()
                except Exception: pass
            self._publisher_threads.clear()

# ========================================================
# UVC driver reload
# ========================================================
def reload_uvc_driver():
    try:
        subprocess.run("sudo modprobe -r uvcvideo", shell=True, check=True)
        time.sleep(1)
        subprocess.run("sudo modprobe uvcvideo debug=0", shell=True, check=True)
        time.sleep(1)
        logger_mp.info("UVC driver reloaded successfully.")
    except subprocess.CalledProcessError as e:
        logger_mp.error(f"Failed to reload driver: {e}")

# ========================================================
# camera finder and cameras
# ========================================================
class CameraFinder:
    """
    Discover connected cameras and their properties.
    vpath: /dev/videoX
    ppath: physical path in /sys/class/video4linux, e.g. /sys/devices/pci0000:00/0000:00:14.0/usb1/1-11/1-11.2/1-11.2:1.0
    uid: USB unique ID, e.g. "001:002"
    dev_info: extra info from uvc
    sn: serial number of the camera
    """
    def __init__(self, realsense_enable=False, verbose=False):
        self.verbose = verbose
        # uvc
        import uvc
        self.uvc_devices = uvc.device_list()
        self.uid_map = {dev["uid"]: dev for dev in self.uvc_devices}
        # all video devices
        self.video_paths = self._list_video_paths()
        # realsense
        if realsense_enable:
            self.rs_serial_numbers = self._list_realsense_serial_numbers()
            self.rs_video_paths = self._list_realsense_video_paths()
            self.rs_rgb_video_paths = [p for p in self.rs_video_paths if self._is_like_rgb(p)]
        else:
            self.rs_serial_numbers = []
            self.rs_video_paths = []
            self.rs_rgb_video_paths = []
        # rgb & uvc
        self.uvc_rgb_video_paths = self._list_uvc_rgb_video_paths()
        self.uvc_rgb_video_ids = [int(v.replace("/dev/video", "")) for v in self.uvc_rgb_video_paths]
        self.uvc_rgb_physical_paths = [self._get_ppath_from_vpath(v) for v in self.uvc_rgb_video_paths]
        self.uvc_rgb_uids = [self._get_uid_from_ppath(p) for p in self.uvc_rgb_physical_paths]
        self.uvc_rgb_dev_info = [self.uid_map.get(uid) for uid in self.uvc_rgb_uids]
        self.uvc_rgb_serial_numbers = [dev_info.get("serialNumber") if dev_info else None for dev_info in self.uvc_rgb_dev_info]
        # all uvc cameras
        self.uvc_rgb_cameras = {}
        for vpath, vid, ppath, uid, dev_info, sn in zip(
            self.uvc_rgb_video_paths,
            self.uvc_rgb_video_ids,
            self.uvc_rgb_physical_paths,
            self.uvc_rgb_uids,
            self.uvc_rgb_dev_info,
            self.uvc_rgb_serial_numbers,
        ):
            self.uvc_rgb_cameras[vpath] = {
                "video_id": vid,
                "physical_path": ppath,
                "uid": uid,
                "dev_info": dev_info,
                "serial_number": sn
            }
        if self.verbose:
            self.info()

    # utils
    def _list_video_paths(self):
        base = "/sys/class/video4linux/"
        if not os.path.exists(base):
            return []
        return [f"/dev/{x}" for x in sorted(os.listdir(base)) if x.startswith("video")]

    def _list_uvc_rgb_video_paths(self):
        return [p for p in self.video_paths if self._is_like_rgb(p) and p not in self.rs_video_paths]

    def _list_realsense_video_paths(self):
        def _read_text(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read().strip()
            except Exception:
                return None

        def _parent_usb_device_sysdir(video_sysdir):
            d = os.path.realpath(os.path.join(video_sysdir, "device"))
            for _ in range(10):
                if d is None or d == "/" or not os.path.isdir(d):
                    break
                id_vendor = _read_text(os.path.join(d, "idVendor"))
                id_product = _read_text(os.path.join(d, "idProduct"))
                if id_vendor and id_product:
                    return d
                d_next = os.path.dirname(d)
                if d_next == d:
                    break
                d = d_next
            return None

        ports = []
        for devnode in sorted(glob.glob("/dev/video*")):
            sysdir = f"/sys/class/video4linux/{os.path.basename(devnode)}"
            name = _read_text(os.path.join(sysdir, "name"))
            usb_dir = _parent_usb_device_sysdir(sysdir)
            vendor_id = _read_text(os.path.join(usb_dir, "idVendor")) if usb_dir else None

            # Match RealSense by name and Intel vendor ID
            if name and "realsense" in name.lower() and (vendor_id or "").lower() in ("8086", "32902"):
                ports.append(devnode)

        return ports
    
    def get_realsense_module(self) -> object:
        try:
            import pyrealsense2 as rs
            return rs
        except ImportError:
            arch = platform.machine()
            system = platform.system()
            print(f"[RealSense] Platform: {system} / {arch}")

            if system == "Linux" and arch.startswith("aarch64"):
                # Jetson NX / arm64
                msg = (
                    "[RealSense] pyrealsense2 not installed. please build from source:\n"
                    "    cd ~\n"
                    "    git clone https://github.com/IntelRealSense/librealsense.git\n"
                    "    cd librealsense\n"
                    "    git checkout v2.50.0\n"
                    "    mkdir build && cd build\n"
                    "    cmake .. -DBUILD_PYTHON_BINDINGS=ON -DPYTHON_EXECUTABLE=$(which python3)\n"
                    "    make -j$(nproc)\n"
                    "    sudo make install\n"
                )
            else:
                # x86/x64
                msg = (
                    "[RealSense] pyrealsense2 not installed. You can try:\n"
                    "    pip install pyrealsense2\n"
                )
            raise RuntimeError(msg)

    def _list_realsense_serial_numbers(self):
        rs = self.get_realsense_module()
        ctx = rs.context()
        devices = ctx.query_devices()
        serials = []
        for dev in devices:
            try:
                serials.append(dev.get_info(rs.camera_info.serial_number))
            except Exception:
                continue
        return serials

    def _get_ppath_from_vpath(self, video_path):
        sysfs_path = f"/sys/class/video4linux/{os.path.basename(video_path)}/device"
        return os.path.realpath(sysfs_path)

    def _get_uid_from_ppath(self, physical_path):
        def read_file(path):
            return open(path).read().strip() if os.path.exists(path) else None

        busnum_file = os.path.join(physical_path, "busnum")
        devnum_file = os.path.join(physical_path, "devnum")

        if not (os.path.exists(busnum_file) and os.path.exists(devnum_file)):
            parent = os.path.dirname(physical_path)
            busnum_file = os.path.join(parent, "busnum")
            devnum_file = os.path.join(parent, "devnum")

        if os.path.exists(busnum_file) and os.path.exists(devnum_file):
            bus = read_file(busnum_file)
            dev = read_file(devnum_file)
            return f"{bus}:{dev}"
        return None

    def _is_like_rgb(self, video_path):
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return False
        ret, frame = cap.read()
        cap.release()
        return ret and frame is not None and frame.ndim == 3 and frame.shape[2] == 3

    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    def is_rs_serial_exist(self, serial_number):
        return str(serial_number) in self.rs_serial_numbers

    def is_vpath_exist(self, vpath):
        return vpath in self.video_paths
    
    def is_ppath_exist(self, physical_path):
        for cam in self.uvc_rgb_cameras.values():
            if cam.get("physical_path") == physical_path:
                return True
        return False
    
    def get_uid_by_sn(self, serial_number):
        matches = [
            cam for cam in self.uvc_rgb_cameras.values()
            if cam.get("serial_number") == str(serial_number)
        ]
        if not matches:
            return None
        if len(matches) > 1:
            raise ValueError(f"Multiple cameras found with serial number {serial_number}")
        return matches[0].get("uid")

    def get_uid_by_ppath(self, physical_path):
        for cam in self.uvc_rgb_cameras.values():
            if cam.get("physical_path") == physical_path:
                return cam.get("uid")
        return None
    
    def get_uid_by_vpath(self, video_path):
        cam = self.uvc_rgb_cameras.get(video_path)
        if cam:
            return cam.get("uid")
        return None
    
    def get_vpath_by_sn(self, serial_number):
        matches = []
        for cam in self.uvc_rgb_cameras.values():
            if cam.get("serial_number") == str(serial_number):
                vpath = f"/dev/video{cam.get('video_id')}"
                matches.append(vpath)
        if not matches:
            return None
        if len(matches) > 1:
            raise ValueError(f"Multiple video devices found for serial number {serial_number}: {matches}. ")
        return matches[0]

    def get_vpath_by_ppath(self, physical_path):
        base = "/sys/class/video4linux/"
        matches = []
        for v in os.listdir(base):
            sys_path = os.path.realpath(os.path.join(base, v, "device"))
            if sys_path == physical_path:
                vpath = f"/dev/{v}"
                if self._is_like_rgb(vpath):
                    matches.append(vpath)
        if not matches:
            return None
        if len(matches) > 1:
            raise ValueError(f"Multiple video devices found for physical path {physical_path}: {matches}. ")
        return matches[0]
    

    def info(self):
        logger_mp.info("======================= Camera Discovery Start ==================================")
        logger_mp.info("Found video devices: %s", self.video_paths)
        logger_mp.info("Found RGB video devices: %s", self.uvc_rgb_video_paths)

        if self.rs_serial_numbers:
            logger_mp.info("----------------------- Realsense Cameras ----------------------------------")
            logger_mp.info(f"RealSense serial numbers: {self.rs_serial_numbers}")
            logger_mp.info(f"RealSense video paths: {self.rs_video_paths}")
            logger_mp.info(f"RealSense RGB-like video paths: {self.rs_rgb_video_paths}")

        for idx, (vpath, cam) in enumerate(self.uvc_rgb_cameras.items(), start=1):
            logger_mp.info("----------------------- OpenCV / UVC Camera %d -----------------------------", idx)
            logger_mp.info("video_path    : %s", vpath)
            logger_mp.info("video_id      : %s", cam.get("video_id"))
            logger_mp.info("serial_number : %s", cam.get("serial_number") or "unknown")
            logger_mp.info("physical_path : %s", cam.get("physical_path"))
            logger_mp.info("extra_info:")

            dev_info = cam.get("dev_info")
            uid = cam.get("uid")

            if dev_info:
                for k, v in dev_info.items():
                    logger_mp.info("    %s: %s", k, v)
                try:
                    import uvc
                    cap = uvc.Capture(uid)
                    for fmt in cap.available_modes:
                        logger_mp.info("    format: %dx%d@%d %s", fmt.height, fmt.width, fmt.fps, fmt.format_name)
                    cap.close()
                    cap = None
                except Exception as e:
                    logger_mp.warning("    failed to get formats: %s", e)
            else:
                logger_mp.info("    no uvc extra info available")

        logger_mp.info("=========================== Camera Discovery End ================================")

class BaseCamera:
    def __init__(self, cam_topic, img_shape, fps, 
                 enable_zmq=True, zmq_port=55555, enable_webrtc=False, webrtc_port=66666, webrtc_codec=None):
        self._ready = threading.Event()
        self._cam_topic = cam_topic
        self._img_shape = img_shape # (H, W)
        self._fps = fps
        self._enable_zmq = enable_zmq
        self._zmq_port = zmq_port
        self._zmq_buffer = TripleRingBuffer()

        self._enable_webrtc = enable_webrtc
        self._webrtc_port = webrtc_port
        self._webrtc_codec = webrtc_codec
        if self._enable_webrtc:
            self._webrtc_buffer = TripleRingBuffer()
        else:
            self._webrtc_buffer = None

    def __str__(self):
        raise NotImplementedError
    
    def __repr__(self):
        return self.__str__()

    def _update_frame(self):
        """Return a jepg frame as bytes, and a bgr frame as numpy array"""
        raise NotImplementedError
    
    def wait_until_ready(self, timeout=None):
        """Block until the camera is ready (first frame is available) or timeout occurs."""
        return self._ready.wait(timeout=timeout)

    def enable_webrtc(self):
        return self._enable_webrtc
    
    def enable_zmq(self):
        return self._enable_zmq

    def get_jpeg_bytes(self):
        jpeg_bytes = self._zmq_buffer.read() if self._zmq_buffer else None
        return jpeg_bytes

    def get_bgr_frame(self):
        bgr_numpy = self._webrtc_buffer.read() if self._enable_webrtc and self._webrtc_buffer else None
        return bgr_numpy

    def get_depth_frame(self):
        """Return a depth frame as bytes, or None if not supported. 
           Before call this function, must first call get_frame() to update the latest depth data."""
        return None

    def get_zmq_port(self):
        """Return the zmq port number the camera is serving on."""
        return self._zmq_port

    def get_img_shape(self):
        """Return the configured image shape as [height, width]."""
        return list(self._img_shape) if self._img_shape is not None else None
    
    def get_webrtc_port(self):
        """Return the webrtc port number the camera is serving on."""
        return self._webrtc_port
    
    def get_webrtc_codec(self):
        """Return the webrtc codec setting."""
        return self._webrtc_codec

    def get_fps(self):
        """Return the camera FPS setting."""
        return self._fps

    def release(self):
        """Release camera resources."""
        raise NotImplementedError

@dataclass
class Capture:
    """One acquisition, including its paired depth and original timestamps."""
    jpeg: Optional[bytes] = None
    bgr: Optional[np.ndarray] = None
    depth: Optional[bytes] = None
    stamp: int = field(default_factory=time.monotonic_ns)
    wall: int = field(default_factory=time.time_ns)
    rgbd: Optional[tuple] = None

    def encoded(self):
        if self.jpeg is None and self.bgr is not None:
            ok, data = cv2.imencode(".jpg", self.bgr)
            if not ok:
                raise RuntimeError("JPEG encoding failed")
            self.jpeg = data.tobytes()
        return self.jpeg


class ColorCamera(BaseCamera):
    capture = None

    def get_jpeg_bytes(self):
        return self.capture.encoded() if self.capture and self._enable_zmq else None

    def get_bgr_frame(self):
        if not self.capture:
            return None
        if self.capture.bgr is not None:
            return self.capture.bgr
        return cv2.imdecode(np.frombuffer(self.capture.jpeg, np.uint8), cv2.IMREAD_COLOR)

    def get_depth_frame(self):
        return self.capture.depth if self.capture else None


class RealSenseCamera(ColorCamera):
    def __init__(self, cam_topic, serial_number, img_shape, fps, 
                 enable_zmq=True, zmq_port = 55555, enable_webrtc=False, webrtc_port=66666, webrtc_codec=None, enable_depth=False):
        rs = self.check_pyrealsense2_install()
        super().__init__(cam_topic, img_shape, fps, enable_zmq, zmq_port, enable_webrtc, webrtc_port, webrtc_codec)
        self._serial_number = serial_number
        self._enable_depth = enable_depth
        self.unitask_rgbd = None
        try:
            align_to = rs.stream.color
            self.align = rs.align(align_to)
            self.pipeline = rs.pipeline()
            config = rs.config()
            config.enable_device(self._serial_number)
            if cam_topic == "head_camera" and not enable_depth:
                from .depth_publisher import configure
                self.unitask_rgbd = configure(rs, config, cam_topic, serial_number, fps)

            # Let OpenCV handle native YUYV on color-only cameras. On Jetson the
            # SDK BGR conversion can take longer than a 1080p frame interval.
            width, height = self._img_shape[1], self._img_shape[0]
            self._yuyv = False
            if not self._enable_depth and hasattr(config, "can_resolve"):
                config.enable_stream(rs.stream.color, width, height, rs.format.yuyv, self._fps)
                self._yuyv = config.can_resolve(rs.pipeline_wrapper(self.pipeline))
            if not self._yuyv:
                config.enable_stream(rs.stream.color, width, height, rs.format.bgr8, self._fps)
            if self._enable_depth:
                config.enable_stream(rs.stream.depth, self._img_shape[1], self._img_shape[0], rs.format.z16, self._fps)

            profile = self.pipeline.start(config)
            self._device = profile.get_device()
            if self._device is None:
                logger_mp.error('[RealSenseCamera] pipe_profile.get_device() is None .')
            if self._enable_depth:
                assert self._device is not None
                depth_sensor = self._device.first_depth_sensor()
                self.g_depth_scale = depth_sensor.get_depth_scale()

            self.intrinsics = profile.get_stream(rs.stream.color).as_video_stream_profile().get_intrinsics()
            if self.unitask_rgbd:
                self.unitask_rgbd.start(profile)
            logger_mp.info(str(self))
        except Exception as e:
            if self.pipeline:
                try:
                    self.pipeline.stop()
                except:
                    pass
            raise RuntimeError(f"[RealSenseCamera] Failed to initialize RealSense camera {self._serial_number}: {e}")

    def __str__(self):
        return (
            f"[RealSenseCamera: {self._cam_topic}] initialized with "
            f"{self._img_shape[0]}x{self._img_shape[1]} @ {self._fps} FPS.\n"
            f"ZMQ: {'enabled, zmq_port=' + str(self._zmq_port) if self._enable_zmq else 'disabled'}; "
            f"WebRTC: {'enabled, webrtc_port=' + str(self._webrtc_port) if self._enable_webrtc else 'disabled'}"
        )

    def check_pyrealsense2_install(self):
        try:
            import pyrealsense2 as rs
            return rs
        except Exception as e:
            raise ImportError(
                "pyrealsense2 not installed. Install Intel RealSense SDK and pyrealsense2 Python bindings."
            ) from e
    
    def _update_frame(self):
        frames = self.pipeline.wait_for_frames(2000)
        aligned = self.align.process(frames) if self._enable_depth else frames
        color = aligned.get_color_frame()
        if not color:
            raise RuntimeError("No RealSense color frame")
        depth = aligned.get_depth_frame() if self._enable_depth else None
        # Release SDK buffers before the next read, even if encoding stalls.
        image = np.asanyarray(color.get_data())
        if self._yuyv:
            packed = image.view(np.uint8).reshape(self._img_shape[0], self._img_shape[1], 2)
            bgr = cv2.cvtColor(packed, cv2.COLOR_YUV2BGR_YUY2)
        else:
            bgr = image.copy()
        self.capture = Capture(bgr=bgr,
                               rgbd=self.unitask_rgbd.sample(frames, color) if self.unitask_rgbd else None,
                               depth=np.asanyarray(depth.get_data()).tobytes() if depth else None)
        self._ready.set()

    def release(self):
        if self.unitask_rgbd:
            self.unitask_rgbd.close()
        pipeline, self.pipeline = self.pipeline, None
        if pipeline is not None:
            pipeline.stop()
        logger_mp.info(f"[RealSenseCamera] Released {self._cam_topic}")

class UVCCamera(ColorCamera):
    def __init__(self, cam_topic, uid, img_shape, fps, 
                 enable_zmq=True, zmq_port=55555, enable_webrtc=False, webrtc_port=66666, webrtc_codec=None):
        super().__init__(cam_topic, img_shape, fps, enable_zmq, zmq_port, enable_webrtc, webrtc_port, webrtc_codec)
        import uvc
        self.uid = uid
        self.cap = None
        try:
            self.cap = uvc.Capture(self.uid)
        except Exception as e:
            self.cap = None
            raise RuntimeError(f"[UVCCamera] Failed to open camera {self._cam_topic}: {e}")

        try:
            self.cap.frame_mode = self._choose_mode(self.cap, width=self._img_shape[1], height=self._img_shape[0], fps=self._fps)
            logger_mp.info(str(self))
        except Exception as e:
            self.cap = None
            raise RuntimeError(f"[UVCCamera] Failed to set mode for {self._cam_topic}: {e}")

    def __str__(self):
        return (
            f"[UVCCamera: {self._cam_topic}] initialized with "
            f"{self._img_shape[0]}x{self._img_shape[1]} @ {self._fps} FPS, MJPG.\n"
            f"ZMQ: {'enabled, zmq port=' + str(self._zmq_port) if self._enable_zmq else 'disabled'}; "
            f"WebRTC: {'enabled, webrtc port=' + str(self._webrtc_port) if self._enable_webrtc else 'disabled'}"
        )

    def _choose_mode(self, cap, width=None, height=None, fps=None):
        for m in cap.available_modes:
            if m.width == width and m.height == height and m.fps == fps and m.format_name == "MJPG":
                return m
        raise ValueError("[UVCCamera] No matching uvc mode found")

    def _update_frame(self):
        frame = self.cap.get_frame_robust()
        if frame is None or frame.jpeg_buffer is None:
            raise RuntimeError("Missing UVC JPEG frame")
        self.capture = Capture(jpeg=bytes(frame.jpeg_buffer))
        self._ready.set()

    def release(self):
        cap, self.cap = self.cap, None
        if cap is not None:
            cap.close()
        logger_mp.info(f"[UVCCamera] Released {self._cam_topic}")

class OpenCVCamera(ColorCamera):
    def __init__(self, cam_topic, video_path, img_shape, fps, 
                 enable_zmq=True, zmq_port=55555, enable_webrtc=False, webrtc_port=66666, webrtc_codec=None,
                 fourcc="MJPG", buffer_size=None):
        super().__init__(cam_topic, img_shape, fps, enable_zmq, zmq_port, enable_webrtc, webrtc_port, webrtc_codec)
        self._video_path = video_path
        self._fourcc = fourcc.upper()
        if len(self._fourcc) != 4:
            raise ValueError(f"[OpenCVCamera] FOURCC must contain 4 characters, got {fourcc!r}")

        self.cap = cv2.VideoCapture(self._video_path, cv2.CAP_V4L2)
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self._fourcc))
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._img_shape[0])
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH,  self._img_shape[1])
        self.cap.set(cv2.CAP_PROP_FPS, self._fps)

        if buffer_size is not None and not self.cap.set(cv2.CAP_PROP_BUFFERSIZE, buffer_size):
            logger_mp.warning(f"[OpenCVCamera] {cam_topic} could not set buffer size {buffer_size}")
        # Avoid a lossy decode/re-encode for USB MJPEG. Some OpenCV builds
        # ignore CONVERT_RGB or return padded data. Verify before using raw mode.
        self._raw_jpeg = False
        if self._fourcc == "MJPG" and self.cap.set(cv2.CAP_PROP_CONVERT_RGB, 0):
            ok, sample = self.cap.read()
            jpeg = self._jpeg_payload(sample) if ok else None
            if jpeg:
                decoded = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                self._raw_jpeg = decoded is not None and decoded.shape[:2] == tuple(self._img_shape)
            if not self._raw_jpeg:
                self.cap.set(cv2.CAP_PROP_CONVERT_RGB, 1)
        if not self._raw_jpeg and not self._can_read_frame():
            self.release()
            raise RuntimeError(f"[OpenCVCamera] Camera {self._cam_topic} failed to read frames.")
        logger_mp.info(f"{self} native MJPEG={self._raw_jpeg}")

    @staticmethod
    def _jpeg_payload(frame):
        if frame is None or frame.ndim > 2:
            return None
        data = frame.tobytes()
        end = data.rfind(b"\xff\xd9")
        return data[:end + 2] if data.startswith(b"\xff\xd8") and end > 2 else None

    def __str__(self):
        return (
            f"[OpenCVCamera: {self._cam_topic}] initialized with "
            f"{self._img_shape[0]}x{self._img_shape[1]} @ {self._fps} FPS, FOURCC={self._fourcc}.\n"
            f"ZMQ: {'enabled, zmq port=' + str(self._zmq_port) if self._enable_zmq else 'disabled'}; "
            f"WebRTC: {'enabled, webrtc port=' + str(self._webrtc_port) if self._enable_webrtc else 'disabled'}"
        )
        
    def _can_read_frame(self):
        success, _ = self.cap.read()
        return success
    
    def _update_frame(self):
        ok, frame = self.cap.read()
        if not ok:
            raise RuntimeError("V4L2 capture failed")
        if self._raw_jpeg:
            jpeg = self._jpeg_payload(frame)
            if not jpeg:
                raise RuntimeError("Incomplete MJPEG frame")
            self.capture = Capture(jpeg=jpeg)
        else:
            self.capture = Capture(bgr=frame)
        self._ready.set()

    def release(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None
        logger_mp.info(f"[OpenCVCamera] Released {self._cam_topic}")

class OpenCVDepthCamera(BaseCamera):
    def __init__(self, cam_topic, video_path, img_shape, fps,
                 enable_zmq=True, zmq_port=55559, fourcc="Z16 ", depth_dtype="uint16"):
        super().__init__(cam_topic, img_shape, fps, enable_zmq, zmq_port, False, None, None)
        self._video_path = video_path
        self._fourcc = fourcc
        self._depth_dtype = np.dtype(depth_dtype)
        if len(self._fourcc) != 4:
            raise ValueError(f"[OpenCVDepthCamera] FOURCC must contain 4 characters, got {fourcc!r}")

        self.cap = cv2.VideoCapture(self._video_path, cv2.CAP_V4L2)
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self._fourcc))
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._img_shape[0])
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._img_shape[1])
        self.cap.set(cv2.CAP_PROP_FPS, self._fps)
        self.cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)

        if not self._can_read_frame():
            self.release()
            raise RuntimeError(f"[OpenCVDepthCamera] Camera {self._cam_topic} failed to initialize or read frames.")
        logger_mp.info(str(self))

    def __str__(self):
        return (
            f"[OpenCVDepthCamera: {self._cam_topic}] initialized with "
            f"{self._img_shape[0]}x{self._img_shape[1]} @ {self._fps} FPS, FOURCC={self._fourcc!r}, dtype={self._depth_dtype}.\n"
            f"ZMQ: {'enabled, zmq port=' + str(self._zmq_port) if self._enable_zmq else 'disabled'}; "
            "WebRTC: disabled"
        )

    def _can_read_frame(self):
        success, _ = self.cap.read()
        return success

    def _normalize_depth_frame(self, frame):
        depth = np.asarray(frame)
        if depth.ndim == 3:
            depth = depth[:, :, 0]
        if depth.dtype != self._depth_dtype:
            depth = depth.astype(self._depth_dtype, copy=False)
        expected_size = int(self._img_shape[0]) * int(self._img_shape[1])
        if depth.size != expected_size:
            raise RuntimeError(
                f"[OpenCVDepthCamera] Unexpected depth frame shape {depth.shape}; "
                f"expected {self._img_shape}"
            )
        return np.ascontiguousarray(depth.reshape(self._img_shape))

    def _update_frame(self):
        if self.cap is not None:
            ret, frame = self.cap.read()
            if ret:
                depth = self._normalize_depth_frame(frame)
                self._zmq_buffer.write(depth.tobytes())

                if not self._ready.is_set():
                    self._ready.set()
            else:
                raise RuntimeError

    def release(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None
        logger_mp.info(f"[OpenCVDepthCamera] Released {self._cam_topic}")

class FFmpegDepthCamera(BaseCamera):
    def __init__(self, cam_topic, video_path, img_shape, fps,
                 enable_zmq=True, zmq_port=55559, input_format="gray16le", depth_dtype="uint16"):
        super().__init__(cam_topic, img_shape, fps, enable_zmq, zmq_port, False, None, None)
        self._video_path = video_path
        self._input_format = input_format
        self._depth_dtype = np.dtype(depth_dtype)
        self._frame_size = int(self._img_shape[0]) * int(self._img_shape[1]) * self._depth_dtype.itemsize
        self._process = None
        self._pending_frame = None
        self._start_process()
        self._pending_frame = self._read_frame_bytes()
        if self._pending_frame is None:
            self.release()
            raise RuntimeError(f"[FFmpegDepthCamera] Camera {self._cam_topic} failed to initialize or read frames.")
        logger_mp.info(str(self))

    def __str__(self):
        return (
            f"[FFmpegDepthCamera: {self._cam_topic}] initialized with "
            f"{self._img_shape[0]}x{self._img_shape[1]} @ {self._fps} FPS, input_format={self._input_format}, dtype={self._depth_dtype}.\n"
            f"ZMQ: {'enabled, zmq port=' + str(self._zmq_port) if self._enable_zmq else 'disabled'}; "
            "WebRTC: disabled"
        )

    def _start_process(self):
        self._stop_process()
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "v4l2",
            "-input_format",
            self._input_format,
            "-video_size",
            f"{self._img_shape[1]}x{self._img_shape[0]}",
            "-framerate",
            str(self._fps),
            "-i",
            self._video_path,
            "-f",
            "rawvideo",
            "-pix_fmt",
            self._input_format,
            "-",
        ]
        self._process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=self._frame_size * 2,
        )

    def _stop_process(self):
        if self._process is None:
            return
        try:
            self._process.terminate()
            self._process.wait(timeout=1.0)
        except Exception:
            try:
                self._process.kill()
            except Exception:
                pass
        self._process = None

    def _read_frame_bytes(self):
        if self._process is None or self._process.stdout is None:
            return None
        data = self._process.stdout.read(self._frame_size)
        if len(data) != self._frame_size:
            return None
        return data

    def _update_frame(self):
        frame_bytes = self._pending_frame
        self._pending_frame = None
        if frame_bytes is None:
            frame_bytes = self._read_frame_bytes()
        if frame_bytes is None:
            self._start_process()
            frame_bytes = self._read_frame_bytes()
        if frame_bytes is None:
            raise RuntimeError

        self._zmq_buffer.write(frame_bytes)

        if not self._ready.is_set():
            self._ready.set()

    def release(self):
        self._stop_process()
        logger_mp.info(f"[FFmpegDepthCamera] Released {self._cam_topic}")

class IsaacSimCamera(BaseCamera):
    def __init__(self, cam_topic, img_shape, fps,
                 enable_zmq=True, zmq_port=55555, enable_webrtc=False, webrtc_port=66666, webrtc_codec=None,
                 image_source="head", binocular=False):
        """
        IsaacSim camera that reads from shared memory.

        Args:
            cam_topic: camera topic name
            img_shape: image shape [height, width]
            fps: frames per second
            enable_zmq: enable ZMQ publishing
            zmq_port: ZMQ port
            enable_webrtc: enable WebRTC publishing
            webrtc_port: WebRTC port
            webrtc_codec: WebRTC codec preference
            image_source: which image to read from shared memory ("head", "left", "right")
            binocular: if True and image_source=="head", concatenate left+right for binocular vision
        """
        super().__init__(cam_topic, img_shape, fps, enable_zmq, zmq_port, enable_webrtc, webrtc_port, webrtc_codec)
        from tools.shared_memory_utils import MultiImageReader # https://github.com/unitreerobotics/unitree_sim_isaaclab/tree/main/tools
        self.multi_image_reader = MultiImageReader()
        self._image_source = image_source  # "head", "left", or "right"
        self._binocular = binocular
        # For IsaacSim cameras, set ready immediately since the camera object is initialized
        # and will wait for shared memory data in _update_frame
        self._ready.set()
        logger_mp.info(str(self))

    def __str__(self):
        mode = "binocular" if self._binocular else "monocular"
        return (
            f"[IsaacSimCamera: {self._cam_topic}] initialized with "
            f"{self._img_shape[0]}x{self._img_shape[1]} @ {self._fps} FPS, source='{self._image_source}', mode='{mode}'.\n"
            f"ZMQ: {'enabled, zmq port=' + str(self._zmq_port) if self._enable_zmq else 'disabled'}; "
            f"WebRTC: {'enabled, webrtc port=' + str(self._webrtc_port) if self._enable_webrtc else 'disabled'}"
        )

    def _update_frame(self):
        # Get the image data based on source and binocular settings
        frame_data = None
        if self._binocular:
            # For binocular cameras: concatenate left + right images
            left_img = self.multi_image_reader.read_single_image('left')
            right_img = self.multi_image_reader.read_single_image('right')
            logger_mp.debug(f"[IsaacSimCamera] {self._cam_topic} - left: {left_img is not None}, right: {right_img is not None}")

            if left_img is not None and right_img is not None:
                frame_data = cv2.hconcat([left_img, right_img])
                logger_mp.debug(f"[IsaacSimCamera] {self._cam_topic} - concatenated binocular frame: {frame_data.shape}")
        else:
            # For monocular cameras: use the specified source directly
            frame_data = self.multi_image_reader.read_single_image(self._image_source)
            if frame_data is None:
                logger_mp.debug(f"[IsaacSimCamera] {self._cam_topic} - no data for source '{self._image_source}'")

        # Publish the frame data only if we have valid data
        if frame_data is not None:
            # For ZMQ: encode to JPEG bytes
            if self._enable_zmq:
                ok, buf = cv2.imencode(".jpg", frame_data)
                if ok:
                    self._zmq_buffer.write(buf.tobytes())
                else:
                    logger_mp.warning(f"[IsaacSimCamera] Failed to encode to JPEG for {self._cam_topic}")

            # For WebRTC: use BGR frames directly
            if self._enable_webrtc:
                self._webrtc_buffer.write(frame_data)

            if not self._ready.is_set():
                self._ready.set()
        else:
            logger_mp.debug(f"[IsaacSimCamera] No data available for {self._cam_topic}, frame_data is None")
            return False

    def release(self):
        if hasattr(self, 'multi_image_reader') and self.multi_image_reader is not None:
            self.multi_image_reader.close()
        self.multi_image_reader = None
        logger_mp.info(f"[IsaacSimCamera] Released {self._cam_topic}")
# ========================================================
# image server
# ========================================================
class ImageServer:
    @staticmethod
    def _read_text(path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read().strip()
        except OSError:
            return None

    @classmethod
    def _usb_serial_from_device_path(cls, device_path):
        current = device_path
        for _ in range(10):
            serial = cls._read_text(os.path.join(current, "serial"))
            if serial:
                return serial
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        return None

    @classmethod
    def _resolve_direct_video_path(cls, cam_cfg):
        """Resolve a V4L2 node without opening every camera during discovery."""
        expected_serial = str(cam_cfg.get("serial_number")) if cam_cfg.get("serial_number") else None
        expected_interface = str(cam_cfg.get("usb_interface")) if cam_cfg.get("usb_interface") else None
        expected_index = cam_cfg.get("video_index")
        expected_index = int(expected_index) if expected_index is not None else None
        stable_selector = expected_serial or expected_interface or expected_index is not None
        matches = []

        for sysfs_path in glob.glob("/sys/class/video4linux/video*"):
            device_path = os.path.realpath(os.path.join(sysfs_path, "device"))
            if expected_serial and cls._usb_serial_from_device_path(device_path) != expected_serial:
                continue
            if expected_interface and not os.path.basename(device_path).endswith(f":{expected_interface}"):
                continue
            index_text = cls._read_text(os.path.join(sysfs_path, "index"))
            if expected_index is not None and index_text != str(expected_index):
                continue
            matches.append(f"/dev/{os.path.basename(sysfs_path)}")

        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            logger_mp.error(f"[Image Server] Stable camera selector matched multiple nodes: {matches}")
            return None

        # Only fall back to video_id when no stable selector was configured.
        video_id = cam_cfg.get("video_id")
        fallback = f"/dev/video{video_id}" if video_id is not None else None
        if not stable_selector and fallback and os.path.exists(fallback):
            return fallback
        return None

    def __init__(self, cam_config, realsense_enable=False, camera_finder_verbose=False, isaacsim_enable=False):
        validate_config(cam_config)
        _apply_webrtc_config(cam_config.get("webrtc", {}))
        self.console = None
        self._isaacsim_enable = isaacsim_enable
        self._stop_event = threading.Event()
        self._publisher_threads = []
        self._failure_timeout = max(0.5, float(os.getenv("XR_TELEOP_CAMERA_FAILURE_TIMEOUT", "2")))
        self._zmq_host = os.getenv("TELEIMAGER_ZMQ_HOST", "0.0.0.0")
        self._webrtc_host = os.getenv("TELEIMAGER_WEBRTC_HOST", "0.0.0.0")
        # Keep the wire format camera-only. Encoder settings aren't camera topics.
        self._cam_config = {k: dict(v) for k, v in cam_config.items() if k != "webrtc"}
        self._sensors = {}
        self._pairs = {}
        self._snapshots = {}
        self._snapshot_lock = threading.Lock()
        for name, cfg in self._cam_config.items():
            kind = cfg.get("type", "uvc").lower()
            if kind in ("rgbd", "opencv_depth"):
                cfg["enable_webrtc"] = False
                cfg["data_format"] = "rgbd" if kind == "rgbd" else "depth_z16"
            if kind != "rgbd":
                if cfg.get("enable_webrtc") or cfg.get("enable_zmq"):
                    self._sensors[name] = cfg
                continue
            if not cfg.get("enable_zmq"):
                continue
            color = cfg.get("color_camera", "head_camera")
            if cfg.get("depth"):
                depth = f"__{name}_depth"
                self._sensors[depth] = dict(cfg["depth"], type="opencv_depth",
                                            enable_zmq=False, enable_webrtc=False)
            else:
                depth = cfg.get("depth_camera", "head_depth_camera")
                self._sensors[depth] = self._cam_config[depth]
            self._sensors[color] = self._cam_config[color]
            self._pairs[name] = (color, depth)
        self._pair_sources = {topic for pair in self._pairs.values() for topic in pair}
        self._responser = ZMQ_Responser(self._cam_config,
                                        host=os.getenv("TELEIMAGER_CONFIG_HOST", "0.0.0.0"),
                                        port=config_port())
        self._zmq_publisher_manager = ZMQ_PublisherManager()
        self._webrtc_publisher_manager = WebRTC_PublisherManager()

    @classmethod
    def _video_path(cls, cfg):
        # Stable identifiers must never silently select a different physical camera.
        if cfg.get("physical_path") and not cfg.get("direct_video_id"):
            for entry in glob.glob("/sys/class/video4linux/video*"):
                if (os.path.realpath(os.path.join(entry, "device")) == cfg["physical_path"]
                        and cls._read_text(os.path.join(entry, "index")) == str(cfg.get("video_index", 0))):
                    return "/dev/" + os.path.basename(entry)
            return None
        if not cfg.get("direct_video_id") and cfg.get("serial_number"):
            cfg = {"video_index": 0, **cfg}
        return cls._resolve_direct_video_path(cfg)

    @classmethod
    def _uvc_uid(cls, cfg):
        import uvc
        if not cfg.get("physical_path") and cfg.get("serial_number"):
            # libuvc may detach the kernel driver: /dev/videoN need not exist.
            matches = [dev["uid"] for dev in uvc.device_list()
                       if str(dev.get("serialNumber")) == str(cfg["serial_number"])]
            if len(matches) != 1:
                raise RuntimeError(f"Expected one UVC device, found {len(matches)}")
            return matches[0]
        video = cls._video_path(cfg)
        if video:
            device = Path("/sys/class/video4linux", Path(video).name, "device").resolve()
            for path in (device, *device.parents):
                bus, number = cls._read_text(path / "busnum"), cls._read_text(path / "devnum")
                if bus and number:
                    return f"{bus}:{number}"
        raise RuntimeError("No matching USB camera")

    def _open_camera(self, name, cfg):
        kind = "isaacsim" if self._isaacsim_enable else cfg.get("type", "uvc").lower()
        # A dependency may need JPEG bytes internally without an external PUB socket.
        args = (cfg["image_shape"], cfg.get("fps", 30),
                cfg.get("enable_zmq", False) or name in self._pair_sources, cfg.get("zmq_port"),
                cfg.get("enable_webrtc", False), cfg.get("webrtc_port"), cfg.get("webrtc_codec"))
        if kind == "realsense":
            return RealSenseCamera(name, str(cfg["serial_number"]), *args,
                                   enable_depth=cfg.get("enable_depth", False))
        if kind == "uvc":
            return UVCCamera(name, self._uvc_uid(cfg), *args)
        if kind == "isaacsim":
            binocular = cfg.get("binocular", False)
            source = "head" if binocular else next((side for side in ("left", "right") if side in name), "head")
            return IsaacSimCamera(name, *args, image_source=source, binocular=binocular)
        path = self._video_path(cfg)
        if not path:
            raise RuntimeError("No matching V4L2 video node")
        if kind == "opencv_depth":
            return FFmpegDepthCamera(name, path, *args[:4],
                                     cfg.get("ffmpeg_input_format", "gray16le"), cfg.get("depth_dtype", "uint16"))
        return OpenCVCamera(name, path, *args, fourcc=cfg.get("fourcc", "MJPG"),
                            buffer_size=cfg.get("buffer_size"))

    def _forward(self, name, cfg, frame):
        # Do not let the JPEG encoder block acquisition. Already compressed
        # cameras also pass the original JPEG to WebRTC for on-demand decoding.
        if cfg.get("enable_webrtc"):
            video = frame.bgr if frame.bgr is not None else frame.jpeg
            if video is not None:
                self._webrtc_publisher_manager.publish(
                    video, cfg["webrtc_port"], host=self._webrtc_host, codec_pref=cfg.get("webrtc_codec"))
        jpeg = frame.encoded() if cfg.get("enable_zmq") or name in self._pair_sources else frame.jpeg
        if time.monotonic_ns() - frame.stamp > self._failure_timeout * 1e9:
            return
        if frame.rgbd:
            source, stamp, meta, depth = frame.rgbd
            source.publish(stamp, meta, depth, jpeg)
        if self.console and name in self.console.channels:
            self.console.publish(name, jpeg if jpeg is not None else frame.bgr)
        if name in self._pair_sources:
            with self._snapshot_lock:
                self._snapshots[name] = (frame.stamp, frame.wall, jpeg, frame.depth)
        if cfg.get("enable_zmq") and jpeg is not None:
            self._zmq_publisher_manager.publish(jpeg, cfg["zmq_port"], host=self._zmq_host)

    def _output_worker(self, name, cfg, pending):
        while True:
            frame = pending.get()
            if frame is None:
                return
            try:
                self._forward(name, cfg, frame)
            except Exception as exc:
                logger_mp.warning(f"[Image Server] Dropped {name} frame: {exc}")

    def _camera_worker(self, name, cfg):
        """Own open/read/release in one thread. No stale-frame publishing on disconnect."""
        channel = self.console.channels.get(name) if self.console else None
        while not self._stop_event.is_set():
            camera = output = None
            pending = LatestQueue()
            trial = channel.pending if channel else None
            try:
                target = dict(cfg, **mode_settings(trial)) if trial else cfg
                camera = self._open_camera(name, target)
                if channel:
                    self.console.opened(name, camera)
                    if getattr(camera, "unitask_rgbd", None):
                        channel.depth_enabled = True
                if trial:
                    # Never feed trial frames into ZMQ, WebRTC or RGB-D. A failed
                    # attempt leaves cfg unchanged for the next open.
                    for _ in range(3):
                        if camera._update_frame() is False:
                            raise RuntimeError("No test frame")
                        verify_frame(camera, target)
                    self.console.commit(name, target)
                    trial = None
                output = threading.Thread(target=self._output_worker, args=(name, cfg, pending),
                                          name=f"{name}_out", daemon=True)
                output.start()
                interval = 1.0 / cfg.get("fps", 30)
                last_success = deadline = time.monotonic()
                while not self._stop_event.is_set() and not (channel and channel.pending):
                    try:
                        if camera._update_frame() is not False:
                            if isinstance(camera, ColorCamera):
                                pending.put_nowait(camera.capture)
                            else:
                                pending.put_nowait(Capture(camera.get_jpeg_bytes(), camera.get_bgr_frame(),
                                                           camera.get_depth_frame()))
                            last_success = time.monotonic()
                    except Exception:
                        if time.monotonic() - last_success >= self._failure_timeout:
                            raise
                    deadline = max(deadline + interval, time.monotonic())
                    self._stop_event.wait(max(0.0, deadline - time.monotonic()))
            except Exception as exc:
                if trial:
                    self.console.rollback(name)
                    logger_mp.warning(f"[Image Server] {name} failed mode {trial}, restoring: {exc}")
                else:
                    logger_mp.warning(f"[Image Server] {name} offline: {exc}. Retrying in 2s.")
            finally:
                if output is not None:
                    pending.put_nowait(None)
                    output.join()
                if channel:
                    self.console.offline(name)
                with self._snapshot_lock:
                    self._snapshots.pop(name, None)
                if camera is not None:
                    try:
                        camera.release()
                    except Exception as exc:
                        logger_mp.warning(f"[Image Server] {name} release: {exc}")
            if not trial and not (channel and channel.pending):
                self._stop_event.wait(2.0)

    def _rgbd_pub(self, name, pair):
        color, depth = pair
        cfg = self._cam_config[name]
        interval = 1.0 / cfg.get("fps", 30)
        previous = (0, 0)
        frame_id = 0
        while not self._stop_event.wait(interval):
            with self._snapshot_lock:
                rgb = self._snapshots.get(color)
                z = self._snapshots.get(depth)
            if not rgb or not z or rgb[0] == previous[0] or z[0] == previous[1]:
                continue
            depth_bytes = z[3] if color == depth else z[2]
            if not rgb[2] or not depth_bytes:
                continue
            if time.monotonic_ns() - min(rgb[0], z[0]) > self._failure_timeout * 1e9:
                continue
            if abs(rgb[0] - z[0]) > cfg.get("max_skew_ms", 100) * 1e6:
                continue
            previous = (rgb[0], z[0])
            frame_id += 1
            meta = {
                "stream": name, "data_format": "rgbd", "frame_id": frame_id,
                "timestamp_ns": rgb[1], "depth_timestamp_ns": z[1],
                "color_camera": color, "depth_camera": depth,
                "color_format": "jpeg", "depth_format": "depth_z16",
                "color_shape": self._sensors[color]["image_shape"],
                "depth_shape": self._sensors[depth]["image_shape"],
                "depth_dtype": cfg.get("depth_dtype", "uint16"),
            }
            self._zmq_publisher_manager.publish(
                (json.dumps(meta).encode(), rgb[2], depth_bytes), cfg["zmq_port"], host=self._zmq_host)

    def start(self):
        for target, mapping in ((self._camera_worker, self._sensors), (self._rgbd_pub, self._pairs)):
            for name, value in mapping.items():
                thread = threading.Thread(target=target, args=(name, value), name=name, daemon=True)
                thread.start()
                self._publisher_threads.append(thread)

    def wait(self):
        self._stop_event.wait()
        self._responser.stop()
        for thread in self._publisher_threads:
            thread.join(timeout=2.5)
        self._zmq_publisher_manager.close()
        self._webrtc_publisher_manager.close()

    def stop(self):
        self._stop_event.set()

# ========================================================
# utility functions
# ========================================================
def signal_handler(server, signum, frame):
    logger_mp.info(f"[Image Server] Received signal {signum}, initiating graceful shutdown...")
    server.stop()

def set_performance_mode(cores=[0, 1, 2]):
    try:
        import psutil
    except ImportError:
        logger_mp.warning("psutil not installed, skipping CPU affinity")
        return
    try:
        p = psutil.Process(os.getpid())
        
        # Set CPU affinity for the process and all its threads
        p.cpu_affinity(cores)
        logger_mp.info(f"[Performance] CPU Affinity locked to: {cores}")

    except psutil.AccessDenied:
        logger_mp.warning("[Performance] Access Denied: Run as sudo for full optimization")
    except Exception as e:
        logger_mp.error(f"[Performance] Error: {e}")

def run_isaacsim_server():
    # Load config file, start image server
    try:
        with open(CONFIG_PATH, "r") as f:
            cam_config = yaml.safe_load(f)
    except Exception as e:
        logger_mp.error(f"Failed to load configuration file at {CONFIG_PATH}: {e}")
        exit(1)
    # start image server
    server = ImageServer(cam_config, realsense_enable=False, camera_finder_verbose=False, isaacsim_enable=True)
    server.start()
    return server

def _serve():
    # command line args
    parser = argparse.ArgumentParser()
    parser.add_argument('--cf', action = 'store_true', help = 'Enable camera found mode, print all connected cameras info')
    parser.add_argument('--rs', action='store_true', help='Include RealSense in --cf discovery. Server uses YAML type.')
    parser.add_argument('--no-affinity', action='store_false', dest='affinity', help='Disable CPU affinity setting for performance optimization.')
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--profile", help="g1, g1d or h2 (default). G1-D is also accepted.")
    source.add_argument("--config", help="Explicit camera YAML path")
    parser.add_argument("--check-config", action="store_true",
                        help="Validate YAML without opening devices or binding ports")
    args = parser.parse_args()
    if args.cf and not args.check_config:
        CameraFinder(realsense_enable=args.rs, verbose=True)
        return
    try:
        path = resolve_config(args.profile, args.config)
        config = load_config(path)
        modes = ModeStore(config)
        modes.restore(config)
        _apply_webrtc_config(config.get("webrtc", {}))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(str(exc))
    print(f"Camera configuration: {path}", flush=True)
    if args.check_config:
        for name, cfg in config.items():
            if name != "webrtc" and (cfg.get("enable_zmq") or cfg.get("enable_webrtc")):
                print(name, cfg.get("type", "uvc"), cfg.get("image_shape"), cfg.get("fps", 30),
                      "ZMQ", cfg.get("zmq_port") if cfg.get("enable_zmq") else "-",
                      "WebRTC", cfg.get("webrtc_port") if cfg.get("enable_webrtc") else "-")
        return
    if args.affinity:
        set_performance_mode()
    if os.getenv("TELEIMAGER_RELOAD_UVC", "0") == "1":
        reload_uvc_driver()
    server = ImageServer(config, realsense_enable=args.rs)
    port = int(os.getenv("TELEIMAGER_CONSOLE_PORT", "0"))
    if port:
        from .camera_console import CameraConsole, management_token
        try:
            if WEBRTC_SCHEME != "https":
                raise ValueError("Camera console requires HTTPS")
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(CERT_PEM_PATH, KEY_PEM_PATH)
            profile = {"g1": "G1", "g1d": "G1-D", "cam_config_server": "H2", "h2": "H2"}.get(path.stem, path.stem)
            server.console = CameraConsole(server._sensors, modes, profile, management_token())
        except (OSError, ValueError) as exc:
            logger_mp.error(f"Camera console disabled: {exc}")
    signal.signal(signal.SIGINT, functools.partial(signal_handler, server))
    signal.signal(signal.SIGTERM, functools.partial(signal_handler, server))
    server.start()
    if server.console:
        try:
            asyncio.run(server.console.run(server, server._webrtc_host, port, tls))
        except OSError as exc:
            logger_mp.error(f"Camera console unavailable: {exc}")
    server.wait()
    return server.console and server.console.restarting


def main():
    while _serve():
        # The supplied systemd unit uses Restart=always. Let it relaunch the
        # process, including logging helpers. Standalone runs rebuild in place.
        if os.getenv("TELEIMAGER_SYSTEMD_RESTART") == "1":
            break


if __name__ == "__main__":
    main()
