from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from recorder.config import Config
from recorder.core import Recorder
from recorder.demo import FakePlayer
from recorder.obs import FakeObs, ObsStatus
from recorder.server import create_app


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "video"
    root.mkdir()
    (root / "raw.mkv").write_bytes(b"video")
    (root / "secret.txt").write_text("no")
    cfg = Config(data_dir=tmp_path / "data")
    cfg.server.token = "test"
    cfg.obs.audio_source = "녹화 창 소리"
    rec = Recorder(cfg, FakeObs(root), player=FakePlayer(), pid_finder=lambda: set())
    client = TestClient(create_app(rec, background=False))
    client.headers["Authorization"] = "Bearer test"
    return rec, client, root


def test_live_health(library):
    rec, c, root = library
    rec.obs.items.append(dict(sourceName="녹화 창 소리", sceneItemEnabled=True,
                              inputKind="wasapi_process_output_capture"))
    rec.obs.monitor = lambda name: "OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT"
    data = c.get("/api/health").json()
    assert data["obs"]["record_directory"] == str(root) and data["disk"]["free"]
    assert data["obs"]["bindings"]["audio"]["enabled"]
    assert any("모니터링" in entry["msg"] for entry in data["isolation"])
    assert not data["browser"]["alive"]
    assert c.get("/api/health", headers={"Authorization": ""}).status_code == 401


def test_file_ops(library):
    rec, c, root = library
    assert [f["path"] for f in c.get("/api/files").json()] == ["raw.mkv"]
    data = dict(path="raw.mkv", title="CON", folder="series/b?c")
    name = c.patch("/api/files", json=data).json()["path"]
    assert name == "series/b_c/_CON.mkv"
    request = {"path": name}
    ticket = c.post("/api/files/confirm-delete", json=request).json()
    (root / name).write_bytes(b"new")
    assert c.request("DELETE", "/api/files", json=ticket).status_code == 409
    ticket = c.post("/api/files/confirm-delete", json=request).json()
    assert c.request("DELETE", "/api/files", json=ticket).status_code == 200
    assert not (root / name).exists() and (root / "secret.txt").exists()


@pytest.mark.parametrize("path", ["../raw.mkv", r"..\raw.mkv", "C:/raw.mkv", "/raw.mkv",
                                  "secret.txt", "raw.mkv:bad.mkv", "C:raw.mkv"])
def test_path_boundary(library, path):
    rec, c, root = library
    assert 400 <= c.patch("/api/files", json={"path": path, "title": "bad"}).status_code < 500
    assert c.patch("/api/files", json={"path": "raw.mkv", "folder": "../escape"}).status_code == 400
    assert (root / "raw.mkv").exists()


def test_guard_external_obs_and_disconnect(library):
    rec, c, root = library
    rec.obs.start()
    data = dict(path="raw.mkv", title="bad")
    assert c.patch("/api/files", json=data).status_code == 409
    rec.obs.status = lambda: ObsStatus(False)
    assert c.post("/api/files/confirm-delete", json=data).status_code == 409
    assert (root / "raw.mkv").exists()


def test_session_cannot_move_outside_root(library):
    rec, c, root = library
    s = rec.sessions.create()
    path = root.parent / "outside.mkv"
    path.touch()
    s.output_path = str(path)
    rec.sessions.save(s)
    assert c.patch(f"/api/recordings/{s.id}", json={"title": "oops"}).status_code == 409
    assert path.exists()



def test_subfolder_link_escape(library):
    _, c, root = library
    outer = root.parent / "outside"
    outer.mkdir()
    (outer / "outside.mp4").touch()
    try:
        (root / "link").symlink_to(outer, target_is_directory=True)
    except OSError:
        import os
        if os.name != "nt":
            raise
        import _winapi
        _winapi.CreateJunction(str(outer), str(root / "link"))
    assert len(c.get("/api/files").json()) == 1
    assert c.patch("/api/files", json={"path":"raw.mkv","folder":"link/sub"}).status_code == 403
    assert not (outer / "sub").exists()


def test_current_rec_and_sync(library):
    rec, c, root = library
    rec.cfg.recording.rename_to_title = False
    rec.player.open("https://site.example/one")
    rec.player.seek(to=100)
    rec.obs.output_path = str(root / "raw.mkv")
    session = c.post("/api/record/start", json={"current": True}).json()
    assert [item[0] for item in rec.player.calls].count("open") == 1
    assert session["start_at"] == 100 and rec.stop_on_end
    assert c.post("/api/record/stop").status_code == 200
    assert c.patch("/api/files", json={"path":"raw.mkv","folder":"new"}).status_code == 200
    assert Path(rec.sessions.get(session["id"]).output_path) == root / "new/raw.mkv"


def test_duration_probe(library):
    import shutil
    import subprocess
    if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg / ffprobe 없음")
    _, c, root = library
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=32x32:d=1",
                    "-c:v", "mpeg4", str(root / "second.mp4")], check=True)
    assert c.get("/api/files/duration", params={"path":"second.mp4"}).json()["duration"] == pytest.approx(1)



def test_rename_retries_when_obs_is_still_finalizing(library, monkeypatch):
    rec, _, root = library
    s = rec.sessions.create(title="final")
    s.output_path = str(root / "raw.mkv")
    rec.sessions.save(s)
    rec.obs.start()
    def finalize(_):
        assert (root / "raw.mkv").exists()
        rec.obs.stop()
    monkeypatch.setattr("recorder.core.time.sleep", finalize)
    rec._rename_file_later(s.id)
    assert (root / "final.mkv").is_file()


def test_session_create_phone_mode(library):
    # core.start가 넘기는 mode/phone_position/lead_seconds를 create가 받아야 한다.
    # 원격 sessions.py가 옛 버전이라 mode에서 터진 회귀 방지.
    rec, _, _ = library
    s = rec.sessions.create(title="폰 녹화", url="https://reanime.cz", start_at=571.83,
                            source=None, mode="phone", phone_position=571.83, lead_seconds=3.0)
    assert s.mode == "phone" and s.phone_position == 571.83 and s.lead_seconds == 3.0
    loaded = rec.sessions.get(s.id)
    assert loaded.mode == "phone" and loaded.lead_seconds == 3.0
