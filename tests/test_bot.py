"""Тесты логики бота без обращения к Telegram и сайтам: pytest tests/"""
import json
import os
import sys
import threading
import time
import types
import urllib.request
from http.server import ThreadingHTTPServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from telebot.apihelper import ApiTelegramException  # noqa: E402

import main  # noqa: E402


def make_call(user, msg, data="dl_q720", chat=1):
    return types.SimpleNamespace(
        id=f"c{msg}", data=data, from_user=types.SimpleNamespace(id=user),
        message=types.SimpleNamespace(chat=types.SimpleNamespace(id=chat), message_id=msg),
    )


@pytest.fixture(autouse=True)
def clean_state():
    main._user_jobs.clear()
    main._in_progress.clear()
    main._active_jobs.clear()
    main._last_probe.clear()
    main._shutdown.clear()
    main._shutdown_done.clear()
    while not main.job_queue.empty():
        main.job_queue.get_nowait()
    yield


def fake_info(formats, **extra):
    return {"title": "Тест <b>", "duration": 3725, "formats": formats, **extra}


def run_probe(monkeypatch, info):
    monkeypatch.setattr(main, "is_public_url", lambda u: True)
    monkeypatch.setattr(
        main, "run_cmd",
        lambda cmd, t: types.SimpleNamespace(stdout=json.dumps(info), stderr="", returncode=0),
    )
    return main.probe_media("http://example.com/x")


def test_probe_lists_only_real_qualities(monkeypatch):
    formats = [{"vcodec": "avc1", "acodec": "none", "width": w, "height": h, "filesize": s}
               for w, h, s in [(1920, 1080, 200e6), (1280, 720, 90e6), (854, 480, 45e6), (640, 360, 25e6)]]
    formats.append({"vcodec": "none", "acodec": "mp4a", "filesize": 5e6})
    r = run_probe(monkeypatch, fake_info(formats))
    assert [q[0] for q in r["qualities"]] == [1080, 720, 480, 360]
    assert r["qualities"][0][1] == 205e6
    text, markup = main.build_menu(r)
    assert "1080p" in text and "⚠️" in text and "&lt;b&gt;" in text and "1:02:05" in text
    data = [b.callback_data for row in markup.keyboard for b in row]
    assert data == ["dl_q1080", "dl_q720", "dl_q480", "dl_q360", "dl_audio"]


def test_probe_does_not_invent_1080(monkeypatch):
    formats = [{"vcodec": "h264", "acodec": "aac", "width": 960, "height": 540},
               {"vcodec": "h264", "acodec": "aac", "width": 640, "height": 360}]
    r = run_probe(monkeypatch, fake_info(formats))
    assert [q[0] for q in r["qualities"]] == [540, 360]
    assert "1080p" not in main.build_menu(r)[0]


def test_probe_vertical_video(monkeypatch):
    formats = [{"vcodec": "h264", "acodec": "aac", "width": 1080, "height": 1920},
               {"vcodec": "h264", "acodec": "aac", "width": 720, "height": 1280}]
    r = run_probe(monkeypatch, fake_info(formats))
    assert r["portrait"] and [q[0] for q in r["qualities"]] == [1080, 720]


def test_probe_garbage_falls_back_to_default_menu(monkeypatch):
    monkeypatch.setattr(main, "is_public_url", lambda u: True)
    monkeypatch.setattr(main, "run_cmd", lambda cmd, t: types.SimpleNamespace(stdout="not json", stderr="", returncode=1))
    assert main.probe_media("http://example.com/x") is None
    _, markup = main.build_menu(None)
    assert [b.callback_data for row in markup.keyboard for b in row] == ["dl_video", "dl_audio"]


def test_fetch_builds_format_selector(monkeypatch):
    seen = {}

    def fake_run(cmd, deadline, on_progress=None):
        seen["cmd"] = cmd
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(main, "run_ytdlp", fake_run)
    import tempfile
    main._fetch(tempfile.mkdtemp(), "u", 1080, "42M", 0, "width", lambda line: None)
    cmd = seen["cmd"]
    assert "width<=1080" in cmd[cmd.index("-f") + 1] and "--progress" in cmd
    assert main._height_steps(1080) == [1080, 720, 480, 360]
    assert main._height_steps(480) == [480, 360]


