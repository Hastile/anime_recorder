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
import logging
import time
import urllib.error
import urllib.request
from fractions import Fraction

from .library import RecorderError

AUDIO_RATE = 48000
VIDEO_CLOCK = 90000

log = logging.getLogger(__name__)


def pts_for(capture_ts: float, origin: float, clock: int) -> int:
    """캡처 시각을 공통 원점 기준 pts로. 음수는 0으로 자른다."""
    return max(0, int(round((capture_ts - origin) * clock)))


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


class _Track:
    """aiortc MediaStreamTrack의 최소 인터페이스. aiortc 없이도 import 가능하게."""

    kind = ""

    def __init__(self, manager: "StreamManager"):
        self.manager = manager
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=3)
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
            self._inner = _Track(manager)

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
    async def _recv_video(self, inner: _Track):
        from aiortc.mediastreams import MediaStreamError
        import av

        while True:
            item = await inner.queue.get()
            if item is None:
                raise MediaStreamError
            jpeg, ts = item
            try:
                container = av.open(io.BytesIO(jpeg))
                frame = next(container.decode(video=0))
            except Exception:
                self.drops += 1
                continue
            frame = frame.reformat(width=_even(self.cfg.width), height=_even(self.cfg.height),
                                   format="yuv420p")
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
                    await ws.send(json.dumps({"id": 2, "method": "Page.startScreencast",
                                              "params": {"format": "jpeg",
                                                         "quality": self.cfg.quality,
                                                         "maxWidth": self.cfg.width,
                                                         "maxHeight": self.cfg.height,
                                                         "everyNthFrame": 1}}))
                    while self.peers:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=10)
                        except TimeoutError:
                            continue  # 정지 화면이면 프레임이 안 온다. 연결은 유지
                        msg = json.loads(raw)
                        if msg.get("method") != "Page.screencastFrame":
                            continue
                        params = msg["params"]
                        await ws.send(json.dumps(
                            {"id": 3, "method": "Page.screencastFrameAck",
                             "params": {"sessionId": params["sessionId"]}}))
                        jpeg = base64.b64decode(params["data"])
                        # metadata.timestamp는 epoch 초. 오디오와 같은 단조 시계로 맞추려면
                        # 수신 시각을 쓰는 편이 안전하다(로컬 전송이라 지연이 작다).
                        item = (jpeg, time.monotonic())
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

        def push(data: bytes) -> None:
            item = (data, time.monotonic())
            for track in list(self.audio_tracks):
                track._inner.push(item)

        def callback(data, frames, timing, status):
            loop.call_soon_threadsafe(push, bytes(data))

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
            pc.addTrack(audio)

            async with self._lock:
                first = not self.peers
                self.peers.add(pc)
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
                if pc.connectionState in ("failed", "closed", "disconnected"):
                    await self._close_peer(pc, video, audio)

            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type))
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            # LAN/Tailscale host 후보만으로 닿으므로 ICE 수집 완료까지 기다려 한 번에 답한다.
            for _ in range(100):
                if pc.iceGatheringState == "complete":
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
        return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}

    async def _close_peer(self, pc, video, audio) -> None:
        async with self._lock:
            self.peers.discard(pc)
            self.video_tracks.discard(video)
            self.audio_tracks.discard(audio)
            last = not self.peers
        video._inner.stop()
        audio._inner.stop()
        try:
            await pc.close()
        except Exception:  # noqa: BLE001
            pass
        if last:
            self._stop_audio_source()
            for task in list(self._tasks):
                task.cancel()
