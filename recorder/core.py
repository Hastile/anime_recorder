"""녹화기 본체: 폰에서 보낸 페이지를 PC에서 열어 원본 화질로 녹화한다."""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from .config import Config
from .audio import Audio
from .adapters import Adapters, Action, origin, reanime
from .isolation import (GLOBAL_AUDIO_KINDS, BrowserWindow, WindowControl, build_browser_cmd,
                        check_obs_setup, effective_position, find_browser, popen_kwargs,
                        profile_pids)
from .library import Library, RecorderError, RecordingBusy, VIDEO_EXT, safe_filename
from .isolation import process_memory, APP_AUDIO_KINDS, WINDOW_KINDS
from .obs import ObsError
from .sessions import Session, SessionStore
from .stream import StreamManager
from .urls import normalize_url

log = logging.getLogger(__name__)


def parse_time(text: str | float | None) -> float | None:
    """'12:34', '1:02:03', '95' → 초. 비어 있으면 None."""
    if text is None or text == "":
        return None
    if isinstance(text, (int, float)):
        return float(text)
    parts = text.strip().split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        raise ValueError("시작 위치는 12:34 같은 형식으로 입력하세요")
    sec = 0.0
    for n in nums:
        sec = sec * 60 + n
    return sec


def frame_is_blank(data: bytes | None) -> bool | None:
    """OBS 소스 스크린샷(JPEG)이 빈 화면인지. 판단 불가면 None.

    검은/투명 캡처는 거의 균일한 색이라 밝기 분산이 0에 가깝다.
    어두운 장면이라도 자막·UI·노이즈가 있으면 분산이 생긴다.
    """
    if not data:
        return None
    try:
        import io

        from PIL import Image, ImageStat

        img = Image.open(io.BytesIO(data)).convert("L").resize((64, 36))
        stat = ImageStat.Stat(img)
        return stat.stddev[0] < 2.0
    except Exception:  # noqa: BLE001 - Pillow 없음/디코딩 실패
        # 균일한 640x360 JPEG는 수 KB 수준이다. 큰 파일은 내용이 있는 것.
        return len(data) < 6000


class LegacyPlayer:
    """Playwright가 없을 때: 브라우저만 띄우고 영상 조작은 하지 않는다."""

    controllable = False

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def open(self, url: str) -> None:
        url = normalize_url(url)
        b = self.cfg.browser
        exe = find_browser(b.executable)
        if not exe:
            raise RecorderError("녹화용 브라우저(크롬/엣지)를 찾을 수 없습니다. config.toml의 browser.executable을 지정하세요")
        subprocess.Popen(build_browser_cmd(
            exe, self.cfg.data_dir / "browser-profile", url,
            size=b.window_size or None,
            position=effective_position(b.window_position or None, b.hide_window),
            extra=b.extra_args),
            **popen_kwargs())

    def wait_for_video(self, timeout: float = 20) -> bool:
        return False

    def state(self) -> dict | None:
        return None

    def close(self) -> None:
        pass


def make_player(cfg: Config):
    try:
        import playwright  # noqa: F401
    except ImportError:
        log.warning("playwright가 없어 영상 자동 조작 없이 동작합니다 (pip install playwright)")
        return LegacyPlayer(cfg)
    from .browser import BrowserController

    b = cfg.browser
    ctl = BrowserController(find_browser(b.executable), cfg.data_dir / "browser-profile",
                            size=b.window_size or None, position=b.window_position or None,
                            extra_args=b.extra_args, hide_window=b.hide_window,
                            cdp_port=cfg.stream.cdp_port if cfg.stream.enabled else 0)
    ctl.video_timeout = b.video_timeout
    ctl.controllable = True
    return ctl


