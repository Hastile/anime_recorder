import pytest
from fastapi.testclient import TestClient

from recorder.config import Config, StreamConfig
from recorder.core import Recorder
from recorder.demo import FakePlayer
from recorder.library import RecorderError
from recorder.obs import FakeObs
from recorder.server import create_app
from recorder.stream import StreamManager, pick_target, pts_for


def test_pts_share_origin():
    origin = 100.0
    assert pts_for(101.0, origin, 48000) == 48000
    assert pts_for(101.0, origin, 90000) == 90000
    assert pts_for(99.0, origin, 48000) == 0


def test_pick_target_prefers_current_url():
    targets = [
        {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://a"},
        {"type": "page", "url": "https://reanime.cz/watch", "webSocketDebuggerUrl": "ws://b"},
        {"type": "worker", "url": "https://x", "webSocketDebuggerUrl": "ws://c"},
    ]
    assert pick_target(targets, "https://reanime.cz/watch")["webSocketDebuggerUrl"] == "ws://b"
    assert pick_target(targets)["webSocketDebuggerUrl"] == "ws://b"
    assert pick_target([]) is None


def test_stream_config_defaults():
    cfg = StreamConfig()
    assert cfg.enabled and cfg.cdp_port == 9223 and cfg.width <= 1280 and cfg.height <= 720


class FakeAudio:
    ready = False
    checking = False
    error = None


def test_offer_blocked_until_route_checked():
    import asyncio

    mgr = StreamManager(StreamConfig(), FakeAudio())
    with pytest.raises(RecorderError, match="출력 경로"):
        asyncio.run(mgr.handle_offer("v=0", "offer"))


def test_ui_is_player_first_with_sheets(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    cfg.server.token = "secret"
    rec = Recorder(cfg, FakeObs(record_dir=tmp_path), player=FakePlayer(), sleep=lambda s: None)
    client = TestClient(create_app(rec, background=False))
    client.headers["Authorization"] = "Bearer secret"
    html = client.get("/").text
    assert '<video id="stream"' in html
    assert 'data-tab=' not in html          # 탭 4개 제거
    assert html.count('class="sheet"') == 3  # 탐색/녹화본/상태 시트
    assert 'id="dot-obs"' in html and 'id="home-recent"' in html
    status = client.get("/api/status").json()
    assert status["stream"]["enabled"] is True
    assert status["stream"]["peers"] == 0
    # 출력 경로 미확인 상태에서는 오퍼가 거부된다 (PC 무음 원칙)
    r = client.post("/api/stream/offer", json={"sdp": "v=0", "type": "offer"})
    assert r.status_code == 409
