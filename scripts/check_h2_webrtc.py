"""H2 deployment probe. Use synthetic video by default or a local camera's /offer."""

import argparse
import asyncio
import sys
from importlib.metadata import PackageNotFoundError, version


# A self-test between identical aiortc peers alone cannot detect Chrome incompatibility.
TESTED = {"aiortc": "1.15.0", "cryptography": "46.0.7", "pyOpenSSL": "25.3.0"}


def check_stack():
    errors = []
    for package, wanted in TESTED.items():
        try:
            installed = version(package)
        except PackageNotFoundError:
            installed = "missing"
        if installed != wanted:
            errors.append(f"{package}={installed} (expected {wanted})")
    if errors:
        raise RuntimeError("unverified H2 WebRTC dependencies: " + ", ".join(errors)
                           + '\nIn the teleimager environment run: '
                           + 'python -m pip install -e "teleop/teleimager[server]"')
    from cryptography.hazmat.backends.openssl.backend import backend

    openssl = backend.openssl_version_text()
    print("WebRTC:", ", ".join(f"{p}={v}" for p, v in TESTED.items()), openssl)
    if not openssl.startswith("OpenSSL 3."):
        raise RuntimeError("unexpected DTLS backend. Install the tested cryptography wheel.")


async def camera_answer(port, offer):
    import aiohttp
    from aiortc import RTCSessionDescription

    # A self-signed certificate is expected on loopback. Never follow redirects.
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"https://127.0.0.1:{port}/offer",
            json={"sdp": offer.sdp, "type": offer.type, "codec": "h264"},
            ssl=False, allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise RuntimeError(f"/offer returned HTTP {response.status}")
            body = await response.json()
            if body.get("type") != "answer" or not body.get("sdp"):
                raise RuntimeError("invalid WebRTC answer")
            return RTCSessionDescription(sdp=body["sdp"], type="answer")


async def probe(port=None, timeout=12):
    from aiortc import (RTCConfiguration, RTCPeerConnection, RTCRtpSender,
                        VideoStreamTrack)

    config = RTCConfiguration(iceServers=[])
    receiver = RTCPeerConnection(config)
    sender = None if port else RTCPeerConnection(config)
    video = receiver.addTransceiver("video", direction="recvonly")
    stage = "H.264 offer"

    async def receive():
        nonlocal stage
        codecs = [c for c in RTCRtpSender.getCapabilities("video").codecs
                  if c.mimeType.lower() == "video/h264"]
        if not codecs:
            raise RuntimeError("H.264 encoder unavailable")
        video.setCodecPreferences(codecs)
        await receiver.setLocalDescription(await receiver.createOffer())
        offer = receiver.localDescription
        stage = "camera /offer" if port else "synthetic answer"
        if sender:
            sender.addTrack(VideoStreamTrack())
            await sender.setRemoteDescription(offer)
            await sender.setLocalDescription(await sender.createAnswer())
            answer = sender.localDescription
        else:
            answer = await camera_answer(port, offer)
        await receiver.setRemoteDescription(answer)
        stage = "first video frame"
        if video.receiver.track is None:
            raise RuntimeError("no video track negotiated")
        return await video.receiver.track.recv()

    try:
        try:
            frame = await asyncio.wait_for(receive(), timeout)
        except Exception as exc:
            reason = "timeout" if isinstance(exc, asyncio.TimeoutError) else str(exc)
            raise RuntimeError(
                f"{stage}: {reason}, ICE={receiver.iceConnectionState}, "
                f"DTLS={video.receiver.transport.state}"
            ) from exc
        if video.receiver.transport.state != "connected":
            raise RuntimeError("DTLS disconnected before verification")
        print(f"OK {port or 'synthetic'}: ICE={receiver.iceConnectionState}, "
              f"DTLS=connected, H.264 {frame.width}x{frame.height}")
    finally:
        await receiver.close()
        if sender:
            await sender.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, help="Teleimager HTTPS port on 127.0.0.1")
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("invalid port")
    try:
        check_stack()
        asyncio.run(probe(args.port))
    except Exception as exc:
        sys.exit(f"H2 WebRTC check failed: {exc}")


if __name__ == "__main__":
    main()
