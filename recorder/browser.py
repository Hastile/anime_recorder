"""녹화용 브라우저 조작 (Playwright).

폰에서 공유한 주소를 PC의 녹화 전용 브라우저로 열고,
- 영상 찾기 (iframe 안의 플레이어 포함)
- 시작 위치로 이동, 재생, 소리 켜기
- 영상을 창에 꽉 채우기 (녹화 화면을 깔끔하게)
- 재생 상태 읽기 (끝나면 녹화 자동 정지에 사용)
- 폰에서 재생/일시정지/이동

Playwright의 동기 API는 만든 스레드에서만 써야 하므로, 전용 작업 스레드 하나에서 모두 처리한다.
"""

from __future__ import annotations

import logging
import queue
import threading
from concurrent.futures import Future
from pathlib import Path

from .isolation import ANTI_THROTTLE_ARGS, effective_position
from .audio import SILENCE

log = logging.getLogger(__name__)


class BrowserError(RuntimeError):
    pass


# 페이지 안에서 가장 큰 <video>를 찾는다
_FIND_VIDEO = """selector => {
  const vids = [...document.querySelectorAll(selector)];
  let best = null, bestArea = 0;
  for (const v of vids) {
    if (v.tagName !== "VIDEO") continue;
    const r = v.getBoundingClientRect();
    const area = Math.max(r.width * r.height, (v.videoWidth || 0) * (v.videoHeight || 0) / 100);
    if (area > bestArea) { best = v; bestArea = area; }
  }
  return best;
}"""

_STATE = """(v) => ({ time: v.currentTime || 0, currentTime: v.currentTime || 0, volume: v.volume, duration: isFinite(v.duration) ? v.duration : null,
  paused: v.paused, ended: v.ended, muted: v.muted })"""

# 자막 별도 파싱: 소프트 자막은 textTrack 큐나 플레이어 자막 DOM에 있다.
# 하드섭(H-SUB)은 영상에 박혀 있어 분리할 수 없고, 그 경우 text는 비어 있다.
_CAPTION = """(v) => {
  const clean = (t) => { const d = document.createElement('div');
    d.innerHTML = t || ''; return d.textContent.replace(/\\s+/g, ' ').trim(); };
  const tracks = [...(v.textTracks || [])].map((t, i) =>
    ({index: i, label: t.label || '', language: t.language || '', mode: t.mode}));
  for (const mode of ['showing', 'hidden']) {
    for (const t of v.textTracks || []) {
      if (t.mode !== mode || !t.activeCues) continue;
      const text = [...t.activeCues].map(c => clean(c.text)).filter(Boolean).join(' ');
      if (text) return {text, time: v.currentTime || 0, source: 'track', tracks};
    }
  }
  const sels = ['.jw-captions', '.jw-text-track-cue', '.vjs-text-track-display',
                '[class*="caption" i]', '[class*="subtitle" i]', '[class*="subtitles" i]'];
  for (const sel of sels) {
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      const text = clean(el.innerText || el.textContent);
      if (text && text.length <= 300)
        return {text, time: v.currentTime || 0, source: 'dom', tracks};
    }
  }
  return {text: '', time: v.currentTime || 0, source: null, tracks};
}"""

_FILL_CSS = ("position:fixed!important;inset:0!important;left:0!important;top:0!important;"
             "width:100vw!important;height:100vh!important;max-width:none!important;max-height:none!important;"
             "margin:0!important;padding:0!important;border:0!important;transform:none!important;"
             "z-index:2147483647!important;background:#000!important;")

_APPLY_FILL = """(el, css) => {
  el.dataset.arPrevStyle = el.getAttribute('style') || '';
  el.setAttribute('style', el.dataset.arPrevStyle + ';' + css);
  if (el.tagName === 'VIDEO') { el.style.setProperty('object-fit', 'contain', 'important'); el.controls = false; }
  document.documentElement.style.setProperty('overflow', 'hidden', 'important');
  document.body && document.body.style.setProperty('overflow', 'hidden', 'important');
}"""


