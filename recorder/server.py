"""HTTP API와 폰용 웹앱(PWA)을 제공한다."""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .adapters import Action, Spec
from .core import Recorder, RecorderError, parse_time
from .obs import ObsError
from .pairing import HostInfo, Pairing, serve_discovery

STATIC = Path(__file__).parent / "static"


class StartReq(BaseModel):
    url: str = ""
    title: str = ""
    start_at: str | float | None = None  # "12:34" 또는 초
    stop_on_end: bool = True
    current: bool = False
    scene_note: str = ""
    prefix: str | None = None
    expected_episode: str = ""
    live: bool = False  # 폰에서 지금 재생 중인 위치 (PC 준비 시간만큼 보정)
    source: str = ""  # phone=폰 앱 ● REC, pc=웹 리모컨 REC. 모드 판정은 이걸 우선한다
    lead_seconds: float = 3.0  # 폰 위치보다 이만큼 앞에서 PC 녹화 시작


class CaptionTrackReq(BaseModel):
    index: int = -2  # -1이면 자막 끄기, 그 외는 트랙 번호(라벨이 우선)
    label: str = ""
    language: str = ""


class SeekReq(BaseModel):
    delta: float | None = None
    to: str | float | None = None


class RenameReq(BaseModel):
    title: str


class FileReq(BaseModel):
    path: str
    title: str | None = None
    folder: str | None = None


class DeleteReq(BaseModel):
    path: str
    ticket: str


class OfferReq(BaseModel):
    sdp: str
    type: str = "offer"


class PairStartReq(BaseModel):
    device: str = ""


class PairConfirmReq(BaseModel):
    pair_id: str
    pin: str


def show_pin(device: str, pin: str) -> None:
    """PC 화면에 페어링 PIN을 크게 보여준다."""
    print("\n" + "=" * 40 + f"\n  페어링 요청: {device}\n  PIN:  {' '.join(pin)}\n" + "=" * 40 + "\n", flush=True)
    import sys

    if sys.platform == "win32":
        import ctypes

        text = f"{device}에서 연결을 요청했습니다.\n\n휴대폰에 이 PIN을 입력하세요:\n\n        {pin}"
        # MB_OK | MB_ICONINFORMATION | MB_TOPMOST | MB_SETFOREGROUND
        threading.Thread(target=ctypes.windll.user32.MessageBoxW,
                         args=(None, text, "Anime Recorder 페어링", 0x40 | 0x40000 | 0x10000),
                         daemon=True).start()


