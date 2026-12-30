"""폰용 WebRTC A/V 스트림.

영상은 전용 브라우저 페이지의 CDP screencast(JPEG 프레임)로 받고, 소리는
VB-CABLE 캡처 PCM으로 받는다. 둘을 같은 PeerConnection의 오디오/비디오
트랙으로 보내고, 캡처 시각을 같은 원점 기준 pts로 찍어 A/V 동기를 맞춘다.

캡처 방식 선택 근거:
- OBS 창 캡처 재사용: OBS 인코더/가상카메라를 건드려 녹화와 충돌할 수 있다.
- Windows 창 캡처(mss 등): hide_window의 화면 밖 창은 캡처가 안 된다.
- getDisplayMedia 탭 캡처: 권한 선택창이 필요하고 전용 창에 손이 간다.
- CDP screencast: 페이지 렌더링을 직접 받으므로 화면 밖 창에서도 동작하고
  (anti-throttle 옵션으로 렌더링 유지), OBS 캡처와 완전히 분리된다.

PC 스피커 무음 원칙은 그대로다. 오디오는 기존과 같은 CABLE Output에서만
읽고, 출력 경로가 확인되지 않았으면 스트림 자체를 열지 않는다.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import ipaddress
import logging
import re
import time
import urllib.error
import urllib.request
import warnings
from fractions import Fraction

from .library import RecorderError

AUDIO_RATE = 48000
VIDEO_CLOCK = 90000

log = logging.getLogger(__name__)

# aiortc가 libvpx 인코더에 넘기는 partitions 옵션은 현재 PyAV/FFmpeg 조합에서
# 쓰이지 않아 매 인코딩마다 UnusedOptionWarning이 찍힌다. 우리 코드가 설정한
# 옵션이 아니므로 해당 경고만 좁게 걸러 로그 소음을 없앤다.
warnings.filterwarnings(
    "ignore",
    message=r"The libvpx encoder did not use these options.*",
    module=r"aiortc\.codecs\.vpx",
)


def pts_for(capture_ts: float, origin: float, clock: int) -> int:
    """캡처 시각을 공통 원점 기준 pts로. 음수는 0으로 자른다."""
    return max(0, int(round((capture_ts - origin) * clock)))

def _usable_candidate_ip(ip: str) -> bool:
    """Tailscale(100.64/10)과 사설 LAN만 남긴다. 링크로컬/IPv6 후보는
    바인드 실패와 체크 지연만 만들어 연결을 늦춘다."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.version != 4 or addr.is_link_local or addr.is_loopback:
        return False
    return addr in ipaddress.ip_network("100.64.0.0/10") or addr.is_private


def filter_sdp_candidates(sdp: str) -> str:
    """answer SDP에서 쓸모없는 ICE 후보 줄을 제거한다. 후보가 전부
    걸러지면 원본을 그대로 둔다(연결 기회 자체를 없애지 않기 위해)."""
    lines = sdp.splitlines()
    kept, dropped = [], 0
    for line in lines:
        m = re.match(r"a=candidate:\S+ \d+ \w+ \d+ (\S+) \d+ typ ", line)
        if m and not _usable_candidate_ip(m.group(1)):
            dropped += 1
            continue
        kept.append(line)
    if dropped and not any(l.startswith("a=candidate:") for l in kept):
        return sdp
    return "\r\n".join(kept) + "\r\n"


def cap_sdp_bitrate(sdp: str, kbps: int) -> str:
    """answer SDP의 영상 섹션에 b=AS 상한을 넣는다.

    aiortc에는 sender 파라미터 API가 없어 SDP가 유일한 상한 수단이다.
    상한이 없으면 인코더가 지연을 쌓아서라도 화질을 지키려 한다.
    """
    if kbps <= 0:
        return sdp
    out, in_video = [], False
    for line in sdp.splitlines():
        if line.startswith("m="):
            in_video = line.startswith("m=video")
        if in_video and line.startswith("b=AS:"):
            continue
        out.append(line)
        if in_video and line.startswith("m=video"):
            out.append(f"b=AS:{int(kbps)}")
            in_video = False
    return "\r\n".join(out) + "\r\n"


def pick_target(targets: list[dict], current_url: str | None = None) -> dict | None:
    """CDP /json/list에서 전용 브라우저 페이지를 고른다."""
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        return None
    if current_url:
        for t in pages:
            if t.get("url") == current_url:
                return t
    for t in pages:
        if t.get("url") not in ("about:blank", ""):
            return t
    return pages[0]


