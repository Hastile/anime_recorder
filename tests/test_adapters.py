from pathlib import Path
import pytest

from recorder.adapters import Action, Adapters, Spec, origin
from recorder.browser import BrowserController
from recorder.core import RecorderError
from recorder.isolation import find_browser


def test_spec_boundary(tmp_path):
    sites = Adapters(tmp_path)
    sites.save(Spec(home="https://site.example", search="#q"))
    assert sites.spec("https://site.example/search").search == "#q"
    assert not sites.spec("https://site.example.evil").search
    for url in ("file:///C:/x", "javascript:1", "https://me@host", "data:,1"):
        with pytest.raises(ValueError):
            origin(url)


@pytest.fixture
def chromium(tmp_path):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        exe = find_browser() or pw.chromium.executable_path
        if not Path(exe).is_file():
            pytest.skip("설치된 Chromium 없음")
        browser = pw.chromium.launch(executable_path=exe, headless=True, args=["--mute-audio"])
        try:
            yield browser
        finally:
            browser.close()


def test_discovery_to_episode(chromium, tmp_path):
    sites = Adapters(tmp_path)
    ctl = BrowserController(None, tmp_path)
    ctl._ctx = chromium.new_context()
    ctl._page = page = ctl._ctx.new_page()
    page.route("**/*", lambda route: route.fulfill(path=Path(__file__).parent / "fixtures/site.html",
                                                  content_type="text/html; charset=utf-8"))
    page.goto("https://site.example/")
    def run(action, value=""):
        return sites.run(ctl, Action(action=action, value=value))

    draft = run("discover")
    assert draft["patterns"] == ["/watch/{n}"] and draft["videos"] == 1
    spec = Spec(**draft["spec"])
    sites.save(spec)
    assert run("search", "여행")["results"][0]["title"] == "별의 여행"
    page.goto("https://site.example/series/1")
    links = run("episodes")["episodes"]
    page.goto(links[0]["url"])
    assert run("watch")["qualities"][1]["title"] == "720p"
    assert run("next")["target"] == links[1]["url"]
    assert run("quality", "720")["qualities"][1]["selected"]
    assert sites.recent()[0]["url"] == page.url
    spec.search = "[invalid"
    sites.save(spec)
    with pytest.raises(RecorderError, match="검색 입력창"):
        run("search", "x")


def test_reanime_public_pages(chromium, tmp_path):
    from recorder.adapters import reanime

    sites = Adapters(tmp_path)
    ctl = BrowserController(None, tmp_path)
    ctl._ctx = chromium.new_context()
    ctl._page = page = ctl._ctx.new_page()
    page.route("**/*", lambda route: route.fulfill(body="""
        <title>Example Season 2 - Episode 4 | Re:ANIME</title>
        <a href="/anime/show"><img alt="Example Season 2">8.6</a>
        <a href="/anime/show">duplicate</a>
        <h2>Episodes</h2><span>10</span>
        <a href="/watch/show?ep=3" data-episode="3" title="Previous">3</a>
        <a href="/watch/show?ep=4" data-episode="4"><h3>04. This one</h3>Synopsis</a>
        <a href="/watch/show?ep=5" data-episode="5" title="Next">5</a>
        <a href="/watch/other?ep=1" data-episode="1">wrong</a>
        <video></video>""", content_type="text/html; charset=utf-8"))
    req = Action(action="search", url=reanime.HOME, value="프리렌")
    assert reanime.destination(req).endswith("?q=Frieren")
    page.goto(reanime.destination(req))
    rows = sites.run(ctl, req)["results"]
    assert rows == [{"title":"Example Season 2", "url":reanime.HOME+"/anime/show"}]
    req = Action(action="episodes", url=rows[0]["url"])
    page.goto(reanime.destination(req))
    listing = sites.run(ctl, req)
    assert listing["count"] == 10 and len(listing["episodes"]) == 3
    item = listing["episodes"][1]
    assert item["title"] == "04. This one"
    page.goto(item["url"]+"&lang=sub")
    sites.run(ctl, Action(action="watch", url=item["url"]))
    assert sites.run(ctl, Action(action="next"))["target"].endswith("ep=5")
    assert sites.run(ctl, Action(action="previous"))["target"].endswith("ep=3")
    with pytest.raises(RecorderError, match="회차 확인"):
        sites.run(ctl, Action(action="watch", url=listing["episodes"][0]["url"]))


@pytest.mark.parametrize("title,number,expected", [
    ("Example Season 2", "4", "S2 E04"), ("Example 3rd Season", "4", "S3 E04"),
    ("Example Part 2", "2.5", "E02.5"), ("Example Winter 2026", "1", "E01"),
    ("ONE PIECE", "488", "E0488"), ("Bleach: Thousand-Year Blood War", "45", "TYBW E45"),
    ("Pokémon Horizons: The Series", "160", "PM2023 E160"),
    ("Frieren: Beyond Journey’s End", "2", "S1 E02"),
    # 스틸 볼 런: Reanime은 스테이지별로 1화부터 세고 파일은 통산 회차다.
    ("Steel Ball Run: JoJo's Bizarre Adventure 1st Stage", "1", "E01"),
    ("Steel Ball Run: JoJo's Bizarre Adventure 2nd Stage", "1", "E02"),
    ("Steel Ball Run: JoJo's Bizarre Adventure 2nd Stage", "3", "E04"),
    ("Steel Ball Run: JoJo's Bizarre Adventure 2nd Stage", "11", "E12"),
    ("Steel Ball Run: JoJo's Bizarre Adventure 2nd Stage", "12", "E12"),
    ("Steel Ball Run: JoJo's Bizarre Adventure 4th Stage", "1", "E13"),
])
def test_reanime_naming(title, number, expected):
    from recorder.adapters import reanime as r
    url = r.link("show", number)+"&lang=sub"
    heading = f"{title} - Episode {number} | Re:ANIME"
    assert not r.metadata(url.replace(".cz/", ".cz.fake/"), heading)
    assert not r.metadata(url, "Other - Episode 999 | Re:ANIME")
    info = r.metadata(url, heading)
    assert r.filename(info, 571.99, "한/줄") == expected+" 0931 한_줄"
    assert r.filename(info, 3723.6, prefix="") == info["label"]+" 010203"


