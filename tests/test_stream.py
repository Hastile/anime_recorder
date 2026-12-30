import pytest
from fastapi.testclient import TestClient

from recorder.config import Config, StreamConfig
from recorder.core import Recorder
from recorder.demo import FakePlayer
from recorder.library import RecorderError
from recorder.obs import FakeObs
from recorder.server import create_app
from recorder.stream import StreamManager, filter_sdp_candidates, pick_target, pts_for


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
    assert html.count('class="sheet"') == 3  # 자막/녹화본/상태 시트 (탐색은 메인 화면)
    assert 'id="dot-obs"' in html and 'id="recent"' in html and 'id="sites"' in html
    # 재생이 곧 소리 켜기: 별도 소리 버튼 없이 작은 칩만 남는다
    assert 'id="sound"' not in html and 'id="sound-chip"' in html
    # 최근 목록은 비디오 영역 밖(아래)에 있어 겹쳐 보이지 않는다
    assert html.index('id="sites"') > html.index('class="track"')
    app_js = client.get("/app.js").text
    assert "ensureStream" in app_js          # 재생/회차 선택이 스트림을 켠다
    stream_js = client.get("/stream.js").text
    assert "muted = true" in stream_js       # 음소거로 먼저 재생해 화면부터 띄운다
    assert "영상 실패" in stream_js          # 폴백해도 실패 이유를 남긴다
    audio_js = client.get("/audio.js").text
    assert 'text("#stream-state"' not in audio_js  # 폴백이 영상 상태를 덮지 않는다
    status = client.get("/api/status").json()
    assert status["stream"]["enabled"] is True
    assert status["stream"]["peers"] == 0
    # 출력 경로 미확인 상태에서는 오퍼가 거부된다 (PC 무음 원칙)
    r = client.post("/api/stream/offer", json={"sdp": "v=0", "type": "offer"})
    assert r.status_code == 409


class ReadyAudio:
    ready = True
    checking = False
    error = None

    def open_stream(self, callback):
        from contextlib import contextmanager

        @contextmanager
        def stream():
            yield

        return stream()


def test_offer_answers_with_real_aiortc():
    """aiortc MediaStreamTrack.recv는 추상 메서드라 트랙 생성부터 검증한다."""
    aiortc = pytest.importorskip("aiortc")
    import asyncio

    async def run():
        client = aiortc.RTCPeerConnection()
        client.addTransceiver("video", direction="recvonly")
        client.addTransceiver("audio", direction="recvonly")
        await client.setLocalDescription(await client.createOffer())
        mgr = StreamManager(StreamConfig(), ReadyAudio())
        try:
            answer = await mgr.handle_offer(
                client.localDescription.sdp, client.localDescription.type)
            assert answer["type"] == "answer" and "m=video" in answer["sdp"]
            assert "m=audio" in answer["sdp"]
        finally:
            for pc in list(mgr.peers):
                await mgr._close_peer(pc, *list(mgr.video_tracks)[:1],
                                      *list(mgr.audio_tracks)[:1])
            await client.close()

    asyncio.run(run())


def test_offer_failure_is_recorder_error_not_500():
    pytest.importorskip("aiortc")
    import asyncio

    mgr = StreamManager(StreamConfig(), ReadyAudio())
    with pytest.raises(RecorderError, match="스트림 연결 실패"):
        asyncio.run(mgr.handle_offer("not-an-sdp", "offer"))
    assert mgr.peers == set()  # 실패한 피어가 남지 않는다


def test_filter_sdp_candidates_keeps_tailscale_and_lan_only():
    sdp = "\r\n".join([
        "v=0", "m=video 9 UDP/TLS/RTP/SAVPF 96",
        "a=candidate:1 1 udp 1 100.72.70.28 5000 typ host",
        "a=candidate:2 1 udp 1 192.168.0.10 5000 typ host",
        "a=candidate:3 1 udp 1 169.254.12.14 5000 typ host",
        "a=candidate:4 1 udp 1 fd7a:115c:a1e0::1 5000 typ host",
        "a=rtpmap:96 VP8/90000", ""])
    out = filter_sdp_candidates(sdp)
    assert "100.72.70.28" in out and "192.168.0.10" in out
    assert "169.254" not in out and "fd7a" not in out
    # 전부 걸러지면 원본 유지
    only_bad = "a=candidate:1 1 udp 1 169.254.1.1 5000 typ host\r\n"
    assert filter_sdp_candidates(only_bad) == only_bad


