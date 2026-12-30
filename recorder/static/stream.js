// 폰용 WebRTC A/V 스트림. 영상과 소리를 한 PeerConnection으로 받아 동기를 맞춘다.
// 재생 버튼이 곧 소리 켜기다. 실패하면 기존 WebSocket PCM 오디오로 폴백하되,
// 영상 실패 이유는 화면에 그대로 남긴다 (폴백 메시지에 덮이지 않게).
(() => {
  let pc = null, statsTimer = null, frameTimer = null, attempts = 0, retry = null, wanted = false;
  let connectTimer = null;
  let frameSeen = false, fallbackNote = "";
  const video = () => $("#stream");
  const message = (s) => text("#stream-state", s);

  function chip() {
    const c = $("#sound-chip");
    const v = video();
    if (pc && frameSeen && v.muted) { c.hidden = false; c.textContent = "소리 켜기"; }
    else if (pc || wanted) { c.hidden = false; c.textContent = "스트림 끄기"; }
    else c.hidden = true;
  }

  function stop(reason = "") {
    wanted = false; frameSeen = false; fallbackNote = "";
    clearTimeout(retry); clearTimeout(connectTimer); clearInterval(statsTimer); clearInterval(frameTimer);
    const old = pc; pc = null; old?.close();
    const v = video(); v.pause(); v.srcObject = null;
    document.body.classList.remove("streaming");
    message(reason); chip();
  }

  // 자동재생 정책: 음소거로 먼저 재생해 화면부터 띄우고, 재생이 시작되면
  // 음소거를 푼다. 음소거 해제가 막히면 칩을 눌러 켤 수 있게 남긴다.
  async function playVideo(peer) {
    const v = video();
    v.muted = true;
    try { await v.play(); } catch { /* 프레임이 오면 다시 시도 */ }
    if (pc !== peer) return;
    v.muted = false;
    if (v.paused) { v.muted = true; v.play().catch(() => {}); }
    chip();
  }

  function watchFrames(peer) {
    clearInterval(frameTimer);
    const started = Date.now();
    frameTimer = setInterval(() => {
      if (pc !== peer) return clearInterval(frameTimer);
      const v = video();
      if (v.videoWidth > 0 && v.readyState >= 2) {
        if (!frameSeen) {
          frameSeen = true;
          document.body.classList.add("streaming");
          message(fallbackNote || "스트림 수신 중");
          chip();
        }
        return;
      }
      if (Date.now() - started > 10000) {
        clearInterval(frameTimer);
        const serverError = state?.stream?.error;
        attempts++;
        message("영상이 오지 않습니다" + (serverError ? " · " + serverError : "") +
          (attempts < 3 ? " · 다시 연결합니다" : " · 전용 창을 닫고 다시 재생해 보세요"));
        if (attempts < 3 && wanted) {
          const old = pc; pc = null; old?.close();
          retry = setTimeout(connect, 800);
        }
      }
    }, 500);
  }

  async function connect() {
    if (!wanted) return;
    frameSeen = false;
    message(attempts ? "다시 연결 중 · " + attempts : "스트림 연결 중…");
    const peer = pc = new RTCPeerConnection();
    // 연결이 매달리면(서버 오퍼 처리 지연 등) 표시가 "다시 연결 중 · 1"에서
    // 영원히 멈춘다. 12초 안에 connected가 안 되면 끊고 다시 시도한다.
    clearTimeout(connectTimer);
    connectTimer = setTimeout(() => {
      if (pc !== peer || !wanted || peer.connectionState === "connected") return;
      attempts++;
      message("연결 지연 · 다시 연결합니다");
      pc = null; peer.close();
      retry = setTimeout(connect, Math.min(15000, 1000 * 2 ** Math.min(attempts, 4)));
    }, 12000);
    peer.addTransceiver("video", {direction: "recvonly"});
    peer.addTransceiver("audio", {direction: "recvonly"});
    peer.ontrack = (e) => {
      try { e.receiver.jitterBufferTarget = 0; } catch { /* 미지원 브라우저 */ }
      try { e.receiver.playoutDelayHint = 0; } catch { /* 미지원 브라우저 */ }
      if (pc !== peer) return;
      const v = video();
      // 영상/소리 트랙이 서로 다른 스트림으로 도착할 수 있다. srcObject를
      // 덮어쓰면 먼저 온 소리가 사라지므로 한 MediaStream에 합친다.
      if (!v.srcObject) v.srcObject = new MediaStream();
      if (!v.srcObject.getTracks().includes(e.track)) v.srcObject.addTrack(e.track);
      playVideo(peer);
    };
    let disconnectTimer = null;
    peer.onconnectionstatechange = () => {
      if (pc !== peer) return;
      if (peer.connectionState === "connected") {
        clearTimeout(connectTimer);
        clearTimeout(disconnectTimer);
        attempts = 0;
        return;
      }
      // disconnected는 일시적일 수 있다. 바로 끊으면 10초 간격 재연결
      // 루프가 되므로 8초 유예 후에도 그대로일 때만 다시 붙는다.
      // 영상 자리는 유지한다(srcObject를 비우지 않음).
      const reconnect = () => {
        if (pc !== peer || !wanted) return;
        attempts++;
        message("끊김 · 재연결 대기");
        const old = pc; pc = null; old.close();
        retry = setTimeout(connect, Math.min(15000, 1000 * 2 ** Math.min(attempts, 4)));
      };
      if (peer.connectionState === "failed") reconnect();
      else if (peer.connectionState === "disconnected") {
        clearTimeout(disconnectTimer);
        disconnectTimer = setTimeout(() => {
          if (peer.connectionState === "disconnected") reconnect();
        }, 8000);
      }
    };
    try {
      const offer = await peer.createOffer();
      await peer.setLocalDescription(offer);
      // 후보를 모아서 한 번에 보낸다. 안 모으면 서버가 폰 후보를 몰라
      // prflx 발견에 의존하고 consent 체크가 불안정해진다.
      if (peer.iceGatheringState !== "complete") {
        await Promise.race([
          new Promise((res) => peer.addEventListener("icegatheringstatechange", () => {
            if (peer.iceGatheringState === "complete") res();
          })),
          new Promise((res) => setTimeout(res, 2500)),
        ]);
      }
      const answer = await api("/api/stream/offer", {method: "POST",
        signal: AbortSignal.timeout(10000),
        body: {sdp: peer.localDescription.sdp, type: peer.localDescription.type}});
      if (pc !== peer) return;
      await peer.setRemoteDescription(answer);
      watchFrames(peer);
      clearInterval(statsTimer);
      statsTimer = setInterval(async () => {
        if (pc !== peer || document.hidden || !frameSeen) return;
        try {
          const stats = await peer.getStats();
          let rtt = null, jitter = null, audioBuffer = null;
          stats.forEach((r) => {
            if (r.type === "candidate-pair" && r.state === "succeeded" && r.currentRoundTripTime != null)
              rtt = Math.round(r.currentRoundTripTime * 1000);
            if (r.type === "inbound-rtp" && r.kind === "audio" && r.jitter != null)
              jitter = Math.round(r.jitter * 1000);
            if (r.type === "inbound-rtp" && r.kind === "audio" &&
                r.jitterBufferDelay != null && r.jitterBufferEmittedCount)
              audioBuffer = Math.round(r.jitterBufferDelay / r.jitterBufferEmittedCount * 1000);
            // 자막 오버레이를 영상 지연만큼 늦춰 동기를 맞추는 데 쓴다.
            if (r.type === "inbound-rtp" && r.kind === "video" &&
                r.jitterBufferDelay != null && r.jitterBufferEmittedCount)
              window.streamDelayMs = Math.round(
                r.jitterBufferDelay / r.jitterBufferEmittedCount * 1000) +
                (rtt != null ? Math.round(rtt / 2) : 0);
          });
          if (rtt != null) message("스트림 · 왕복 " + rtt + " ms" +
            (jitter != null ? " · 지터 " + jitter + " ms" : "") +
            (audioBuffer != null ? " · 소리버퍼 " + audioBuffer + " ms" : ""));
        } catch { /* 통계 실패는 무시 */ }
      }, 2000);
    } catch (e) {
      if (pc !== peer) return;  // 워치독/재연결이 이미 새 시도를 시작함
      pc = null;
      peer.close();
      if (wanted && attempts < 5 && (e.name === "TimeoutError" || e.name === "AbortError")) {
        attempts++;
        message("연결 지연 · 다시 연결합니다");
        retry = setTimeout(connect, Math.min(15000, 1000 * 2 ** Math.min(attempts, 4)));
        return;
      }
      // 스트림이 안 되면 소리만이라도 기존 PCM으로 폴백. 이유는 지우지 않는다.
      fallbackNote = "영상 실패 (" + e.message + ") · 소리만 연결됨";
      message(fallbackNote);
      wanted = false;
      if (!window.pcmActive?.()) window.togglePcmAudio?.();
      chip();
    }
  }

  // 재생 버튼 등 사용자 탭에서 호출. 이미 켜져 있으면 아무것도 안 한다.
  window.ensureStream = () => {
    if (pc || wanted) return;
    if (window.pcmActive?.()) return;  // 소리만 폴백 중이면 건드리지 않는다
    wanted = true; attempts = 0; fallbackNote = "";
    connect(); chip();
  };
  window.streamActive = () => !!(pc || wanted);
  click("#sound-chip", () => {
    const v = video();
    if (pc && frameSeen && v.muted) { v.muted = false; v.play().catch(() => {}); chip(); return; }
    if (pc || wanted) return stop();
    window.ensureStream();
  });
  click("#stream", () => {  // 화면을 눌러도 재생/음소거 해제 재시도
    const v = video();
    if (v.srcObject && v.paused) playVideo(pc);
    else if (v.srcObject && v.muted) { v.muted = false; chip(); }
  });
  window.addEventListener("pagehide", () => { if (pc) stop(); });
})();
