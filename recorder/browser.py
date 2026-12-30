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

from .isolation import ANTI_THROTTLE_ARGS, WindowControl, effective_position, profile_pids
from .audio import SILENCE
from .urls import normalize_url

log = logging.getLogger(__name__)


class BrowserError(RuntimeError):
    pass


# 페이지 안에서 가장 큰 <video>를 찾는다
_FIND_VIDEO = """selector => {
  const vids = [...document.querySelectorAll(selector)];
  let best = null, bestArea = -1;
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
                '.plyr__captions', '.art-subtitle', '.shaka-text-container',
                '[class*="caption" i]', '[class*="subtitle" i]', '[class*="cue" i]'];
  for (const sel of sels) {
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      // 설정 메뉴 항목·버튼은 자막이 아니다. 자막은 화면 아래쪽에 뜬다.
      if (el.closest('button, li, [role="menu"], [role="menuitem"], select')) continue;
      if (r.top < innerHeight * 0.35) continue;
      const text = clean(el.innerText || el.textContent);
      if (text && text.length <= 300 &&
          !/^(english|korean|한국어|off|subtitles?|captions?)$/i.test(text))
        return {text, time: v.currentTime || 0, source: 'dom', tracks};
    }
  }
  return {text: '', time: v.currentTime || 0, source: null, tracks};
}"""

