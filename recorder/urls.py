"""폰 주소창에서 읽은 URL 정규화.

Android 접근성 서비스가 읽은 주소창 텍스트에는 LRM(U+200E) 같은
방향 문자나 제로폭 문자가 섞일 수 있다. 그대로 Playwright에 넘기면
"Cannot navigate to invalid URL"로 녹화 시작이 실패한다.
"""

from __future__ import annotations

import unicodedata
from urllib.parse import urlsplit, urlunsplit


def _strip_invisible(text: str) -> str:
    # Cf: 방향/제로폭/BOM 등 서식 문자, Cc: 제어 문자.
    # 공백류(일반 공백, NBSP, 전각 공백 등)도 주소 안에서는 제거한다.
    return "".join(
        c for c in text
        if unicodedata.category(c) not in ("Cf", "Cc") and not c.isspace()
    )


def normalize_url(url: str) -> str:
    """보이지 않는 문자와 공백을 제거하고 http(s) 주소인지 검증한다.

    스킴이 없으면 https를 붙인다(폰 주소창은 도메인만 보여줄 때가 있다).
    잘못된 주소면 ValueError를 던진다.
    """
    cleaned = _strip_invisible(url or "").replace("\\", "/")
    if not cleaned:
        raise ValueError("http 또는 https 페이지 주소를 입력하세요")
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    elif "://" not in cleaned:
        # "reanime.cz/watch/..." 같은 스킴 없는 주소. "javascript:..."처럼
        # 콜론이 먼저 나오면 스킴으로 보고 아래에서 거부한다.
        head = cleaned.split("/", 1)[0]
        if ":" not in head:
            cleaned = "https://" + cleaned
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("http 또는 https 페이지 주소를 입력하세요")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("아이디/비밀번호가 포함된 주소는 사용할 수 없습니다")
    host = parsed.hostname
    if not host:
        raise ValueError("http 또는 https 페이지 주소를 입력하세요")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("주소 포트 형식이 올바르지 않습니다") from None
    host = host.lower()
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValueError("주소 도메인 형식이 올바르지 않습니다") from None
    if ":" in host:  # IPv6
        host = f"[{host}]"
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/",
                       parsed.query, parsed.fragment))
