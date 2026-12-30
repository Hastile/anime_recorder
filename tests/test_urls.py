import pytest

from recorder.urls import normalize_url


def test_strips_lrm_from_phone_address_bar():
    # 실제 실패 사례: https://‎reanime.cz (호스트 앞에 LRM U+200E)
    assert normalize_url("https://\u200ereanime.cz") == "https://reanime.cz/"


@pytest.mark.parametrize("raw,expected", [
    ("\ufeffhttps://reanime.cz/watch/1", "https://reanime.cz/watch/1"),
    ("https://reanime\u200b.cz/watch/\u20601?ep=\u202a3",
     "https://reanime.cz/watch/1?ep=3"),
    ("  https:// reanime.cz /watch/1  ", "https://reanime.cz/watch/1"),
    ("https://reanime.cz/\u00a0watch", "https://reanime.cz/watch"),
    ("reanime.cz/watch/1", "https://reanime.cz/watch/1"),
    ("\u200ereanime.cz", "https://reanime.cz/"),
    ("//reanime.cz/watch", "https://reanime.cz/watch"),
    ("HTTPS://REANIME.CZ/Watch", "https://reanime.cz/Watch"),
    ("http://192.168.0.10:8765/", "http://192.168.0.10:8765/"),
])
def test_normalize_url(raw, expected):
    assert normalize_url(raw) == expected


@pytest.mark.parametrize("raw", [
    "",
    "   ",
    "\u200e\u200f",
    "javascript:alert(1)",
    "file:///etc/passwd",
    "https://user:pass@reanime.cz/",
    "https://reanime.cz:99999/",
    "https://",
])
def test_normalize_url_rejects(raw):
    with pytest.raises(ValueError):
        normalize_url(raw)


def test_record_start_cleans_invisible_chars(tmp_path):
    from recorder.config import Config
    from recorder.core import Recorder
    from recorder.demo import FakePlayer
    from recorder.obs import FakeObs

    cfg = Config(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    obs = FakeObs(record_dir=tmp_path)
    player = FakePlayer()
    rec = Recorder(cfg, obs, player=player, sleep=lambda s: None)
    s = rec.start("https://\u200ereanime.cz/watch/1", origin="phone", live=True,
                  start_at=100.0)
    assert player.opened == "https://reanime.cz/watch/1"
    assert s.url == "https://reanime.cz/watch/1"
    assert obs.recording
