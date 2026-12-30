from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from recorder.config import Config
from recorder.core import Recorder, parse_time, safe_filename
from recorder.obs import FakeObs
from recorder.server import create_app

from recorder.demo import FakePlayer


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    cfg.server.token = "secret"
    obs = FakeObs(record_dir=tmp_path)
    obs.clock = Clock()
    player = FakePlayer()
    rec = Recorder(cfg, obs, player=player, sleep=lambda s: None)
    client = TestClient(create_app(rec, background=False))
    client.headers["Authorization"] = "Bearer secret"
    return rec, obs, player, client, tmp_path


def wait_rename(rec, sid):
    import time
    for _ in range(50):
        p = rec.sessions.get(sid).output_path
        if p and not Path(p).name.startswith("raw"):
            return p
        time.sleep(0.05)
    return rec.sessions.get(sid).output_path


def test_requires_token(env):
    *_, client, _ = env
    assert client.get("/api/status", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/status").status_code == 200
    assert client.get("/").status_code == 200


def test_shared_page_recorded_from_position(env):
    rec, obs, player, client, tmp = env
    raw = tmp / "raw 2026-10-31.mkv"
    raw.write_bytes(b"x")
    obs.output_path = str(raw)

    r = client.post("/api/record/start", json={"url": "https://ex.com/ep3", "start_at": "12:34"})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["title"] == "진격의 거인 3화 - 스트리밍"  # 비우면 페이지 제목
    assert s["start_at"] == 754
    # 시작 위치로 맞춰 멈춰 두고, 화면을 채우고, 녹화가 시작된 다음 재생
    names = [c[0] for c in player.calls]
    assert names.index("pause") < names.index("fill") < len(names) - 1
    assert player.calls[-1] == ("play", None) and player.time == 754 and obs.recording

    st = client.get("/api/status").json()
    assert st["player"]["time"] == 754 and st["stop_on_end"] is True

    obs.clock.t += 30
    out = client.post("/api/record/stop").json()
    assert out["duration"] == 30 and ("close",) in player.calls
    final = wait_rename(rec, s["id"])
    assert Path(final).name == "진격의 거인 3화 - 스트리밍.mkv" and Path(final).exists()


def test_stops_when_video_ends(env):
    rec, obs, player, client, tmp = env
    client.post("/api/record/start", json={"url": "https://ex.com/ep", "title": "3화"})
    obs.clock.t += 10
    rec.tick()
    assert obs.recording
    player.ended = True
    rec.tick()
    assert not obs.recording and rec.active_id is None
    assert "끝나" in rec.events[0]["msg"] or any("끝나" in e["msg"] for e in rec.events)


def test_no_auto_stop_when_disabled_or_no_video(env):
    rec, obs, player, client, _ = env
    client.post("/api/record/start", json={"url": "https://ex.com", "stop_on_end": False})
    player.ended = True
    rec.tick()
    assert obs.recording
    client.post("/api/record/stop")

    player.has_video = False
    player.ended = False
    r = client.post("/api/record/start", json={"url": "https://ex.com"}).json()
    assert obs.recording and client.get("/api/status").json()["stop_on_end"] is False


def test_pause_resume_and_seek(env):
    rec, obs, player, client, _ = env
    client.post("/api/record/start", json={"url": "https://ex.com"})
    assert client.post("/api/record/pause").status_code == 200
    assert obs.paused and player.paused
    client.post("/api/record/resume")
    assert not obs.paused and not player.paused
    t = client.post("/api/player/seek", json={"delta": 10}).json()["time"]
    assert t == 10
    assert client.post("/api/player/seek", json={"to": "1:00"}).json()["time"] == 60


def test_record_without_url(env):
    rec, obs, player, client, _ = env
    s = client.post("/api/record/start", json={}).json()
    assert obs.recording and player.calls == [] and s["title"]
    assert client.post("/api/record/start", json={}).status_code == 409


def test_rename_after_recording(env):
    rec, obs, player, client, tmp = env
    rec.cfg.recording.rename_to_title = False
    raw = tmp / "raw.mkv"
    raw.write_bytes(b"x")
    (tmp / "새 이름.mkv").write_bytes(b"other")  # 이름이 겹치면 (2)
    obs.output_path = str(raw)
    s = client.post("/api/record/start", json={}).json()
    client.post("/api/record/stop")
    r = client.patch(f"/api/recordings/{s['id']}", json={"title": "새 이름"}).json()
    assert Path(r["output_path"]).name == "새 이름 (2).mkv" and not raw.exists()
    r = client.patch(f"/api/recordings/{s['id']}", json={"title": 'a/b:c?'}).json()
    assert Path(r["output_path"]).name == "a_b_c_.mkv"
    lst = client.get("/api/recordings").json()
    assert lst[0]["title"] == "a/b:c?"
    assert client.patch(f"/api/recordings/{s['id']}", json={"title": " "}).status_code == 400


def test_rename_while_recording_applies_at_stop(env):
    rec, obs, player, client, tmp = env
    raw = tmp / "raw.mkv"
    raw.write_bytes(b"x")
    obs.output_path = str(raw)
    s = client.post("/api/record/start", json={}).json()
    client.patch(f"/api/recordings/{s['id']}", json={"title": "도중에 바꾼 이름"})
    client.post("/api/record/stop")
    assert Path(wait_rename(rec, s["id"])).name == "도중에 바꾼 이름.mkv"


def test_helpers():
    assert parse_time("12:34") == 754 and parse_time("1:02:03") == 3723 and parse_time("") is None
    with pytest.raises(ValueError):
        parse_time("abc")
    assert safe_filename('  제목: "1화" ') == "제목_ _1화_"


def test_pairing_flow(env):
    rec, *_ = env
    from recorder.pairing import Pairing
    pins = []
    pairing = Pairing(rec.cfg.data_dir)
    pairing.on_pin = lambda d, p: pins.append(p)
    c = TestClient(create_app(rec, background=False, pairing=pairing))
    assert c.get("/api/info").json()["app"] == "anime-recorder"
    pid = c.post("/api/pair/start", json={"device": "Galaxy"}).json()["pair_id"]
    bad = "0000" if pins[0] != "0000" else "1111"
    r = c.post("/api/pair/confirm", json={"pair_id": pid, "pin": bad})
    assert r.status_code == 403 and "남음" in r.json()["detail"]
    tok = c.post("/api/pair/confirm", json={"pair_id": pid, "pin": pins[0]}).json()["token"]
    assert c.get("/api/status", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert c.post("/api/pair/confirm", json={"pair_id": pid, "pin": pins[0]}).status_code == 403


def test_pairing_lockout(tmp_path):
    from recorder.pairing import Pairing
    p = Pairing(tmp_path)
    pins = []
    p.on_pin = lambda d, pin: pins.append(pin)
    pid = p.start("x")
    wrong = "0000" if pins[0] != "0000" else "1111"
    for _ in range(5):
        with pytest.raises(PermissionError):
            p.confirm(pid, wrong)
    with pytest.raises(PermissionError, match="만료"):
        p.confirm(pid, pins[0])


def test_discovery_responds(tmp_path):
    import json, socket, threading, time
    from recorder.pairing import DISCOVERY_MAGIC, HostInfo, serve_discovery
    info = HostInfo(tmp_path, "집PC", 8765)
    stop = threading.Event()
    threading.Thread(target=serve_discovery, args=(info, stop, 18766), daemon=True).start()
    time.sleep(0.3)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2)
    s.sendto(DISCOVERY_MAGIC, ("127.0.0.1", 18766))
    d = json.loads(s.recvfrom(4096)[0])
    stop.set()
    assert d["name"] == "집PC" and d["id"] == info.id


def test_live_start_compensates_for_setup_time(env, monkeypatch):
    rec, obs, player, client, _ = env
    import recorder.core as core
    t = [100.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: t[0])
    orig_open = player.open

    def slow_open(url):
        orig_open(url)
        t[0] += 6.0  # PC에서 페이지를 여는 데 6초
    player.open = slow_open
    client.post("/api/record/start", json={"url": "https://ex.com", "start_at": 300, "live": True})
    # 준비 6초 보정 후 장면 앞 3초 리드
    assert player.time == 303 and player.calls[-1] == ("play", None)


def test_reanime_position_and_session(env):
    rec, obs, player, client, tmp = env
    raw = tmp / "raw.mkv"
    raw.write_bytes(b"x")
    obs.output_path = str(raw)
    player.title = "Example Season 2 - Episode 4 | Re:ANIME"
    player.open("https://reanime.cz/watch/show?ep=4&lang=sub")
    player.time = 571.83
    body = {"current":True, "scene_note":"메모", "expected_episode":"show:5"}
    assert client.post("/api/record/start", json=body).is_error
    assert not obs.recording
    body["expected_episode"] = "show:4"
    s = client.post("/api/record/start", json=body).json()
    assert s["title"] == "S2 E04 0931 메모"
    obs.clock.t += 5
    client.post("/api/record/stop")
    final = wait_rename(rec, s["id"])
    assert Path(final).name == "S2 E04 0931 메모.mkv"
    rec.files.move(Path(final).name, title="직접 수정", folder="test")
    f = client.get("/api/files").json()[0]
    assert f["source"]["stem"] == "S2 E04 0931"
    assert f["source"]["position"] == 571.83 and f["duration"] == 5


def test_shell_is_not_cached(env):
    *_, client, _ = env
    for path in ("/", "/app.js", "/style.css", "/sw.js"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.headers.get("cache-control") == "no-cache", path


def test_recent_has_korean_display(env):
    rec, *_, client, _ = env
    rec.sites.remember("https://reanime.cz/watch/x?ep=5",
                       "Bleach: Thousand-Year Blood War - The Calamity - Episode 5 | Re:ANIME")
    recent = client.get("/api/sites").json()["recent"]
    assert recent[0]["display"] == "블리치 천년혈전 편: 화진담 (4부)"


def test_phone_live_session_mode_and_filename(env):
    rec, obs, player, client, tmp = env
    player.title = "Example Season 2 - Episode 4 | Re:ANIME"
    s = client.post("/api/record/start", json={
        "url": "https://reanime.cz/watch/show?ep=4&lang=sub",
        "title": "폰 제목", "start_at": 571.83, "live": True, "lead_seconds": 3}).json()
    assert s["mode"] == "phone" and s["lead_seconds"] == 3
    assert s["title"].startswith("S2 E04 0928")
    st = client.get("/api/status").json()
    assert st["mode"] == "phone" and st["session"]["mode"] == "phone"


def test_phone_source_mode_even_when_not_live(env):
    # 폰 앱 ● REC인데 MediaSession 재생 상태를 못 읽은 경우(live=False)에도 폰 모드여야 한다.
    rec, obs, player, client, tmp = env
    s = client.post("/api/record/start", json={
        "url": "https://ex.com", "start_at": 120, "live": False,
        "source": "phone"}).json()
    assert s["mode"] == "phone"
    assert client.get("/api/status").json()["mode"] == "phone"


def test_pc_source_mode(env):
    rec, obs, player, client, tmp = env
    s = client.post("/api/record/start", json={
        "url": "https://ex.com", "start_at": 120, "source": "pc"}).json()
    assert s["mode"] == "pc"


def test_start_ignored_by_obs_is_reported(env):
    rec, obs, player, client, _ = env
    obs.start_ignored = True  # start_record 성공 응답인데 출력이 안 켜지는 상황
    r = client.post("/api/record/start", json={"url": "https://ex.com", "source": "phone"})
    assert r.status_code >= 400 and "녹화 상태가 아닙니다" in r.json()["detail"]
    assert rec.active_id is None and not obs.recording
    st = client.get("/api/status").json()
    assert "녹화 상태가 아닙니다" in st["last_error"]
    assert any("녹화 시작 실패" in e["msg"] for e in st["events"])


def test_scene_auto_switch_to_recording_scene(env):
    rec, obs, player, client, _ = env
    rec.cfg.obs.video_source = "녹화 창"
    rec.cfg.obs.audio_source = "녹화 창 소리"
    obs.scene = "제목 없음"
    obs.scene_items_by_scene = {
        "제목 없음": [{"sourceName": "화면 캡처", "inputKind": "monitor_capture",
                       "sceneItemEnabled": True}],
        "Anime Recorder": [
            {"sourceName": "녹화 창", "inputKind": "window_capture", "sceneItemEnabled": True},
            {"sourceName": "녹화 창 소리", "inputKind": "wasapi_process_output_capture",
             "sceneItemEnabled": True}],
    }
    r = client.post("/api/record/start", json={})
    assert r.status_code == 200, r.text
    assert obs.scene == "Anime Recorder" and obs.recording


def test_binding_failure_names_the_problem(env):
    rec, obs, player, client, _ = env
    rec.cfg.obs.video_source = "녹화 창"
    rec.cfg.obs.audio_source = "녹화 창 소리"
    player.audio = object()  # 실제 플레이어처럼 오디오 경로 검사 대상
    r = client.post("/api/record/start", json={"url": "https://ex.com", "source": "phone"})
    assert r.status_code >= 400
    detail = r.json()["detail"]
    assert "OBS 녹화 준비 실패" in detail and "장면:" in detail
    assert not obs.recording and rec.last_error == detail


def test_phone_root_url_resolved_from_title(env, monkeypatch):
    # 폰 주소창이 루트만 읽혀도 제목으로 회차 URL을 찾아 그 페이지를 연다.
    rec, obs, player, client, tmp = env
    from recorder.adapters import reanime
    monkeypatch.setattr(reanime, "search_http", lambda name: {"results": [
        {"title": "Example Season 2", "url": reanime.HOME + "/anime/show"}]})
    player.title = "Example Season 2 - Episode 4 | Re:ANIME"
    s = client.post("/api/record/start", json={
        "url": "https://reanime.cz/",
        "title": "Example Season 2 - Episode 4 | Re:ANIME",
        "start_at": 571.83, "live": True, "source": "phone"}).json()
    assert s["url"] == "https://reanime.cz/watch/show?ep=4"
    assert s["title"].startswith("S2 E04")
    assert player.opened == "https://reanime.cz/watch/show?ep=4"
