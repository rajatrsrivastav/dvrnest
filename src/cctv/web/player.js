// The browser only contacts the dashboard. Each attempt owns its socket,
// peer connection, media URL, timers and fetch via one AbortController.
export function socketURL(path) {
  const url = new URL(path, location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  return url.href;
}

async function webrtc(video, target, signal, fail, expired) {
  const peer = new RTCPeerConnection({ iceServers: [] });
  signal.addEventListener("abort", () => peer.close(), { once: true });
  peer.addTransceiver("video", { direction: "recvonly" });
  peer.ontrack = ({ track }) => {
    if (signal.aborted) return;
    track.onended = fail;
    video.srcObject = new MediaStream([track]);
    video.play().catch(fail);
  };
  peer.onconnectionstatechange = () => {
    if (peer.connectionState === "failed") fail();
  };
  await peer.setLocalDescription(await peer.createOffer());
  // The HTTP SDP endpoint doesn't accept trickled candidates.
  if (peer.iceGatheringState !== "complete") {
    await new Promise(resolve => {
      const timer = setTimeout(resolve, 1500);
      peer.onicegatheringstatechange = () => {
        if (peer.iceGatheringState === "complete") {
          clearTimeout(timer);
          resolve();
        }
      };
    });
  }
  if (signal.aborted) return;
  const res = await fetch("/api/webrtc/" + target, {
    method: "POST", signal, headers: { "Content-Type": "application/sdp" },
    body: peer.localDescription.sdp,
  });
  if (signal.aborted) return;
  if (res.status === 401) return expired();
  if (!res.ok) return fail();
  await peer.setRemoteDescription({ type: "answer", sdp: await res.text() });
}

function mse(video, target, signal, fail, expired) {
  const Source = window.MediaSource || window.ManagedMediaSource;
  const codecs = ["avc1.640029", "avc1.64002A", "avc1.640033", "hvc1.1.6.L153.B0"]
    .filter(c => Source.isTypeSupported(`video/mp4; codecs="${c}"`));
  if (!codecs.length) return fail();

  const media = new Source();
  const url = URL.createObjectURL(media);
  let socket, buffer, bytes = 0;
  const pending = [];
  signal.addEventListener("abort", () => {
    socket?.close();
    URL.revokeObjectURL(url);
    pending.length = 0;
  }, { once: true });

  function drain() {
    if (signal.aborted || !buffer || buffer.updating) return;
    try {
      const ranges = buffer.buffered;
      if (ranges.length) {
        const end = ranges.end(ranges.length - 1);
        if (end - video.currentTime > 2) video.currentTime = end - 0.35;
        if (end - ranges.start(0) > 10) {
          buffer.remove(0, end - 5);
          return;
        }
      }
      if (pending.length) {
        const part = pending.shift();
        bytes -= part.byteLength;
        buffer.appendBuffer(part);
      }
    } catch { fail(); }
  }

  media.addEventListener("sourceopen", () => {
    socket = new WebSocket(socketURL("/api/mse/" + target));
    socket.binaryType = "arraybuffer";
    socket.onopen = () => socket.send(JSON.stringify({ type: "mse", value: codecs.join(",") }));
    socket.onclose = event => {
      if (signal.aborted) return;
      if (event.code === 4401) expired();
      else fail();
    };
    socket.onmessage = ({ data }) => {
      if (signal.aborted) return;
      try {
        if (typeof data === "string") {
          const msg = JSON.parse(data);
          if (msg.type !== "mse" || buffer) return fail();
          buffer = media.addSourceBuffer(msg.value);
          buffer.addEventListener("updateend", drain, { signal });
          buffer.addEventListener("error", fail, { signal });
        } else {
          bytes += data.byteLength;
          if (!buffer || bytes > 8 * 1024 * 1024 || pending.length > 160) return fail();
          pending.push(data);
          drain();
        }
      } catch { fail(); }
    };
  }, { once: true, signal });
  video.disableRemotePlayback = true;
  video.src = url;
  video.play().catch(fail);
}

// Prefer HD in the detail view, but keep it usable on sub-stream-only DVRs.
export function playStream(video, channel, hd, status, expired, mi = false) {
  // Tailscale Serve forwards HTTP and WebSocket traffic. Its clients cannot
  // reach the peer connection listener bound to this computer's loopback.
  const remote = location.hostname?.endsWith(".ts.net");
  let active, retry, failures = 0;
  function stop() {
    clearTimeout(retry);
    active?.abort();
    video.pause();
    video.srcObject = null;
    video.removeAttribute("src");
    video.load();
  }

  function start(useHD, useMSE) {
    active = new AbortController();
    const { signal } = active;
    const target = Number(channel) + "?hd=" + useHD;
    const quality = mi ? "Mi Home" : useHD ? "HD" : "SD";
    const mode = useMSE ? "MSE" : "WebRTC";
    status("Connecting · " + quality, false);

    function fail() {
      if (signal.aborted) return;
      stop();
      if (!useMSE) retry = setTimeout(() => start(useHD, true), 0);
      else if (useHD) retry = setTimeout(() => start(false, remote), 0);
      else {
        status("No video · Retrying", false);
        retry = setTimeout(() => start(hd, remote), Math.min(30000, (mi ? 5000 : 1500) * 2 ** failures++));
      }
    }

    // The WebRTC clock can advance while the last decoded image stays frozen.
    // Ask for one presented frame per check, even on high-frame-rate cameras.
    let lastFrame = performance.now(), lastTime = -1, frameRequest, ready = false;
    function presented() {
      frameRequest = undefined;
      if (signal.aborted) return;
      if (!ready) status(quality + " · " + mode, true);
      ready = true;
      lastFrame = performance.now();
      failures = 0;
    }
    function sample() {
      if (video.requestVideoFrameCallback) {
        if (frameRequest == null) frameRequest = video.requestVideoFrameCallback(presented);
      } else if (video.readyState >= 2 && !video.paused && video.currentTime !== lastTime) {
        lastTime = video.currentTime;
        presented();
      }
    }
    sample();
    const watch = setInterval(() => {
      sample();
      if (performance.now() - lastFrame <= 9000) return;
      // Browsers may suppress frame presentation in background tabs or offscreen.
      const rect = video.getBoundingClientRect?.();
      if (video.ownerDocument?.hidden || rect?.bottom <= 0 || rect?.top >= window.innerHeight) {
        lastFrame = performance.now();
      } else fail();
    }, 750);
    signal.addEventListener("abort", () => {
      clearInterval(watch);
      if (frameRequest != null) video.cancelVideoFrameCallback(frameRequest);
    }, { once: true });
    video.addEventListener("error", fail, { signal });
    if (!useMSE) webrtc(video, target, signal, fail, expired).catch(fail);
    else {
      try { mse(video, target, signal, fail, expired); }
      catch { fail(); }
    }
  }
  start(hd, remote);
  return stop;
}
