from pathlib import Path

import pytest

from recorder.config import Config
from recorder.core import Recorder
from recorder.isolation import (OFFSCREEN_POSITION, BrowserWindow, build_browser_cmd,
                                check_obs_setup, effective_position, obs_window_string)
from recorder.obs import FakeObs

from recorder.demo import FakePlayer


class FakeWindows:
    """Win32 창 제어 흉내."""
    ok = True

    def __init__(self):
        self.windows: list[BrowserWindow] = []
        self.fg = 111  # 사용자가 작업 중인 창
        self.calls = []
        self.minimized = set()

    def foreground(self):
        return self.fg

    def find_windows(self, pids):
        return list(self.windows)

    def send_to_back(self, hwnd):
        self.calls.append(("back", hwnd))

    def hide_offscreen(self, hwnd):
        self.calls.append(("hide", hwnd))

    def focus(self, hwnd):
        self.calls.append(("focus", hwnd))
        self.fg = hwnd

    def exists(self, hwnd):
        return any(w.hwnd == hwnd for w in self.windows)

    def is_minimized(self, hwnd):
        return hwnd in self.minimized

    def restore_behind(self, hwnd):
        self.calls.append(("restore", hwnd))
        self.minimized.discard(hwnd)

    def close(self, hwnd):
        self.calls.append(("close", hwnd))
        self.windows = [w for w in self.windows if w.hwnd != hwnd]


@pytest.fixture
def env(tmp_path):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    cfg.browser.wait_seconds = 2
    cfg.obs.video_source = "브라우저"
    cfg.obs.audio_source = "브라우저 소리"
    obs = FakeObs(record_dir=tmp_path)
    win = FakeWindows()
    old = BrowserWindow(50, 1, "이전 녹화 창", "Chrome_WidgetWin_1", "chrome.exe")
    win.windows.append(old)

    def on_open(url):
        # 브라우저가 열리면 새 창이 생기고 포커스를 가져감
        win.windows.append(BrowserWindow(200, 2, "3화 - 스트리밍", "Chrome_WidgetWin_1", "chrome.exe"))
        win.fg = 200

    rec = Recorder(cfg, obs, player=FakePlayer(on_open=on_open), sleep=lambda s: None,
                   windows=win, pid_finder=lambda: {1, 2})
    return rec, obs, win


def test_opens_binds_and_returns_focus(env):
    rec, obs, win = env
    rec.start(url="https://example.com/ep3")
    assert rec.browser.hwnd == 200  # 기존 창(50)이 아니라 새로 뜬 창
    expected = obs_window_string("3화 - 스트리밍", "Chrome_WidgetWin_1", "chrome.exe")
    assert obs.windows == {"브라우저": expected, "브라우저 소리": expected}
    assert ("back", 200) in win.calls and ("focus", 111) in win.calls
    assert win.fg == 111  # 작업하던 창으로 포커스 복귀


def test_minimized_window_is_restored_behind(env):
    rec, obs, win = env
    rec.start(url="https://x")
    win.minimized.add(200)
    rec.tick()
    assert ("restore", 200) in win.calls and obs.recording


def test_browser_closed_on_stop(env):
    rec, obs, win = env
    rec.start(url="https://x")
    rec.stop()
    assert ("close",) in rec.player.calls and rec.browser is None
    assert win.exists(50)  # 다른 창은 건드리지 않음


def test_no_url_does_not_touch_windows(env):
    rec, obs, win = env
    rec.start()
    assert win.calls == [] and obs.windows == {}


def test_window_string_escaping():
    assert obs_window_string("a:b#c", "Cls", "x.exe") == "a#3Ab#22c:Cls:x.exe"


def test_browser_cmd_isolated_profile(tmp_path):
    cmd = build_browser_cmd("chrome", tmp_path / "prof", "https://x", size=[1920, 1080])
    joined = " ".join(cmd)
    assert f"--user-data-dir={(tmp_path / 'prof').resolve()}" in cmd
    assert "CalculateNativeWinOcclusion" in joined and "HardwareMediaKeyHandling" in joined
    assert cmd[-1] == "--app=https://x" and "--window-size=1920,1080" in cmd


def test_check_obs_setup_warns_about_leaks():
    items = [{"sourceName": "모니터", "inputKind": "monitor_capture", "sceneItemEnabled": True}]
    inputs = [{"inputName": "데스크톱 오디오", "inputKind": "wasapi_output_capture"},
              {"inputName": "마이크", "inputKind": "wasapi_input_capture"}]
    report = check_obs_setup(items, inputs, {"마이크": True})
    warns = [r["msg"] for r in report if r["level"] == "warn"]
    assert any("화면 전체" in w for w in warns)
    assert any("데스크톱 오디오" in w and "마이크" not in w for w in warns)