@pytest.mark.parametrize("query,expected", [
    ("블리치 천년혈전", "Bleach: Thousand-Year Blood War"),
    ("블리치 천년혈전 2부", "Bleach: Thousand-Year Blood War"),
    ("천년혈전", "Bleach: Thousand-Year Blood War"),
    ("블리치", "Bleach"), ("프리렌 2기", "Frieren"), ("장송의 프리렌", "Frieren"),
    ("귀멸의 칼날", "Demon Slayer"), ("체인소맨", "Chainsaw Man"),
    ("Bleach", "Bleach"), ("모르는 작품", "모르는 작품"),
])
def test_reanime_query_translation(query, expected):
    from urllib.parse import parse_qs, urlsplit

    from recorder.adapters import Action, reanime as r
    req = Action(action="search", url=r.HOME, value=query)
    assert parse_qs(urlsplit(r.destination(req)).query)["q"] == [expected]


@pytest.mark.parametrize("translated,expected", [
    ("Bleach: Thousand-Year Blood War", "Bleach"),
    ("Re:Zero", ""), ("Frieren", ""), ("", ""),
])
def test_reanime_short_query(translated, expected):
    from recorder.adapters import reanime as r
    assert r.short_query(translated) == expected


@pytest.mark.parametrize("title,expected", [
    ("Bleach: Thousand-Year Blood War", "블리치 천년혈전 편"),
    ("Bleach: Thousand-Year Blood War - The Blood Warfare", "블리치 천년혈전 편 (1부)"),
    ("Bleach: Thousand-Year Blood War - The Separation", "블리치 천년혈전 편: 결별담 (2부)"),
    ("Bleach: Thousand-Year Blood War Part 3", "블리치 천년혈전 편: 상극담 (3부)"),
    ("Bleach: Thousand-Year Blood War - The Calamity", "블리치 천년혈전 편: 화진담 (4부)"),
    ("Bleach", "블리치"), ("Frieren: Beyond Journey’s End Season 2", "장송의 프리렌 2기"),
    ("Jujutsu Kaisen 3rd Season", "주술회전 3기"), ("One Piece", "원피스"),
    ("Pokémon Horizons: The Series", "포켓몬스터"), ("Example Season 2", None),
    ("Unknown Show", None), ("", None),
])
def test_reanime_display_title(title, expected):
    from recorder.adapters import reanime as r
    assert r.display_title(title) == expected


def test_reanime_http_parse_search_and_listing():
    """탐색 HTML 파싱: 재생 페이지를 건드리지 않고 목록만 읽는다."""
    from recorder.adapters import reanime as r
    search_html = """
    <a href="/anime/frieren"><img alt="Frieren: Beyond Journey's End"><h3>Frieren</h3></a>
    <a href="/anime/frieren"><h3>dup</h3></a>
    <a href="/anime/bleach-tybw"><h3>Bleach: Thousand-Year Blood War</h3></a>
    <a href="https://evil.example/anime/x"><h3>evil</h3></a>"""
    rows = r.parse_search_html(search_html)
    assert [x["title"] for x in rows] == [
        "Frieren: Beyond Journey's End", "Bleach: Thousand-Year Blood War"]
    assert rows[0]["display"] == "장송의 프리렌"
    listing_html = """
    <h2>Episodes</h2><span>1200</span>
    <a data-episode="488" href="/watch/one-piece?ep=488"><h3>The Final Blow</h3></a>
    <a data-episode="489" href="/watch/one-piece?ep=489"><h3>489. Shanks</h3></a>
    <a data-episode="1" href="/watch/other?ep=1"><h3>other</h3></a>"""
    links = r.parse_listing_html(listing_html, "one-piece")
    assert list(links) == ["488", "489"]
    assert links["488"]["title"].startswith("488. ")
    assert links["489"]["url"].endswith("ep=489")


def test_reanime_resolve_from_title():
    from recorder.adapters import reanime as r
    title = "STEEL BALL RUN JoJo's Bizarre Adventure 2nd - 3rd STAGE - Episode 3 | Re:ANIME"
    assert r.parse_episode_title(title) == (
        "STEEL BALL RUN JoJo's Bizarre Adventure 2nd - 3rd STAGE", "3")
    assert r.parse_episode_title("Re:ANIME — Stream Anime Free Online") is None
    def fake_search(name):
        return {"results": [
            {"title": "Steel Ball Run: JoJo's Bizarre Adventure 1st Stage",
             "url": r.HOME + "/anime/sbr1"},
            {"title": "STEEL BALL RUN JoJo's Bizarre Adventure 2nd - 3rd STAGE",
             "url": r.HOME + "/anime/sbr23"},
        ]}
    assert r.resolve_from_title(title, search=fake_search) == r.HOME + "/watch/sbr23?ep=3"
    with pytest.raises(RecorderError, match="공유"):
        r.resolve_from_title("Unknown Show - Episode 1 | Re:ANIME", search=fake_search)
