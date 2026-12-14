"""Тесты разбора фото-каруселей TikTok (без обращения к сети)."""
import json
import os
import sys
import types

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402


def _tt_page(item):
    return ('<html><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            + json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": item}}}})
            + "</script></html>")


def test_tiktok_page_photos_parsed():
    item = {"imagePost": {"images": [
        {"imageURL": {"urlList": ["https://cdn/x1.webp", "https://cdn/x1.jpeg"]}},
        {"imageURL": {"urlList": ["https://cdn/x2.webp"]}},
        {"imageURL": {"urlList": []}},
    ]}, "music": {"playUrl": "https://cdn/m.mp3"}}
    data = main.parse_tiktok_page(_tt_page(item))
    assert data == {"type": "images", "images": ["https://cdn/x1.jpeg", "https://cdn/x2.webp"],
                    "video": None, "audio": "https://cdn/m.mp3"}


def test_tiktok_page_without_photos_or_garbage_gives_none():
    assert main.parse_tiktok_page(_tt_page({"video": {"playAddr": "x"}})) is None
    assert main.parse_tiktok_page("<html>captcha</html>") is None
    assert main.parse_tiktok_page('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{oops</script>') is None
    assert main.parse_tiktok_page(None) is None


def test_tikwm_403_falls_back_to_page_photos(monkeypatch):
    item = {"imagePost": {"images": [{"imageURL": {"urlList": ["https://cdn/a.jpeg"]}}]}}
    monkeypatch.setattr(main.requests, "head", lambda *a, **k: types.SimpleNamespace(url="https://www.tiktok.com/@u/photo/1"))
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: types.SimpleNamespace(
        status_code=403, text="", json=lambda: (_ for _ in ()).throw(ValueError())))
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: types.SimpleNamespace(status_code=200, text=_tt_page(item)))
    data = main.get_tiktok_data("https://vt.tiktok.com/abc")
    assert data["type"] == "images" and data["images"] == ["https://cdn/a.jpeg"]
