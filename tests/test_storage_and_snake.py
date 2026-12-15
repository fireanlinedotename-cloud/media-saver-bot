"""Тесты хранилища (на sqlite, тот же SQL, что и для Postgres), рекордов Змейки и M4A."""
import hashlib
import hmac
import json
import os
import sys
import time
import types
from urllib.parse import urlencode

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import main  # noqa: E402
import snake_api  # noqa: E402
import storage  # noqa: E402

TOKEN = "123456:TEST"


@pytest.fixture
def db(tmp_path):
    s = storage.Store(sqlite_path=str(tmp_path / "t.db"))
    s.init(time.time())
    return s


def signed(user, token=TOKEN, auth_date=None):
    data = {"auth_date": str(int(auth_date or time.time())), "query_id": "q", "user": json.dumps(user)}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


def test_disabled_store_is_harmless():
    s = storage.Store()
    assert not s.enabled
    s.init(0)
    assert s.cache_load("u", "m") is None and s.stat_top() == [] and s.score_top() == []
    s.stat_add(1)


def test_cache_roundtrip_and_ttl(db):
    db.cache_save("u", "v720", [("video", "F1", "📦 1/2"), ("video", "F2", None)], time.time())
    assert db.cache_load("u", "v720") == [("video", "F1", "📦 1/2"), ("video", "F2", None)]
    db.cache_save("u", "v720", [("video", "G", None)], time.time())   # перезапись
    assert db.cache_load("u", "v720") == [("video", "G", None)]
    db.cache_delete("u", "v720")
    assert db.cache_load("u", "v720") is None
    db.cache_save("old", "m", [("audio", "A", None)], time.time() - 200 * 86400)
    db.init(time.time())
    assert db.cache_load("old", "m") is None


def test_stats_and_scores(db):
    for uid in (5, 5, 5, 7, 7, 9):
        db.stat_add(uid)
    assert db.stat_top(2) == [(5, 3), (7, 2)]
    db.score_submit(1, "Аня", 10, 1)
    db.score_submit(1, "Аня", 4, 2)      # рекорд не уменьшается
    db.score_submit(2, "Боря", 12, 3)
    assert db.score_top() == [("Боря", 12), ("Аня", 10)] and db.score_of(1) == 10 and db.score_of(99) == 0


def test_cache_survives_restart_via_store(db, monkeypatch):
    monkeypatch.setattr(main, "store", db)
    db.cache_save("http://x", "v720", [("video", "F", None)], time.time())
    main._cache.clear()
    assert main.cache_get("http://x", "v720") == [("video", "F", None)]
    assert ("http://x", "v720") in main._cache   # дальше уже из памяти


def test_init_data_verification():
    user = {"id": 42, "first_name": "Аня"}
    assert snake_api.verify_init_data(signed(user), TOKEN)["id"] == 42
    assert snake_api.verify_init_data(signed(user), "999:OTHER") is None          # чужой токен
    assert snake_api.verify_init_data(signed(user, auth_date=time.time() - 3 * 86400), TOKEN) is None   # устарело
    assert snake_api.verify_init_data(signed(user).replace("42", "43"), TOKEN) is None   # подделка
    assert snake_api.verify_init_data("", TOKEN) is None and snake_api.verify_init_data(None, TOKEN) is None


def test_submit_score_rules(db):
    snake_api._last_submit.clear()
    body = lambda init, score: json.dumps({"initData": init, "score": score}).encode()
    init = signed({"id": 1, "first_name": "Аня"})
    status, data = snake_api.submit_score(db, TOKEN, body(init, 7))
    assert status == 200 and data["top"] == [{"name": "Аня", "best": 7}] and data["best"] == 7
    assert snake_api.submit_score(db, TOKEN, body(init, 8))[0] == 429                      # слишком часто
    snake_api._last_submit.clear()
    assert snake_api.submit_score(db, TOKEN, body(init, 9999))[0] == 400                   # невозможный счёт
    assert snake_api.submit_score(db, TOKEN, body(init, -1))[0] == 400
    assert snake_api.submit_score(db, TOKEN, body("мусор", 5))[0] == 403
    assert snake_api.submit_score(db, TOKEN, b"{oops")[0] == 400
    assert snake_api.submit_score(db, TOKEN, b"x" * 5000)[0] == 413


def test_http_endpoints(db, monkeypatch):
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    monkeypatch.setattr(main, "store", db)
    monkeypatch.setattr(main, "BOT_TOKEN", TOKEN)
    snake_api._last_submit.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), main.SimpleHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        req = urllib.request.Request(base + "/snake/score", method="POST",
                                     data=json.dumps({"initData": signed({"id": 3, "first_name": "Вася"}), "score": 5}).encode(),
                                     headers={"Content-Type": "application/json"})
        assert json.loads(urllib.request.urlopen(req, timeout=5).read())["best"] == 5
        top = json.loads(urllib.request.urlopen(base + "/snake/top", timeout=5).read())
        assert top == {"top": [{"name": "Вася", "best": 5}]}
        assert "/snake/top" in urllib.request.urlopen(base + "/snake", timeout=5).read().decode()
    finally:
        server.shutdown()


def test_m4a_button_mode_and_command(monkeypatch, tmp_path):
    info = {"title": "T", "duration": 65, "portrait": False, "qualities": [(720, 1e7)]}
    _, markup = main.build_menu(info)
    assert "dl_m4a" in [b.callback_data for row in markup.keyboard for b in row]
    assert main.cache_mode("dl_m4a", None) == "m4a" and main._is_download_callback(types.SimpleNamespace(data="dl_m4a"))
    seen = {}

    def fake_run(cmd, deadline, on_progress=None):
        seen["cmd"] = cmd
        (tmp_path / "a.m4a").write_bytes(b"x")
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)

    sent = []
    monkeypatch.setattr(main, "run_ytdlp", fake_run)
    monkeypatch.setattr(main, "is_public_url", lambda u: True)
    monkeypatch.setattr(main, "set_status", lambda *a: None)
    monkeypatch.setattr(main, "send_audio_file", lambda chat, path, **k: sent.append(path) or "FID")
    main.deliver_generic(1, None, "https://example.com/a", "dl_m4a", str(tmp_path))
    cmd = seen["cmd"]
    assert cmd[cmd.index("--audio-format") + 1] == "m4a" and sent[0].endswith(".m4a")
    assert main.cache_get("https://example.com/a", "m4a") == [("audio", "FID", None)]
