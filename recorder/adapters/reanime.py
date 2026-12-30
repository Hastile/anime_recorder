"""Reanime의 공개 검색·회차 링크와 플레이어 제목을 사용한다."""
import html as html_lib
import re
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit

from ..library import RecorderError, safe_filename

HOME = "https://reanime.cz"
EP = r"\d{1,5}(?:\.\d{1,2})?"
ALIASES = {
    "장송의 프리렌": "Frieren", "프리렌": "Frieren", "원피스": "One Piece",
    "블리치 천년혈전": "Bleach: Thousand-Year Blood War", "천년혈전": "Bleach: Thousand-Year Blood War",
    "블리치": "Bleach", "나의 히어로 아카데미아": "My Hero Academia", "나히아": "My Hero Academia",
    "주술회전": "Jujutsu Kaisen", "리제로": "Re:Zero", "re제로": "Re:Zero",
    "포켓몬스터": "Pokemon", "포켓몬": "Pokemon", "드래곤볼": "Dragon Ball", "무직전생": "Mushoku Tensei",
    "명탐정 코난": "Detective Conan", "코난": "Detective Conan", "사이버펑크": "Cyberpunk", "프리큐어": "Precure",
    "진격의 거인": "Attack on Titan", "죠죠의 기묘한 모험": "JoJo", "죠죠": "JoJo", "스틸 볼 런": "Steel Ball Run",
    "전생슬": "That Time I Got Reincarnated", "귀멸의 칼날": "Demon Slayer", "체인소 맨": "Chainsaw Man",
    "체인소맨": "Chainsaw Man", "스파이 패밀리": "Spy x Family", "원펀맨": "One Punch Man",
    "나루토": "Naruto", "보루토": "Boruto", "하이큐": "Haikyu", "약사의 혼잣말": "The Apothecary Diaries",
    "던전밥": "Delicious in Dungeon", "마슐": "Mashle", "괴수 8호": "Kaiju No. 8", "단다단": "Dandadan",
    "사카모토 데이즈": "Sakamoto Days", "마도카 마기카": "Madoka Magica", "마마마": "Madoka Magica",
    "에반게리온": "Evangelion", "강철의 연금술사": "Fullmetal Alchemist", "헌터x헌터": "Hunter x Hunter",
    "헌터헌터": "Hunter x Hunter", "은혼": "Gintama", "블랙클로버": "Black Clover", "블랙 클로버": "Black Clover",
    "일곱 개의 대죄": "The Seven Deadly Sins", "일곱개의 대죄": "The Seven Deadly Sins",
    "황천의 츠가이": "Yomi no Tsugai", "윈드 브레이커": "Wind Breaker", "장송의프리렌": "Frieren",
}


def translate_query(query):
    """한국어 검색어를 Reanime이 찾는 영문 제목으로 바꾼다.

    정확히 일치하지 않아도 별칭이 검색어 안에 들어 있으면 가장 긴 별칭으로
    변환한다(예: "블리치 천년혈전 2부", "프리렌 2기"). 별칭이 없으면
    원문 그대로 검색하고, 결과 없음 안내는 search()가 맡는다.
    """
    text = re.sub(r"\s+", " ", (query or "").strip())
    key = text.lower()
    if key in ALIASES:
        return ALIASES[key]
    for alias in sorted(ALIASES, key=len, reverse=True):
        if alias in key:
            return ALIASES[alias]
    return text


