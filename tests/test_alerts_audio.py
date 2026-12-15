"""Тесты оповещения о сбоях и метаданных аудио (название, исполнитель, обложка)."""
import json
import os
import shutil
import subprocess
import sys
import types

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import audiometa  # noqa: E402
import main  # noqa: E402
from alerts import FailureMonitor  # noqa: E402


def test_monitor_alerts_only_on_many_system_failures():
    m = FailureMonitor(window=3600, min_jobs=4, ratio=0.5, cooldown=1000)
    assert m.record("fail_dl", "a.com", now=0) is None          # мало загрузок
    assert m.record(None, "a.com", now=1) is None
    assert m.record("err_private", "a.com", now=2) is None      # не по вине сервера: в счёт не идёт
    assert m.record("err_unavailable", "a.com", now=3) is None
    assert m.record(None, "b.com", now=4) is None               # 1 сбой из 3
    text = m.record("err_youtube", "youtube.com", now=5)        # 2 сбоя из 4: порог
    assert text and "2 из 4" in text and "youtube.com" in text and "err_youtube" in text


def test_monitor_cooldown_and_window():
    m = FailureMonitor(window=5000, min_jobs=2, ratio=0.5, cooldown=1000)
    m.record("fail_dl", "x", now=0)
    assert m.record("fail_dl", "x", now=1)
    assert m.record("fail_dl", "x", now=2) is None               # молчим, пока идёт пауза
    assert m.record("fail_dl", "x", now=1500)                    # пауза прошла
    m2 = FailureMonitor(window=100, min_jobs=2, ratio=0.5, cooldown=0)
    m2.record("fail_dl", "x", now=0)
    assert m2.record(None, "x", now=500) is None                 # старый сбой вышел из окна


def test_no_alert_when_mostly_ok():
    m = FailureMonitor(min_jobs=4, ratio=0.5)
    for i in range(9):
        assert m.record(None, "ok.com", now=i) is None
    assert m.record("fail_dl", "ok.com", now=10) is None


def test_run_job_reports_to_monitor(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "monitor", FailureMonitor(min_jobs=2, ratio=0.5, cooldown=0))
    monkeypatch.setattr(main, "notify_admin", lambda text: sent.append(text))
    monkeypatch.setattr(main, "set_status", lambda *a: None)
    monkeypatch.setattr(main, "finish_status", lambda *a: None)
    monkeypatch.setattr(main, "delete_status", lambda *a: None)

    def boom(*a, **k):
        raise main.UserError("fail_dl")

    monkeypatch.setattr(main, "deliver_generic", boom)
    job = {"chat_id": 1, "status": "S", "url": "https://www.example.com/x", "kind": "dl_video",
           "height": 720, "dim": "height", "lang": "ru"}
    main.run_job(job)
    main.run_job(job)
    assert any("Много сбоев" in x and "example.com" in x for x in sent)


def test_meta_from_info():
    assert audiometa.meta_from_info({"title": "Song", "uploader": "Chan"}) == ("Song", "Chan")
    assert audiometa.meta_from_info({"track": "Real", "title": "Real (official video)", "artist": "Band"}) == ("Real", "Band")
    assert audiometa.meta_from_info({"title": "T", "artists": ["A", "B"]}) == ("T", "A, B")
    assert audiometa.meta_from_info({"title": "T", "channel": "Artist - Topic"}) == ("T", "Artist")
    assert audiometa.meta_from_info({"title": "x" * 200})[0] == "x" * 64
    assert audiometa.meta_from_info(None) == (None, None)


def test_read_meta_and_cover(tmp_path):
    assert audiometa.read_meta(str(tmp_path)) == (None, None, None)
    (tmp_path / "abc.info.json").write_text(json.dumps({"title": "T", "uploader": "U", "duration": 61.4}), encoding="utf-8")
    (tmp_path / "abc.jpg").write_bytes(b"x")
    assert audiometa.read_meta(str(tmp_path)) == ("T", "U", 61)
    assert audiometa.find_cover(str(tmp_path)).endswith("abc.jpg")
    (tmp_path / "broken.info.json").write_text("{", encoding="utf-8")   # битый файл не должен ронять отправку
    assert audiometa.read_meta(str(tmp_path))[0] in ("T", None)


def test_send_audio_file_passes_metadata(monkeypatch, tmp_path):
    audio, cover = tmp_path / "a.mp3", tmp_path / "c.jpg"
    audio.write_bytes(b"a")
    cover.write_bytes(b"c")
    seen = {}

    def fake_send(chat, f, **kw):
        seen.update(kw, chat=chat, thumb_open=not kw["thumbnail"].closed)
        return types.SimpleNamespace(audio=types.SimpleNamespace(file_id="FID"))

    monkeypatch.setattr(main.bot, "send_audio", fake_send)
    assert main.send_audio_file(5, str(audio), title="T", performer="P", duration=9, thumb_path=str(cover)) == "FID"
    assert seen["title"] == "T" and seen["performer"] == "P" and seen["duration"] == 9 and seen["thumb_open"]
    assert seen["thumbnail"].closed                                  # файл обложки закрыт после отправки
    seen.clear()
    monkeypatch.setattr(main.bot, "send_audio", lambda chat, f, **kw: seen.update(kw) or types.SimpleNamespace(audio=None))
    main.send_audio_file(5, str(audio))
    assert "thumbnail" not in seen and "title" not in seen         # без метаданных ведёт себя как раньше


def test_generic_audio_sends_title_and_cover(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, deadline, on_progress=None):
        seen["cmd"] = cmd
        (tmp_path / "id.mp3").write_bytes(b"x")
        (tmp_path / "id.info.json").write_text(json.dumps({"title": "Песня", "uploader": "Автор", "duration": 100}), encoding="utf-8")
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)

    sent = {}
    monkeypatch.setattr(main, "run_ytdlp", fake_run)
    monkeypatch.setattr(main, "is_public_url", lambda u: True)
    monkeypatch.setattr(main, "set_status", lambda *a: None)
    monkeypatch.setattr(main, "make_audio_thumb", lambda wd: "THUMB")
    monkeypatch.setattr(main, "send_audio_file", lambda chat, path, **k: sent.update(k) or "FID")
    main.deliver_generic(1, None, "https://example.com/a", "dl_audio", str(tmp_path))
    cmd = seen["cmd"]
    assert "--embed-metadata" in cmd and "--write-thumbnail" in cmd and "--write-info-json" in cmd
    assert sent == {"title": "Песня", "performer": "Автор", "duration": 100, "thumb_path": "THUMB"}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нет ffmpeg")
def test_make_audio_thumb_is_square_and_small(tmp_path):
    src = tmp_path / "cover.jpg"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=1280x720", "-frames:v", "1", str(src)],
                   check=True, capture_output=True)
    out = main.make_audio_thumb(str(tmp_path))
    assert out and os.path.getsize(out) <= 200 * 1024
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", out],
                           capture_output=True, text=True).stdout.strip()
    assert probe == "320,320"


def test_make_audio_thumb_without_cover(tmp_path):
    assert main.make_audio_thumb(str(tmp_path)) is None


def test_tiktok_audio_metadata_in_page_parser():
    page = '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">' + json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": {
        "itemInfo": {"itemStruct": {"imagePost": {"images": [{"imageURL": {"urlList": ["https://c/1.jpeg"]}}]},
                                    "music": {"playUrl": "https://c/m.mp3", "title": "Звук", "authorName": "Кто-то"}}}}}}) + "</script>"
    data = main.parse_tiktok_page(page)
    assert data["audio_title"] == "Звук" and data["audio_author"] == "Кто-то"