def _even(n: int) -> int:
    return max(2, n - n % 2)


def crop_box(rect: dict | None, frame_w: int, frame_h: int):
    """페이지 좌표의 <video> 영역을 screencast 프레임 좌표의 크롭으로 바꾼다.

    rect: {x, y, width, height, viewport_w, viewport_h} (CSS 픽셀).
    영상이 화면 대부분을 차지하면(fill 적용 후) 크롭하지 않는다.
    반환: (left, top, right, bottom) 잘라낼 양 또는 None.
    """
    if not rect:
        return None
    vw, vh = rect.get("viewport_w") or 0, rect.get("viewport_h") or 0
    w, h = rect.get("width") or 0, rect.get("height") or 0
    if vw <= 0 or vh <= 0 or w < vw * 0.4 or h < vh * 0.4:
        return None
    if w >= vw * 0.97 and h >= vh * 0.97:
        return None  # 이미 전체화면이다
    sx, sy = frame_w / vw, frame_h / vh
    left = max(0, int(rect.get("x", 0) * sx))
    top = max(0, int(rect.get("y", 0) * sy))
    right = max(0, frame_w - int((rect.get("x", 0) + w) * sx))
    bottom = max(0, frame_h - int((rect.get("y", 0) + h) * sy))
    # yuv420p 크롭은 짝수 정렬이 안전하다
    left, top, right, bottom = (v - v % 2 for v in (left, top, right, bottom))
    if frame_w - left - right < 64 or frame_h - top - bottom < 64:
        return None
    return left, top, right, bottom


# 가장 큰 <video>의 페이지 내 위치. 플레이어가 iframe 안이면 메인
# 페이지에 video가 없어 크롭을 포기하게 되므로, 그때는 가장 큰 iframe
# 영역 자체를 플레이어 영역으로 쓴다.
_VIDEO_RECT_JS = """(() => {
  let best = null, area = 0;
  for (const v of document.querySelectorAll('video')) {
    const r = v.getBoundingClientRect();
    if (r.width * r.height > area) { area = r.width * r.height; best = r; }
  }
  if (!best || area < innerWidth * innerHeight * 0.2) {
    for (const f of document.querySelectorAll('iframe')) {
      const r = f.getBoundingClientRect();
      if (r.width * r.height > area) { area = r.width * r.height; best = r; }
    }
  }
  if (!best) return null;
  return {x: best.x, y: best.y, width: best.width, height: best.height,
          viewport_w: innerWidth, viewport_h: innerHeight};
})()"""


class _Track:
    """aiortc MediaStreamTrack의 최소 인터페이스. aiortc 없이도 import 가능하게."""

    kind = ""

    def __init__(self, manager: "StreamManager", maxsize: int = 3):
        self.manager = manager
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._ended = False

    def push(self, item) -> None:
        if self._ended:
            return
        if self.queue.full():
            try:
                self.queue.get_nowait()
                self.manager.drops += 1
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(item)

    def stop(self) -> None:
        self._ended = True
        self.push(None)


def _make_track(kind: str, manager: "StreamManager", recv):
    from aiortc import MediaStreamTrack

    # recv는 aiortc에서 추상 메서드다. 인스턴스에 나중에 붙이는 방식으로는
    # Track() 생성 자체가 TypeError로 실패하므로 클래스에 정의해야 한다.
    class Track(MediaStreamTrack):
        def __init__(self):
            super().__init__()
            # 영상은 최신 프레임만, 소리는 10ms 블록 2개(20ms)만 남긴다.
            # 큐에 쌓이면 그만큼 지연이 그대로 굳는다.
            self._inner = _Track(manager, maxsize=1 if kind == 'video' else 2)

        async def recv(self):
            return await recv(self._inner)

        def stop(self) -> None:
            self._inner.stop()
            super().stop()

    Track.kind = kind
    return Track()