# 영문 제목 -> 한글 표시명. 검색 별칭(ALIASES)의 역방향이 기본이고,
# Reanime이 실제로 쓰는 긴 영문 제목은 여기에 따로 적는다.
DISPLAY_NAMES = {
    "frieren: beyond journey's end": "장송의 프리렌",
    "re:zero -starting life in another world-": "리제로",
    "mushoku tensei: jobless reincarnation": "무직전생",
    "that time i got reincarnated as a slime": "전생했더니 슬라임이었던 건에 대하여",
    "demon slayer: kimetsu no yaiba": "귀멸의 칼날",
    "jojo's bizarre adventure": "죠죠의 기묘한 모험",
    "pokemon horizons: the series": "포켓몬스터",
    "pokemon horizons": "포켓몬스터",
    "haikyu!!": "하이큐",
    "fullmetal alchemist: brotherhood": "강철의 연금술사",
    "neon genesis evangelion": "에반게리온",
    "puella magi madoka magica": "마도카 마기카",
    "cyberpunk: edgerunners": "사이버펑크: 엣지러너",
    "bleach: thousand-year blood war": "블리치 천년혈전 편",
}
for _ko, _en in ALIASES.items():
    # 같은 영문 제목에 별칭이 여럿이면 가장 긴 한글명을 표시명으로 쓴다.
    _key = _en.lower()
    if len(_ko) > len(DISPLAY_NAMES.get(_key, "")):
        DISPLAY_NAMES[_key] = _ko

# 천년혈전 파트 부제 공식 한국어 표기: 2쿨 결별담, 3쿨 상극담, 4쿨 화진담.
# 1쿨은 부제가 없어 "블리치 천년혈전 편 (1부)"로만 구분한다.
TYBW_PARTS = [
    (r"the calamity|part\s*4|4th\s+(?:part|cour)", "블리치 천년혈전 편: 화진담 (4부)"),
    (r"the conflict|part\s*3|3rd\s+(?:part|cour)", "블리치 천년혈전 편: 상극담 (3부)"),
    (r"the separation|part\s*2|2nd\s+(?:part|cour)", "블리치 천년혈전 편: 결별담 (2부)"),
    (r"the blood warfare|part\s*1|1st\s+(?:part|cour)", "블리치 천년혈전 편 (1부)"),
]


def display_title(title):
    """영문 제목의 한글 표시명을 돌려준다. 모르면 None.

    시즌 표기(Season 2, 2nd Season)는 "2기"로 붙이고, 천년혈전은
    파트 부제까지 한글로 바꾼다. 파일명 로직과는 무관한 표시 전용이다.
    """
    text = re.sub(r"\s+", " ", (title or "").strip())
    if not text:
        return None
    low = text.lower().replace("’", "'").replace("é", "e")
    if "thousand-year blood war" in low:
        for marker, label in TYBW_PARTS:
            if re.search(marker, low):
                return label
        return DISPLAY_NAMES["bleach: thousand-year blood war"]
    season = None
    m = re.search(r"\b(?:season\s+(\d{1,2})|(\d{1,2})(?:st|nd|rd|th)\s+season)\b", low)
    if m:
        season = int(m[1] or m[2])
        low = re.sub(r"\s+", " ", (low[:m.start()] + low[m.end():]).strip(" -:"))
    for english in sorted(DISPLAY_NAMES, key=len, reverse=True):
        if low == english or low.startswith(english + " ") or low.startswith(english + ":"):
            name = DISPLAY_NAMES[english]
            return name + (f" {season}기" if season and season > 1 else "")
    return None


def matches(url):
    u = urlsplit(url or "")
    return u.scheme == "https" and u.netloc.lower() in ("reanime.cz", "reanime.cz:443")


def slug(url):
    m = re.fullmatch(r"/(?:watch|anime)/([a-zA-Z0-9_-]+)/?", urlsplit(url).path)
    return m[1] if m and matches(url) else None


def episode(url):
    values = parse_qs(urlsplit(url).query).get("ep", [])
    return values[0] if len(values) == 1 and re.fullmatch(EP, values[0]) else None


def link(key, number):
    return f"{HOME}/watch/{key}?ep={number}"


