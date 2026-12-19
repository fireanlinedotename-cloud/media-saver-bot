"""Личная история, панель владельца и GIF (без сети и без настоящего Telegram)."""
import os
import sys
import time
import types

import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import storage  # noqa: E402
from messages import MESSAGES  # noqa: E402


class FakeBot:
    def __init__(self):
        self.replies, self.edits, self.answers, self.animations = [], [], [], []

    def reply_to(self, message, text, **kw):
        self.replies.append((text, kw))

    def edit_message_text(self, text, **kw):
        self.edits.append((text, kw))

    def answer_callback_query(self, cid, text=None, **kw):
        self.answers.append(text)

    def send_animation(self, chat_id, f, **kw):
        self.animations.append(chat_id)
        return types.SimpleNamespace(animation=types.SimpleNamespace(file_id="ANIM"))


@pytest.fixture
def fake(monkeypatch):
    b = FakeBot()
    monkeypatch.setattr(main, "bot", b)
    main._history.clear()
    main._banned.clear()
    return b


def msg(user, text, chat_type="private", lang="ru"):
    return types.SimpleNamespace(
        text=text, chat=types.SimpleNamespace(type=chat_type, id=user),
        from_user=types.SimpleNamespace(id=user, language_code=lang))


@pytest.fixture
def db(tmp_path):
    s = storage.Store(sqlite_path=str(tmp_path / "h.db"))
    s.init(time.time())
    return s


# --- история в базе ---
def test_store_history_dedupe_limit_and_isolation(db):
    now = time.time()
    for i in range(14):
        db.history_add(1, f"https://x/{i}", "dl_video", now + i)
    db.history_add(2, "https://secret/2", "dl_audio", now)
    rows = db.history_list(1)
    assert len(rows) == storage.HISTORY_KEEP and rows[0][0] == "https://x/13"
    db.history_add(1, "https://x/10", "dl_video", now + 100)      # повтор обновляет, а не дублирует
    assert [r[0] for r in db.history_list(1)].count("https://x/10") == 1
    assert db.history_list(1)[0][0] == "https://x/10"
    assert [r[0] for r in db.history_list(2)] == ["https://secret/2"]
    db.history_clear(1)
    assert db.history_list(1) == [] and len(db.history_list(2)) == 1


def test_store_history_old_entries_removed_on_init(tmp_path):
    s = storage.Store(sqlite_path=str(tmp_path / "o.db"))
    s.init(time.time())
    s.history_add(1, "https://old", "dl_video", time.time() - 200 * 86400)
    s.init(time.time())
    assert s.history_list(1) == []


# --- команды /history и /clear_history ---
def test_history_is_personal_and_private_chat_only(fake):
    main.history_add(1, "https://a.example/1", "dl_video")
    main.history_add(2, "https://b.example/2", "dl_audio")
    main.send_history(msg(1, "/history"))
    text = fake.replies[-1][0]
    assert "https://a.example/1" in text and "b.example" not in text
    assert fake.replies[-1][1].get("disable_web_page_preview") is True
    main.send_history(msg(1, "/history", chat_type="group"))
    assert fake.replies[-1][0] == MESSAGES["ru"]["history_private"]
    main.send_history(msg(1, "/clear_history"))
    assert fake.replies[-1][0] == MESSAGES["ru"]["history_cleared"]
    main.send_history(msg(1, "/history"))
    assert fake.replies[-1][0] == MESSAGES["ru"]["history_empty"]
    assert main.history_list(2)       # чужая история не тронута


def test_history_escapes_html_and_skips_unknown_kind(fake):
    main.history_add(1, "https://x.example/?a=<b>&c=1", "dl_video")
    main.history_add(1, "https://nope", "dl_weird")
    text = main.history_text(1)
    assert "&lt;b&gt;" in text and "nope" not in text


def test_history_recorded_on_success_only(fake, monkeypatch):
    status = types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=1)
    base = {"chat_id": 1, "status": status, "url": "https://ok.example/v", "kind": "dl_video",
            "height": 720, "dim": "height", "user_id": 7, "lang": "ru"}
    for name in ("set_status", "delete_status", "finish_status", "track_result", "notify_admin"):
        monkeypatch.setattr(main, name, lambda *a, **k: None)
    monkeypatch.setattr(main, "deliver_generic", lambda *a, **k: None)
    main.run_job(dict(base))
    assert [r[0] for r in main.history_list(7)] == ["https://ok.example/v"]

    def boom(*a, **k):
        raise main.UserError("err_private")
    monkeypatch.setattr(main, "deliver_generic", boom)
    main.run_job(dict(base, url="https://fail.example/v"))
    assert all("fail.example" not in r[0] for r in main.history_list(7))


# --- панель владельца ---
def test_admin_panel_only_for_owner(fake, monkeypatch):
    monkeypatch.setattr(main, "ADMIN_ID", 100)
    main.admin_panel(msg(5, "/admin"))
    assert fake.replies == []
    main.admin_panel(msg(100, "/admin"))
    assert "Панель владельца" in fake.replies[-1][0]


def call(user, data):
    return types.SimpleNamespace(id="c", data=data, from_user=types.SimpleNamespace(id=user),
                                 message=types.SimpleNamespace(chat=types.SimpleNamespace(id=user), message_id=9))