def create_app(rec: Recorder, *, background: bool = True, pairing: Pairing | None = None) -> FastAPI:
    stop_event = threading.Event()
    cfg = rec.cfg
    info = HostInfo(cfg.data_dir, cfg.server.name, cfg.server.port)
    if pairing is None:
        pairing = Pairing(cfg.data_dir)
        pairing.on_pin = show_pin
    last_pair_start = [0.0]

    @asynccontextmanager
    async def lifespan(app):
        if background:
            threading.Thread(target=rec.run_loop, args=(stop_event,), daemon=True).start()
            if cfg.server.discovery:
                threading.Thread(target=serve_discovery, args=(info, stop_event), daemon=True).start()
        yield
        stop_event.set()

    app = FastAPI(title="Anime Recorder", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def no_cache_shell(request, call_next):
        # 폰 브라우저·서비스워커가 옛 app.js를 붙잡으면 서버를 고쳐도
        # 화면이 안 바뀐다. 앱 껍데기는 매번 재검증하게 한다.
        response = await call_next(request)
        if request.method == "GET" and not request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-cache"
        return response
    token = rec.cfg.server.token

    def valid(given):
        return isinstance(given, str) and bool(given) and (
            secrets.compare_digest(given.encode(), token.encode()) or pairing.verify(given))

    def auth(request: Request):
        header = request.headers.get("authorization", "")
        given = header[7:] if header.lower().startswith("bearer ") else ""
        if not valid(given):
            raise HTTPException(401, "토큰이 올바르지 않습니다")

    @app.post("/api/audio/setup", dependencies=[Depends(auth)])
    def mixer():
        rec.prepare_mixer()
        return {"ok": True}

    @app.websocket("/api/audio")
    async def stream(ws: WebSocket):
        await ws.accept()
        try:
            message = await asyncio.wait_for(ws.receive_json(), timeout=5)
            given = message.get("token") if isinstance(message, dict) else None
            if not valid(given):
                await ws.close(code=4401)
                return
            await rec.audio.serve(ws, lambda: valid(given))
        except (WebSocketDisconnect, asyncio.TimeoutError, ValueError):
            return

    @app.exception_handler(ObsError)
    @app.exception_handler(RecorderError)
    async def _rec_err(_, e):
        return JSONResponse({"detail": str(e)}, status_code=409)

    @app.exception_handler(ValueError)
    async def _val_err(_, e):
        return JSONResponse({"detail": str(e)}, status_code=400)

    @app.exception_handler(PermissionError)
    async def _perm_err(_, e):
        return JSONResponse({"detail": str(e)}, status_code=403)

    @app.exception_handler(OSError)
    async def _io_err(_, e):
        return JSONResponse({"detail": f"파일 또는 장치 작업 실패: {e}"}, status_code=409)

    @app.exception_handler(KeyError)
    async def _key_err(_, e):
        return JSONResponse({"detail": "찾을 수 없습니다"}, status_code=404)

    dep = [Depends(auth)]

    # ---- 앱 연결 (토큰 없이 호출) ----------------------------------------
    @app.get("/api/info")
    def host_info():
        return info.as_dict()

    @app.post("/api/pair/start")
    def pair_start(req: PairStartReq):
        now = time.monotonic()
        if now - last_pair_start[0] < 3:
            raise HTTPException(429, "잠시 후 다시 시도하세요")
        last_pair_start[0] = now
        rec.event(f"페어링 요청: {req.device or '휴대폰'}")
        return {"pair_id": pairing.start(req.device)}

    @app.post("/api/pair/confirm")
    def pair_confirm(req: PairConfirmReq):
        tok = pairing.confirm(req.pair_id, req.pin)
        rec.event("새 기기가 연결되었습니다")
        return {"token": tok, "host": info.as_dict()}

    @app.get("/api/devices", dependencies=dep)
    def devices():
        return pairing.list()

    @app.delete("/api/devices/{device_id}", dependencies=dep)
    def remove_device(device_id: str):
        pairing.remove(device_id)
        return {"ok": True}

    @app.post("/api/stream/offer", dependencies=dep)
    async def stream_offer(req: OfferReq):
        return await rec.stream.handle_offer(req.sdp, req.type)

    @app.get("/api/health", dependencies=dep)
    @app.get("/api/status", dependencies=dep)
    def status():
        return rec.status()

    @app.post("/api/record/start", dependencies=dep)
    def start(req: StartReq):
        s = rec.start(req.url.strip(), req.title.strip(), parse_time(req.start_at), req.stop_on_end, req.live,
                      req.current, req.scene_note, req.prefix, req.expected_episode, req.lead_seconds,
                      origin=req.source.strip().lower())
        return asdict(s)

    @app.post("/api/record/stop", dependencies=dep)
    def stop():
        s = rec.stop()
        return asdict(s) if s else {}

    @app.post("/api/record/pause", dependencies=dep)
    def pause():
        rec.pause()
        return {"ok": True}

    @app.post("/api/record/resume", dependencies=dep)
    def resume():
        rec.resume()
        return {"ok": True}

    @app.get("/api/sites", dependencies=dep)
    def sites():
        return rec.sites.index()

    @app.put("/api/sites", dependencies=dep)
    def save_spec(spec: Spec):
        rec.sites.save(spec)
        return {"ok": True}

    @app.post("/api/sites", dependencies=dep)
    def browse(req: Action):
        return rec.browse(req)

    @app.get("/api/player/caption", dependencies=dep)
    def caption():
        return rec.caption()

    @app.get("/api/player/caption/tracks", dependencies=dep)
    def caption_tracks():
        return rec.caption_tracks()

    @app.post("/api/player/caption/track", dependencies=dep)
    def caption_track(req: CaptionTrackReq):
        return rec.set_caption_track(req.index, label=req.label, language=req.language)

    @app.post("/api/player/play", dependencies=dep)
    def play():
        rec.control("play")
        return {"ok": True}

    @app.post("/api/player/pause", dependencies=dep)
    def pause_player():
        rec.control("pause")
        return {"ok": True}

    @app.post("/api/player/seek", dependencies=dep)
    def seek(req: SeekReq):
        return {"time": rec.seek(delta=req.delta, to=parse_time(req.to))}

    @app.get("/api/preview", dependencies=dep)
    def preview(width: int = 640):
        try:
            img = rec.obs.screenshot(max(160, min(width, 1280)))
        except ObsError as e:
            raise HTTPException(503, str(e))
        if not img:
            return Response(status_code=204)
        return Response(img, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/files", dependencies=dep)
    def files():
        return rec.files.list()

    @app.get("/api/files/duration", dependencies=dep)
    def duration(path: str):
        return {"duration": rec.files.duration(path)}

    @app.patch("/api/files", dependencies=dep)
    def move(req: FileReq):
        return {"path": rec.files.move(req.path, req.title, req.folder)}

    @app.post("/api/files/confirm-delete", dependencies=dep)
    def confirm_delete(req: FileReq):
        return rec.files.delete(req.path)

    @app.delete("/api/files", dependencies=dep)
    def delete_file(req: DeleteReq):
        return rec.files.delete(req.path, req.ticket)

    @app.get("/api/recordings", dependencies=dep)
    def recordings():
        return [asdict(s) for s in rec.sessions.list()]

    @app.patch("/api/recordings/{sid}", dependencies=dep)
    def rename(sid: str, req: RenameReq):
        return asdict(rec.rename(sid, req.title))

    @app.delete("/api/recordings/{sid}", dependencies=dep)
    def delete_recording(sid: str):
        with rec._lock:
            if sid == rec.active_id:
                raise RecorderError("녹화 중인 항목은 지울 수 없습니다")
            rec.sessions.delete(sid)  # 녹화 파일 자체는 지우지 않는다
        return {"ok": True}

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
    return app