# 플레이어 설정 메뉴 조작: Reanime 등은 textTrack 모드만 바꿔서는 자막이 안 바뀐다.
# 설정(톱니) → Subtitles → 언어 항목을 실제로 눌러야 플레이어 상태가 바뀐다.
_CAPTION_MENU = r"""async (v, arg) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const norm = t => (t || '').replace(/\s+/g, ' ').trim();
  const visible = el => { const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden'; };
  const clickEl = el => { for (const type of ['pointerdown','mousedown','pointerup','mouseup','click'])
    el.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window})); };
  const clickables = () => [...document.querySelectorAll(
    'button, [role="button"], [role="menuitem"], [role="option"], li, a, div[class*="item" i], div[class*="option" i]')]
    .filter(visible);
  const itemText = el => norm(el.innerText || el.textContent).slice(0, 60);
  const selected = el => el.getAttribute('aria-checked') === 'true' ||
    el.getAttribute('aria-selected') === 'true' ||
    /(^|[-_ ])(active|selected|checked|current|on)([-_ ]|$)/i.test(el.className || '') ||
    !!el.querySelector('[class*="check" i], svg[class*="check" i]');
  const BAD = /quality|speed|playback|audio|1080|720|480|360|^[0-9.]+x$|autoplay|loop/i;
  const collect = () => {
    const seen = new Map();
    for (const el of clickables()) {
      const t = itemText(el);
      if (!t || t.length > 40 || BAD.test(t)) continue;
      if (/^(subtitles?|captions?|자막|settings?|설정)$/i.test(t)) continue;
      if (el.querySelector('video')) continue;
      // 언어 항목으로 보이는 것만: 자막 메뉴가 열려 있을 때 수집한다
      if (!seen.has(t.toLowerCase()))
        seen.set(t.toLowerCase(), {label: t, selected: selected(el), el});
    }
    return [...seen.values()];
  };
  const findByText = (re) => clickables().find(el => re.test(itemText(el)) && itemText(el).length <= 40);
  const settingsBtn = () => {
    const cands = clickables().map(el => {
      const hint = [el.getAttribute('aria-label'), el.title, el.className, el.id,
                    el.getAttribute('data-plyr')].join(' ');
      let score = 0;
      if (/settings?|gear/i.test(hint)) score += 5;
      if (/subtitle|caption|\bcc\b/i.test(hint)) score += 4;
      if (/jw-icon-settings|vjs-menu-button|art-control-setting|plyr__control/i.test(hint)) score += 3;
      return {el, score};
    }).filter(x => x.score > 0).sort((a, b) => b.score - a.score);
    return cands[0]?.el || null;
  };
  const closeMenu = async () => {
    document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
    await sleep(200);
  };
  const openSubtitles = async () => {
    // 이미 언어 목록이 열려 있으면 그대로 쓴다
    let items = collect();
    const looksLikeLangs = items.some(i => /english|korean|한국|off|forced/i.test(i.label));
    if (looksLikeLangs && items.length >= 2) return {items, via: 'menu-open'};
    const btn = settingsBtn();
    if (!btn) return {items: [], via: null, error: '플레이어 설정 버튼을 찾지 못했습니다'};
    clickEl(btn); await sleep(500);
    const sub = findByText(/^(subtitles?|captions?|자막)(\s|$|:)/i) ||
                findByText(/subtitles?|captions?/i);
    if (sub) { clickEl(sub); await sleep(500); }
    items = collect();
    return {items, via: 'menu'};
  };
  const aliases = (label, language) => {
    const out = [label, language].filter(Boolean).map(x => x.toLowerCase());
    const blob = out.join(' ');
    if (/korean|한국|\bko\b/.test(blob)) out.push('korean', '한국어', '한국', 'ko');
    if (/english|영어|\ben\b/.test(blob)) out.push('english', '영어', 'en');
    if (/off|끄기|none/.test(blob) || arg.index === -1) out.push('off', '끄기', 'none', 'disabled');
    return out;
  };
  const opened = await openSubtitles();
  const items = opened.items || [];
  const tracks = items.map((i, n) => ({index: n, label: i.label, language: '',
    mode: i.selected ? 'showing' : 'hidden', source: 'menu'}));
  if (arg.mode === 'list') { await closeMenu(); return {tracks, via: opened.via, error: opened.error || ''}; }
  const want = aliases(arg.label, arg.language);
  const hit = items.find(i => want.some(w => i.label.toLowerCase() === w)) ||
              items.find(i => want.some(w => w.length >= 2 && i.label.toLowerCase().includes(w)));
  if (!hit) { await closeMenu();
    return {tracks, via: opened.via, ok: false,
            error: opened.error || ('자막 메뉴에서 "' + (arg.label || arg.language || '') + '" 항목을 찾지 못했습니다')}; }
  clickEl(hit.el); await sleep(600);
  const after = collect();
  const now = after.find(i => i.label === hit.label);
  await closeMenu();
  return {tracks: after.map((i, n) => ({index: n, label: i.label, language: '',
            mode: i.selected ? 'showing' : 'hidden', source: 'menu'})),
          via: 'menu', ok: true, applied: hit.label,
          verified: !!(now && now.selected)};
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
        self.video_diag = ""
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
        hide = self.hide_window and not visible
        extra = self.extra_args
        if hide:
            # --window-position만으로는 앱 창이 프로필에 저장된 이전 위치로
            # 먼저 반짝 뜬다. 최소화로 시작해 화면 밖에서 복원한다.
            extra = [a for a in extra
                     if not a.startswith(("--start-maximized", "--start-fullscreen"))]
            args.append("--start-minimized")
        args += extra
        # --app: 주소창/탭 없는 창 → 녹화 화면이 깔끔
        args.append(f"--app={url}")
        watcher = self._hide_watcher() if hide else None
        try:
            self._launch_ctx(args)
        finally:
            if watcher:
                watcher.set()
        if hide:
            self._hide_now()
        self._ctx.set_default_timeout(15000)
        self._page = self._pick_page(url)

    def _hide_watcher(self):
        """창이 생기는 즉시 화면 밖으로 보내는 감시 스레드 (시작 반짝임 제거)."""
        import time

        stop = threading.Event()
        win = WindowControl()
        if not win.ok:
            return stop

        def watch():
            while not stop.is_set():
                for w in win.find_windows(profile_pids(self.profile_dir)):
                    win.hide_offscreen(w.hwnd)
                time.sleep(0.05)

        threading.Thread(target=watch, name="hide-window", daemon=True).start()
        return stop

    def _hide_now(self) -> None:
        win = WindowControl()
        if win.ok:
            for w in win.find_windows(profile_pids(self.profile_dir)):
                win.hide_offscreen(w.hwnd)

    def _launch_ctx(self, args):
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
        if url != "about:blank":
            url = normalize_url(url)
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
    def _find_video(self, selector=None):
        """모든 프레임(iframe 플레이어 포함)에서 가장 큰 영상을 찾는다.

        (frame, handle) 또는 None. 아직 메타데이터가 없어 크기가 0인
        <video>도 영상이다. bounding_box가 실패해도(숨김/프레임 분리 중)
        그 프레임을 통째로 버리면 안 된다.
        """
        selector = selector or self.video_selector
        best = None
        best_area = -1.0
        for frame in self._page.frames:
            try:
                h = frame.evaluate_handle(_FIND_VIDEO, selector)
                el = h.as_element()
                if el is None:
                    h.dispose()
                    continue
                try:
                    box = el.bounding_box() or {"width": 0, "height": 0}
                except Exception:  # noqa: BLE001 - 숨김 영상은 박스가 없을 수 있다
                    box = {"width": 0, "height": 0}
                area = box["width"] * box["height"]
                if area > best_area:
                    if best:
                        best[1].dispose()
                    best, best_area = (frame, el), area
                else:
                    el.dispose()
            except Exception as exc:
                if "valid selector" in str(exc) or "SyntaxError" in str(exc):
                    raise BrowserError(f"영상 선택자 오류: {selector}") from exc
                continue
        if best is None and selector != "video":
            # 사이트 규칙의 선택자가 컨테이너를 가리키면 <video>로 다시 찾는다
            return self._find_video("video")
        return best

    def _try_activate_player(self) -> None:
        """영상이 아직 안 생긴 플레이어(서버 선택/재생 버튼 대기)를 깨운다."""
        js = """() => {
          const sels = ['[class*="play" i][class*="button" i]', 'button[aria-label*="play" i]',
                        '.jw-icon-playback', '.vjs-big-play-button', '.plyr__control--overlaid',
                        '[class*="server" i] [class*="item" i]', '[class*="episode" i] [class*="server" i]'];
          for (const sel of sels) {
            const el = document.querySelector(sel);
            if (el) { const r = el.getBoundingClientRect();
              if (r.width && r.height) { el.click(); return sel; } }
          }
          return null;
        }"""
        for frame in self._page.frames:
            try:
                if frame.evaluate(js):
                    return
            except Exception:  # noqa: BLE001
                continue

    def wait_for_video(self, timeout: float = 20) -> bool:
        return self.call(lambda: self.wait_for_video_on_thread(timeout), timeout=timeout + 10)

    def wait_for_video_on_thread(self, timeout):
        import time

        end = time.monotonic() + timeout
        next_activate = time.monotonic() + 4
        while self._alive() and time.monotonic() < end:
            found = self._find_video()
            if found:
                found[1].dispose()
                self.video_diag = ""
                return True
            if time.monotonic() >= next_activate:
                # iframe 플레이어가 클릭 전에는 <video>를 안 만드는 사이트가 있다
                self._try_activate_player()
                next_activate = time.monotonic() + 5
            self._page.wait_for_timeout(250)
        try:
            frames = [f.url for f in self._page.frames]
        except Exception:  # noqa: BLE001
            frames = []
        self.video_diag = f"프레임 {len(frames)}개: " + ", ".join(frames[:4])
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

    def caption_tracks(self) -> dict:
        """자막 트랙 목록: textTrack + 플레이어 설정 메뉴 항목을 합쳐 돌려준다.

        메뉴를 잠깐 열어 읽으므로 몇 초 걸릴 수 있다. 영상은 fill 상태라
        메뉴가 녹화 화면 위에 드러나지 않는다.
        """
        def get():
            if not self._alive():
                return {"tracks": [], "message": "녹화용 브라우저가 열려 있지 않습니다"}
            found = self._find_video()
            if not found:
                return {"tracks": [], "message": "페이지에서 영상을 찾지 못했습니다"}
            _, el = found
            try:
                base = el.evaluate(_CAPTION)
                menu = el.evaluate(_CAPTION_MENU, {"mode": "list", "index": -2,
                                                   "label": "", "language": ""})
            finally:
                el.dispose()
            tracks, seen = [], set()
            for t in (base.get("tracks") or []) + (menu.get("tracks") or []):
                key = (t.get("label") or t.get("language") or "").strip().lower()
                if key and key in seen:
                    continue
                seen.add(key)
                tracks.append({**t, "index": len(tracks)})
            message = "" if tracks else (menu.get("error") or
                        "자막 트랙이 없습니다. 하드섭이거나 이 회차에 자막이 없을 수 있습니다")
            return {"tracks": tracks, "message": message, "via": menu.get("via")}
        return self.call(get, timeout=20)

    def set_caption_track(self, index: int = -2, label: str = "", language: str = "") -> dict:
        """자막 변경. 플레이어 메뉴를 실제로 눌러 바꾸고, 안 되면 textTrack/API로.

        -1 또는 label='끄기'면 끈다. 한글자막은 label='Korean'으로 온다.
        """
        def do():
            if not self._alive():
                raise BrowserError("녹화용 브라우저가 열려 있지 않습니다")
            found = self._find_video()
            if not found:
                raise BrowserError("페이지에서 영상을 찾지 못했습니다")
            _, el = found
            try:
                # 1) 플레이어 설정 메뉴 조작 (Reanime에서 실제로 먹히는 경로)
                menu = el.evaluate(_CAPTION_MENU, {"mode": "set", "index": index,
                                                   "label": label, "language": language})
                if menu.get("ok"):
                    return {"tracks": menu.get("tracks") or [], "ok": True, "via": "menu",
                            "message": f"자막 변경: {menu.get('applied')}" +
                                       ("" if menu.get("verified") else " (선택 표시 확인은 못 했습니다)")}
                # 2) textTrack 모드 + 플레이어 API
                js = """(v, a) => {
                    const tracks = [...(v.textTracks || [])];
                    let hit = -1;
                    tracks.forEach((t, i) => {
                      const name = ((t.label || '') + ' ' + (t.language || '')).toLowerCase();
                      const want = (a.label + ' ' + a.language).toLowerCase().trim();
                      if (a.index === i || (want && name.includes(want.split(' ')[0]))) hit = i;
                    });
                    tracks.forEach((t, i) => { t.mode = i === hit ? 'showing' : 'disabled'; });
                    try { window.jwplayer && jwplayer().setCurrentCaptions(hit + 1); } catch (e) {}
                    try { const p = window.videojs && videojs.getPlayers &&
                        Object.values(videojs.getPlayers())[0];
                      if (p) [...p.textTracks()].forEach((t, i) => t.mode = i === hit ? 'showing' : 'disabled');
                    } catch (e) {}
                    return {hit, tracks: tracks.map((t, i) => ({index: i, label: t.label || '',
                      language: t.language || '', mode: t.mode, source: 'track'}))};
                }"""
                direct = el.evaluate(js, {"index": index, "label": label, "language": language})
                if direct.get("hit", -1) >= 0 or index == -1:
                    return {"tracks": direct.get("tracks") or [], "ok": True, "via": "track",
                            "message": "자막 트랙 변경"}
                raise BrowserError(menu.get("error") or
                                   "자막을 바꾸지 못했습니다. 이 회차에 해당 자막이 없을 수 있습니다")
            finally:
                el.dispose()
        return self.call(do, timeout=25)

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
