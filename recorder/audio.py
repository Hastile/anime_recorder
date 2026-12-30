"""Windows 전용 출력 경로 점검과 같은 포트의 PCM 릴레이. 기본 장치로 대체하지 않는다."""
from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager

from fastapi import WebSocketDisconnect

from .library import RecorderError

RATE = 48000
FRAMES = 960
SILENCE = """async () => {
    const ctx = new AudioContext();
    const src = ctx.createBufferSource();
    src.buffer = ctx.createBuffer(1, 48000, 48000);
    src.loop = true;
    src.connect(ctx.destination);
    src.start();
    await ctx.resume();
    window.probe = {ctx, src};
    setTimeout(() => ctx.close(), 90000);
}"""


def normalized(name):
    return "".join(name.lower().split())


def cable_input(cfg):
    import sounddevice as sd

    matches = [d for d in sd.query_devices() if d["max_input_channels"] >= 2
               and sd.query_hostapis(d["hostapi"])["name"] == "Windows WASAPI"
               and normalized(d["name"]) == normalized(cfg.capture)]
    if len(matches) != 1 or "vb-audio" not in cfg.capture.lower() or "cable" not in cfg.capture.lower():
        raise RecorderError("WASAPI CABLE Output 녹음 장치 이름과 권한을 확인하세요")
    return matches[0]["index"]


@contextmanager
def com_thread():
    import comtypes

    comtypes.CoInitialize()
    try:
        yield
    finally:
        comtypes.CoUninitialize()


def _obs_capture(process, port):
    # Windows 프로세스 루프백은 캡처 주체인 OBS도 같은 출력 세션에 표시한다.
    # 해당 세션을 음소거하면 OBS에 들어가는 녹음까지 사라진다.
    if not port or process.name().lower() not in {"obs64.exe", "obs32.exe"}:
        return False
    connections = getattr(process, "net_connections", None) or process.connections
    return any(conn.status == "LISTEN" and conn.laddr.port == port
               for conn in connections("tcp"))


def endpoints(name, pids, obs_port=None):
    import psutil
    from pycaw.utils import AudioUtilities, IAudioSessionControl2

    devices = AudioUtilities.GetAllDevices(0, 1)  # eRender, DEVICE_STATE_ACTIVE
    selected = [d for d in devices if normalized(d.FriendlyName) == normalized(name)]
    if len(selected) != 1 or "vb-audio" not in name.lower() or "cable" not in name.lower():
        raise RecorderError("전용 CABLE Input 재생 장치를 찾을 수 없습니다")
    if AudioUtilities.GetSpeakers().id == selected[0].id:
        raise RecorderError("CABLE Input을 시스템 기본 출력에서 해제하세요")
    active = False
    for device in devices:
        sessions = device.AudioSessionManager.GetSessionEnumerator()
        for i in range(sessions.GetCount()):
            session = sessions.GetSession(i).QueryInterface(IAudioSessionControl2)
            if session.GetState() != 1:
                continue
            pid = session.GetProcessId()
            if pid in pids:
                if device.id != selected[0].id:
                    raise RecorderError("전용 브라우저 출력이 CABLE Input이 아닙니다. Windows 볼륨 믹서를 확인하세요")
                active = True
            elif device.id == selected[0].id:
                process = psutil.Process(pid) if pid else None
                if not process or not _obs_capture(process, obs_port):
                    app = process.name() if process else "Windows"
                    raise RecorderError(f"다른 앱도 전용 케이블로 출력 중입니다 ({app})")
    return active


class Audio:
    def __init__(self, cfg, pid_finder, obs_port=None):
        self.obs_port = obs_port
        self.cfg = cfg
        self.pids = pid_finder
        self.ready = False
        self.checking = False
        self.error = None
        self.clients = {}
        self.drops = 0
        self.stream_error = None

    def status(self):
        delays = [d for d in self.clients.copy().values() if d is not None]
        return dict(connected=bool(self.clients), listeners=len(self.clients), drops=self.drops,
                    latency_ms=max(delays, default=None), route_checked=self.ready, checking=self.checking,
                    render=self.cfg.render, capture=self.cfg.capture,
                    error=self.error or self.stream_error)

    def check(self, probe=False):
        if sys.platform != "win32":
            raise RecorderError("오디오 출력 확인에는 Windows가 필요합니다")
        with com_thread():
            pids = self.pids()
            if not pids:
                raise RecorderError("전용 브라우저 프로세스를 확인할 수 없습니다")
            if probe:
                cable_input(self.cfg)
            return endpoints(self.cfg.render, pids, self.obs_port)

    def verify(self, page):
        self.ready = False
        try:
            page.evaluate(SILENCE)
            for _ in range(8):
                page.wait_for_timeout(200)
                if self.check(probe=True):
                    self.ready = True
                    self.error = self.stream_error = None
                    return
            raise RecorderError("무음 시험 신호의 Windows 출력 세션이 없습니다")
        except Exception as exc:
            self.error = f"출력 확인 실패: {exc}"
            raise RecorderError(self.error) from exc

    def guard(self):
        if not self.ready:
            return
        try:
            self.check()
        except Exception as exc:
            self.ready = False
            self.error = f"출력 경로 확인 실패로 브라우저 종료: {exc}"
            raise RecorderError(self.error) from exc

    def open_stream(self, callback, block_frames=FRAMES):
        import sounddevice as sd

        return sd.RawInputStream(device=cable_input(self.cfg), samplerate=RATE,
                                 blocksize=max(48, int(block_frames)),
                                 channels=2, dtype="int16", latency="low", callback=callback)

    async def serve(self, ws, authorized):
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue(maxsize=4)
        key = object()

        def push(data, overflow):
            if queue.full():
                queue.get_nowait()
                self.drops += 1
            if overflow:
                self.drops += 1
            queue.put_nowait(data)

        def callback(data, frames, timing, status):
            loop.call_soon_threadsafe(push, bytes(data), bool(status))

        async def receive():
            while True:
                msg = await asyncio.wait_for(ws.receive_json(), timeout=10)
                if not authorized():
                    raise PermissionError("기기 연결이 해제되었습니다")
                self.clients[key] = min(60000, max(0, int(msg["latency_ms"])))
                await ws.send_json({"pong": msg["ping"]})

        receiver = None
        try:
            # 회차 전환 시 새 페이지에 대한 경로 검사가 끝날 때까지 송신하지 않는다.
            for _ in range(60):
                if not self.checking:
                    break
                await asyncio.sleep(.1)
            if not self.ready:
                raise RecorderError(self.error or "PC에서 먼저 전용 페이지를 열고 출력 경로를 확인하세요")
            await asyncio.to_thread(self.check, probe=True)
            with self.open_stream(callback):
                self.stream_error = None
                self.clients[key] = None
                await ws.send_json(dict(rate=RATE, channels=2, format="s16le"))
                receiver = asyncio.create_task(receive())
                while self.ready or self.checking:
                    if receiver.done():
                        receiver.result()
                        break
                    data = await asyncio.wait_for(queue.get(), timeout=2)
                    if self.ready and not self.checking:
                        await asyncio.wait_for(ws.send_bytes(data), timeout=1)
                if self.error:
                    await ws.send_json({"error": self.error})
                else:
                    await ws.send_json({"ended": True})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            self.stream_error = str(exc) or "오디오 응답 시간 초과"
            try:
                await ws.send_json({"error": self.stream_error})
            except (RuntimeError, WebSocketDisconnect, OSError):
                pass
        finally:
            if receiver:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
            self.clients.pop(key, None)
            try:
                await ws.close()
            except (RuntimeError, WebSocketDisconnect, OSError):
                pass
