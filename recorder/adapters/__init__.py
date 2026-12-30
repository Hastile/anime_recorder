"""한 전용 Playwright 페이지에서 실행되는 사이트별 CSS 규칙. 저장한 JSON만 읽는다."""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from ..library import RecorderError
from . import reanime

DISCOVER = Path(__file__).with_name("discover.js").read_text(encoding="utf8")


def origin(url: str):
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or "\\" in url or any(ord(c) < 32 for c in url)):
        raise ValueError("http 또는 https 페이지 주소를 입력하세요")
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=2048)
    home: str
    search: str = ""
    submit: str = ""
    results: str = "main a[href]"
    episodes: str = 'a[href*="episode"]'
    video: str = "video"
    title: str = "title"
    quality: str = ""
    previous: str = ""
    next: str = ""


class Action(BaseModel):
    action: Literal["discover", "open", "search", "episodes", "watch", "previous", "next", "quality"]
    url: str = ""
    value: str = ""


class Adapters:
    def __init__(self, data):
        self.root = data / "adapters"
        self.root.mkdir(parents=True, exist_ok=True)
        self.history = data / "recent.json"
        self.lock = threading.RLock()
        self.queue = []

    def path(self, url):
        key = hashlib.sha256(repr(origin(url)).encode()).hexdigest()
        return self.root / (key + ".json")

    def spec(self, url):
        path = self.path(url)
        return Spec.model_validate_json(path.read_bytes()) if path.exists() else Spec(home=url)

    def save(self, spec: Spec):
        with self.lock:
            path = self.path(spec.home)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(spec.model_dump_json(indent=2), encoding="utf8")
            tmp.replace(path)

    def recent(self):
        return json.loads(self.history.read_text(encoding="utf8")) if self.history.exists() else []

    def index(self):
        recent = []
        for item in self.recent():
            # 최근 본 목록도 검색 결과처럼 한글 표시명을 붙인다.
            heading = (item.get("title") or "").split(" - Episode ")[0]
            display = reanime.display_title(heading)
            recent.append({**item, "display": display} if display else item)
        return {"sites": [Spec.model_validate_json(p.read_bytes()) for p in self.root.glob("*.json")],
                "recent": recent}

    def remember(self, url, title):
        with self.lock:
            entries = [{"url": url, "title": title}] + [r for r in self.recent() if r["url"] != url]
            tmp = self.history.with_suffix(".tmp")
            tmp.write_text(json.dumps(entries[:30], ensure_ascii=False), encoding="utf8")
            tmp.replace(self.history)

    def run(self, ctl, req):
        # BrowserController.call 안에서만 호출
        page = ctl._page
        if not ctl._alive():
            raise RecorderError("사이트 열기 단계: 먼저 PC에서 페이지를 여세요")
        action = req.action
        step = "페이지 확인"
        try:
            spec = self.spec(page.url)
            ctl.video_selector = spec.video or "video"
            if action == "discover":
                step = "구조 분석"
                result = page.evaluate(DISCOVER)
                result["videos"] = sum(frame.locator("video").count() for frame in page.frames)
                return result
            if reanime.matches(req.url) and not reanime.matches(page.url):
                raise RecorderError("Reanime 접속 단계 실패 · 다른 도메인으로 이동했습니다")
            if reanime.matches(page.url):
                if action == "search":
                    step = "Reanime 검색 결과 (영문 또는 로마자 검색어 확인)"
                    return reanime.search(page, req.value)
                if action == "episodes":
                    step = "Reanime 회차 목록"
                    return reanime.listing(page)
                if action in ("previous", "next"):
                    step = "Reanime 인접 회차"
                    return {"target": reanime.adjacent(page, action == "next")}
            if action == "search":
                step = "검색 입력창"
                if not spec.search:
                    raise RecorderError("검색 입력창 규칙이 없습니다. 사이트 분석 후 저장하세요")
                box = page.locator("css=" + spec.search).first
                box.fill(req.value, timeout=4000)
                step = "검색 제출"
                if spec.submit:
                    page.locator("css=" + spec.submit).first.click(timeout=4000)
                else:
                    box.press("Enter", timeout=4000)
                step = "검색 결과"
                return {"results": self.links(page, spec.results)}
            if action == "episodes":
                step = "에피소드 목록"
                self.queue = self.links(page, spec.episodes)
                return {"episodes": self.queue}
            if action in ("previous", "next"):
                step = "이전화" if action == "previous" else "다음화"
                selector = getattr(spec, action)
                if selector:
                    return {"target": self.links(page, selector)[0]["url"]}
                index = next((i for i, link in enumerate(self.queue) if link["url"] == page.url), None)
                if index is None:
                    raise ValueError("작품에서 에피소드 목록을 먼저 불러오세요")
                index += 1 if action == "next" else -1
                if not 0 <= index < len(self.queue):
                    raise ValueError("목록의 처음 또는 마지막입니다")
                return {"target": self.queue[index]["url"]}
            step = "작품 제목"
            title = page.title()
            if spec.title:
                title = page.locator("css=" + spec.title).first.text_content(timeout=3000) or title
            if action == "watch":
                step = f"영상 찾기 ({ctl.video_selector})"
                if not ctl.wait_for_video_on_thread(ctl.video_timeout):
                    raise ValueError("일치하는 video 요소가 없습니다")
                if reanime.matches(page.url):
                    reanime.verify(page, req.url)
                    title = page.title()
                self.remember(page.url, title)
            qualities = []
            if spec.quality and action in ("watch", "quality"):
                step = "화질 선택"
                select = next((f.locator("css=" + spec.quality).first for f in page.frames
                               if f.locator("css=" + spec.quality).count()), None)
                if select is None:
                    raise ValueError(f"선택 상자가 없습니다 ({spec.quality})")
                if action == "quality":
                    select.select_option(value=req.value, timeout=3000, force=True)
                qualities = select.evaluate("s => Array.from(s.options, o => ({value:o.value, title:o.text, selected:o.selected}))")
            elif action == "quality":
                raise RecorderError("화질 선택 규칙이 없습니다")
            return dict(url=page.url, title=title.strip(), qualities=qualities)
        except RecorderError:
            raise
        except Exception as exc:
            raise RecorderError(f"{step} 단계 실패: {str(exc)[:300]}") from exc

    @staticmethod
    def links(page, selector):
        items = page.locator("css=" + selector)
        items.first.wait_for(state="attached", timeout=5000)
        links = items.evaluate_all("""els => els.filter(a => a.href && a.origin === location.origin)
            .slice(0, 500).map(a => ({url:a.href, title:(a.textContent.trim() || a.title || a.href).slice(0,200)}))""")
        if not links:
            raise ValueError(f"같은 사이트의 링크를 찾지 못했습니다 ({selector})")
        return links
