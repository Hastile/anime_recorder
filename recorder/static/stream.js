// 폰용 WebRTC A/V 스트림. 영상과 소리를 한 PeerConnection으로 받아 동기를 맞춘다.
// 실패하면 기존 WebSocket PCM 오디오로 폴백한다 (소리만).
(() => {
  let pc = null, statsTimer = null, attempts = 0, retry = null, wanted = false;
  const video = () => $("#stream");
  const message = (s) => { text("#audio-state", s); text("#stream-state", s); };

  function stop(reason = "폰 스트림 꺼짐") {
    wanted = false;
    clearTimeout(retry); clearInterval(statsTimer);
    const old = pc; pc = null; old?.close();
    const v = video(); v.pause(); v.srcObject = null;
    document.body.classList.remove("streaming");
    text("#sound", "소리 켜기"); $("#sound").classList.remove("on");
    message(reason);
  }

  async function connect() {
    if (!wanted) return;
    message(attempts ? "다시 연결 중 · " + attempts : "스트림 연결 중…");
    const peer = pc = new RTCPeerConnection();
    peer.addTransceiver("video", {direction: "recvonly"});
    peer.addTransceiver("audio", {direction: "recvonly"});
    peer.ontrack = (e) => {
      if (pc !== peer) return;
      const v = video();
      v.srcObject = e.streams[0];
      v.muted = false;
      v.play().catch(() => {});
      document.body.classList.add("streaming");
      attempts = 0;
      message("스트림 수신 중");
    };
    peer.onconnectionstatechange = () => {
      if (pc !== peer) return;
      if (["failed", "disconnected"].includes(peer.connectionState) && wanted) {
        attempts++;
        message("끊김 · 재연결 대기");
        const old = pc; pc = null; old.close();
        retry = setTimeout(connect, Math.min(5000, 700 * attempts));
      }
    };
    try {
      const offer = await peer.createOffer();
      await peer.setLocalDescription(offer);
      const answer = await api("/api/stream/offer", {method: "POST",
        body: {sdp: peer.localDescription.sdp, type: peer.localDescription.type}});
      if (pc !== peer) return;
      await peer.setRemoteDescription(answer);
      clearInterval(statsTimer);
      statsTimer = setInterval(async () => {
        if (pc !== peer || document.hidden) return;
        try {
          const stats = await peer.getStats();
          let rtt = null, jitter = null;
          stats.forEach((r) => {
            if (r.type === "candidate-pair" && r.state === "succeeded" && r.currentRoundTripTime != null)
              rtt = Math.round(r.currentRoundTripTime * 1000);
            if (r.type === "inbound-rtp" && r.kind === "audio" && r.jitter != null)
              jitter = Math.round(r.jitter * 1000);
          });
          if (rtt != null) message("스트림 · 왕복 " + rtt + " ms" +
            (jitter != null ? " · 지터 " + jitter + " ms" : ""));
        } catch { /* 통계 실패는 무시 */ }
      }, 2000);
    } catch (e) {
      if (pc === peer) pc = null;
      peer.close();
      // 스트림이 안 되면 소리만이라도 기존 PCM으로 폴백
      message("스트림 실패 (" + e.message + ") · 소리만 연결합니다");
      wanted = false;
      window.togglePcmAudio?.();
    }
  }

  click("#sound", () => {
    if (pc || wanted) return stop();
    if (window.pcmActive?.()) return window.togglePcmAudio();
    wanted = true; attempts = 0;
    text("#sound", "소리 끄기"); $("#sound").classList.add("on");
    connect();
  });
  window.addEventListener("pagehide", () => { if (pc) stop(); });
})();