def test_stream_js_waits_for_candidates_and_grace():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "recorder/static/stream.js").read_text()
    assert "icegatheringstatechange" in js
    assert "8000" in js  # disconnected 유예
    main = (Path(__file__).parent.parent / "recorder/__main__.py").read_text()
    assert "_Mask" in main and "aioice" in main


def test_no_libvpx_partitions_warning_and_reconnect_watchdog():
    from pathlib import Path
    root = Path(__file__).parent.parent
    py = (root / "recorder/stream.py").read_text()
    assert "The libvpx encoder did not use these options" in py
    assert "filterwarnings" in py
    assert "asyncio.wait_for(pc.close(), 3)" in py  # 옛 피어 종료가 새 오퍼를 막지 않음
    js = (root / "recorder/static/stream.js").read_text()
    assert "12000" in js and "AbortSignal.timeout(10000)" in js  # 매달림 워치독
    assert "if (pc !== peer) return;  // 워치독" in js  # 옛 시도가 새 재연결을 죽이지 않음


def test_crop_box_video_area_only():
    from recorder.stream import crop_box
    # 페이지 안에 플레이어가 작게 있는 경우: 그 영역만 남긴다
    rect = {"x": 100, "y": 50, "width": 800, "height": 450,
            "viewport_w": 1000, "viewport_h": 600}
    assert crop_box(rect, 1000, 600) == (100, 50, 100, 100)
    # 이미 전체화면(fill 적용)이면 크롭하지 않는다
    full = {"x": 0, "y": 0, "width": 1920, "height": 1080,
            "viewport_w": 1920, "viewport_h": 1080}
    assert crop_box(full, 960, 540) is None
    # 너무 작은 영상/정보 없음이면 포기한다 (어긋난 크롭 방지)
    assert crop_box({"x": 0, "y": 0, "width": 100, "height": 60,
                     "viewport_w": 1000, "viewport_h": 600}, 960, 540) is None
    assert crop_box(None, 960, 540) is None


def test_cap_sdp_bitrate_video_only():
    from recorder.stream import cap_sdp_bitrate
    sdp = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
    out = cap_sdp_bitrate(sdp, 1200)
    assert "m=video 9 UDP/TLS/RTP/SAVPF 96\r\nb=AS:1200\r\n" in out
    assert out.count("b=AS:") == 1
    assert cap_sdp_bitrate(sdp, 0) == sdp


def test_stream_defaults_are_low_latency():
    cfg = StreamConfig()
    assert (cfg.width, cfg.height) == (960, 540)
    assert cfg.quality <= 45 and cfg.fps <= 24 and cfg.bitrate_kbps <= 1200
    assert cfg.crop_video is True


