#!/usr/bin/env python3
"""Serve a temporary two-camera WebRTC promotional video recorder."""

from __future__ import annotations

import argparse
import json
import os
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ALLOWED_CAMERA_PORTS = {60001, 60004}
DOWNLOAD_ROOT = Path("/tmp/promo-video-recorder")

INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>双机位宣传视频录制</title>
  <style>
    :root {
      color-scheme: dark;
      font-family: Inter, "Microsoft YaHei", Arial, sans-serif;
      background: #07121c;
      color: #f4f8fb;
    }
    * { box-sizing: border-box; }
    html, body { width: 100%; min-height: 100%; margin: 0; }
    body { background: #07121c; }
    button { font: inherit; }
    .app { min-height: 100vh; display: grid; grid-template-rows: auto auto auto; align-content: start; }
    .topbar {
      min-height: 68px;
      padding: 14px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 20px;
      border-bottom: 1px solid #284459;
      background: #0b2030;
    }
    .title h1 { margin: 0; font-size: 20px; letter-spacing: 0; }
    .title p { margin: 5px 0 0; color: #9fc0d4; font-size: 13px; }
    .stream-states { display: flex; gap: 18px; color: #a9c6d7; font-size: 13px; }
    .stream-state { display: inline-flex; align-items: center; gap: 7px; white-space: nowrap; }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: #7890a0; }
    .stream-state.ready .dot { background: #37e68a; box-shadow: 0 0 0 3px #37e68a20; }
    .stream-state.error .dot { background: #ff5578; }
    .stage {
      position: relative;
      width: 100%;
      aspect-ratio: 32 / 9;
      display: grid;
      place-items: center;
      overflow: hidden;
      background: #02070b;
    }
    #recordCanvas { display: block; width: 100%; height: 100%; object-fit: contain; background: #000; }
    .divider { position: absolute; inset: 0 auto 0 50%; width: 1px; background: #ffffff35; pointer-events: none; }
    .camera-labels { position: absolute; inset: 16px 18px auto; display: flex; justify-content: space-between; pointer-events: none; }
    .camera-labels span { padding: 7px 10px; background: #04111bd9; border: 1px solid #45677d; font-size: 13px; }
    .recording-badge {
      position: absolute;
      top: 16px;
      left: 50%;
      transform: translateX(-50%);
      display: none;
      align-items: center;
      gap: 8px;
      padding: 7px 12px;
      background: #a90e2de8;
      font-weight: 700;
      font-size: 13px;
    }
    .recording .recording-badge { display: flex; }
    .recording-badge i { width: 8px; height: 8px; border-radius: 50%; background: #fff; animation: blink 1s steps(1) infinite; }
    @keyframes blink { 50% { opacity: .25; } }
    .empty-state { position: absolute; color: #90a9b8; text-align: center; pointer-events: none; }
    .empty-state strong { display: block; color: #d7e6ee; margin-bottom: 7px; }
    .controls {
      min-height: 82px;
      padding: 14px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 20px;
      border-top: 1px solid #284459;
      background: #0b2030;
    }
    .record-info { display: flex; align-items: baseline; gap: 12px; min-width: 210px; }
    #timer { font-variant-numeric: tabular-nums; font-size: 24px; font-weight: 750; }
    #message { color: #9fc0d4; font-size: 13px; }
    #message.error { color: #ff8199; }
    .actions { display: flex; gap: 10px; }
    .action {
      height: 44px;
      padding: 0 18px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 9px;
      border: 1px solid #38bdf8;
      border-radius: 5px;
      color: #eaf8ff;
      background: #0879a9;
      cursor: pointer;
      font-weight: 700;
    }
    .action:disabled { opacity: .42; cursor: not-allowed; }
    .action.stop { border-color: #ff5578; background: #8e1532; }
    .record-icon { width: 12px; height: 12px; border-radius: 50%; background: currentColor; }
    .stop-icon { width: 12px; height: 12px; background: currentColor; }
    .source-videos { position: fixed; width: 1px; height: 1px; overflow: hidden; opacity: 0; pointer-events: none; }
    @media (max-width: 720px) {
      .topbar, .controls { padding-left: 14px; padding-right: 14px; }
      .topbar { align-items: flex-start; }
      .stream-states { flex-direction: column; gap: 6px; }
      .controls { flex-wrap: wrap; }
      .actions { width: 100%; }
      .action { flex: 1; }
    }
  </style>
</head>
<body>
  <main class="app" id="app">
    <header class="topbar">
      <div class="title"><h1>双机位宣传视频录制</h1><p>头部相机与右腕相机，左右各占一半，保存为 MP4</p></div>
      <div class="stream-states">
        <span class="stream-state" id="headState"><i class="dot"></i>头部相机连接中</span>
        <span class="stream-state" id="wristState"><i class="dot"></i>右腕相机连接中</span>
      </div>
    </header>
    <section class="stage" id="stage">
      <canvas id="recordCanvas" width="1920" height="540"></canvas>
      <div class="divider"></div>
      <div class="camera-labels"><span>头部相机</span><span>右腕相机</span></div>
      <div class="recording-badge"><i></i><span id="recordingTime">REC 00:00</span></div>
      <div class="empty-state" id="emptyState"><strong>正在连接相机</strong><span>两路画面就绪后即可开始录制</span></div>
    </section>
    <footer class="controls">
      <div class="record-info"><strong id="timer">00:00</strong><span id="message">等待两路相机</span></div>
      <div class="actions">
        <button class="action" id="startButton" type="button" disabled><i class="record-icon"></i>开始录制</button>
        <button class="action stop" id="stopButton" type="button" disabled><i class="stop-icon"></i>结束并保存</button>
      </div>
    </footer>
    <div class="source-videos">
      <video id="headVideo" autoplay playsinline muted></video>
      <video id="wristVideo" autoplay playsinline muted></video>
    </div>
  </main>
  <script>
    const CAMERAS = [
      { port: 60001, video: document.querySelector('#headVideo'), state: document.querySelector('#headState') },
      { port: 60004, video: document.querySelector('#wristVideo'), state: document.querySelector('#wristState') },
    ];
    const app = document.querySelector('#app');
    const canvas = document.querySelector('#recordCanvas');
    const context = canvas.getContext('2d', { alpha: false });
    const emptyState = document.querySelector('#emptyState');
    const startButton = document.querySelector('#startButton');
    const stopButton = document.querySelector('#stopButton');
    const timer = document.querySelector('#timer');
    const recordingTime = document.querySelector('#recordingTime');
    const message = document.querySelector('#message');
    const peers = [];
    let mediaRecorder = null;
    let recordedChunks = [];
    let startedAt = 0;
    let timerHandle = null;

    function setMessage(text, error = false) {
      message.textContent = text;
      message.classList.toggle('error', error);
    }

    function updateReadyState() {
      const ready = CAMERAS.every(camera => camera.video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA);
      startButton.disabled = !ready || Boolean(mediaRecorder);
      emptyState.style.display = ready ? 'none' : '';
      if (ready && !mediaRecorder) setMessage('两路画面已就绪');
    }

    async function connectCamera(camera) {
      const peer = new RTCPeerConnection({ sdpSemantics: 'unified-plan' });
      peers.push(peer);
      peer.addTransceiver('video', { direction: 'recvonly' });
      peer.addEventListener('track', event => {
        if (event.track.kind !== 'video') return;
        camera.video.srcObject = event.streams[0];
        camera.video.play().catch(() => {});
      });
      peer.addEventListener('connectionstatechange', () => {
        const ready = ['connected', 'completed'].includes(peer.connectionState);
        camera.state.classList.toggle('ready', ready);
        camera.state.classList.toggle('error', ['failed', 'disconnected', 'closed'].includes(peer.connectionState));
        camera.state.lastChild.textContent = ready
          ? (camera.port === 60001 ? '头部相机已连接' : '右腕相机已连接')
          : (camera.port === 60001 ? '头部相机连接中' : '右腕相机连接中');
      });
      const offer = await peer.createOffer();
      await peer.setLocalDescription(offer);
      if (peer.iceGatheringState !== 'complete') {
        await new Promise(resolve => {
          const listener = () => {
            if (peer.iceGatheringState !== 'complete') return;
            peer.removeEventListener('icegatheringstatechange', listener);
            resolve();
          };
          peer.addEventListener('icegatheringstatechange', listener);
        });
      }
      const response = await fetch('/api/offer', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ port: camera.port, sdp: peer.localDescription.sdp, type: peer.localDescription.type }),
      });
      const answer = await response.json();
      if (!response.ok) throw new Error(answer.error || `相机 ${camera.port} 连接失败`);
      await peer.setRemoteDescription(answer);
    }

    function drawContain(video, x, y, width, height) {
      context.fillStyle = '#000';
      context.fillRect(x, y, width, height);
      if (!video.videoWidth || !video.videoHeight) {
        return;
      }
      const scale = Math.min(width / video.videoWidth, height / video.videoHeight);
      const targetWidth = video.videoWidth * scale;
      const targetHeight = video.videoHeight * scale;
      const targetX = x + (width - targetWidth) / 2;
      const targetY = y + (height - targetHeight) / 2;
      context.drawImage(video, targetX, targetY, targetWidth, targetHeight);
    }

    function renderFrame() {
      drawContain(CAMERAS[0].video, 0, 0, canvas.width / 2, canvas.height);
      drawContain(CAMERAS[1].video, canvas.width / 2, 0, canvas.width / 2, canvas.height);
      requestAnimationFrame(renderFrame);
    }

    function createRecorder(stream) {
      const candidates = [
        'video/mp4;codecs=avc1.42E01E',
        'video/mp4',
        'video/webm;codecs=vp9',
        'video/webm;codecs=vp8',
        'video/webm',
      ];
      for (const mimeType of candidates) {
        if (!MediaRecorder.isTypeSupported(mimeType)) continue;
        try {
          return new MediaRecorder(stream, { mimeType, videoBitsPerSecond: 12_000_000 });
        } catch (_) {}
      }
      return new MediaRecorder(stream, { videoBitsPerSecond: 12_000_000 });
    }

    function downloadFile(url, filename) {
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
    }

    async function prepareMp4Download(blob) {
      const nativeMp4 = blob.type.toLowerCase().startsWith('video/mp4');
      setMessage(nativeMp4
        ? `正在保存 MP4，大小 ${(blob.size / 1024 / 1024).toFixed(1)} MB`
        : `正在转换 MP4，原始视频 ${(blob.size / 1024 / 1024).toFixed(1)} MB`);
      const response = await fetch('/api/convert', {
        method: 'POST',
        headers: { 'Content-Type': blob.type || 'video/webm' },
        body: blob,
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(payload.error || 'MP4 转换失败');
      }
      return response.json();
    }

    function elapsedText() {
      const seconds = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
      return `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
    }

    function updateTimer() {
      const value = elapsedText();
      timer.textContent = value;
      recordingTime.textContent = `REC ${value}`;
    }

    startButton.addEventListener('click', () => {
      const stream = canvas.captureStream(30);
      recordedChunks = [];
      mediaRecorder = createRecorder(stream);
      mediaRecorder.addEventListener('dataavailable', event => {
        if (event.data.size) recordedChunks.push(event.data);
      });
      mediaRecorder.addEventListener('stop', async () => {
        const sourceMimeType = mediaRecorder.mimeType || 'video/webm';
        const sourceBlob = new Blob(recordedChunks, { type: sourceMimeType });
        const date = new Date();
        const stamp = [
          date.getFullYear(),
          String(date.getMonth() + 1).padStart(2, '0'),
          String(date.getDate()).padStart(2, '0'),
          '-',
          String(date.getHours()).padStart(2, '0'),
          String(date.getMinutes()).padStart(2, '0'),
          String(date.getSeconds()).padStart(2, '0'),
        ].join('');
        try {
          const prepared = await prepareMp4Download(sourceBlob);
          downloadFile(prepared.download_url, prepared.filename || `promo-dual-${stamp}.mp4`);
          setMessage(`MP4 已保存，大小 ${(prepared.size / 1024 / 1024).toFixed(1)} MB`);
        } catch (error) {
          setMessage(error.message, true);
        } finally {
          mediaRecorder = null;
          app.classList.remove('recording');
          startButton.disabled = false;
          stopButton.disabled = true;
        }
      });
      mediaRecorder.start(1000);
      startedAt = Date.now();
      updateTimer();
      timerHandle = setInterval(updateTimer, 250);
      app.classList.add('recording');
      startButton.disabled = true;
      stopButton.disabled = false;
      setMessage(`正在录制 ${canvas.width} × ${canvas.height} / 30 FPS / MP4`);
    });

    stopButton.addEventListener('click', () => {
      if (!mediaRecorder || mediaRecorder.state === 'inactive') return;
      clearInterval(timerHandle);
      mediaRecorder.stop();
      stopButton.disabled = true;
      setMessage('正在生成视频文件');
    });

    CAMERAS.forEach(camera => {
      camera.video.addEventListener('loadeddata', updateReadyState);
      camera.video.addEventListener('playing', updateReadyState);
    });

    Promise.all(CAMERAS.map(connectCamera)).catch(error => {
      setMessage(error.message, true);
      emptyState.querySelector('strong').textContent = '相机连接失败';
      emptyState.querySelector('span').textContent = error.message;
    });
    renderFrame();
    window.addEventListener('beforeunload', () => peers.forEach(peer => peer.close()));
  </script>
</body>
</html>
"""


class RecorderHandler(BaseHTTPRequestHandler):
    camera_host = "127.0.0.1"

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/health":
            self._json({"ok": True, "camera_ports": sorted(ALLOWED_CAMERA_PORTS)})
            return
        if path.startswith("/api/download/"):
            self._send_download(path.rsplit("/", 1)[-1])
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/offer":
            self._proxy_offer()
            return
        if path == "/api/convert":
            self._convert_to_mp4()
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def _proxy_offer(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                raise ValueError("无效的 WebRTC 握手数据")
            payload = json.loads(self.rfile.read(length))
            port = int(payload.get("port", 0))
            if port not in ALLOWED_CAMERA_PORTS:
                raise ValueError("不允许访问该相机端口")
            offer = json.dumps({"sdp": payload.get("sdp", ""), "type": payload.get("type", "offer")}).encode()
            request = urllib.request.Request(
                f"https://{self.camera_host}:{port}/offer",
                data=offer,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(request, timeout=15, context=context) as response:
                answer = response.read()
            self._send(answer, "application/json; charset=utf-8")
        except (ValueError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except (OSError, urllib.error.URLError, urllib.error.HTTPError) as exc:
            self._json({"error": f"相机 WebRTC 握手失败: {exc}"}, HTTPStatus.BAD_GATEWAY)

    def _convert_to_mp4(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 2 * 1024 * 1024 * 1024:
                raise ValueError("录制文件为空或超过 2 GB")
            DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)
            self._cleanup_downloads()
            source_is_mp4 = self.headers.get("Content-Type", "").lower().startswith("video/mp4")
            filename = f"promo-dual-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.mp4"
            output_path = DOWNLOAD_ROOT / filename
            with tempfile.TemporaryDirectory(prefix="promo-recorder-") as temp_dir:
                source_path = Path(temp_dir) / ("recording.mp4" if source_is_mp4 else "recording.webm")
                remaining = length
                with open(source_path, "wb") as source_file:
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("录制文件上传不完整")
                        source_file.write(chunk)
                        remaining -= len(chunk)
                if source_is_mp4:
                    os.replace(source_path, output_path)
                else:
                    result = subprocess.run(
                        [
                            "/usr/bin/ffmpeg",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-y",
                            "-i",
                            str(source_path),
                            "-an",
                            "-c:v",
                            "libx264",
                            "-preset",
                            "veryfast",
                            "-crf",
                            "18",
                            "-pix_fmt",
                            "yuv420p",
                            "-movflags",
                            "+faststart",
                            str(output_path),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=3600,
                        check=False,
                    )
                    if result.returncode:
                        detail = result.stderr.strip().splitlines()
                        raise RuntimeError(detail[-1] if detail else "ffmpeg 转换失败")
                self._json(
                    {
                        "ok": True,
                        "filename": filename,
                        "download_url": f"/api/download/{filename}",
                        "size": output_path.stat().st_size,
                    }
                )
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            self._json({"error": f"MP4 转换失败: {exc}"}, HTTPStatus.BAD_REQUEST)

    def _send_download(self, filename: str) -> None:
        if not filename.startswith("promo-dual-") or not filename.endswith(".mp4") or Path(filename).name != filename:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        file_path = DOWNLOAD_ROOT / filename
        if not file_path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        with file_path.open("rb") as source_file:
            length = file_path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(length))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while chunk := source_file.read(1024 * 1024):
                self.wfile.write(chunk)

    @staticmethod
    def _cleanup_downloads() -> None:
        cutoff = time.time() - 6 * 60 * 60
        for file_path in DOWNLOAD_ROOT.glob("promo-dual-*.mp4"):
            try:
                if file_path.stat().st_mtime < cutoff:
                    file_path.unlink()
            except OSError:
                pass

    def _json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

    def _send(self, body: bytes, content_type: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


    def log_message(self, format: str, *args: object) -> None:
        print(f"{self.client_address[0]} - {format % args}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18100)
    parser.add_argument("--camera-host", default="127.0.0.1")
    args = parser.parse_args()

    RecorderHandler.camera_host = args.camera_host
    server = ThreadingHTTPServer((args.host, args.port), RecorderHandler)
    print(f"双机位宣传视频录制: http://{args.host}:{args.port}/")
    print("摄像头: 60001（头部） + 60004（右腕）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