def destination(req):
    if not matches(req.url):
        return req.url
    if req.action == "search":
        query = req.value.strip()
        if not query:
            raise RecorderError("Reanime 검색어를 입력하세요")
        return HOME + "/search?" + urlencode({"q": translate_query(query)})
    if req.action in ("episodes", "watch"):
        key = slug(req.url)
        if not key:
            raise RecorderError("Reanime 작품을 먼저 검색해 선택하세요")
        if req.action == "episodes" or "/anime/" in req.url:
            return link(key, episode(req.url) or "1")
    return req.url


def metadata(url, title):
    key, number = slug(url or ""), episode(url or "")
    if not key or "/watch/" not in url or not number:
        return None
    m = re.fullmatch(r"(.+?)\s+-\s+Episode\s+("+EP+r")\s*\|\s*Re:ANIME", title or "", re.I)
    if not m or m[2] != number:
        return None
    name = m[1]
    match = re.search(r"\b(?:Season\s+(\d{1,2})|(\d{1,2})(?:st|nd|rd|th)\s+Season)\b", name, re.I)
    season = int(match[1] or match[2]) if match else None
    # 첫 시즌에 번호가 없는 다기 작품. 연도·Part·방영 분기는 시즌 번호가 아니다.
    if name.casefold().replace("’", "'") in {
        "frieren: beyond journey's end", "jujutsu kaisen", "my hero academia", "attack on titan",
        "re:zero -starting life in another world-", "mushoku tensei: jobless reincarnation",
        "that time i got reincarnated as a slime",
    }:
        season = 1
    prefix = f"S{season}" if season else ""
    width = 2
    for pattern, tag, digits in [
        (r"One Piece|Detective Conan|Case Closed", "", 4),
        (r"Bleach: Thousand-Year Blood War.*", "TYBW", 2),
        (r"Pok.mon Horizons.*|Pok.mon \(2023\)", "PM2023", 3),
        (r"Dragon Ball (?:Z )?Kai", "KAI", 2),
        (r"Dragon Ball Super", "DBS", 2),
        (r"Dragon Ball DAIMA", "DAIMA", 2),
    ]:
        if re.fullmatch(pattern, name, re.I):
            prefix, width = tag, digits
            break
    whole, dot, fraction = number.partition(".")
    label_number = int(whole)
    part = None
    if prefix == "TYBW":
        # Reanime은 파트마다 1화부터 다시 세지만 기존 파일은 통산 회차(TYBW E45)를 쓴다.
        # 파트 회차 수: 1부 13, 2부(The Separation) 13, 3부(The Conflict) 14, 4부(The Calamity) 10.
        for marker, part_no, offset, count in [
            (r"The Calamity|Part\s*4|4th\s+(?:Part|Cour)", 4, 40, 10),
            (r"The Conflict|Part\s*3|3rd\s+(?:Part|Cour)", 3, 26, 14),
            (r"The Separation|Part\s*2|2nd\s+(?:Part|Cour)", 2, 13, 13),
            (r"The Blood Warfare|Part\s*1|1st\s+(?:Part|Cour)", 1, 0, 13),
        ]:
            if re.search(marker, name, re.I):
                part = part_no
                # 이미 통산 회차로 보이는 번호는 이중 보정하지 않는다.
                if label_number <= count:
                    label_number += offset
                break
    if re.search(r"Steel Ball Run", name, re.I):
        # Reanime은 스테이지를 별도 작품으로 나눠 1화부터 다시 세지만 기존
        # 파일은 1st STAGE(47분 특별편)를 1화로 치는 통산 회차(E01, E02…)다.
        # 2nd STAGE 항목은 3rd STAGE까지 11화, 4th~6th STAGE는 12화 예정.
        for marker, stage_no, offset, count in [
            (r"[4-6](?:th|nd|rd)\s+Stage", 4, 12, 12),
            (r"[23](?:nd|rd)\s+Stage", 2, 1, 11),
            (r"1st\s+Stage", 1, 0, 1),
        ]:
            if re.search(marker, name, re.I):
                part = stage_no
                # 이미 통산 회차로 보이는 번호는 이중 보정하지 않는다.
                if label_number <= count:
                    label_number += offset
                break
    label = "E" + str(label_number).zfill(width) + dot + fraction
    return dict(key=key, name=name, season=season, episode=number, prefix=prefix, label=label, part=part)