def test_caption_endpoint_and_overlay(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    cfg.server.token = "secret"
    rec = Recorder(cfg, FakeObs(record_dir=tmp_path), player=FakePlayer(), sleep=lambda s: None)
    client = TestClient(create_app(rec, background=False))
    client.headers["Authorization"] = "Bearer secret"
    r = client.get("/api/player/caption")
    assert r.status_code == 200
    assert r.json()["text"] == ""  # 소프트 자막 없음(하드섭 등)이면 빈 값
    html = client.get("/").text
    assert 'id="caption"' in html
    app_js = client.get("/app.js").text
    assert "/api/player/caption" in app_js and "streamDelayMs" in app_js


def test_audio_track_added_and_merged_on_phone():
    """소리 회귀 방지: 서버가 오디오 트랙을 붙이고 폰은 트랙을 합친다."""
    from pathlib import Path
    root = Path(__file__).parent.parent
    py = (root / "recorder/stream.py").read_text()
    assert "pc.addTrack(video)" in py and "pc.addTrack(audio)" in py
    js = (root / "recorder/static/stream.js").read_text()
    assert "addTrack(e.track)" in js          # srcObject 덮어쓰기 금지
    assert "srcObject = e.streams[0]" not in js
    # iframe 플레이어도 크롭 영역으로 잡는다
    assert "querySelectorAll('iframe')" in py


def test_watch_applies_fill_and_cc_and_browse_back(tmp_path):
    from pathlib import Path
    root = Path(__file__).parent.parent
    core = (root / "recorder/core.py").read_text()
    watch = core.split('if req.action == "watch":')[1].split("return result")[0]
    assert 'control("fill")' in watch         # 탐색 재생도 전체화면 채우기
    cfg = Config(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    cfg.server.token = "secret"
    rec = Recorder(cfg, FakeObs(record_dir=tmp_path), player=FakePlayer(), sleep=lambda s: None)
    client = TestClient(create_app(rec, background=False))
    client.headers["Authorization"] = "Bearer secret"
    html = client.get("/").text
    assert 'id="cc-btn"' in html and 'id="cc-sheet"' in html and 'id="site-back"' in html
    app_js = client.get("/app.js").text
    assert "cc:on" in app_js and "cc:size" in app_js and "cc:label" in app_js  # 폰에 저장
    assert "/api/player/caption/track" in app_js
    assert "browseStack" in app_js and "renderBrowse" in app_js  # 탐색 뒤로가기·상태 유지
    r = client.post("/api/player/caption/track", json={"index": 0, "label": "English"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_audio_latency_defaults_and_stale_drop():
    cfg = StreamConfig()
    assert cfg.audio_block_ms == 10 and cfg.audio_max_age_ms == 150
    from pathlib import Path
    root = Path(__file__).parent.parent
    py = (root / "recorder/stream.py").read_text()
    assert "maxsize=1 if kind == 'video' else 2" in py      # 소리 큐 최대 20ms
    assert "audio_max_age_ms" in py                          # 밀린 청크 버리기
    assert "asyncio.to_thread(self._decode_video" in py     # 디코딩이 루프를 막지 않음
    assert "block_frames=block_frames" in py                 # 10ms 캡처 블록
    js = (root / "recorder/static/stream.js").read_text()
    assert "jitterBufferTarget = 0" in js and "소리버퍼" in js


def test_cc_sheet_outside_video_and_explore_visible(tmp_path):
    """자막 설정은 비디오 밖 큰 시트, 탐색은 메인 화면 상시, REC는 조작판 아래."""
    cfg = Config(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    cfg.server.token = "secret"
    rec = Recorder(cfg, FakeObs(record_dir=tmp_path), player=FakePlayer(), sleep=lambda s: None)
    client = TestClient(create_app(rec, background=False))
    client.headers["Authorization"] = "Bearer " + "secret"
    html = client.get("/").text
    assert 'id="cc-panel"' not in html                 # 비디오 안 팝업 제거
    assert 'id="cc-sheet"' in html and 'id="cc-tracks"' in html
    assert 'id="cc-korean"' in html                    # 한글자막 우선
    stage = html.split('class="stage"')[1].split("</div>")[0]
    assert "cc-btn" not in stage                       # CC 버튼도 비디오 밖
    # 탐색은 시트가 아니라 메인 화면에 항상 있다
    assert '<section id="sites">' in html and 'class="sheet"' not in html.split('id="sites"')[1].split(">")[0]
    assert 'id="episode-list"' in html and 'id="jump-play"' in html
    # REC가 탐색보다 위(재생 조작 바로 아래)에 있다
    assert html.index('id="start"') < html.index('id="sites"')
    assert html.index('id="play"') < html.index('id="start"')
    app_js = client.get("/app.js").text
    assert "/api/player/caption/tracks" in app_js
    assert "cc:korean" in app_js and "loadCcTracks" in app_js
    assert "range-chips" in html and "range-chips" in app_js
    # 자막 트랙 목록/변경 API (데모 플레이어)
    r = client.get("/api/player/caption/tracks")
    assert r.status_code == 200
    labels = [t["label"] for t in r.json()["tracks"]]
    assert "Korean" in labels
    r = client.post("/api/player/caption/track", json={"index": 1, "label": "Korean"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_caption_menu_automation_in_browser():
    """textTrack만으로는 안 바뀌므로 설정 메뉴를 실제로 누르는 경로가 있어야 한다."""
    from pathlib import Path
    py = (Path(__file__).parent.parent / "recorder/browser.py").read_text()
    assert "_CAPTION_MENU" in py
    assert "subtitles?" in py and "settingsBtn" in py   # 설정 → Subtitles → 언어
    assert "korean" in py.lower() and "한국어" in py
    assert "def caption_tracks" in py