def test_run_cmd_stream_progress_and_timeout():
    got = []
    proc = main.run_cmd_stream(
        [sys.executable, "-c", "print('[[PROGRESS]]  12.5%'); print('[[PROGRESS]] 99.0%')"], 10, got.append)
    assert len(got) == 2 and proc.returncode == 0
    with pytest.raises(main.UserError):
        main.run_cmd_stream([sys.executable, "-c", "import time; time.sleep(5)"], 1, lambda line: None)


def test_progress_is_throttled(monkeypatch):
    edits = []
    monkeypatch.setattr(main, "set_status", lambda s, t: edits.append(t))
    cb = main.make_progress(None)
    cb("[[PROGRESS]]  10.0%\n")
    cb("[[PROGRESS]]  11.0%\n")
    assert edits == ["⏳ Скачиваю… 10%"]


def test_cache_roundtrip_and_resend(monkeypatch):
    main.cache_put("u", "v720", [("video", "F", None)])
    assert main.cache_get("u", "v720") == [("video", "F", None)]
    main.cache_drop("u", "v720")
    assert main.cache_get("u", "v720") is None
    assert main.cache_mode("dl_audio", 720) == "audio" and main.cache_mode("dl_video", 1080) == "v1080"
    sent = []
    monkeypatch.setattr(main.bot, "send_video", lambda chat, fid, **k: sent.append((fid, k.get("caption"))))
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    assert main.resend_cached(1, [("video", "F1", "Часть 1/2"), ("video", "F2", "Часть 2/2")])
    assert sent == [("F1", "Часть 1/2"), ("F2", "Часть 2/2")]
    monkeypatch.setattr(main.bot, "send_video", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert main.resend_cached(1, [("video", "F1", None)]) is False


def flood_error(retry_after=1):
    return ApiTelegramException("sendVideo", None, {
        "ok": False, "error_code": 429, "description": "Too Many Requests",
        "parameters": {"retry_after": retry_after}})


def test_flood_retry_waits_and_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr(main.time, "sleep", sleeps.append)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise flood_error(7)
        return "ok"

    assert main.with_flood_retry(flaky) == "ok"
    assert len(calls) == 3 and sleeps == [8, 8]


def test_flood_retry_gives_up_and_ignores_other_errors(monkeypatch):
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    with pytest.raises(ApiTelegramException):
        main.with_flood_retry(lambda: (_ for _ in ()).throw(flood_error()), attempts=2)
    other = ApiTelegramException("sendVideo", None, {"ok": False, "error_code": 400, "description": "Bad Request"})
    calls = []

    def bad():
        calls.append(1)
        raise other

    with pytest.raises(ApiTelegramException):
        main.with_flood_retry(bad)
    assert len(calls) == 1   # не повторяем: файл мог уже уйти


def start_workers(monkeypatch, n=2):
    release = threading.Event()
    done = []

    def fake_run(job):
        release.wait(5)
        done.append(job["url"])

    monkeypatch.setattr(main, "run_job", fake_run)
    for _ in range(n):
        threading.Thread(target=main.job_worker, daemon=True).start()
    return release, done


def test_queue_limits_and_cleanup(monkeypatch):
    sent, answers = [], []
    monkeypatch.setattr(main.bot, "send_message",
                        lambda chat, text, **k: (sent.append(text), types.SimpleNamespace(
                            chat=types.SimpleNamespace(id=chat), message_id=len(sent)))[1])
    monkeypatch.setattr(main.bot, "answer_callback_query", lambda cid, text=None, **k: answers.append(text))
    monkeypatch.setattr(main, "MAX_USER_JOBS", 2)
    monkeypatch.setattr(main, "MAX_QUEUE", 3)
    monkeypatch.setattr(main, "HEAVY_SLOTS", 2)
    release, done = start_workers(monkeypatch)

    def call(user, msg, data="dl_q720"):
        main.remember_url(1, msg, f"http://8.8.8.8/{msg}")
        main.process_download(make_call(user, msg, data))

    call(1, 1); call(1, 2)
    time.sleep(0.2)
    call(1, 3)
    assert "уже 2" in answers[-1]
    call(2, 4); call(3, 5); call(4, 6)
    call(5, 7)
    assert "много запросов" in answers[-1]
    assert any("в очереди" in t for t in sent)
    call(2, 4)
    assert "Уже обрабатываю" in answers[-1]
    assert len(main._active_jobs) == 5
    release.set()
    time.sleep(1)
    assert len(done) == 5
    assert not main._user_jobs and not main._in_progress and not main._active_jobs and main._running_jobs == 0


def test_cached_file_skips_queue(monkeypatch):
    monkeypatch.setattr(main.bot, "answer_callback_query", lambda *a, **k: None)
    vids = []
    monkeypatch.setattr(main.bot, "send_video", lambda chat, fid, **k: vids.append(fid))
    main.cache_put("http://8.8.8.8/9", "v720", [("video", "F", None)])
    main.remember_url(1, 9, "http://8.8.8.8/9")
    main.process_download(make_call(9, 9))
    assert vids == ["F"] and main.job_queue.qsize() == 0 and not main._user_jobs


def test_request_refused_during_shutdown(monkeypatch):
    answers = []
    monkeypatch.setattr(main.bot, "answer_callback_query", lambda cid, text=None, **k: answers.append(text))
    main.remember_url(1, 11, "http://8.8.8.8/11")
    main._shutdown.set()
    main.process_download(make_call(1, 11))
    assert "перезапуска" in answers[-1] and main.job_queue.qsize() == 0


def test_graceful_shutdown_warns_unfinished(monkeypatch):
    statuses = []
    monkeypatch.setattr(main, "set_status", lambda s, t: statuses.append((s, t)))
    monkeypatch.setattr(main.bot, "stop_polling", lambda: None)
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    ticks = iter([0, 0, 100])     # цикл ожидания сразу выходит по таймеру
    monkeypatch.setattr(main.time, "monotonic", lambda: next(ticks, 100))
    main._active_jobs[1] = {"id": 1, "status": "STATUS"}
    main._running_jobs = 0
    main.job_queue.put({"x": 1})   # «задача в очереди» не даёт выйти раньше срока
    main.graceful_shutdown()
    assert main._shutdown_done.is_set()
    assert statuses and statuses[0][0] == "STATUS" and "обновляется" in statuses[0][1]


def test_probe_cooldown_and_pending_limit(monkeypatch):
    replies, threads = [], []
    monkeypatch.setattr(main.bot, "reply_to", lambda m, text, **k: (replies.append(text), types.SimpleNamespace(
        chat=types.SimpleNamespace(id=1), message_id=len(replies)))[1])
    monkeypatch.setattr(main.threading, "Thread", lambda target, args=(), daemon=None: types.SimpleNamespace(
        start=lambda: threads.append(args)))
    msg = types.SimpleNamespace(text="https://example.com/v", chat=types.SimpleNamespace(type="private"),
                                from_user=types.SimpleNamespace(id=5))
    main.handle_message(msg)
    main.handle_message(msg)
    assert len(threads) == 1 and any("Не так быстро" in r for r in replies)

    # слишком много проверок сразу: пропускаем yt-dlp, показываем обычное меню
    monkeypatch.setattr(main, "MAX_PENDING_PROBES", 0)
    probed = []
    monkeypatch.setattr(main, "probe_media", lambda url: probed.append(url))
    monkeypatch.setattr(main.bot, "edit_message_text", lambda *a, **k: None)
    main.show_menu(types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=1), "https://example.com/v")
    assert probed == []


def test_health_endpoint():
    server = ThreadingHTTPServer(("127.0.0.1", 0), main.SimpleHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).read()
        data = json.loads(body)
        assert data["status"] == "ok" and {"running", "queued", "uptime_sec"} <= set(data)
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read() == b"Bot is running!"
    finally:
        server.shutdown()
