// 사용자 탭 안에서 AudioContext를 열어 모바일 자동재생 제한을 지킨다.
(() => {
  let ctx, socket, next = 0, timer, retry, rate, rtt, last, losses = 0, attempts = 0;
  const message = s => { text("#audio-state",s); text("#stream-state",s); };
  function stop(reason="폰 오디오 꺼짐") {
    clearTimeout(retry); clearInterval(timer);
    const old = socket; socket = null; old?.close();
    ctx?.close(); ctx = null; next = 0;
    text("#sound","소리 켜기"); $("#sound").classList.remove("on"); message(reason);
    document.body.classList.remove("streaming");
  }
  function connect() {
    if (!ctx) return;
    message(attempts ? "다시 연결 중 · "+attempts : "연결 중…");
    const ws = socket = new WebSocket((location.protocol==="https:"?"wss://":"ws://")+location.host+"/api/audio");
    ws.binaryType = "arraybuffer";
    last = performance.now(); rtt = null; next = 0;
    ws.onopen = () => ws.send(JSON.stringify({token}));
    ws.onmessage = ({data}) => {
      if (socket!==ws) return;
      if (typeof data === "string") {
        const m = JSON.parse(data);
        if (m.error) return stop(m.error);
        if (m.ended) return stop("전용 창이 닫혀 수신을 종료했습니다");
        if (m.pong != null) rtt = performance.now()-m.pong;
        if (m.rate) rate = m.rate;
        return;
      }
      last = performance.now(); attempts = 0;
      if (ctx.state!=="running") return stop("오디오가 중단됐습니다. 다시 켜 주세요");
      const now = ctx.currentTime;
      if (next-now > .16) {losses++; return;}
      if (next < now) {if (next) losses++; next = now + .05;}
      const pcm = new Int16Array(data);
      const buf = ctx.createBuffer(2,pcm.length/2,rate);
      for (let c=0;c<2;c++) {
        const channel = buf.getChannelData(c);
        for (let i=0;i<channel.length;i++) channel[i] = pcm[2*i+c]/32768;
      }
      const source = ctx.createBufferSource();
      source.buffer = buf; source.connect(ctx.destination); source.start(next);
      next += buf.duration;
    };
    timer = setInterval(() => {
      if (performance.now()-last > 4500) {ws.close(); return;}
      if (ws.readyState!==WebSocket.OPEN) return;
      const latency = Math.round((rtt||0)/2 + 1000*(Math.max(0,next-ctx.currentTime)+(ctx.baseLatency||0)+(ctx.outputLatency||0)) + 20);
      ws.send(JSON.stringify({ping:performance.now(),latency_ms:latency}));
      if (next) message((rtt===null?"수신 중":"약 "+latency+" ms")+" · 끊김 "+losses);
    },1000);
    ws.onclose = e => {
      if (socket!==ws) return;
      clearInterval(timer);
      if (e.code===1000 && !state?.audio?.checking && !state?.browser?.alive) {
        stop("전용 브라우저가 닫혔습니다"); return;
      }
      if (e.code===4401) {stop("인증이 필요합니다"); askToken(); return;}
      losses++; attempts++;
      message("끊김 · 재연결 대기");
      retry = setTimeout(connect,Math.min(5000,500*attempts));
    };
  }
  window.pcmActive = () => !!ctx;
  window.togglePcmAudio = async () => {
    if (ctx) return stop();
    try {
      ctx = new (window.AudioContext || window.webkitAudioContext)({latencyHint:"interactive"});
      await ctx.resume();
      if (!ctx) return;
      attempts=losses=0;
      text("#sound","소리 끄기"); $("#sound").classList.add("on");
      connect();
    } catch(e) {stop(e.message);}
  };
  window.addEventListener("pagehide",() => stop());
})();
