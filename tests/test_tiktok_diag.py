"""Диагностика страницы TikTok и гибкий поиск поста (без сети)."""
import json
import os
import sys
import types

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402


def _page(scope):
    return ('<html><title>TikTok - Make Your Day</title><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" '
            'type="application/json">' + json.dumps({"__DEFAULT_SCOPE__": scope}) + "</script></html>")


def test_post_found_under_another_section_name():
    item = {"imagePost": {"images": [{"imageURL": {"urlList": ["https://cdn/a.jpeg"]}}]}}
    data = main.parse_tiktok_page(_page({"webapp.photo-detail": {"itemInfo": {"itemStruct": item}}}))
    assert data and data["images"] == ["https://cdn/a.jpeg"]


def test_describe_page_without_data_block():
    resp = types.SimpleNamespace(status_code=200, url="https://www.tiktok.com/captcha/x")
    text = main.describe_tiktok_page("<html><title>Verify</title>Please verify captcha</html>", resp)
    assert "HTTP 200" in text and "блока данных нет" in text and "captcha" in text and "Verify" in text


def test_describe_page_with_status_code():
    resp = types.SimpleNamespace(status_code=200, url="https://www.tiktok.com/@u/photo/1")
    text = main.describe_tiktok_page(_page({"webapp.video-detail": {"statusCode": 10204}}), resp)
    assert "блок данных есть" in text and "statusCode=10204" in text and "webapp.video-detail" in text
