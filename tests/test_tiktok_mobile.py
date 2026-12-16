"""Запасной мобильный API TikTok и понятная ошибка для фото-каруселей (без сети)."""
import os
import sys
import types

import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
from messages import MESSAGES  # noqa: E402

PHOTO_URL = "https://www.tiktok.com/@u/photo/7504025053323988231"
ITEM = {"aweme_id": "7504025053323988231",
        "image_post_info": {"images": [{"display_image": {"url_list": ["https://cdn/a.webp", "https://cdn/a.jpeg"]}},
                                       {"display_image": {"url_list": ["https://cdn/b.webp"]}}]},
        "music": {"title": "Song", "author": "Band", "play_url": {"url_list": ["https://cdn/m.mp3"]}}}


def test_parse_aweme_photos():
    assert main.parse_tiktok_aweme(ITEM) == {
        "type": "images", "images": ["https://cdn/a.jpeg", "https://cdn/b.webp"], "video": None,
        "audio": "https://cdn/m.mp3", "audio_title": "Song", "audio_author": "Band"}


def test_parse_aweme_without_photos_or_garbage():
    assert main.parse_tiktok_aweme({"aweme_id": "1", "video": {}}) is None
    assert main.parse_tiktok_aweme(None) is None


def test_mobile_api_success_and_failures(monkeypatch):
    calls = []

    def fake_get(url, **k):
        calls.append(url)
        if len(calls) == 1:
            raise main.requests.RequestException("boom")
        return types.SimpleNamespace(status_code=200, json=lambda: {"aweme_list": [ITEM]})
    monkeypatch.setattr(main.requests, "get", fake_get)
    data = main.get_tiktok_mobile(PHOTO_URL)
    assert data["images"][0] == "https://cdn/a.jpeg" and len(calls) == 2
    assert main.get_tiktok_mobile("https://www.tiktok.com/@u") is None


def test_mobile_api_other_post_returned_is_ignored(monkeypatch):
    other = dict(ITEM, aweme_id="999")
    monkeypatch.setattr(main.requests, "get", lambda *a, **k: types.SimpleNamespace(
        status_code=200, json=lambda: {"aweme_list": [other]}))
    assert main.get_tiktok_mobile(PHOTO_URL) is None


def _no_tikwm(monkeypatch, final_url):
    monkeypatch.setattr(main.requests, "head", lambda *a, **k: types.SimpleNamespace(url=final_url))
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: types.SimpleNamespace(
        status_code=403, text="", json=lambda: (_ for _ in ()).throw(ValueError())))
    monkeypatch.setattr(main, "get_tiktok_photos", lambda url: None)


def test_photo_uses_mobile_when_page_has_no_data(monkeypatch):
    _no_tikwm(monkeypatch, PHOTO_URL)
    monkeypatch.setattr(main, "get_tiktok_mobile", lambda url: {"type": "images", "images": ["x"]})
    assert main.get_tiktok_data("https://vt.tiktok.com/abc")["images"] == ["x"]


def test_photo_all_failed_gives_clear_error(monkeypatch):
    _no_tikwm(monkeypatch, PHOTO_URL)
    monkeypatch.setattr(main, "get_tiktok_mobile", lambda url: None)
    with pytest.raises(main.UserError) as e:
        main.get_tiktok_data("https://vt.tiktok.com/abc")
    assert e.value.key == "err_tiktok_photo" and not e.value.notify


def test_video_failure_still_falls_back_to_ytdlp(monkeypatch):
    _no_tikwm(monkeypatch, "https://www.tiktok.com/@u/video/1")
    assert main.get_tiktok_data("https://vt.tiktok.com/abc") is None


def test_message_exists_in_both_languages():
    assert "err_tiktok_photo" in MESSAGES["ru"] and "err_tiktok_photo" in MESSAGES["en"]


def test_tt_request_uses_proxy_only_when_set(monkeypatch):
    seen = {}

    def fake_get(url, **kw):
        seen["proxies"] = kw.get("proxies")
        return "ok"

    monkeypatch.setattr(main.requests, "get", fake_get)
    monkeypatch.setattr(main, "TIKTOK_PROXY", "")
    assert main.tt_request("get", "https://x") == "ok"
    assert seen["proxies"] is None
    monkeypatch.setattr(main, "TIKTOK_PROXY", "http://u:p@h:1")
    main.tt_request("get", "https://x")
    assert seen["proxies"] == {"http": "http://u:p@h:1", "https": "http://u:p@h:1"}
