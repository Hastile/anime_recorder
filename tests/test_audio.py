import threading
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from recorder.config import Config, load_config
from recorder.core import Recorder, RecorderError
from recorder.demo import FakePlayer
from recorder.obs import FakeObs
from recorder.server import create_app


@pytest.fixture
def env(tmp_path):
    cfg = Config(data_dir=tmp_path)
    cfg.server.token = "private"
    rec = Recorder(cfg, FakeObs(tmp_path), player=FakePlayer(), pid_finder=lambda: set())
    c = TestClient(create_app(rec, background=False))
    return rec, c


def test_config_upgrade(tmp_path):
    f = tmp_path / "old.toml"
    f.write_text("[storage]\ndata_dir = '" + tmp_path.as_posix() + "'")
    cfg = load_config(f)
    assert cfg.recording.recordings_dir == "" and "CABLE Input" in cfg.audio.render


def test_reject_before_capture(env):
    rec, c = env
    with c.websocket_connect("/api/audio") as ws:
        ws.send_json({"token": "wrong"})
        with pytest.raises(WebSocketDisconnect) as err:
            ws.receive_json()
        assert err.value.code == 4401
    with c.websocket_connect("/api/audio") as ws:
        ws.send_json({"token": "private"})
        assert "error" in ws.receive_json()
    assert not rec.audio.status()["connected"]


@contextmanager
def fake_stream(callback):
    done = threading.Event()
    def feed():
        while not done.wait(.02):
            callback(bytes(3840), 960, None, False)
    thread = threading.Thread(target=feed, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def test_stream_pcm_and_delay(env, monkeypatch):
    rec, c = env
    rec.audio.ready = True
    monkeypatch.setattr(rec.audio, "check", lambda **kw: True)
    monkeypatch.setattr(rec.audio, "open_stream", fake_stream)
    with c.websocket_connect("/api/audio") as ws:
        ws.send_json({"token": "private"})
        assert ws.receive_json()["rate"] == 48000
        assert len(ws.receive_bytes()) == 3840
        ws.send_json({"ping": 2, "latency_ms": 90})
        for _ in range(20):
            if ws.receive().get("text"):
                break
        assert rec.audio.status()["latency_ms"] == 90
        rec.audio.checking = True
        rec.audio.ready = False
        # 다음 회차 출력 확인을 기다리는 동안에는 연결 유지, PCM 송신 보류
        import time
        time.sleep(.08)
        rec.audio.ready = True
        rec.audio.checking = False
        assert len(ws.receive_bytes()) == 3840
    assert not rec.audio.status()["connected"]


def test_bad_route_closes_player(env, monkeypatch):
    rec, c = env
    rec.audio.ready = True
    def fail():
        raise OSError("route changed")
    monkeypatch.setattr(rec.audio, "check", fail)
    rec.tick()
    assert not rec.audio.ready and "route changed" in rec.audio.error
    assert ("close",) in rec.player.calls

def test_mobile_remote(env, tmp_path, monkeypatch):
    import socket
    import time

    import uvicorn
    from recorder.isolation import find_browser
    from playwright.sync_api import sync_playwright

    rec, c = env
    rec.audio.ready = True
    monkeypatch.setattr(rec.audio, "check", lambda **kw: True)
    monkeypatch.setattr(rec.audio, "open_stream", fake_stream)
    errors = []
    with socket.socket() as sock, sync_playwright() as pw:
        exe = find_browser() or pw.chromium.executable_path
        from pathlib import Path
        if not Path(exe).is_file():
            pytest.skip("설치된 Chromium 없음")
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(c.app, log_level="error", ws="websockets-sansio"))
        worker = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.02)
            browser = pw.chromium.launch(executable_path=exe, headless=True, args=["--mute-audio"])
            page = browser.new_page(viewport={"width": 360, "height": 640}, has_touch=True, is_mobile=True)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.set_default_timeout(6000)
            page.goto(url + "/#token=private")
            page.wait_for_function("document.querySelector('#conn').textContent === 'OBS 연결'")
            for selector in ("#sound", "#play", "#start", "#preset"):
                box = page.locator(selector).bounding_box()
                assert box["y"] + box["height"] < page.locator("nav").bounding_box()["y"]
            page.screenshot(path=str(tmp_path / "remote.png"))
            page.click("#sound")
            page.wait_for_function("document.querySelector('#audio-state').textContent.includes('ms')")
            page.click("#sound")
            page.on("dialog", lambda dlg: dlg.accept())
            page.click("#start")
            page.click("#pause")
            page.wait_for_function("document.querySelector('#pause').textContent.includes('재개')")
            page.click("#stop")
            page.wait_for_selector("#start")
            for tab in ("sites","list","health"):
                page.click(f'[data-tab="{tab}"]')
                assert page.locator("#"+tab).is_visible()
            assert not errors
            browser.close()
        finally:
            server.should_exit = True
            worker.join(5)



def test_obs_requires_matching_sources(env, monkeypatch):
    from recorder.isolation import BrowserWindow

    rec, c = env
    cfg = rec.cfg.obs
    cfg.video_source, cfg.audio_source = "브라우저", "브라우저 소리"
    rec.obs.items.append(dict(sourceName=cfg.audio_source, inputKind="wasapi_process_output_capture",
                              sceneItemEnabled=True))
    window = BrowserWindow(1, 2, "test", "Chrome_WidgetWin_1", "chrome.exe")
    monkeypatch.setattr(rec.win, "find_windows", lambda _: [window])
    rec.browser = window
    rec.player.audio = rec.audio
    rec.audio.ready = True
    rec.player.open("https://site.example/episode/1")
    rec.obs.items[0]["sceneItemEnabled"] = False
    with pytest.raises(RecorderError, match="활성화"):
        rec.start(current=True)
    assert not rec.obs.recording
    rec.obs.items[0]["sceneItemEnabled"] = True
    rec.obs.muted[cfg.audio_source] = True
    with pytest.raises(RecorderError, match="음소거"):
        rec.start(current=True)
    assert not rec.obs.recording
    rec.obs.muted[cfg.audio_source] = False
    rec.start(current=True)
    assert rec.obs.recording and rec.obs.windows[cfg.audio_source] == window.obs_value
    rec.stop()



def test_only_local_obs_websocket_owner_is_capture_session():
    from types import SimpleNamespace
    from recorder.audio import _obs_capture

    conn = SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(port=4455))
    proc = SimpleNamespace(name=lambda: "obs64.exe", net_connections=lambda kind: [conn])
    assert _obs_capture(proc, 4455)
    assert not _obs_capture(proc, 4456)
    assert not _obs_capture(proc, None)
    proc.name = lambda: "other.exe"
    assert not _obs_capture(proc, 4455)