class StreamManager:
    def __init__(self, cfg, audio, url_provider=None):
        self.cfg = cfg          # StreamConfig
        self.audio = audio      # recorder.audio.Audio (ready/checking/open_stream)
        self.url_provider = url_provider or (lambda: None)
        self.peers: set = set()
        self.video_tracks: set = set()
        self.audio_tracks: set = set()
        self.frames = 0
        self.drops = 0
        self.error: str | None = None
        self._origin: float | None = None
        self._tasks: set[asyncio.Task] = set()
        self._audio_stream = None
        self._lock = asyncio.Lock()
        self._peer_tracks: dict = {}
        self._grace: dict = {}
        self._video_rect: dict | None = None

    # ---- 상태 ---------------------------------------------------------
    def status(self) -> dict:
        return dict(enabled=bool(self.cfg.enabled), peers=len(self.peers),
                    connected=bool(self.peers), frames=self.frames, drops=self.drops,
                    width=self.cfg.width, height=self.cfg.height, error=self.error)

    def _origin_ts(self) -> float:
        if self._origin is None:
            self._origin = time.monotonic()
        return self._origin

    # ---- 프레임 변환 ----------------------------------------------------
    def _decode_video(self, jpeg: bytes):
        """JPEG 디코딩+크롭+리포맷. 이벤트 루프에서 돌리면 프레임마다
        수십 ms씩 루프가 막혀 오디오 콜백과 송신이 그만큼 늦어진다.
        반드시 스레드에서 호출할 것."""
        import av

        container = av.open(io.BytesIO(jpeg))
        frame = next(container.decode(video=0))
        if getattr(self.cfg, "crop_video", True):
            box = crop_box(self._video_rect, frame.width, frame.height)
            if box:
                frame.crop_left, frame.crop_top, frame.crop_right, frame.crop_bottom = box
                frame.apply_cropping()
        if (frame.width, frame.height) != (_even(self.cfg.width), _even(self.cfg.height)):
            frame = frame.reformat(width=_even(self.cfg.width), height=_even(self.cfg.height),
                                   format="yuv420p")
        return frame

    async def _recv_video(self, inner: _Track):
        from aiortc.mediastreams import MediaStreamError

        last = None
        while True:
            try:
                item = await asyncio.wait_for(inner.queue.get(), timeout=1.0)
            except TimeoutError:
                if last is None:
                    continue
                item = (last, time.monotonic())  # 정지 화면에서도 RTP를 흘려 consent 유지
            if item is None:
                raise MediaStreamError
            jpeg, ts = item
            last = jpeg
            try:
                frame = await asyncio.to_thread(self._decode_video, jpeg)
            except Exception:
                self.drops += 1
                continue
            frame.pts = pts_for(ts, self._origin_ts(), VIDEO_CLOCK)
            frame.time_base = Fraction(1, VIDEO_CLOCK)
            self.frames += 1
            return frame

    async def _recv_audio(self, inner: _Track):
        from aiortc.mediastreams import MediaStreamError
        import av

        while True:
            item = await inner.queue.get()
            if item is None:
                raise MediaStreamError
            pcm, ts = item
            if self.audio.checking or not self.audio.ready:
                continue  # 경로 재확인 중에는 소리를 내보내지 않는다
            # 밀린 청크를 끝까지 재생하면 지연이 굳는다. 오래된 건 버리고
            # 최신 청크부터 이어 붙인다(짧은 끊김 < 계속 늦는 소리).
            max_age = getattr(self.cfg, "audio_max_age_ms", 150) / 1000
            if max_age > 0 and time.monotonic() - ts > max_age:
                self.drops += 1
                continue
            frame = av.AudioFrame(format="s16", layout="stereo", samples=len(pcm) // 4)
            frame.planes[0].update(pcm)
            frame.sample_rate = AUDIO_RATE
            frame.pts = pts_for(ts, self._origin_ts(), AUDIO_RATE)
            frame.time_base = Fraction(1, AUDIO_RATE)
            return frame

    # ---- 소스: CDP screencast ------------------------------------------
    async def _cdp_targets(self) -> list[dict]:
        def fetch():
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.cfg.cdp_port}/json/list", timeout=3) as r:
                return json.loads(r.read().decode("utf-8"))

        return await asyncio.to_thread(fetch)

    async def _screencast_loop(self) -> None:
        while self.peers:
            try:
                import websockets
                target = pick_target(await self._cdp_targets(), self.url_provider())
                if not target:
                    raise RecorderError("전용 브라우저 페이지를 찾지 못했습니다")
                async with websockets.connect(target["webSocketDebuggerUrl"],
                                              max_size=8 * 1024 * 1024) as ws:
                    self.error = None
                    await ws.send(json.dumps({"id": 1, "method": "Page.enable"}))
                    await ws.send(json.dumps({"id": 4, "method": "Runtime.enable"}))
                    await ws.send(json.dumps({"id": 2, "method": "Page.startScreencast",
                                              "params": {"format": "jpeg",
                                                         "quality": self.cfg.quality,
                                                         "maxWidth": self.cfg.width,
                                                         "maxHeight": self.cfg.height,
                                                         "everyNthFrame": 1}}))
                    last_sent = 0.0
                    rect_at = 0.0
                    min_interval = 1.0 / max(1, getattr(self.cfg, "fps", 24))
                    while self.peers:
                        now = time.monotonic()
                        if getattr(self.cfg, "crop_video", True) and now - rect_at > 2.0:
                            rect_at = now
                            await ws.send(json.dumps(
                                {"id": 5, "method": "Runtime.evaluate",
                                 "params": {"expression": _VIDEO_RECT_JS,
                                            "returnByValue": True}}))
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=10)
                        except TimeoutError:
                            continue  # 정지 화면이면 프레임이 안 온다. 연결은 유지
                        msg = json.loads(raw)
                        if msg.get("id") == 5:
                            value = (msg.get("result", {}).get("result", {}) or {}).get("value")
                            self._video_rect = value if isinstance(value, dict) else None
                            continue
                        if msg.get("method") != "Page.screencastFrame":
                            continue
                        params = msg["params"]
                        await ws.send(json.dumps(
                            {"id": 3, "method": "Page.screencastFrameAck",
                             "params": {"sessionId": params["sessionId"]}}))
                        # 프레임률 상한. ack는 이미 보냈으므로 여기서 버려도
                        # 다음 프레임은 계속 온다. 밀린 프레임은 지연만 만든다.
                        now = time.monotonic()
                        if now - last_sent < min_interval:
                            self.drops += 1
                            continue
                        last_sent = now
                        jpeg = base64.b64decode(params["data"])
                        # metadata.timestamp는 프레임 캡처 epoch 초. 수신 시각을
                        # 그대로 pts로 쓰면 렌더+JPEG 전송 시간만큼 영상이
                        # 미래로 찍혀 폰이 소리를 영상에 맞춰 늦춘다.
                        # 캡처 나이만큼 되돌려 실제 캡처 시각에 가깝게 찍는다.
                        age = time.time() - float(params.get("metadata", {}).get("timestamp") or 0)
                        age = min(max(age, 0.0), 0.5) if age < 5 else 0.0
                        item = (jpeg, time.monotonic() - age)
                        for track in list(self.video_tracks):
                            track._inner.push(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 폰에 상태로 보여준다
                if isinstance(exc, (ConnectionRefusedError, urllib.error.URLError)) or \
                        "Connection refused" in str(exc) or "timed out" in str(exc):
                    # CDP 포트 없이 떠 있는 옛 전용 창이 가장 흔한 원인이다.
                    self.error = ("전용 브라우저에 영상 포트가 없습니다. "
                                  "전용 창을 닫고 폰에서 다시 재생하세요")
                else:
                    self.error = f"스트림 영상 연결 실패: {exc}"
                await asyncio.sleep(1.5)

    # ---- 소스: VB-CABLE PCM ---------------------------------------------
    def _start_audio_source(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._audio_stream is not None:
            return

        block_ms = min(max(getattr(self.cfg, "audio_block_ms", 10), 5), 20)
        block_frames = AUDIO_RATE * block_ms // 1000

        def push(data: bytes) -> None:
            # 콜백 시각은 블록 끝이다. pts는 블록 시작이어야 영상과 맞는다.
            item = (data, time.monotonic() - block_ms / 1000)
            for track in list(self.audio_tracks):
                track._inner.push(item)

        def callback(data, frames, timing, status):
            loop.call_soon_threadsafe(push, bytes(data))

        try:
            stream = self.audio.open_stream(callback, block_frames=block_frames)
        except TypeError:  # 옛 시그니처의 테스트 더블
            stream = self.audio.open_stream(callback)
        stream.__enter__()  # 실패하면 _audio_stream에 남기지 않는다
        self._audio_stream = stream

    def _stop_audio_source(self) -> None:
        if self._audio_stream is not None:
            try:
                self._audio_stream.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._audio_stream = None

    # ---- PeerConnection ---------------------------------------------------
    async def handle_offer(self, sdp: str, sdp_type: str) -> dict:
        if not self.cfg.enabled:
            raise RecorderError("스트림이 설정에서 꺼져 있습니다 (stream.enabled)")
        if self.audio.checking or not self.audio.ready:
            raise RecorderError(self.audio.error or
                                "PC에서 먼저 전용 페이지를 열고 출력 경로를 확인하세요")
        try:
            from aiortc import RTCPeerConnection, RTCSessionDescription
        except ImportError as exc:
            raise RecorderError("aiortc가 없습니다. pip install aiortc 후 서버를 재시작하세요") from exc

        pc = video = audio = None
        try:
            pc = RTCPeerConnection()
            video = _make_track("video", self, self._recv_video)
            audio = _make_track("audio", self, self._recv_audio)
            pc.addTrack(video)
            pc.addTrack(audio)  # 빠지면 영상만 오고 소리가 안 들린다

            # 폰 한 대가 보는 구조다. 옛 피어를 먼저 닫아야 재연결마다
            # 피어가 쌓여 consent 만료 로그와 후보 체크가 겹치지 않는다.
            for old_pc, (old_v, old_a) in list(self._peer_tracks.items()):
                await self._close_peer(old_pc, old_v, old_a)
            async with self._lock:
                first = not self.peers
                self.peers.add(pc)
                self._peer_tracks[pc] = (video, audio)
                self.video_tracks.add(video)
                self.audio_tracks.add(audio)
                if first:
                    self._origin = None
                    self.frames = 0
                    self.drops = 0
                    task = asyncio.create_task(self._screencast_loop())
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                    self._start_audio_source(asyncio.get_running_loop())

            @pc.on("connectionstatechange")
            async def _on_state():
                state = pc.connectionState
                if state in ("connected", "completed"):
                    task = self._grace.pop(pc, None)
                    if task:
                        task.cancel()
                elif state == "disconnected":
                    # 일시적 disconnected로 바로 끊으면 재연결 루프가 된다.
                    # 10초 유예 안에 돌아오지 않을 때만 정리한다.
                    async def _expire():
                        await asyncio.sleep(10)
                        if pc.connectionState == "disconnected":
                            await self._close_peer(pc, video, audio)
                    old = self._grace.pop(pc, None)
                    if old:
                        old.cancel()
                    self._grace[pc] = asyncio.create_task(_expire())
                elif state in ("failed", "closed"):
                    await self._close_peer(pc, video, audio)

            # 오퍼 처리가 매달리면 폰 요청이 영원히 안 돌아와 재연결 표시가
            # 멈춘 것처럼 보인다. 상한을 두고 실패로 돌려 재시도하게 한다.
            await asyncio.wait_for(
                pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type)), 10)
            answer = await asyncio.wait_for(pc.createAnswer(), 10)
            await asyncio.wait_for(pc.setLocalDescription(answer), 10)
            # LAN/Tailscale host 후보만으로 닿으므로 ICE 수집 완료까지 기다려 한 번에 답한다.
            # 쓸모없는 인터페이스 바인드 시도가 수집을 늦춘다. 후보가
            # 하나라도 잡히면 최대 2초까지만 기다리고 답한다.
            for _ in range(40):
                if pc.iceGatheringState == "complete":
                    break
                if pc.localDescription and "a=candidate:" in pc.localDescription.sdp:
                    await asyncio.sleep(0.3)
                    break
                await asyncio.sleep(0.05)
        except RecorderError:
            if pc is not None and video is not None and audio is not None:
                await self._close_peer(pc, video, audio)
            raise
        except Exception as exc:  # noqa: BLE001 - 500으로 새지 않게 폰에 이유를 준다
            log.exception("스트림 오퍼 처리 실패")
            if pc is not None and video is not None and audio is not None:
                await self._close_peer(pc, video, audio)
            self.error = f"스트림 연결 실패 ({type(exc).__name__}: {exc})"
            raise RecorderError(self.error) from exc
        return {"sdp": cap_sdp_bitrate(filter_sdp_candidates(pc.localDescription.sdp),
                                       getattr(self.cfg, "bitrate_kbps", 1200)),
                "type": pc.localDescription.type}

    async def _close_peer(self, pc, video, audio) -> None:
        task = self._grace.pop(pc, None)
        if task and task is not asyncio.current_task():
            task.cancel()
        async with self._lock:
            self._peer_tracks.pop(pc, None)
            self.peers.discard(pc)
            self.video_tracks.discard(video)
            self.audio_tracks.discard(audio)
            last = not self.peers
        video._inner.stop()
        audio._inner.stop()
        try:
            # 옛 피어 종료가 매달리면 새 오퍼 처리가 그 뒤에서 멈춘다.
            await asyncio.wait_for(pc.close(), 3)
        except Exception:  # noqa: BLE001
            pass
        if last:
            self._stop_audio_source()
            for task in list(self._tasks):
                task.cancel()