def stamp(seconds):
    hours, rest = divmod(int(seconds), 3600)
    return (f"{hours:02}" if hours else "") + f"{rest // 60:02}{rest % 60:02}"


def filename(info, seconds, memo="", prefix=None):
    if prefix is not None:
        info["prefix"] = prefix.strip()[:24]
    stem = safe_filename(f"{info['prefix']} {info['label']} {stamp(seconds)}".strip())
    info.update(stem=stem, position=seconds)
    return safe_filename(f"{stem} {memo.strip()}".strip())


def short_query(translated):
    """긴 제목 검색이 빈 결과일 때 다시 시도할 짧은 검색어.

    "Bleach: Thousand-Year Blood War"처럼 콜론 뒤 부제가 붙은 제목은
    사이트 검색이 부분 일치로 못 찾을 수 있어 첫 구간만으로 재검색한다.
    """
    head = re.split(r"[:\-]", translated or "", maxsplit=1)[0].strip()
    return head if len(head) >= 3 and head != (translated or "").strip() else ""


def search(page, query=""):
    cards = page.locator('a[href^="/anime/"]')
    try:
        cards.first.wait_for(state="attached", timeout=8500)
    except Exception:
        retry = short_query(translate_query(query)) if query else ""
        if not retry:
            shown = translate_query(query) if query else ""
            hint = f" (변환된 검색어: {shown})" if shown and shown != query.strip() else ""
            raise ValueError(
                f"'{query.strip()}' 검색 결과가 없습니다{hint}. "
                "영문 또는 로마자 제목으로 다시 검색하세요 (예: Bleach, Frieren)")
        page.goto(HOME + "/search?" + urlencode({"q": retry}),
                  wait_until="domcontentloaded")
        cards = page.locator('a[href^="/anime/"]')
        try:
            cards.first.wait_for(state="attached", timeout=8500)
        except Exception as exc:
            shown = translate_query(query)
            raise ValueError(
                f"'{query.strip()}' 검색 결과가 없습니다 (변환된 검색어: {shown}, "
                f"짧은 검색어 '{retry}' 재시도도 실패). "
                "영문 또는 로마자 제목으로 다시 검색하세요 (예: Bleach, Frieren)"
            ) from exc
    rows = cards.evaluate_all("""els => els.map(a => ({
        url:a.href, title:(a.querySelector('img')?.alt || a.querySelector('h3')?.textContent || '').trim()
    }))""")
    results = {}
    for row in rows:
        key = slug(row["url"])
        if key and row["title"]:
            display = display_title(row["title"])
            if display:
                row = {**row, "display": display}
            results.setdefault(key, row)
    if not results:
        raise ValueError("작품 링크 또는 제목을 찾지 못했습니다")
    rows_out = list(results.values())
    if "천년혈전" in (query or ""):
        rows_out.sort(key=lambda r: "thousand-year" not in r["title"].lower())
    return {"results": rows_out, "title": f"Reanime · 검색 결과 {len(results)}개"}


def listing(page):
    key = slug(page.url)
    cards = page.locator("a[data-episode][href]")
    cards.first.wait_for(state="attached", timeout=8000)
    rows = cards.evaluate_all("""els => els.map(a => ({url:a.href, number:a.dataset.episode,
        title:a.querySelector('h3')?.textContent.trim() || a.title || a.innerText.trim()}))""")
    links = {}
    for row in rows:
        n = row["number"]
        if key and slug(row["url"]) == key and n == episode(row["url"]):
            label = row["title"] or n
            if not re.match(r"^0*"+re.escape(n)+r"(?:\. |$)", label):
                label = f"{n}. {label}"
            links[n] = dict(url=link(key, n), title=label[:180])
    if not links:
        raise ValueError("현재 작품과 일치하는 회차 카드가 없습니다")
    total = page.evaluate("""() => [...document.querySelectorAll('h2')]
        .find(h => h.textContent.trim()==='Episodes')?.nextElementSibling?.textContent.trim()""")
    count = int(total) if total and total.isdecimal() else None
    heading = page.title().split(" - Episode ")[0]
    return dict(episodes=list(links.values()), base=link(key, ""), count=count,
                current=episode(page.url),
                title=(display_title(heading) or heading) + (f" · {count}화" if count else ""))