def test_admin_ban_unban_buttons(fake, monkeypatch):
    monkeypatch.setattr(main, "ADMIN_ID", 100)
    main.admin_callback(call(5, "adm_ban:42"))                 # чужой человек: ничего не происходит
    assert 42 not in main._banned and fake.edits == []
    main.admin_callback(call(100, "adm_ban:42"))
    assert 42 in main._banned
    main.admin_callback(call(100, "adm_ban:100"))              # себя заблокировать нельзя
    assert 100 not in main._banned
    main.admin_callback(call(100, "adm_banned"))
    buttons = [b.callback_data for row in fake.edits[-1][1]["reply_markup"].keyboard for b in row]
    assert "adm_unban:42" in buttons and "adm_home" in buttons
    main.admin_callback(call(100, "adm_unban:42"))
    assert 42 not in main._banned
    main.admin_callback(call(100, "adm_ban:abc"))              # мусор в данных не роняет бота
    main.admin_callback(call(100, "adm_stats"))
    assert "Статистика" in fake.edits[-1][0]


def test_admin_top_lists_people_without_owner(fake, monkeypatch):
    monkeypatch.setattr(main, "ADMIN_ID", 100)
    monkeypatch.setattr(main, "_stats_users", main.Counter({100: 50, 7: 3, 8: 2}))
    text, markup = main.admin_screen("top")
    buttons = [b.callback_data for row in markup.keyboard for b in row]
    assert "adm_ban:7" in buttons and "adm_ban:8" in buttons and "adm_ban:100" not in buttons


# --- GIF ---
def test_gif_button_mode_and_callback():
    _, markup = main.build_menu(None)
    assert "dl_gif" in [b.callback_data for row in markup.keyboard for b in row]
    info = {"title": "T", "duration": 60, "portrait": False, "qualities": [(720, 1e7)]}
    _, markup = main.build_menu(info)
    assert "dl_gif" in [b.callback_data for row in markup.keyboard for b in row]
    assert main.cache_mode("dl_gif", None) == "gif"
    assert main.cache_mode("dl_gif", 480, (0, 10)) == "gif"
    assert main._is_download_callback(types.SimpleNamespace(data="dl_gif"))


def test_make_gif_command(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, timeout):
        seen["cmd"] = cmd
        (tmp_path / "gif.mp4").write_bytes(b"x")
        return types.SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(main, "run_cmd", fake_run)
    out = main.make_gif(str(tmp_path / "v.mp4"), str(tmp_path))
    cmd = seen["cmd"]
    assert out.endswith("gif.mp4") and "-an" in cmd and cmd[cmd.index("-t") + 1] == str(main.GIF_SECONDS)


def test_make_gif_failure_is_user_error(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "run_cmd", lambda cmd, t: types.SimpleNamespace(returncode=1, stderr="bad", stdout=""))
    with pytest.raises(main.UserError) as e:
        main.make_gif(str(tmp_path / "v.mp4"), str(tmp_path))
    assert e.value.key == "fail_gif"


def test_generic_gif_downloads_only_first_seconds_and_caches(fake, monkeypatch, tmp_path):
    seen = {}

    def fake_download(workdir, url, deadline, height=None, dim="height", on_progress=None, section=None):
        seen["section"], seen["height"] = section, height
        return str(tmp_path / "v.mp4")

    monkeypatch.setattr(main, "is_public_url", lambda u: True)
    monkeypatch.setattr(main, "download_video", fake_download)
    monkeypatch.setattr(main, "set_status", lambda *a: None)
    monkeypatch.setattr(main, "make_gif", lambda p, w: str(tmp_path / "gif.mp4"))
    (tmp_path / "gif.mp4").write_bytes(b"x")
    main.deliver_generic(1, None, "https://example.com/g", "dl_gif", str(tmp_path))
    assert seen["section"] == (0, main.GIF_SECONDS) and seen["height"] == 480
    assert fake.animations == [1]
    assert main.cache_get("https://example.com/g", "gif") == [("animation", "ANIM", None)]


def test_tiktok_gif_from_photos_is_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "get_tiktok_data", lambda url: {"type": "images", "images": ["x"], "video": None})
    monkeypatch.setattr(main, "set_status", lambda *a: None)
    with pytest.raises(main.UserError) as e:
        main.deliver_tiktok(1, None, "https://www.tiktok.com/@u/photo/1", "dl_gif", str(tmp_path))
    assert e.value.key == "err_gif_photos" and not e.value.notify


def test_cached_animation_is_resent(fake):
    assert main.resend_cached(5, [("animation", "ANIM", None)]) is True
    assert fake.animations == [5]


def test_new_messages_in_both_languages():
    keys = ("btn_gif", "st_making_gif", "err_gif_photos", "fail_gif", "history_title", "history_empty",
            "history_foot", "history_cleared", "history_private", "cmd_history", "cmd_clear_history",
            "kind_video", "kind_audio", "kind_m4a", "kind_gif")
    for lang in ("ru", "en"):
        for k in keys:
            assert MESSAGES[lang][k]
    assert set(MESSAGES["ru"]) == set(MESSAGES["en"])