class BrowserController:
    def __init__(self, executable: str | None, profile_dir: Path, *, size: list[int] | None = None,
                 position: list[int] | None = None, extra_args: list[str] | None = None,
                 headless: bool = False, hide_window: bool = False, cdp_port: int = 0):
        self.video_selector = "video"
        self.video_timeout = 20
        self.audio = None
        self.executable = executable
        self.profile_dir = Path(profile_dir)
        self.size = size
        self.position = position
        self.hide_window = hide_window
        self.cdp_port = cdp_port
        self.extra_args = extra_args or []
        self.headless = headless
        self._q: queue.Queue = queue.Queue()
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._pw = None
        self._ctx = None
        self._page = None

    # ---- 작업 스레드 ----------------------------------------------------
    def _run(self) -> None:
        while True:
            fn, fut = self._q.get()
            if fn is None:
                break
            try:
                fut.set_result(fn())
            except Exception as e:  # noqa: BLE001 - 호출한 쪽에 그대로 전달
                fut.set_exception(e)

    def call(self, fn, timeout: float = 60):
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="browser", daemon=True)
                self._thread.start()
        fut: Future = Future()
        self._q.put((fn, fut))
        return fut.result(timeout)

    # ---- 브라우저 ---------------------------------------------------------
    def _alive(self) -> bool:
        try:
            return self._ctx is not None and self._page is not None and not self._page.is_closed()
        except Exception:  # noqa: BLE001
            return False

    def _launch(self, url: str, *, visible: bool = False):
        from playwright.sync_api import sync_playwright

        if self._pw is None:
            self._pw = sync_playwright().start()
        args = [a for a in ANTI_THROTTLE_ARGS if not a.startswith("--no-first-run")] + ["--no-first-run"]
        if self.size:
            args.append(f"--window-size={self.size[0]},{self.size[1]}")
        pos = self.position if visible else effective_position(self.position, self.hide_window)
        if pos:
            args.append(f"--window-position={pos[0]},{pos[1]}")
        if self.cdp_port:
            # 폰 스트림용 CDP screencast. 로컬호스트에만 연다.
            args += [f"--remote-debugging-port={self.cdp_port}",
                     "--remote-debugging-address=127.0.0.1"]
        args += self.extra_args
        # --app: 주소창/탭 없는 창 → 녹화 화면이 깔끔
        args.append(f"--app={url}")
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(self.profile_dir.resolve()),
            executable_path=self.executable or None,
            headless=self.headless,
            chromium_sandbox=True,
            args=args,
            # 프로필의 광고 차단 확장과 브라우저 팝업 차단을 녹화 창에서도 유지한다.
            ignore_default_args=["--enable-automation", "--disable-extensions", "--disable-popup-blocking"],
            no_viewport=True,
        )
        self._ctx.set_default_timeout(15000)
        self._page = self._pick_page(url)

    def _pick_page(self, url: str):
        pages = self._ctx.pages
        page = next((p for p in pages if p.url not in ("about:blank", "")), None)
        if page is None:
            page = pages[0] if pages else self._ctx.new_page()
            page.goto(url, wait_until="domcontentloaded")
        for p in pages:
            if p is not page and p.url == "about:blank":
                try:
                    p.close()
                except Exception:  # noqa: BLE001
                    pass
        return page

    def prepare_mixer(self):
        def go():
            self._close_ctx()
            # 볼륨 믹서 설정은 눈으로 확인해야 하므로 이 창만 화면에 띄운다
            self._launch("about:blank", visible=True)
            self._page.goto("about:blank")
            self._page.evaluate("document.title = 'Anime Recorder · Windows 볼륨 믹서 설정'")
            self._page.evaluate(SILENCE)
        self.call(go)

    @staticmethod
    def _list_only(route):
        req = route.request
        if req.resource_type == "media" or (req.resource_type == "document" and req.frame.parent_frame):
            route.abort()
        else:
            route.fallback()

    def open(self, url: str, *, list_only=False) -> None:
        def go():
            if not self._alive():
                self._close_ctx()
                self._launch("about:blank")
            if getattr(self, "_listing", False):
                self._page.unroute("**/*", self._list_only)
            self._listing = list_only
            if list_only:
                self._page.route("**/*", self._list_only)
            if self.audio:
                self.audio.checking = True
                self.audio.ready = False
                try:
                    self._page.goto("about:blank")
                    self.audio.verify(self._page)
                except Exception:
                    self._close_ctx()
                    raise
                finally:
                    self.audio.checking = False
            try:
                self._page.goto(url, wait_until="domcontentloaded")
            except Exception:
                self._close_ctx()
                raise
        try:
            self.call(go, timeout=60)
        except Exception as e:
            raise BrowserError(f"브라우저를 열 수 없습니다: {e}") from e

    def _close_ctx(self) -> None:
        if self.audio:
            self.audio.ready = False
        try:
            if self._ctx is not None:
                self._ctx.close()
        except Exception:  # noqa: BLE001
            pass
        self._ctx = self._page = None

    def close(self) -> None:
        try:
            self.call(self._close_ctx, timeout=20)
        except Exception:  # noqa: BLE001
            pass

    # ---- 영상 ------------------------------------------------------------
    def _find_video(self):
        """모든 프레임에서 가장 큰 영상을 찾는다. (frame, handle) 또는 None."""
        best = None
        best_area = 0.0
        for frame in self._page.frames:
            try:
                h = frame.evaluate_handle(_FIND_VIDEO, self.video_selector)
                el = h.as_element()
                if el is None:
                    h.dispose()
                    continue
                box = el.bounding_box() or {"width": 0, "height": 0}
                area = box["width"] * box["height"] + 1
                if area > best_area:
                    if best:
                        best[1].dispose()
                    best, best_area = (frame, el), area
                else:
                    el.dispose()
            except Exception as exc:
                if "valid selector" in str(exc) or "SyntaxError" in str(exc):
                    raise BrowserError(f"영상 선택자 오류: {self.video_selector}") from exc
                continue
        return best

    def wait_for_video(self, timeout: float = 20) -> bool:
        return self.call(lambda: self.wait_for_video_on_thread(timeout), timeout=timeout + 10)

    def wait_for_video_on_thread(self, timeout):
        import time

        end = time.monotonic() + timeout
        while self._alive() and time.monotonic() < end:
            found = self._find_video()
            if found:
                found[1].dispose()
                return True
            self._page.wait_for_timeout(250)
        return False

    def _with_video(self, js: str, arg=None):
        if not self._alive():
            raise BrowserError("녹화용 브라우저가 열려 있지 않습니다")
        found = self._find_video()
        if not found:
            raise BrowserError("페이지에서 영상을 찾지 못했습니다")
        _, el = found
        try:
            return el.evaluate(js, arg) if arg is not None else el.evaluate(js)
        finally:
            el.dispose()

    def tabs(self):
        def collect():
            if not self._ctx:
                return []
            return [dict(title=p.title(), url=p.url, current=p == self._page) for p in self._ctx.pages]
        return self.call(collect, timeout=3)

    def state(self) -> dict | None:
        def get():
            if not self._alive():
                return None
            found = self._find_video()
            if not found:
                return {"found": False, "title": self._page.title()}
            st = found[1].evaluate(_STATE)
            found[1].dispose()
            st.update(found=True, title=self._page.title())
            return st
        try:
            return self.call(get, timeout=10)
        except Exception:  # noqa: BLE001
            return None

    def play(self, start_at: float | None = None) -> None:
        if self.audio and not self.audio.ready:
            raise BrowserError("전용 오디오 경로가 확인되지 않아 재생을 차단했습니다")
        # 메타데이터가 로드된 뒤에 이동해야 위치가 적용된다
        js = """async (v, t) => {
            if (v.readyState < 1) await new Promise(r => { v.addEventListener('loadedmetadata', r, {once: true}); setTimeout(r, 8000); });
            if (t !== null && t >= 0) v.currentTime = t;
            v.muted = false; if (v.volume === 0) v.volume = 1;
            return v.play().then(() => true, () => false); }"""
        if not self.call(lambda: self._with_video(js, start_at if start_at is not None else -1), timeout=20):
            raise BrowserError("사이트에서 재생을 거부했습니다")

    def caption(self) -> dict | None:
        """현재 자막 한 줄. 소프트 자막이 없으면 text가 비어 있다."""
        def get():
            if not self._alive():
                return None
            found = self._find_video()
            if not found:
                return None
            try:
                return found[1].evaluate(_CAPTION)
            finally:
                found[1].dispose()
        try:
            return self.call(get, timeout=5)
        except Exception:  # noqa: BLE001 - 자막 실패가 재생을 막으면 안 된다
            return None

    def set_caption_track(self, index: int) -> dict:
        """자막 트랙 선택. -1이면 전부 끈다. 폰 CC 설정에서 호출."""
        js = """(v, idx) => {
            const tracks = [...(v.textTracks || [])];
            tracks.forEach((t, i) => { t.mode = i === idx ? 'showing' : 'disabled'; });
            return tracks.map((t, i) =>
              ({index: i, label: t.label || '', language: t.language || '', mode: t.mode}));
        }"""
        return {"tracks": self.call(lambda: self._with_video(js, index), timeout=10)}

    def pause(self) -> None:
        self.call(lambda: self._with_video("v => v.pause()"), timeout=10)

    def capture_position(self):
        """실제 녹화 직전 탐색이 끝난 프레임에서 시각을 확정한다."""
        js = """async v => {
            v.pause();
            for (let i=0; i<160 && (v.seeking || v.readyState<2); i++)
                await new Promise(r=>setTimeout(r, 75));
            if (v.mediaKeys || v.seeking || v.readyState<2 || v.ended || !v.paused)
                throw Error("영상 위치를 확정할 수 없습니다. 재생 상태와 DRM 여부를 확인하세요");
            return v.currentTime;
        }"""
        return self.call(lambda: self._with_video(js), timeout=16)

    def toggle(self) -> None:
        self.call(lambda: self._with_video("v => v.paused ? v.play() : v.pause()"), timeout=10)

    def seek(self, delta: float | None = None, to: float | None = None) -> float:
        js = """(v, a) => { const t = a.to !== null ? a.to : v.currentTime + a.delta;
                v.currentTime = Math.max(0, Math.min(isFinite(v.duration) ? v.duration - 0.5 : t, t));
                return v.currentTime; }"""
        return self.call(lambda: self._with_video(js, {"delta": delta or 0, "to": to}), timeout=10)

    def fill(self) -> None:
        """영상(과 영상을 감싼 iframe들)을 창에 꽉 채운다."""
        def do():
            found = self._find_video()
            if not found:
                raise BrowserError("페이지에서 영상을 찾지 못했습니다")
            frame, el = found
            el.evaluate(_APPLY_FILL, _FILL_CSS)
            el.dispose()
            f = frame
            while f.parent_frame is not None:
                f.frame_element().evaluate(_APPLY_FILL, _FILL_CSS)
                f = f.parent_frame
        self.call(do, timeout=20)