def test_check_obs_setup_clean():
    items = [{"sourceName": "브라우저", "inputKind": "window_capture", "sceneItemEnabled": True},
             {"sourceName": "모니터", "inputKind": "monitor_capture", "sceneItemEnabled": False}]
    inputs = [{"inputName": "브라우저", "inputKind": "window_capture"},
              {"inputName": "브라우저 소리", "inputKind": "wasapi_process_output_capture"},
              {"inputName": "데스크톱 오디오", "inputKind": "wasapi_output_capture"}]
    report = check_obs_setup(items, inputs, {"데스크톱 오디오": True}, "브라우저", "브라우저 소리")
    assert all(r["level"] == "ok" for r in report), report


def test_status_includes_isolation(env):
    rec, obs, win = env
    st = rec.status()
    assert st["isolation"] and isinstance(st["isolation"][0]["msg"], str)



def test_recorder_preserves_profile_extensions_and_popup_blocking(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from recorder.browser import BrowserController

    ctl = BrowserController("msedge.exe", tmp_path / "browser-profile", extra_args=["--start-fullscreen"])
    ctl._pw = Mock()
    monkeypatch.setattr(ctl, "_pick_page", lambda url: None)
    ctl._launch("about:blank")
    args, options = ctl._pw.chromium.launch_persistent_context.call_args
    assert args[0] == str(ctl.profile_dir.resolve())
    for flag in ("--disable-extensions", "--disable-popup-blocking"):
        assert flag in options["ignore_default_args"]
        assert flag not in options["args"]
    assert options["chromium_sandbox"] and "--start-fullscreen" in options["args"]


def test_hide_window_defaults_off_and_offscreen_position():
    assert Config().browser.hide_window is False  # 기존 사용자 동작 유지
    assert effective_position([1920, 0], False) == [1920, 0]
    assert effective_position([1920, 0], True) == OFFSCREEN_POSITION
    assert effective_position(None, True) == OFFSCREEN_POSITION


def test_hide_window_sends_browser_offscreen(env):
    rec, obs, win = env
    rec.cfg.browser.hide_window = True
    rec.start(url="https://example.com/ep3")
    assert ("hide", 200) in win.calls and ("back", 200) not in win.calls
    assert win.fg == 111  # 포커스는 하던 작업으로 복귀
    # 최소화돼도 복원 후 다시 화면 밖으로
    win.minimized.add(200)
    rec.tick()
    assert win.calls[-2:] == [("restore", 200), ("hide", 200)]


def test_browser_launch_offscreen_but_mixer_visible(tmp_path):
    from unittest.mock import Mock

    from recorder.browser import BrowserController

    ctl = BrowserController("msedge.exe", tmp_path / "browser-profile", hide_window=True)
    ctl._pw = Mock()
    ctl._pick_page = lambda url: None
    ctl._launch("about:blank")
    args = ctl._pw.chromium.launch_persistent_context.call_args[1]["args"]
    assert f"--window-position={OFFSCREEN_POSITION[0]},{OFFSCREEN_POSITION[1]}" in args
    # 위치 인자만으로는 저장된 앱 창 위치로 반짝 뜨므로 최소화로 시작한다
    assert "--start-minimized" in args
    ctl._launch("about:blank", visible=True)  # 볼륨 믹서 설정 창은 보여야 함
    args = ctl._pw.chromium.launch_persistent_context.call_args[1]["args"]
    assert not any(a.startswith("--window-position=") for a in args)
    assert "--start-minimized" not in args


def test_existing_window_reused_after_restart(env):
    rec, obs, win = env
    rec.player.on_open = None  # 전용 창이 이미 떠 있어 새 창이 안 생기는 상황
    rec.browser = None
    rec.start(url="https://example.com/ep3")
    assert rec.browser.hwnd == 50
    assert obs.windows["브라우저"].startswith("이전 녹화 창")


def test_title_change_rebinds_on_tick(env):
    rec, obs, win = env
    rec.start(url="https://x")
    win.windows[1] = BrowserWindow(200, 2, "4화 - 스트리밍", "Chrome_WidgetWin_1", "chrome.exe")
    rec.tick()
    assert obs.windows["브라우저"].startswith("4화")


def test_binding_tolerates_title_change(env):
    rec, obs, win = env
    rec.start(url="https://x")
    win.windows[1] = BrowserWindow(200, 2, "제목 바뀜", "Chrome_WidgetWin_1", "chrome.exe")
    st = rec.status()
    assert st["obs"]["bindings"]["video"]["bound"] is True


def test_window_close_when_idle_is_silent(env):
    """녹화 종료로 우리가 닫은 창/유휴 상태 창 닫힘은 에러가 아니다."""
    rec, obs, win = env
    rec.start(url="https://x")
    rec.stop()  # close_on_stop: player.close() + browser=None
    rec.browser = BrowserWindow(200, 2, "3화", "Chrome_WidgetWin_1", "chrome.exe")
    win.windows = [w for w in win.windows if w.hwnd != 200]
    rec.tick()
    assert rec.browser is None
    assert not any("닫혔습니다" in e["msg"] for e in rec.events)


def test_window_missing_during_recording_needs_three_checks(env):
    rec, obs, win = env
    rec.start(url="https://x")
    win.windows = [w for w in win.windows if w.hwnd != 200]
    rec._guard_browser()
    rec._guard_browser()
    assert rec.browser is not None  # 일시적 미탐지는 오탐으로 보지 않는다
    assert not any("닫혔습니다" in e["msg"] for e in rec.events)
    rec._guard_browser()
    assert rec.browser is None
    assert any("닫혔습니다" in e["msg"] for e in rec.events)


def test_window_missing_rebinds_to_other_dedicated_window(env):
    rec, obs, win = env
    rec.start(url="https://x")
    win.windows = [w for w in win.windows if w.hwnd != 200]  # 50번 창은 남아 있음
    rec._guard_browser()
    assert rec.browser.hwnd == 50
    assert not any("닫혔습니다" in e["msg"] for e in rec.events)


def test_find_video_accepts_zero_area_and_bounding_failure():
    """메타데이터 전 크기 0인 <video>, bounding_box 실패 프레임도 영상으로 인정."""
    from recorder.browser import BrowserController

    class El:
        def bounding_box(self):
            raise RuntimeError("not visible")

        def dispose(self):
            pass

    class Handle:
        def as_element(self):
            return El()

        def dispose(self):
            pass

    class Frame:
        url = "https://player.example/embed"

        def evaluate_handle(self, js, selector):
            assert "bestArea = -1" in js  # 0 크기 영상도 후보
            return Handle()

    ctl = BrowserController.__new__(BrowserController)
    ctl.video_selector = "video"
    ctl._page = type("P", (), {"frames": [Frame()]})()
    found = ctl._find_video()
    assert found is not None


def test_find_video_falls_back_to_video_selector():
    from recorder.browser import BrowserController

    class Handle:
        def __init__(self, el):
            self._el = el

        def as_element(self):
            return self._el

        def dispose(self):
            pass

    class El:
        def bounding_box(self):
            return {"width": 640, "height": 360}

        def dispose(self):
            pass

    class Frame:
        url = "https://example.com/ep"

        def evaluate_handle(self, js, selector):
            return Handle(El() if selector == "video" else None)

    ctl = BrowserController.__new__(BrowserController)
    ctl.video_selector = ".player-container"  # 컨테이너를 가리키는 규칙
    ctl._page = type("P", (), {"frames": [Frame()]})()
    assert ctl._find_video() is not None


def test_offscreen_position_avoids_minimized_coordinate():
    from recorder.isolation import offscreen_position

    # -32000은 최소화 좌표라 쓰지 않는다. 가상 화면 왼쪽 바깥으로 보낸다.
    assert OFFSCREEN_POSITION != [-32000, -32000]
    assert offscreen_position(0, 0, 1920, 1080) == [-2020, 0]
    assert offscreen_position(-1920, 0, 1920, 1080) == [-3940, 0]


def test_bind_obs_forces_wgc_and_title_priority(env):
    rec, obs, win = env
    rec._bind_obs(BrowserWindow(200, 2, "3화", "Chrome_WidgetWin_1", "msedge.exe"))
    # 영상 소스: WGC(2)+제목 일치(1). BitBlt면 Chromium이 검은 화면이다.
    assert obs.settings["브라우저"]["method"] == 2
    assert obs.settings["브라우저"]["priority"] == 1
    # 오디오 소스는 창만 지정한다.
    assert "method" not in obs.settings["브라우저 소리"]


def _jpeg(color, size=(640, 360)):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def test_frame_is_blank():
    from recorder.core import frame_is_blank

    assert frame_is_blank(_jpeg((0, 0, 0))) is True
    assert frame_is_blank(None) is None
    import io

    from PIL import Image

    img = Image.new("RGB", (640, 360), (10, 10, 40))
    for x in range(0, 640, 80):
        for y in range(0, 360, 80):
            if (x // 80 + y // 80) % 2:
                img.paste((240, 240, 240), (x, y, x + 80, y + 80))
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    assert frame_is_blank(buf.getvalue()) is False


def test_verify_capture_blocks_blank_recording(env):
    from recorder.library import RecorderError

    rec, obs, win = env
    obs.shot = _jpeg((0, 0, 0))
    with pytest.raises(RecorderError, match="빈 화면"):
        rec._verify_capture()


def test_verify_capture_recovers_by_restoring_window(env):
    rec, obs, win = env
    rec.cfg.browser.hide_window = True
    rec.browser = BrowserWindow(200, 2, "3화", "Chrome_WidgetWin_1", "msedge.exe")
    obs.shot = _jpeg((0, 0, 0))
    orig_restore = win.restore_behind

    def restore(hwnd):
        orig_restore(hwnd)
        obs.shot = _jpeg((200, 30, 30))  # 단색이라도 검정과 다르면... 분산 0이라 빈 화면
        import io

        from PIL import Image

        img = Image.new("RGB", (640, 360), (20, 20, 60))
        img.paste((240, 240, 240), (0, 0, 320, 180))
        buf = io.BytesIO()
        img.save(buf, "JPEG")
        obs.shot = buf.getvalue()

    win.restore_behind = restore
    rec._verify_capture()  # 예외 없이 통과해야 한다
    assert ("restore", 200) in win.calls