class Recorder:
    def __init__(self, cfg: Config, obs, *, player=None, sleep=time.sleep,
                 windows: WindowControl | None = None, pid_finder=None):
        self.cfg = cfg
        self.obs = obs
        self.player = player if player is not None else make_player(cfg)
        self.win = windows or WindowControl()
        self._pid_finder = pid_finder or (lambda: profile_pids(cfg.data_dir / "browser-profile"))
        local_obs = cfg.obs.host in {"localhost", "127.0.0.1", "::1"}
        self.audio = Audio(cfg.audio, self._pid_finder, cfg.obs.port if local_obs else None)
        if hasattr(self.player, "audio"):
            self.player.audio = self.audio
        self.stream = StreamManager(cfg.stream, self.audio, url_provider=self._current_url)
        self._sleep = sleep
        self.sessions = SessionStore(cfg.data_dir / "sessions")
        self.files = Library(self)
        self.sites = Adapters(cfg.data_dir)
        self.browser: BrowserWindow | None = None
        self._window_missing = 0
        self._isolation: tuple[float, list[dict]] = (0.0, [])
        self._lock = threading.RLock()
        self.active_id: str | None = None
        self._active_since = 0.0
        self.stop_on_end = False
        self.starting = False
        self.last_error: str | None = None
        self.events: deque[dict] = deque(maxlen=40)

    # ---- 이벤트 로그 -------------------------------------------------
    def event(self, msg: str, level: str = "info") -> None:
        getattr(log, "error" if level == "error" else "info")(msg)
        self.events.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "msg": msg, "level": level})

    def _current_url(self):
        try:
            if hasattr(self.player, "tabs"):
                return next((t["url"] for t in self.player.tabs() if t["current"]), None)
        except Exception:
            return None
        return None

    # ---- 상태 -------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            st = self.obs.status()
            # OBS에서 직접 녹화를 멈춘 경우 정리
            if (self.active_id and st.connected and not st.recording and not self.starting
                    and time.monotonic() - self._active_since > 5):
                self._finish(output_path=None, duration=None, note="OBS에서 녹화가 중지됨")
            active = self.sessions.get(self.active_id) if self.active_id else None
        rec_dir = self.obs.record_directory() if st.connected else None
        disk = None
        try:
            if not rec_dir:
                raise OSError
            u = shutil.disk_usage(rec_dir)
            disk = {"free": u.free, "total": u.total}
        except OSError:
            pass
        player = self.player.state() if not self.starting else None
        pids = self._pid_finder()
        browser = dict(alive=bool(pids), ram_bytes=process_memory(pids), tabs=[], url=None,
                       title=(player or {}).get("title"))
        if hasattr(self.player, "tabs") and not self.starting:
            try:
                browser["tabs"] = self.player.tabs()
                current = next((t for t in browser["tabs"] if t["current"]), {})
                browser.update(url=current.get("url"), title=current.get("title"))
            except Exception as e:
                browser["error"] = str(e)
        report = list(self.isolation(max_age=2)) if st.connected else []
        if rec_dir and self.cfg.recording.recordings_dir and Path(rec_dir).resolve() != Path(self.cfg.recording.recordings_dir).resolve():
            report.append(dict(level="warn", msg="OBS 저장 폴더와 recordings_dir 설정이 다릅니다"))
        details = self._bindings(report) if st.connected else {}
        return {
            "obs": dict(st.as_dict(), record_directory=rec_dir, **details),
            "browser": browser,
            "source": reanime.metadata(browser["url"], browser["title"]) if (player or {}).get("found") else None,
            "audio": self.audio.status(),
            "stream": self.stream.status(),
            "recordings_dir": self.cfg.recording.recordings_dir or rec_dir,
            "starting": self.starting,
            "last_error": self.last_error,
            "mode": (active.mode if active else ("pc" if (player or {}).get("found") else "phone-ready")),
            "session": active.__dict__.copy() if active else None,
            "player": player,
            "controllable": getattr(self.player, "controllable", False),
            "stop_on_end": self.stop_on_end,
            "disk": disk,
            "events": list(self.events)[:8],
            "isolation": report,
            "browser_window": self.browser.title if self.browser else None,
        }

    def _bindings(self, report):
        info = {"scene": None, "bindings": {}}
        try:
            info["scene"] = self.obs.scene_name()
            items = self.obs.scene_items()
            browser = self.browser
            current = next((w for w in self.win.find_windows({browser.pid})
                            if w.hwnd == browser.hwnd), None) if browser else None
            if current is None:
                # 서버 재시작 등으로 self.browser가 비었거나 낡았으면 전용 창을 다시 찾는다
                wins = self._browser_windows()
                current = wins[0] if wins else None
                if current:
                    self.browser = current
            for role, name, kinds in (("video", self.cfg.obs.video_source, WINDOW_KINDS),
                                      ("audio", self.cfg.obs.audio_source, APP_AUDIO_KINDS)):
                enabled = any(i.get("sourceName") == name and i.get("sceneItemEnabled")
                              and i.get("inputKind") in kinds for i in items)
                binding = dict(name=name, enabled=enabled, bound=False, window=None)
                info["bindings"][role] = binding
                if not enabled:
                    report.append(dict(level="warn", msg=f"현재 장면에서 {name or role} 소스가 비활성 또는 누락됨"))
                    continue
                window = self.obs.window(name)
                binding.update(window=window,
                               bound=bool(current and self._window_matches(window, current)))
                if not binding["bound"]:
                    report.append(dict(level="warn", msg=f"{name} 전용 창 연결 미확인"))
                if role == "audio":
                    binding.update(muted=self.obs.is_muted(name), monitoring=self.obs.monitor(name))
                    if binding["muted"]:
                        report.append(dict(level="warn", msg=f"{name} 음소거 중"))
                    if binding["monitoring"] != "OBS_MONITORING_TYPE_NONE":
                        report.append(dict(level="warn", msg=f"{name} 오디오 모니터링을 끄세요"))
        except ObsError as e:
            report.append(dict(level="warn", msg=f"OBS 소스 연결 확인 실패: {e}"))
        return info

    # ---- 녹화 -------------------------------------------------------
    def start(self, url: str = "", title: str = "", start_at: float | None = None,
              stop_on_end: bool = True, live: bool = False, current: bool = False,
              scene_note: str = "", prefix: str | None = None, expected_episode: str = "",
              lead_seconds: float = 3.0, origin: str = "") -> Session:
        """live: 폰에서 지금 재생 중인 위치를 보낸 경우. PC 준비에 걸린 시간만큼 앞으로 맞춘다."""
        if url:
            try:
                # 폰 주소창에서 읽은 주소에는 LRM 등 보이지 않는 문자가 섞일 수 있다.
                url = normalize_url(url)
            except ValueError as e:
                self.last_error = str(e)
                self.event(f"녹화 시작 실패: {e}", "error")
                raise RecorderError(str(e)) from e
        # 폰 주소창은 도메인만 읽히는 경우가 많다(Chrome/Samsung Internet은
        # 포커스 없을 때 경로를 숨김). 제목에 회차가 있는데 URL에 회차
        # 경로가 없거나 어긋나면 제목 검색으로 실제 재생 URL을 역추적한다.
        if url and reanime.matches(url):
            parsed = reanime.parse_episode_title(title)
            if parsed and (not reanime.slug(url) or reanime.episode(url) != parsed[1]):
                try:
                    if reanime.slug(url) and "/anime/" in url:
                        resolved = reanime.link(reanime.slug(url), parsed[1])
                    else:
                        resolved = reanime.resolve_from_title(title)
                except Exception as e:  # noqa: BLE001
                    msg = str(e) if isinstance(e, RecorderError) else f"제목으로 회차 주소 찾기 실패: {e}"
                    self.last_error = msg
                    self.event(f"녹화 시작 실패: {msg}", "error")
                    raise RecorderError(msg) from e
                if resolved:
                    self.event(f"폰 주소가 루트라 제목으로 회차 주소를 찾았습니다: {resolved}")
                    url = resolved
        requested = time.monotonic()
        phone_position = start_at if live else None
        with self._lock:
            status = self.obs.status()
            if self.starting or self.active_id or status.recording:
                raise RecorderError("이미 녹화 중입니다")
            if not status.connected:
                raise RecorderError("OBS WebSocket 연결을 확인하세요")
            self.starting = True
        try:
            playing = False
            source = None
            if expected_episode and (not current or live):
                raise RecorderError("현재 선택한 회차에서만 자동 이름을 쓸 수 있습니다")
            if current:
                st = self.player.state() or {}
                if not st.get("found"):
                    raise RecorderError("현재 페이지에서 영상을 찾지 못했습니다")
                if hasattr(self.player, "tabs"):
                    url = next((t["url"] for t in self.player.tabs() if t["current"]), "")
                else:
                    url = getattr(self.player, "opened", "")
                if not url:
                    raise RecorderError("현재 영상 주소를 확인할 수 없습니다")
                source = reanime.metadata(url, st.get("title"))
                if expected_episode and (not source or expected_episode != f"{source['key']}:{source['episode']}"):
                    raise RecorderError("선택한 회차가 변경됐습니다. 리모컨에서 확인 후 다시 눌러 주세요")
                self.control("pause")
                if start_at is not None:
                    self.seek(to=start_at)
                if source:
                    start_at = (self.player.capture_position() if hasattr(self.player, "capture_position")
                                else self.player.state()["time"])
                    if hasattr(self.player, "tabs"):
                        tab = next(t for t in self.player.tabs() if t["current"])
                        if reanime.metadata(tab["url"], tab["title"]) != source:
                            raise RecorderError("녹화 준비 중 회차가 변경됐습니다")
                    source["duration"] = st.get("duration")
                    proposed = reanime.filename(source, start_at, scene_note, prefix)
                    title = title or proposed
                else:
                    start_at = st["time"] if start_at is None else start_at
                    title = title or st.get("title", "")
                if self.cfg.browser.fill_video:
                    self.control("fill")
                self._refresh_binding(self.browser)
                playing = True
            elif url:
                playing = self._prepare(url, start_at)
                st = self.player.state() or {}
                # 메타데이터는 PC 페이지에서 읽어 자동 파일명을 유지한다.
                source = reanime.metadata(url, st.get("title"))
                if source:
                    source["duration"] = st.get("duration")
                    proposed = reanime.filename(
                        source, max(0.0, (start_at or 0) - (lead_seconds if live else 0)),
                        scene_note, prefix)
                    title = proposed
                elif not title:
                    title = st.get("title") or ""
            self._ensure_scene()
            if url and hasattr(self.player, "audio"):
                bindings = self._bindings([])["bindings"]
                if not all(bindings.get(k, {}).get("bound") for k in ("audio", "video")):
                    # 제목 변경/서버 재시작으로 연결이 풀렸으면 창을 다시 찾아 재바인딩
                    if self._recover_binding():
                        bindings = self._bindings([])["bindings"]
                audio = bindings.get("audio", {})
                problems = []
                if not self.audio.ready:
                    problems.append("PC 무음 오디오 경로 미확인" + (f"({self.audio.error})" if self.audio.error else ""))
                for role, label in (("video", "녹화 창"), ("audio", "녹화 창 소리")):
                    b = bindings.get(role, {})
                    if not b.get("enabled"):
                        problems.append(f"{label} 소스가 현재 장면에 없거나 꺼짐")
                    elif not b.get("bound"):
                        problems.append(f"{label} 소스가 전용 창에 연결 안 됨")
                if problems:
                    raise RecorderError("OBS 녹화 준비 실패: " + ", ".join(problems)
                                        + f" (장면: {self._scene_label()})")
                if audio.get("muted", True) or audio.get("monitoring") != "OBS_MONITORING_TYPE_NONE":
                    raise RecorderError("OBS 앱 오디오 음소거 해제와 모니터링 끄기를 확인하세요")
            if url or current:
                self._verify_capture()
            try:
                self.obs.start()
            except ObsError as e:
                raise RecorderError(f"OBS 녹화 시작 명령 실패: {e} (장면: {self._scene_label()})")
            # start_record가 성공 응답이어도 출력이 안 켜지는 경우가 있다
            # (인코더/저장 경로 오류 등). 실제 녹화 상태를 확인해야
            # 폰에 "녹화 중"이라고 거짓말하지 않는다.
            for _ in range(12):
                if self.obs.status().recording:
                    break
                self._sleep(0.25)
            else:
                st = self.obs.status()
                raise RecorderError(
                    "OBS 녹화 시작 명령 후에도 녹화 상태가 아닙니다"
                    + (f": {st.error}" if st.error else "")
                    + f" (장면: {self._scene_label()}) OBS 녹화 설정(인코더/저장 폴더)을 확인하세요")
            if playing:
                # 녹화가 시작된 다음 재생해야 앞부분이 잘리지 않는다
                try:
                    if live and start_at is not None:
                        # 폰은 계속 재생 중. 준비 시간만큼 앞으로 가되,
                        # 장면 앞부분을 놓치지 않게 lead_seconds만큼 뒤에서 시작한다.
                        effective = max(0.0, start_at + (time.monotonic() - requested)
                                        - max(0.0, lead_seconds))
                        self.player.seek(to=effective)
                        start_at = effective
                    self.player.play()
                except Exception as e:  # noqa: BLE001
                    self.event(f"재생 시작 실패: {e}", "error")
            with self._lock:
                s = self.sessions.create(title=title, url=url, start_at=start_at, source=source,
                                     mode="phone" if (live or origin == "phone") else "pc",
                                     phone_position=phone_position,
                                     lead_seconds=max(0.0, lead_seconds) if live else 0.0)
                self.active_id, self._active_since = s.id, time.monotonic()
                self.stop_on_end = bool(stop_on_end and playing)
            self.last_error = None
            self.event(f"녹화 시작: {s.title}")
            return s
        except RecorderError as e:
            self.last_error = str(e)
            self.event(f"녹화 시작 실패: {e}", "error")
            raise
        except Exception as exc:
            self.last_error = f"녹화 준비 실패: {exc}"
            self.event(self.last_error, "error")
            raise RecorderError(self.last_error) from exc
        finally:
            self.starting = False

    def control(self, name):
        try:
            getattr(self.player, name)()
        except Exception as e:
            raise RecorderError(f"{name} 조작 실패: {e}") from e

    def _current_page_url(self):
        try:
            return self.player.call(lambda: self.player._page.url if self.player._alive() else "", timeout=5)
        except Exception:  # noqa: BLE001
            return ""

    def browse(self, req: Action):
        if req.url:
            try:
                req = req.model_copy(update={"url": normalize_url(req.url)})
            except ValueError as e:
                raise RecorderError(str(e)) from e
        with self._lock:
            if not hasattr(self.player, "call"):
                raise RecorderError("사이트 탐색은 Playwright가 필요합니다")
            if req.action != "quality" and (self.starting or self.active_id or self.obs.status().recording):
                raise RecorderError("녹화 중에는 페이지를 바꿀 수 없습니다")
            if req.action in ("previous", "next"):
                target = self.player.call(lambda: self.sites.run(self.player, req))["target"]
                req = Action(action="watch", url=target)
            # 검색·회차 목록은 재생 페이지를 갈아치우지 않는다.
            # Reanime 공개 HTML로 목록만 읽고, 실패했을 때만 브라우저로 연다.
            if req.action in ("search", "episodes") and (
                    reanime.matches(req.url) or not req.url):
                current_url = self._current_page_url()
                playing = bool((self.player.state() or {}).get("found"))
                try:
                    if req.action == "search":
                        return reanime.search_http(req.value)
                    target_url = req.url or current_url
                    if not reanime.slug(target_url):
                        raise RecorderError("먼저 작품을 검색해 선택하거나 재생 중인 작품이 있어야 합니다")
                    return reanime.listing_http(
                        target_url,
                        current=reanime.episode(current_url)
                        if reanime.slug(current_url) == reanime.slug(target_url) else None)
                except RecorderError:
                    raise
                except Exception as exc:  # noqa: BLE001 - HTML 구조 변경 등
                    if playing:
                        # 브라우저로 열면 지금 재생이 끊긴다. 끊지 않고 이유를 알린다.
                        raise RecorderError(
                            f"탐색 목록을 읽지 못했습니다 ({str(exc)[:160]}). "
                            "재생을 끊지 않기 위해 페이지는 그대로 뒀습니다") from exc
                    self.event(f"탐색 HTML 읽기 실패, 브라우저로 엽니다: {exc}", "error")
                    if not req.url:
                        req = Action(action=req.action, url=current_url, value=req.value)
            if req.url:
                if req.action == "quality":
                    raise ValueError("화질은 현재 영상에서만 선택할 수 있습니다")
                target = reanime.destination(req)
                self.browser = self._open_window(target, list_only=req.action == "episodes" and reanime.matches(target))
            result = self.player.call(lambda: self.sites.run(self.player, req),
                                      timeout=self.cfg.browser.video_timeout + 30)
            if req.action == "watch":
                # 탐색 재생에서도 전체화면 채우기. 녹화 때만 적용하면
                # 폰 스트림에서 플레이어 주변 UI까지 보인다.
                if self.cfg.browser.fill_video:
                    try:
                        self.control("fill")
                    except RecorderError as e:
                        self.event(f"전체화면 채우기 실패: {e}", "error")
                self._refresh_binding(self.browser)
                self.control("play")
            return result

    def _check_monitor(self):
        if not self.obs.status().connected:
            raise RecorderError("OBS가 연결되지 않아 모니터링 상태를 확인할 수 없습니다")
        name = self.cfg.obs.audio_source
        if not name or self.obs.monitor(name) != "OBS_MONITORING_TYPE_NONE":
            raise RecorderError("OBS에서 녹화 창 소리 모니터링을 꺼 주세요")

    def prepare_mixer(self):
        with self._lock:
            if self.starting or self.active_id or self.obs.status().recording:
                raise RecorderError("녹화를 마친 뒤 설정하세요")
            if not hasattr(self.player, "prepare_mixer"):
                raise RecorderError("Playwright 전용 브라우저가 필요합니다")
            self.browser = self._open_window(None)

    def _open_window(self, url, *, list_only=False):
        if url:
            url = normalize_url(url)
            origin(url)
        if isinstance(self.player, LegacyPlayer):
            raise RecorderError("무음 경로를 확인하려면 Playwright가 필요합니다")
        if url and hasattr(self.player, "audio"):
            self._check_monitor()
        if url and hasattr(self.player, "video_selector"):
            self.player.video_selector = self.sites.spec(url).video or "video"
        b = self.cfg.browser
        prev_focus = self.win.foreground()
        before = {w.hwnd for w in self._browser_windows()}
        try:
            if url:
                if list_only:
                    self.player.open(url, list_only=True)
                else:
                    self.player.open(url)
            else:
                self.player.prepare_mixer()
        except Exception as e:
            if b.send_to_back:
                self.win.focus(prev_focus)
            raise RecorderError(str(e)) from e
        found = None
        for _ in range((int(b.wait_seconds / 0.5) or 1) if self.win.ok else 0):
            found = next((w for w in self._browser_windows() if w.hwnd not in before), None)
            if not found and self.browser:
                found = next((w for w in self._browser_windows() if w.hwnd == self.browser.hwnd), None)
            if not found and not self.browser:
                # 서버 재시작 후처럼 전용 창이 이미 떠 있으면 새 창이 안 생긴다.
                # 전용 프로필 창 중 가장 큰 것을 그대로 쓴다.
                wins = self._browser_windows()
                found = wins[0] if wins else None
            if found:
                break
            self._sleep(0.5)
        if found and url and b.hide_window:
            # 화면 밖으로 보내고 작업표시줄에서도 숨김 (캡처는 유지)
            self.win.hide_offscreen(found.hwnd)
            self.win.focus(prev_focus)
        elif found and b.send_to_back:
            # 녹화 창은 뒤로, 포커스는 하던 작업으로 (PC 작업 방해 X)
            self.win.send_to_back(found.hwnd)
            self.win.focus(prev_focus)

        return found

    def _prepare(self, url: str, start_at: float | None) -> bool:
        """페이지를 열고 영상을 시작 위치에 맞춰 멈춰 둔다. 영상 조작이 되면 True."""
        b = self.cfg.browser
        found = self._open_window(url)
        playing = False
        if getattr(self.player, "controllable", False):
            if self.player.wait_for_video(b.video_timeout):
                try:
                    self.player.play(start_at)  # 버퍼링/메타데이터 로드
                    self.player.pause()
                    if start_at is not None:
                        self.player.seek(to=start_at)
                    if b.fill_video:
                        self.player.fill()
                    playing = True
                except Exception as e:  # noqa: BLE001
                    self.event(f"영상 조작 실패: {e}", "error")
            else:
                diag = getattr(self.player, "video_diag", "")
                self.event("페이지에서 영상을 찾지 못해 화면 그대로 녹화합니다"
                           + (f" ({diag})" if diag else ""), "error")
        else:
            self._sleep(b.wait_seconds)

        self._refresh_binding(found)
        return playing

    def _refresh_binding(self, found):
        if found:
            # 페이지가 로드된 뒤의 제목으로 다시 읽어서 OBS 소스에 연결
            self.browser = next((w for w in self._browser_windows() if w.hwnd == found.hwnd), found)
            self._bind_obs(self.browser)
        elif self.win.ok:
            self.event("녹화 창을 찾지 못해 OBS 소스를 자동 연결하지 못했습니다", "error")

    def stop(self, note: str = "녹화 종료") -> Session | None:
        with self._lock:
            if self.starting:
                raise RecorderError("녹화를 준비하고 있습니다")
            return self._stop(note)

    def _stop(self, note):
        st = self.obs.status()
        if not st.recording:
            raise RecorderError("녹화 중이 아닙니다")
        duration = st.duration_ms / 1000
        try:
            path = self.obs.stop()
        except ObsError as e:
            raise RecorderError(str(e))
        with self._lock:
            return self._finish(output_path=path, duration=duration, note=note)

    def pause(self) -> None:
        """영상과 녹화를 함께 일시정지."""
        try:
            self.obs.pause()
        except ObsError as e:
            raise RecorderError(str(e))
        self._player_call("pause")
        self.event("일시정지")

    def resume(self) -> None:
        self._player_call("play")
        try:
            self.obs.resume()
        except ObsError as e:
            raise RecorderError(str(e))
        self.event("다시 녹화")

    def caption(self) -> dict:
        if not hasattr(self.player, "caption"):
            return {"text": "", "time": None, "source": None, "tracks": []}
        return self.player.caption() or {"text": "", "time": None, "source": None, "tracks": []}

    def caption_tracks(self) -> dict:
        """자막 트랙 목록. 플레이어 설정 메뉴까지 열어 읽는다."""
        if not hasattr(self.player, "caption_tracks"):
            return {"tracks": [], "message": "이 브라우저는 자막 목록을 지원하지 않습니다"}
        try:
            return self.player.caption_tracks()
        except Exception as e:  # noqa: BLE001
            raise RecorderError(str(e))

    def set_caption_track(self, index: int = -2, label: str = "", language: str = "") -> dict:
        if not hasattr(self.player, "set_caption_track"):
            raise RecorderError("이 브라우저는 자막 트랙 변경을 지원하지 않습니다")
        try:
            return self.player.set_caption_track(index, label=label, language=language)
        except RecorderError:
            raise
        except Exception as e:  # noqa: BLE001
            raise RecorderError(str(e))

    def seek(self, delta: float | None = None, to: float | None = None) -> float:
        if not getattr(self.player, "controllable", False):
            raise RecorderError("이 브라우저는 영상 조작을 지원하지 않습니다")
        try:
            return self.player.seek(delta=delta, to=to)
        except Exception as e:  # noqa: BLE001
            raise RecorderError(str(e))

    def _player_call(self, name: str) -> None:
        if getattr(self.player, "controllable", False):
            try:
                getattr(self.player, name)()
            except Exception as e:  # noqa: BLE001
                self.event(f"영상 조작 실패: {e}", "error")

    def _finish(self, output_path: str | None, duration: float | None, note: str) -> Session | None:
        if not self.active_id:
            return None
        s = self.sessions.get(self.active_id)
        self.active_id, self.stop_on_end = None, False
        s.ended_at = datetime.now().isoformat(timespec="seconds")
        s.output_path = output_path or self._guess_latest_recording(s)
        s.duration = duration
        self.sessions.save(s)
        self.event(f"{note}: {Path(s.output_path).name if s.output_path else '파일 경로 미확인'}")
        if self.cfg.browser.close_on_stop and (self.browser or s.url):
            # 창을 닫는 동안 백그라운드 guard가 "창이 닫혔습니다"로
            # 오탐하지 않게, 먼저 참조를 비우고 닫는다.
            self.browser = None
            self.player.close()
        if output_path and self.cfg.recording.rename_to_title and s.title:
            threading.Thread(target=self._rename_file_later, args=(s.id,), daemon=True).start()
        return s

    def _guess_latest_recording(self, s: Session) -> str | None:
        rec_dir = self.obs.record_directory()
        if not rec_dir or not Path(rec_dir).is_dir():
            return None
        started = datetime.fromisoformat(s.started_at).timestamp() - 30
        files = [p for p in Path(rec_dir).iterdir()
                 if p.suffix.lower() in VIDEO_EXT and p.stat().st_mtime >= started]
        return str(max(files, key=lambda p: p.stat().st_mtime)) if files else None

    # ---- 이름 변경 ----------------------------------------------------
    def rename(self, sid: str, title: str) -> Session:
        title = title.strip()
        if not title:
            raise ValueError("이름을 입력하세요")
        with self._lock:
            s = self.sessions.get(sid)
            if sid == self.active_id or not s.output_path:
                # 활성 녹화는 종료 후 적용할 제목만 예약한다.
                s.title = title
                self.sessions.save(s)
                return s
            return self._rename_file(sid, title)

    def _rename_file(self, sid: str, title=None) -> Session:
        with self._lock:
            s = self.sessions.get(sid)
            if not s.output_path:
                return s
            src = Path(s.output_path)
            root = self.files.root()
            if not src.is_relative_to(root):
                raise RecorderError("OBS 파일이 관리 폴더 밖에 있습니다")
            self.files.move(src.relative_to(root).as_posix(), title or s.title)
            return self.sessions.get(sid)

    def _rename_file_later(self, sid: str) -> None:
        # OBS가 파일을 다 닫을 때까지 잠깐 기다리며 재시도
        for _ in range(10):
            try:
                s = self._rename_file(sid)
                if s.output_path:
                    self.event(f"저장: {Path(s.output_path).name}")
                return
            except (PermissionError, RecordingBusy):
                time.sleep(1)
            except (OSError, KeyError, ValueError, RecorderError) as e:
                self.event(f"이름 변경 실패: {e}", "error")
                return
        self.event("파일이 사용 중이라 이름을 바꾸지 못했습니다. 녹화본 목록에서 다시 시도하세요", "error")

    # ---- 녹화 전용 브라우저 창 -----------------------------------------
    def _browser_windows(self) -> list[BrowserWindow]:
        return self.win.find_windows(self._pid_finder())

    def _scene_label(self) -> str:
        try:
            return self.obs.scene_name() or "미확인"
        except Exception:  # noqa: BLE001
            return "미확인"

    def _ensure_scene(self) -> None:
        """녹화 전용 장면으로 맞춘다. 다른 장면에 있으면 소스가 있는 장면을 찾아 전환."""
        try:
            current = self.obs.scene_name()
            wanted = self.cfg.obs.scene.strip()
            if wanted:
                if current != wanted:
                    self.obs.set_scene(wanted)
                    self.event(f"OBS 장면 전환: {current} → {wanted}")
                return
            names = [n for n in (self.cfg.obs.video_source, self.cfg.obs.audio_source) if n]
            if not names:
                return
            def has_sources(scene):
                items = self.obs.scene_items(scene)
                return all(any(i.get("sourceName") == n and i.get("sceneItemEnabled")
                               for i in items) for n in names)
            if has_sources(current):
                return
            for scene in self.obs.scenes():
                if scene != current and has_sources(scene):
                    self.obs.set_scene(scene)
                    self.event(f"OBS 장면 전환: {current} → {scene} (녹화 소스가 있는 장면)")
                    return
        except ObsError as e:
            self.event(f"OBS 장면 확인 실패: {e}", "error")

    @staticmethod
    def _window_matches(obs_value, current: BrowserWindow) -> bool:
        """OBS에 저장된 창 값과 현재 창이 같은 창인지. 제목은 재생 중에도 바뀐다."""
        if not obs_value:
            return False
        if obs_value == current.obs_value:
            return True
        # 제목:클래스:실행파일 에서 클래스/실행파일이 같으면 같은 전용 창으로 본다
        parts = str(obs_value).rsplit(":", 2)
        return len(parts) == 3 and parts[1] == current.cls and parts[2] == current.exe

    def _recover_binding(self) -> bool:
        """전용 창을 다시 찾아 OBS 소스에 재연결한다. 성공하면 True."""
        wins = self._browser_windows()
        if not wins:
            self.event("전용 브라우저 창을 찾지 못했습니다 (프로필 프로세스 미감지)", "error")
            return False
        w = wins[0]
        if self.win.is_minimized(w.hwnd):
            self.win.restore_behind(w.hwnd)
        if self.cfg.browser.hide_window:
            self.win.hide_offscreen(w.hwnd)
        self.browser = w
        self._bind_obs(w)
        return True

    def _bind_obs(self, w: BrowserWindow) -> None:
        bound = False
        for name in (self.cfg.obs.video_source, self.cfg.obs.audio_source):
            if not name:
                continue
            try:
                # 영상 소스는 WGC+제목 일치까지 고정한다. BitBlt로 남아 있으면
                # Chromium 창이 검은 화면으로 찍힌다.
                self.obs.set_window(name, w.obs_value,
                                    capture=name == self.cfg.obs.video_source)
                bound = True
            except ObsError as e:
                self.event(f"OBS 소스 '{name}' 연결 실패: {e}", "error")
        if bound:
            self.event(f"녹화 창 연결: {w.title} ({w.exe})")
        self._isolation = (0.0, [])

    def _capture_blank(self) -> bool | None:
        name = self.cfg.obs.video_source
        if not name:
            return None
        try:
            return frame_is_blank(self.obs.screenshot(640, name=name))
        except Exception:  # noqa: BLE001 - 스크린샷 실패는 판단 불가로
            return None

    def _fit_scene_item(self) -> None:
        """영상 소스 장면 아이템이 캔버스 밖/0크기면 화면에 맞춘다."""
        name = self.cfg.obs.video_source
        if not name:
            return
        try:
            scene = self.obs.scene_name()
            item = next((i for i in self.obs.scene_items(scene)
                         if i.get("sourceName") == name), None)
            if not item or item.get("sceneItemId") is None:
                return
            t = item.get("sceneItemTransform") or {}
            w = t.get("width") or 0
            h = t.get("height") or 0
            x, y = t.get("positionX") or 0, t.get("positionY") or 0
            vs = self.obs.video_settings()
            bw, bh = vs.get("base_width") or 1920, vs.get("base_height") or 1080
            if w > 0 and h > 0 and x < bw and y < bh and x + w > 0 and y + h > 0:
                return
            self.obs.set_scene_item_transform(scene, item["sceneItemId"], {
                "positionX": 0, "positionY": 0, "rotation": 0,
                "scaleX": 1, "scaleY": 1, "alignment": 5,
                "boundsType": "OBS_BOUNDS_SCALE_INNER",
                "boundsAlignment": 0, "boundsWidth": bw, "boundsHeight": bh,
                "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0,
            })
            self.event(f"영상 소스 '{name}' 장면 배치를 캔버스에 맞췄습니다")
        except Exception as e:  # noqa: BLE001
            self.event(f"영상 소스 장면 배치 확인 실패: {e}", "error")

    def _verify_capture(self) -> None:
        """녹화 전에 OBS가 실제로 프레임을 잡는지 확인한다.

        바인딩 로그만으로는 빈 파일이 생기는 걸 못 막는다. 소스
        스크린샷이 빈 화면이면 창을 화면 안 맨 뒤로 되돌려 재확인하고,
        그래도 비면 녹화를 시작하지 않고 이유를 알린다.
        """
        self._fit_scene_item()
        blank = self._capture_blank()
        if blank is not True:
            return
        for _ in range(2):
            self._sleep(0.7)
            if self._capture_blank() is not True:
                return
        # 화면 밖 배치가 캡처를 죽이는 경우: 화면 안 맨 뒤로 되돌린다.
        w = self.browser
        if w and self.cfg.browser.hide_window:
            self.event("캡처가 빈 화면이라 녹화 창을 화면 안 맨 뒤로 되돌립니다", "error")
            self.win.restore_behind(w.hwnd)
            self._sleep(0.7)
            self._bind_obs(w)
            self._sleep(0.7)
            if self._capture_blank() is not True:
                self.event("화면 안 배치에서는 캡처가 됩니다. 이번 녹화는 창을 맨 뒤에 둡니다")
                return
        settings = {}
        try:
            settings = self.obs.input_settings(self.cfg.obs.video_source)
        except Exception:  # noqa: BLE001
            pass
        raise RecorderError(
            "OBS 윈도우 캡처가 빈 화면입니다. 녹화를 시작하지 않았습니다. "
            f"(소스: {self.cfg.obs.video_source}, 장면: {self._scene_label()}, "
            f"method: {settings.get('method')}, priority: {settings.get('priority')}, "
            f"window: {settings.get('window')}) "
            "OBS에서 해당 소스 미리보기가 보이는지 확인하세요")

    def _guard_browser(self) -> None:
        """녹화 중 창이 최소화되면 캡처가 멈추므로 맨 뒤에서 다시 복원한다.

        창이 사라졌을 때: 다른 전용 창이 있으면 그쪽으로 재연결하고,
        녹화 중이 아니면 조용히 정리한다(종료 시 close_on_stop으로
        우리가 닫은 창을 에러로 보고하면 안 된다). 녹화 중이면
        연속 3회 확인한 뒤에야 닫힘으로 판정한다(제목 변경/복원 중
        일시적 미탐지 오탐 방지).
        """
        w = self.browser
        if not w:
            return
        if not self.win.exists(w.hwnd):
            wins = [x for x in self._browser_windows() if x.hwnd != w.hwnd]
            if wins:
                self._window_missing = 0
                self.browser = wins[0]
                self._bind_obs(wins[0])
                return
            if not (self.active_id or self.starting):
                self.browser = None
                self._window_missing = 0
                self.audio.ready = False
                return
            self._window_missing += 1
            if self._window_missing >= 3:
                self.browser = None
                self._window_missing = 0
                self.audio.ready = False
                self.event("녹화 창이 닫혔습니다", "error")
            return
        self._window_missing = 0
        if self.win.is_minimized(w.hwnd):
            self.win.restore_behind(w.hwnd)
            if self.cfg.browser.hide_window:
                self.win.hide_offscreen(w.hwnd)
            self.event("녹화 창이 최소화되어 맨 뒤에 다시 띄웠습니다")

    # ---- 격리 점검 ---------------------------------------------------
    def isolation(self, max_age: float = 10.0) -> list[dict]:
        ts, cached = self._isolation
        if time.monotonic() - ts < max_age and cached:
            return cached
        try:
            inputs = self.obs.inputs()
            muted = {i["inputName"]: self.obs.is_muted(i["inputName"])
                     for i in inputs if i.get("inputKind") in GLOBAL_AUDIO_KINDS}
            report = check_obs_setup(self.obs.scene_items(), inputs, muted,
                                     self.cfg.obs.video_source, self.cfg.obs.audio_source)
        except ObsError as e:
            return [{"level": "warn", "msg": f"OBS 설정을 읽지 못했습니다: {e}"}]
        exe = find_browser(self.cfg.browser.executable)
        if exe:
            report.append({"level": "ok", "msg": f"녹화 전용 브라우저: {Path(exe).name} (별도 프로필)"})
        else:
            report.append({"level": "warn", "msg": "녹화용 브라우저(크롬/엣지)를 찾을 수 없습니다"})
        if not getattr(self.player, "controllable", False):
            report.append({"level": "warn", "msg": "영상 자동 조작이 꺼져 있습니다 (pip install playwright)"})
        if not (self.cfg.obs.video_source or self.cfg.obs.audio_source):
            report.append({"level": "warn", "msg": "OBS 소스 자동 연결이 꺼져 있습니다 "
                           "(config.toml의 obs.video_source / audio_source)"})
        self._isolation = (time.monotonic(), report)
        return report

    # ---- 백그라운드 루프 ------------------------------------------------
    def tick(self) -> None:
        if self.audio.ready:
            try:
                self.audio.guard()
                self._check_monitor()
            except (ObsError, RecorderError) as exc:
                self.audio.ready = False
                self.audio.error = str(exc)
                self.player.close()
                self.event(str(exc), "error")
                if self.active_id and not self.starting:
                    self.stop(note="오디오 경로 문제로 녹화를 멈췄습니다")
                    return
        self._guard_browser()
        if self.browser and self.win.ok:
            cur = next((w for w in self._browser_windows()
                        if w.hwnd == self.browser.hwnd), None)
            if cur and cur.obs_value != self.browser.obs_value:
                self.browser = cur
                self._bind_obs(cur)  # 제목이 바뀌면 OBS 창 캡처가 풀릴 수 있다
        if not self.active_id:
            return
        if self.stop_on_end:
            st = self.player.state()
            if st and st.get("found"):
                dur = st.get("duration")
                ended = st.get("ended") or (dur and st.get("time", 0) >= dur - 0.3 and st.get("paused"))
                if ended:
                    try:
                        self.stop(note="영상이 끝나 녹화를 멈췄습니다")
                    except RecorderError as e:
                        self.stop_on_end = False
                        self.event(f"자동 정지 실패: {e}", "error")
                    return
        if time.monotonic() - self._active_since > 5:
            with self._lock:
                st = self.obs.status()
                if not self.starting and st.connected and not st.recording:
                    self._finish(output_path=None, duration=None, note="OBS에서 녹화가 중지됨")

    def run_loop(self, stop_event: threading.Event, interval: float = 1.0) -> None:
        while not stop_event.wait(interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 루프는 절대 죽지 않게
                log.exception("백그라운드 작업 오류")
