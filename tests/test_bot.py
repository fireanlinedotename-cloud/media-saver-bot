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
    main._ctx.lang = "ru"
    main._banned.clear()
    main._trim_wait.clear()
    main._stats_users.clear()
    main._no_game.clear()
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
    assert data == ["dl_q1080", "dl_q720", "dl_q480", "dl_q360", "dl_audio", "dl_m4a", "dl_trim", "dl_gif"]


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
    assert [b.callback_data for row in markup.keyboard for b in row] == ["dl_video", "dl_audio", "dl_gif"]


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
    while not main.job_queue.empty():   # чтобы заглушка не досталась рабочим потокам других тестов
        main.job_queue.get_nowait()
    assert main._shutdown_done.is_set()
    assert statuses and statuses[0][0] == "STATUS" and "обновляется" in statuses[0][1]


def test_probe_cooldown_and_pending_limit(monkeypatch):
    replies, threads = [], []
    monkeypatch.setattr(main.bot, "reply_to", lambda m, text, **k: (replies.append(text), types.SimpleNamespace(
        chat=types.SimpleNamespace(id=1), message_id=len(replies)))[1])
    monkeypatch.setattr(main.threading, "Thread", lambda target, args=(), daemon=None: types.SimpleNamespace(
        start=lambda: threads.append(args)))
    msg = types.SimpleNamespace(text="https://example.com/v", chat=types.SimpleNamespace(type="private", id=1),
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


def test_extract_urls_unique_in_order():
    text = "смотри https://a.com/1, и https://b.com/2! ещё раз https://a.com/1 и (https://c.com/3)"
    assert main.extract_urls(text) == ["https://a.com/1", "https://b.com/2", "https://c.com/3"]
    assert main.extract_urls(text, 2) == ["https://a.com/1", "https://b.com/2"]
    assert main.extract_urls("нет ссылок") == [] and main.extract_urls(None) == []
    assert main.extract_url("x https://a.com/1 y") == "https://a.com/1"


def test_several_links_in_one_message(monkeypatch):
    replies, threads = [], []
    monkeypatch.setattr(main.bot, "reply_to", lambda m, text, **k: (replies.append(text), types.SimpleNamespace(
        chat=types.SimpleNamespace(id=1), message_id=len(replies)))[1])
    monkeypatch.setattr(main.threading, "Thread", lambda target, args=(), daemon=None: types.SimpleNamespace(
        start=lambda: threads.append(args)))
    monkeypatch.setattr(main, "MAX_LINKS", 3)
    links = " ".join(f"https://example.com/v{i}" for i in range(5))
    msg = types.SimpleNamespace(text=links, chat=types.SimpleNamespace(type="private", id=1),
                                from_user=types.SimpleNamespace(id=7, language_code="ru"))
    main.handle_message(msg)
    assert [a[1] for a in threads] == [f"https://example.com/v{i}" for i in range(3)]   # только первые три
    assert sum("Смотрю" in r for r in replies) == 3 and any("первые 3" in r for r in replies)


def test_tiktok_and_other_links_mixed(monkeypatch):
    replies, threads, remembered = [], [], []
    monkeypatch.setattr(main.bot, "reply_to", lambda m, text, **k: (replies.append(text), types.SimpleNamespace(
        chat=types.SimpleNamespace(id=1), message_id=len(replies)))[1])
    monkeypatch.setattr(main.threading, "Thread", lambda target, args=(), daemon=None: types.SimpleNamespace(
        start=lambda: threads.append(args)))
    monkeypatch.setattr(main, "remember_url", lambda c, m, u, portrait=False: remembered.append(u))
    msg = types.SimpleNamespace(text="https://vm.tiktok.com/abc https://example.com/v",
                                chat=types.SimpleNamespace(type="private", id=1),
                                from_user=types.SimpleNamespace(id=8, language_code="ru"))
    main.handle_message(msg)
    assert remembered == ["https://vm.tiktok.com/abc"] and [a[1] for a in threads] == ["https://example.com/v"]


def test_language_choice():
    U = lambda code: types.SimpleNamespace(language_code=code)
    assert main.lang_of(U("ru")) == "ru" and main.lang_of(U("uk")) == "ru" and main.lang_of(U(None)) == "ru"
    assert main.lang_of(U("en")) == "en" and main.lang_of(U("pt-BR")) == "en" and main.lang_of(U("de")) == "en"
    assert main.lang_of(None) == "ru"
    main.set_lang(U("en"))
    assert main.t("need_link") == "Please send a valid link to a video."
    assert main.UserError("err_audio_big").text().startswith("❌ The audio")
    assert main.UserError("err_audio_big").text("ru").startswith("❌ Аудио")
    main.set_lang(U("ru"))


def test_translations_are_complete_and_consistent():
    import string
    ru, en = main.MESSAGES["ru"], main.MESSAGES["en"]
    assert set(ru) == set(en)
    fields = lambda s: {f for _, f, _, _ in string.Formatter().parse(s) if f}
    for key in ru:
        assert fields(ru[key]) == fields(en[key]), key


def test_english_menu_and_errors():
    main._ctx.lang = "en"
    info = {"title": "T", "duration": 65, "portrait": False, "qualities": [(1080, 200e6), (720, 90e6)]}
    text, markup = main.build_menu(info)
    assert "Choose quality" in text and "heavy" in text and "Files over 50 MB" in text
    labels = [b.text for row in markup.keyboard for b in row]
    assert "🎬 1080p · ~191 MB ⚠️" in labels
    assert "🎵 MP3 (Audio)" in labels
    assert "Choose a download format" in main.build_menu(None)[0]
    assert main.explain_ytdlp_error("Sign in to confirm you're not a bot").text().startswith("❌ YouTube isn't")
    assert main.explain_ytdlp_error("whatever").notify and not main.explain_ytdlp_error("private video").notify
    main._ctx.lang = "ru"


def test_job_runs_in_language_of_its_owner(monkeypatch):
    shown = []
    monkeypatch.setattr(main, "set_status", lambda s, text: shown.append(text))
    monkeypatch.setattr(main, "notify_admin", lambda text: shown.append("ADMIN:" + text))

    def boom(*a, **k):
        raise main.UserError("fail_dl")

    monkeypatch.setattr(main, "deliver_generic", boom)
    job = {"chat_id": 1, "status": "S", "url": "http://example.com/x", "kind": "dl_video",
           "height": 720, "dim": "height", "lang": "en"}
    main.run_job(job)
    assert any(x.startswith("❌ Couldn't download") for x in shown)
    assert not any(x.startswith("ADMIN:") for x in shown) or main.ADMIN_ID == 0


def test_shutdown_message_uses_job_language(monkeypatch):
    statuses = []
    monkeypatch.setattr(main, "set_status", lambda s, text: statuses.append(text))
    monkeypatch.setattr(main.bot, "stop_polling", lambda: None)
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    ticks = iter([0, 100])
    monkeypatch.setattr(main.time, "monotonic", lambda: next(ticks, 100))
    main._running_jobs = 0
    main._active_jobs[1] = {"id": 1, "status": "A", "lang": "en"}
    main._active_jobs[2] = {"id": 2, "status": "B", "lang": "ru"}
    main.graceful_shutdown()
    assert any("The bot is updating" in x for x in statuses) and any("Бот обновляется" in x for x in statuses)


# ---------- фрагмент и /ban ----------

@pytest.mark.parametrize("text,expected", [
    ("0:30-1:15", (30, 75)), ("30-75", (30, 75)), ("1:02:03 – 1:05:00", (3723, 3900)), (" 0:10 - 0:20 ", (10, 20)),
])
def test_parse_range_ok(text, expected):
    assert main.parse_range(text) == (expected, None)


@pytest.mark.parametrize("text,err,duration", [
    ("привет", "trim_bad", None), ("1:00", "trim_bad", None), ("1:15-0:30", "trim_order", None),
    ("0:00-10:00", "trim_long", None), ("5:00-5:30", "trim_beyond", 120),
])
def test_parse_range_errors(text, err, duration):
    assert main.parse_range(text, duration) == (None, err)


def test_parse_range_end_clamped_to_duration():
    assert main.parse_range("0:30-2:00", 100) == ((30, 100), None)


def _capture(monkeypatch):
    out = []
    monkeypatch.setattr(main.bot, "reply_to", lambda m, text, **k: out.append(text))
    monkeypatch.setattr(main.bot, "send_message", lambda chat, text, **k: (out.append(text), types.SimpleNamespace(
        chat=types.SimpleNamespace(id=chat), message_id=99))[1])
    monkeypatch.setattr(main.bot, "answer_callback_query", lambda *a, **k: out.append(("cb", a[1:] , k)))
    return out


def test_trim_flow_queues_job_with_section(monkeypatch):
    out = _capture(monkeypatch)
    main.remember_url(1, 10, "https://example.com/v", False, 600)
    main.trim_prompt(make_call(5, 10, "dl_trim"))
    assert (1, 5) in main._trim_wait and any("0:30-1:15" in str(x) for x in out)
    msg = types.SimpleNamespace(text="0:30-1:15", chat=types.SimpleNamespace(type="private", id=1),
                                from_user=types.SimpleNamespace(id=5, language_code="ru"))
    main.handle_message(msg)
    job = main.job_queue.get_nowait()
    assert job["section"] == (30, 75) and job["url"] == "https://example.com/v" and job["kind"] == "dl_video"
    assert (1, 5) not in main._trim_wait


def test_trim_bad_range_keeps_waiting_and_link_cancels(monkeypatch):
    out = _capture(monkeypatch)
    main._trim_wait[(1, 5)] = {"url": "https://example.com/v", "portrait": False, "duration": 600, "ts": time.monotonic()}
    mk = lambda text: types.SimpleNamespace(text=text, chat=types.SimpleNamespace(type="private", id=1),
                                            from_user=types.SimpleNamespace(id=5, language_code="ru"))
    main.handle_message(mk("ерунда"))
    assert (1, 5) in main._trim_wait and main.job_queue.empty() and any("Не понял" in str(x) for x in out)
    monkeypatch.setattr(main.threading, "Thread", lambda target, args=(), daemon=None: types.SimpleNamespace(start=lambda: None))
    main.handle_message(mk("https://example.com/other"))
    assert (1, 5) not in main._trim_wait


def test_trim_cache_mode_and_command(monkeypatch, tmp_path):
    assert main.cache_mode("dl_video", 720, (30, 75)) == "v720_30-75"
    assert main.cache_mode("dl_video", 720) == "v720"
    seen = {}
    monkeypatch.setattr(main, "run_ytdlp", lambda cmd, deadline, on_progress=None: (
        seen.setdefault("cmd", cmd), types.SimpleNamespace(stdout="", stderr="", returncode=1))[1])
    main._fetch(str(tmp_path), "https://example.com/v", 720, "50M", time.monotonic() + 100, "height", None, (30, 75))
    cmd = seen["cmd"]
    assert "--download-sections" in cmd and "*30-75" in cmd and "--max-filesize" not in cmd


def test_ban_commands_admin_only_and_effects(monkeypatch):
    out = _capture(monkeypatch)
    monkeypatch.setattr(main, "ADMIN_ID", 1000)
    cmd = lambda uid, text: types.SimpleNamespace(text=text, from_user=types.SimpleNamespace(id=uid),
                                                  chat=types.SimpleNamespace(type="private", id=uid))
    main.admin_ban(cmd(2, "/ban 42"))
    assert 42 not in main._banned
    main.admin_ban(cmd(1000, "/ban 42"))
    assert 42 in main._banned
    main.admin_ban(cmd(1000, "/ban 1000"))
    assert 1000 not in main._banned
    out.clear()
    main.handle_message(types.SimpleNamespace(text="https://example.com/v", chat=types.SimpleNamespace(type="private", id=42),
                                              from_user=types.SimpleNamespace(id=42, language_code="ru")))
    assert out == []
    main.process_download(make_call(42, 5))
    assert main.job_queue.empty() and any(isinstance(x, tuple) and "Доступ" in str(x) for x in out)
    main.admin_ban(cmd(1000, "/unban 42"))
    assert 42 not in main._banned


def test_stats_lists_active_users(monkeypatch):
    out = _capture(monkeypatch)
    monkeypatch.setattr(main, "ADMIN_ID", 1000)
    main.stat_user(111)
    main.stat_user(111)
    main.stat_user(222)
    main.send_stats(types.SimpleNamespace(text="/stats", from_user=types.SimpleNamespace(id=1000),
                                          chat=types.SimpleNamespace(type="private", id=1000)))
    assert any("111 (2)" in str(x) for x in out)


# ---------- мини-игра ----------

def test_snake_page_is_served():
    server = ThreadingHTTPServer(("127.0.0.1", 0), main.SimpleHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        resp = urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/snake", timeout=5)
        assert resp.headers["Content-Type"].startswith("text/html")
        body = resp.read().decode()
        assert "<canvas" in body and "Змейка" in body
    finally:
        server.shutdown()


def test_game_button_only_in_private_chats_with_https(monkeypatch):
    private, group = types.SimpleNamespace(type="private"), types.SimpleNamespace(type="group")
    monkeypatch.setattr(main, "SNAKE_URL", None)
    assert main.game_markup(private) is None
    monkeypatch.setattr(main, "SNAKE_URL", "https://bot.example.com/snake")
    assert main.game_markup(group) is None
    btn = main.game_markup(private).keyboard[0][0]
    assert btn.web_app.url == "https://bot.example.com/snake" and "Змейка" in btn.text


def test_status_keeps_game_button_until_final(monkeypatch):
    monkeypatch.setattr(main, "SNAKE_URL", "https://bot.example.com/snake")
    edits = []
    monkeypatch.setattr(main.bot, "edit_message_text", lambda text, **k: edits.append((text, k.get("reply_markup"))))
    status = types.SimpleNamespace(chat=types.SimpleNamespace(id=1, type="private"), message_id=5)
    main.set_status(status, "⏳ Скачиваю… 10%")
    main.finish_status(status, "❌ ошибка")
    assert edits[0][1] is not None and edits[1][1] is None


def test_trim_request_counts_as_activity(monkeypatch):
    _capture(monkeypatch)
    main._trim_wait[(1, 5)] = {"url": "https://example.com/v", "portrait": False, "duration": 600, "ts": time.monotonic()}
    main.handle_message(types.SimpleNamespace(text="0:10-0:20", chat=types.SimpleNamespace(type="private", id=1),
                                              from_user=types.SimpleNamespace(id=5, language_code="ru")))
    main.job_queue.get_nowait()   # чтобы рабочие потоки других тестов не взяли задачу
    assert main._stats_users[5] == 1


def test_snake_steers_with_one_moving_finger():
    # управление не должно требовать отрыва пальца: направление берётся на touchmove
    assert "touchmove" in main.SNAKE_HTML and "queue" in main.SNAKE_HTML