# ---- 재생을 끊지 않는 탐색 -------------------------------------------------
# 검색·회차 목록을 전용 브라우저에서 열면 지금 재생 중인 페이지가 갈아치워진다.
# 공개 페이지 HTML을 직접 읽어 목록만 가져오고, 재생 페이지는 건드리지 않는다.
# HTML 구조가 바뀌어 못 읽으면 호출 쪽이 브라우저 방식으로 되돌아간다.

def _fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=12) as res:
        return res.read(4_000_000).decode("utf-8", "replace")


def _text(fragment):
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()


def parse_search_html(page_html):
    """검색 결과 HTML에서 작품 카드만 뽑는다. (브라우저 search()와 같은 형태)"""
    results = {}
    for m in re.finditer(r'<a\b[^>]*href="(/anime/[a-zA-Z0-9_-]+/?)"[^>]*>(.*?)</a>',
                         page_html or "", re.S | re.I):
        url = HOME + m.group(1)
        key = slug(url)
        if not key or key in results:
            continue
        body = m.group(2)
        alt = re.search(r'<img\b[^>]*\balt="([^"]*)"', body, re.I)
        h3 = re.search(r"<h3\b[^>]*>(.*?)</h3>", body, re.S | re.I)
        title = _text(alt.group(1) if alt else "") or _text(h3.group(1) if h3 else "")
        if not title:
            continue
        row = {"url": url, "title": title}
        display = display_title(title)
        if display:
            row["display"] = display
        results[key] = row
    return list(results.values())


def search_http(query):
    """브라우저를 건드리지 않는 검색. 실패하면 예외를 올려 호출 쪽이 판단한다."""
    query = (query or "").strip()
    if not query:
        raise RecorderError("Reanime 검색어를 입력하세요")
    translated = translate_query(query)
    rows = parse_search_html(_fetch(HOME + "/search?" + urlencode({"q": translated})))
    retry = short_query(translated)
    if not rows and retry:
        rows = parse_search_html(_fetch(HOME + "/search?" + urlencode({"q": retry})))
    if not rows:
        hint = f" (변환된 검색어: {translated})" if translated != query else ""
        raise ValueError(f"'{query}' 검색 결과가 없습니다{hint}. "
                         "영문 또는 로마자 제목으로 다시 검색하세요 (예: Bleach, Frieren)")
    if "천년혈전" in query:
        rows.sort(key=lambda r: "thousand-year" not in r["title"].lower())
    return {"results": rows, "title": f"Reanime · 검색 결과 {len(rows)}개"}


def parse_listing_html(page_html, key):
    links = {}
    for m in re.finditer(r'<a\b([^>]*)>(.*?)</a>', page_html or "", re.S | re.I):
        attrs, body = m.group(1), m.group(2)
        ep = re.search(r'data-episode="([^"]+)"', attrs)
        href = re.search(r'href="([^"]+)"', attrs)
        if not ep or not href:
            continue
        n = ep.group(1)
        url = href.group(1)
        if url.startswith("/"):
            url = HOME + url
        if slug(url) != key or episode(url) != n or n in links:
            continue
        h3 = re.search(r"<h3\b[^>]*>(.*?)</h3>", body, re.S | re.I)
        label = _text(h3.group(1) if h3 else "") or _text(body) or n
        if not re.match(r"^0*" + re.escape(n) + r"(?:\. |$)", label):
            label = f"{n}. {label}"
        links[n] = dict(url=link(key, n), title=label[:180])
    return links


