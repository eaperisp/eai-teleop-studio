// Receive-only player shared with the local Unitask Studio web client.
// One receive-only connection per visible camera. No local media or external ICE servers.
const LiveVideo = (() => {
  function sample(reports, video, presented, now) {
    const list = [...reports.values()];
    const inbound = list.find(r => r.type === "inbound-rtp" && (r.kind || r.mediaType) === "video");
    const transport = reports.get(inbound?.transportId);
    const pair = reports.get(transport?.selectedCandidatePairId) ||
      list.find(r => r.type === "candidate-pair" && r.state === "succeeded" && r.nominated);
    const quality = video.getVideoPlaybackQuality?.();
    return {
      now, ssrc: inbound?.ssrc,
      shown: quality?.totalVideoFrames ? quality.totalVideoFrames - quality.droppedVideoFrames : presented,
      total: quality?.totalVideoFrames, dropped: quality?.droppedVideoFrames,
      frames: inbound?.framesReceived, bytes: inbound?.bytesReceived,
      received: inbound?.packetsReceived, lost: inbound?.packetsLost,
      codec: reports.get(inbound?.codecId)?.mimeType?.split("/")[1],
      rtt: Number.isFinite(pair?.currentRoundTripTime) ? Math.round(pair.currentRoundTripTime * 1000) : null,
    };
  }

  function metrics(previous, current) {
    const result = {transport: "WebRTC", rtt: current.rtt, codec: current.codec};
    if (!previous || current.now <= previous.now || current.ssrc !== previous.ssrc) return result;
    const seconds = (current.now - previous.now) / 1000;
    const delta = name => current[name] - previous[name];
    const rate = name => delta(name) >= 0 ? delta(name) / seconds : null;
    result.playing = rate("shown");
    result.received = rate("frames");
    result.mbps = delta("bytes") >= 0 ? rate("bytes") * 8 / 1e6 : null;
    if (delta("total") > 0 && delta("dropped") >= 0 && delta("dropped") <= delta("total")) {
      result.dropped = 100 * delta("dropped") / delta("total");
    }
    // Late RTP packets may decrease the cumulative loss counter.
    const missed = Math.max(0, delta("lost"));
    const packets = delta("received") + missed;
    if (packets > 0 && delta("received") >= 0) result.lost = 100 * missed / packets;
    return result;
  }

  async function negotiate(pc, endpoint, preferred, signal, preview) {
    pc.addTransceiver("video", {direction: "recvonly"});
    await pc.setLocalDescription(await pc.createOffer());
    if (pc.iceGatheringState !== "complete" && !signal.aborted) {
      await new Promise(resolve => {
        pc.onicegatheringstatechange = () => {
          if (pc.iceGatheringState === "complete") resolve();
        };
        signal.addEventListener("abort", resolve, {once: true});
      });
    }
    if (signal.aborted) return;
    const {type, sdp} = pc.localDescription;
    const h264 = /a=rtpmap:\d+ H264\//i.test(sdp);
    const vp8 = /a=rtpmap:\d+ VP8\//i.test(sdp);
    if (!h264 && !vp8) throw new Error("浏览器没有可用的视频解码器");
    const codec = h264 && (!vp8 || preferred?.toLowerCase() !== "vp8") ? "h264" : "vp8";
    const response = await fetch(endpoint + "/webrtc/offer", {
      method: "POST", signal, cache: "no-store", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({type, sdp, codec, preview}),
    });
    if (!response.ok) throw new Error("视频协商失败（" + response.status + "）");
    const answer = await response.json();
    if (!signal.aborted) await pc.setRemoteDescription(answer);
  }

  // Resolves on stop, rejects on failure so the caller can switch just this camera to JPEG.
  async function receive(image, endpoint, preferred, signal, onFrame, preview) {
    if (signal.aborted) return;
    if (!globalThis.RTCPeerConnection) throw new Error("浏览器不支持 WebRTC");
    const pc = new RTCPeerConnection({iceServers: []});
    const session = new AbortController();
    const video = document.createElement("video");
    video.className = image.className;
    video.setAttribute("aria-label", image.alt);
    video.autoplay = video.muted = video.playsInline = true;
    image.after(video);
    let timer, startup, callback, stop;
    try {
      await new Promise((resolve, reject) => {
        stop = resolve;
        signal.addEventListener("abort", stop, {once: true});
        startup = setTimeout(() => reject(new Error("等待首帧超时")), 15000);
        let presented, last, lastProgress, previous;
        const frame = (_, metadata) => {
          presented = metadata.presentedFrames;
          if (!session.signal.aborted) callback = video.requestVideoFrameCallback(frame);
        };
        if (video.requestVideoFrameCallback) callback = video.requestVideoFrameCallback(frame);
        pc.onconnectionstatechange = () => {
          if (pc.connectionState === "failed") reject(new Error("WebRTC 连接中断"));
        };
        pc.ontrack = event => {
          if (event.track.kind !== "video" || session.signal.aborted) return;
          event.track.onended = () => reject(new Error("视频流已结束"));
          video.srcObject = event.streams[0] || new MediaStream([event.track]);
          video.play().catch(reject);
        };
        video.onerror = () => reject(new Error("浏览器视频解码失败"));
        video.onplaying = () => {
          if (timer || session.signal.aborted) return;
          clearTimeout(startup);
          lastProgress = performance.now();
          onFrame({transport: "WebRTC"});
          const tick = async () => {
            let reports;
            try { reports = await pc.getStats(); } catch { reports = new Map(); }
            if (session.signal.aborted) return;
            const current = sample(reports, video, presented, performance.now());
            const progress = current.shown ?? video.currentTime;
            if (progress !== last) lastProgress = current.now;
            last = progress;
            if (current.now - lastProgress > 3500) return reject(new Error("画面停止更新"));
            onFrame({...metrics(previous, current), width: video.videoWidth, height: video.videoHeight});
            previous = current;
          };
          timer = setInterval(tick, 1000);
          tick();
        };
        negotiate(pc, endpoint, preferred, session.signal, preview).catch(reject);
      });
    } finally {
      session.abort();
      signal.removeEventListener("abort", stop);
      clearTimeout(startup);
      clearInterval(timer);
      if (callback !== undefined) video.cancelVideoFrameCallback(callback);
      pc.close();
      video.srcObject = null;
      video.remove();
    }
  }

  return {receive, metrics, sample};
})();