def listing_http(url, current=None):
    """회차 목록을 HTML로 읽는다. url은 작품/시청 주소, current는 지금 회차."""
    key = slug(url or "")
    if not key:
        raise RecorderError("Reanime 작품을 먼저 검색해 선택하세요")
    page_html = _fetch(link(key, episode(url) or current or "1"))
    links = parse_listing_html(page_html, key)
    if not links:
        raise ValueError("현재 작품과 일치하는 회차 카드가 없습니다")
    total = re.search(r">\s*Episodes\s*</h2>\s*<[^>]+>\s*(\d+)\s*<", page_html)
    count = int(total.group(1)) if total else None
    title_m = re.search(r"<title>(.*?)</title>", page_html, re.S | re.I)
    heading = _text(title_m.group(1) if title_m else "").split(" - Episode ")[0]
    return dict(episodes=list(links.values()), base=link(key, ""), count=count,
                current=current or episode(url),
                title=(display_title(heading) or heading) + (f" · {count}화" if count else ""))


def adjacent(page, forward):
    listing_data = listing(page)
    links = listing_data["episodes"]
    number = episode(page.url)
    idx = next((i for i, a in enumerate(links) if episode(a["url"]) == number), None)
    if idx is None:
        raise ValueError("현재 회차가 목록에 없습니다")
    target = idx + (1 if forward else -1)
    if 0 <= target < len(links):
        return links[target]["url"]
    # 100화 단위로 나뉜 작품만 화면 밖의 인접 회차로 이동한다.
    if number.isdigit() and len(links) < (listing_data["count"] or 0):
        n = int(number) + (1 if forward else -1)
        if 1 <= n <= listing_data["count"]:
            return link(slug(page.url), n)
    raise ValueError("첫 회 또는 마지막 회입니다")


def parse_episode_title(title):
    """폰 MediaSession 제목 "작품명 - Episode 3 | Re:ANIME" -> (작품명, 회차)."""
    m = re.fullmatch(r"(.+?)\s+-\s+Episode\s+(" + EP + r")(?:\s*\|\s*Re:ANIME)?",
                     (title or "").strip(), re.I)
    return (m[1].strip(), m[2]) if m else None


def _norm_name(name):
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower().replace("’", "'")).strip()


def resolve_from_title(title, search=None):
    """제목만으로 회차 URL을 역추적한다.

    폰 브라우저 주소창은 포커스가 없을 때 도메인만 보여줘 접근성 읽기로는
    경로(/watch/...?ep=N)를 얻을 수 없다. MediaSession 제목에는 작품명과
    회차가 들어 있으므로, 어댑터 검색으로 작품을 찾아 회차 URL을 만든다.
    동명이작 오인 방지를 위해 정규화한 제목이 정확히 일치하는 결과만 쓴다.
    """
    parsed = parse_episode_title(title)
    if not parsed:
        return None
    name, number = parsed
    rows = (search or search_http)(name)["results"]
    exact = [r for r in rows if _norm_name(r["title"]) == _norm_name(name)]
    if len(exact) != 1:
        raise RecorderError(
            f"폰 주소에서 회차 경로를 읽지 못했고 제목 '{name}' 검색 결과에서 "
            f"정확히 일치하는 작품을 찾지 못했습니다 (후보 {len(rows)}개). "
            "브라우저 공유 → PC에서 녹화로 보내주세요")
    return link(slug(exact[0]["url"]), number)


def verify(page, requested):
    info = metadata(page.url, page.title())
    if not info or (requested and (slug(requested) != info["key"] or
                                   episode(requested) not in (None, info["episode"]))):
        raise RecorderError("Reanime 회차 확인 실패 · 주소와 페이지 제목이 선택한 회차와 다릅니다")
    return info
