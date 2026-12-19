import glob
import html
import ipaddress
import json
import logging
import math
import os
import queue
import re
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import threading
import traceback
from collections import Counter, OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import requests
import telebot
import audiometa
import snake_api
import storage
from alerts import FailureMonitor
from messages import MESSAGES
from snake_page import SNAKE_HTML
from telebot.apihelper import ApiTelegramException
from telebot.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputMediaPhoto,
    InputTextMessageContent,
    WebAppInfo,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("media-saver-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("Переменная окружения BOT_TOKEN не задана")

bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=6)
store = storage.Store(os.getenv("DATABASE_URL") or None)   # постоянная база (Neon); без неё всё в памяти
monitor = FailureMonitor(                                   # тревога владельцу, если бот массово ошибается
    min_jobs=int(os.getenv("ALERT_MIN_JOBS", "6")),
    ratio=float(os.getenv("ALERT_RATIO", "0.5")),
    cooldown=int(os.getenv("ALERT_COOLDOWN", "10800")),
)

LINKNI_URL = "https://telegram.me/linknibot/app?startapp=x_2z50t"

# --- Лимиты и таймауты ---
MAX_UPLOAD_BYTES = 49 * 1024 * 1024      # Bot API не принимает файлы больше ~50 МБ
TARGET_BYTES = 44 * 1024 * 1024          # к этому размеру подгоняем при сжатии
MAX_SOURCE_BYTES = 500 * 1024 * 1024     # больше исходник не скачиваем
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_ALBUM_PHOTOS = 20
YTDLP_TIMEOUT = 900
FFMPEG_TIMEOUT = 900
SPLIT_TIMEOUT = 300
# Значения можно менять в Render -> Environment, не трогая код
MAX_DURATION = int(os.getenv("MAX_DURATION", "1800"))                  # дольше 30 минут не скачиваем
COMPRESS_MAX_SECONDS = int(os.getenv("COMPRESS_MAX_SECONDS", "240"))   # TikTok: сжимаем только ролики до 4 минут
TARGET_HEIGHT = int(os.getenv("TARGET_HEIGHT", "720"))                 # желаемое качество
MIN_HEIGHT = int(os.getenv("MIN_HEIGHT", "360"))                       # ниже этого качества не опускаемся
SPLIT_MAX_MB = int(os.getenv("SPLIT_MAX_MB", "400"))                   # больше этого размера не скачиваем
FIT_MAX_FILESIZE = "42M"                                               # размер, который отправляем одним файлом
SPLIT_MAX_FILESIZE = f"{SPLIT_MAX_MB}M"
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)                        # Telegram ID владельца: ему приходят ошибки и /stats
QUALITY_TIERS = (1080, 720, 480, 360)                                  # какие качества вообще предлагаем
PROGRESS_MIN_INTERVAL = 3.0                                            # как часто обновляем проценты загрузки, сек
PROBE_TIMEOUT = 60
PROBE_COOLDOWN = float(os.getenv("PROBE_COOLDOWN", "2"))               # не чаще одной проверки ссылки в N секунд от человека
MAX_PENDING_PROBES = int(os.getenv("MAX_PENDING_PROBES", "10"))        # сколько проверок ссылок ждёт одновременно
KEEPALIVE_URL = os.getenv("KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL")  # адрес для самопинга (Render задаёт сам)
KEEPALIVE_INTERVAL = int(os.getenv("KEEPALIVE_INTERVAL", "600"))       # раз в 10 минут, Render усыпляет через 15
MAX_LINKS = int(os.getenv("MAX_LINKS", "3"))                           # сколько ссылок берём из одного сообщения
TRIM_MAX_SECONDS = int(os.getenv("TRIM_MAX_SECONDS", "300"))           # самый длинный фрагмент, который можно вырезать
TRIM_SOURCE_MAX = 4 * 3600                                             # из роликов до 4 часов можно вырезать фрагмент
TRIM_WAIT_SECONDS = 600                                                # сколько ждём, пока человек напишет диапазон
HTTP_TIMEOUT = (5, 30)
GIF_SECONDS = int(os.getenv("GIF_SECONDS", "10"))                      # сколько секунд видео берём в GIF
GIF_WIDTH = 480                                                        # ширина GIF в пикселях (не больше)
# Необязательный прокси (резидентный) только для запросов к TikTok: http://user:pass@host:port
TIKTOK_PROXY = os.environ.get("TIKTOK_PROXY", "").strip()


def tt_request(method, url, **kwargs):
    """requests.<method> для запросов к TikTok: через TIKTOK_PROXY, если он задан."""
    if TIKTOK_PROXY:
        kwargs.setdefault("proxies", {"http": TIKTOK_PROXY, "https": TIKTOK_PROXY})
    return getattr(requests, method)(url, **kwargs)


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

DOWNLOAD_ROOT = os.path.join(tempfile.gettempdir(), "media-saver-bot")
COOKIE_CANDIDATES = [
    os.getenv("COOKIES_FILE"),
    "/etc/secrets/cookies.txt",   # Secret File на Render
    "cookies.txt",
]

# Скачивания выполняют HEAVY_SLOTS отдельных рабочих потоков, остальные ждут в очереди.
# Приём сообщений от этого не зависит: меню и команды отвечают сразу.
HEAVY_SLOTS = int(os.getenv("HEAVY_SLOTS", "2"))
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "15"))                  # сколько задач может ждать в очереди
MAX_USER_JOBS = int(os.getenv("MAX_USER_JOBS", "2"))           # сколько задач одновременно у одного человека
job_queue = queue.Queue()
_queue_lock = threading.Lock()
_running_jobs = 0
_user_jobs = Counter()
heavy_1080 = threading.BoundedSemaphore(1)                     # 1080p тяжёлый: не больше одного за раз
_active_jobs = {}                                              # задачи в очереди и в работе (для сообщения при перезапуске)
_job_counter = 0
_last_probe = {}                                               # user_id -> время последней проверки ссылки
_pending_probes = 0
_probe_lock = threading.Lock()
_shutdown = threading.Event()
_shutdown_done = threading.Event()
_banned = {int(x) for x in re.findall(r"\d+", os.getenv("BANNED_IDS", ""))}   # заблокированные ID (плюс команда /ban)
_trim_wait = {}                                                # (chat_id, user_id) -> ссылка, для которой ждём диапазон
_trim_lock = threading.Lock()


class UserError(Exception):
    """Ошибка, текст которой безопасно показать пользователю. Хранит ключ сообщения и параметры:
    текст подбирается под язык человека в момент показа. Ключи на fail_ означают «стоит сообщить владельцу»."""

    def __init__(self, key, **params):
        super().__init__(key)
        self.key = key
        self.params = params

    def text(self, lang=None):
        return t(self.key, lang, **self.params)

    @property
    def notify(self):
        return self.key.startswith("fail_")


# --- Языки: русский (по умолчанию) и английский; сами тексты лежат в messages.py ---
RU_LANGS = ("ru", "uk", "be", "kk")
_ctx = threading.local()   # язык текущего потока (обработчик или задача); у каждого человека свой


def lang_of(user):
    """Язык интерфейса по настройкам Telegram у человека: русский для ru/uk/be/kk и если неизвестно, иначе английский."""
    code = (getattr(user, "language_code", None) or "ru").lower()
    return "ru" if code.split("-")[0] in RU_LANGS else "en"


def set_lang(user):
    _ctx.lang = lang_of(user)
    return _ctx.lang


def cur_lang():
    return getattr(_ctx, "lang", "ru")


def t(key, lang=None, **kw):
    text = MESSAGES.get(lang or cur_lang(), MESSAGES["ru"]).get(key) or MESSAGES["ru"][key]
    return text.format(**kw) if kw else text


# --- Хранилище ссылок: ключ = (chat_id, id сообщения с кнопками) ---
_urls = OrderedDict()
_urls_lock = threading.Lock()
_URLS_MAX = 1000

_in_progress = set()
_in_progress_lock = threading.Lock()


def remember_url(chat_id, message_id, url, portrait=False, duration=None):
    with _urls_lock:
        _urls[(chat_id, message_id)] = {"url": url, "portrait": portrait, "duration": duration}
        while len(_urls) > _URLS_MAX:
            _urls.popitem(last=False)


def get_link(chat_id, message_id):
    with _urls_lock:
        return _urls.get((chat_id, message_id))


# --- Кэш уже отправленных файлов: повторная ссылка уходит мгновенно по file_id Telegram ---
_cache = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_MAX = 500


def cache_mode(kind, height, section=None):
    if kind == "dl_audio":
        return "audio"
    if kind == "dl_m4a":
        return "m4a"
    if kind == "dl_gif":
        return "gif"
    return f"v{height}_{section[0]}-{section[1]}" if section else f"v{height}"


def cache_get(url, mode):
    with _cache_lock:
        items = _cache.get((url, mode))
        if items:
            _cache.move_to_end((url, mode))
            return items
    items = store.cache_load(url, mode) if store.enabled else None   # после перезапуска берём из базы
    if items:
        with _cache_lock:
            _cache[(url, mode)] = items
    return items


def cache_put(url, mode, items):
    with _cache_lock:
        _cache[(url, mode)] = items
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    store.bg(store.cache_save, url, mode, items, time.time())


def cache_drop(url, mode):
    with _cache_lock:
        _cache.pop((url, mode), None)
    store.bg(store.cache_delete, url, mode)


# --- Личная история загрузок: видна только самому человеку (в личном чате), владельцу тоже не видна ---
HISTORY_KEEP = storage.HISTORY_KEEP
_history = OrderedDict()   # user_id -> [(url, kind, ts)], новые первыми; запасной вариант, если базы нет
_history_lock = threading.Lock()
_HISTORY_USERS_MAX = 5000
KIND_LABELS = {"dl_video": "kind_video", "dl_audio": "kind_audio", "dl_m4a": "kind_m4a", "dl_gif": "kind_gif"}


def history_add(user_id, url, kind):
    if not user_id or kind not in KIND_LABELS:
        return
    now = time.time()
    with _history_lock:
        items = [i for i in _history.pop(user_id, []) if not (i[0] == url and i[1] == kind)]
        items.insert(0, (url, kind, now))
        _history[user_id] = items[:HISTORY_KEEP]
        while len(_history) > _HISTORY_USERS_MAX:
            _history.popitem(last=False)
    store.bg(store.history_add, user_id, url, kind, now)


def history_list(user_id):
    rows = store.history_list(user_id) if store.enabled else []
    if rows:
        return rows
    with _history_lock:
        return list(_history.get(user_id, []))


def history_clear(user_id):
    with _history_lock:
        _history.pop(user_id, None)
    if store.enabled:
        store.history_clear(user_id)


def history_text(user_id):
    rows = history_list(user_id)
    if not rows:
        return t("history_empty")
    lines = [t("history_title"), ""]
    for i, (url, kind, ts) in enumerate(rows, 1):
        label = t(KIND_LABELS.get(kind, "kind_video"))
        lines.append(f"{i}. {label} · {time.strftime('%d.%m', time.gmtime(ts))}\n{html.escape(url[:200])}")
    lines += ["", t("history_foot")]
    return "\n".join(lines)


# --- Простая статистика (живёт до перезапуска сервиса) ---
_stats = Counter()
_stats_hosts = Counter()
_stats_users = Counter()
_stats_lock = threading.Lock()
STARTED_AT = time.time()


def stat_inc(name, url=None):
    with _stats_lock:
        _stats[name] += 1
        if url:
            host = (urlparse(url).hostname or "?").lower()
            if host.startswith("www."):
                host = host[4:]
            _stats_hosts[host] += 1


def stat_user(user_id):
    store.bg(store.stat_add, user_id)
    with _stats_lock:
        _stats_users[user_id] += 1
        if len(_stats_users) > 2000:   # не даём словарю расти бесконечно
            for uid, _ in _stats_users.most_common()[1000:]:
                del _stats_users[uid]


def is_banned(user):
    return bool(user) and getattr(user, "id", None) in _banned


def notify_admin(text):
    if not ADMIN_ID:
        return
    try:
        bot.send_message(ADMIN_ID, text[:3500], disable_web_page_preview=True)
    except Exception as e:
        log.debug("Не удалось написать админу: %s", e)


# Одновременно проверяем (yt-dlp -J) не больше 3 ссылок
probe_slots = threading.BoundedSemaphore(3)


# --- Мини-сервер для Render / UptimeRobot ---
class SimpleHandler(BaseHTTPRequestHandler):
    def _respond(self, with_body):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        if with_body:
            self.wfile.write(b"Bot is running!")

    def _json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path.split("?")[0] != "/snake/score":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > snake_api.MAX_BODY:
            self._json(413, {"error": "bad size"})
            return
        status, data = snake_api.submit_score(store, BOT_TOKEN, self.rfile.read(length))
        self._json(status, data)

    def do_GET(self):
        if self.path.split("?")[0] == "/snake/top":
            self._json(200, {"top": snake_api.top_list(store)})
            return
        if self.path.split("?")[0] == "/snake":
            body = SNAKE_HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/health":
            with _queue_lock:
                data = {"status": "ok", "running": _running_jobs, "queued": job_queue.qsize(),
                        "uptime_sec": int(time.time() - STARTED_AT)}
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self._respond(True)

    def do_HEAD(self):
        self._respond(False)

    def log_message(self, *args):
        pass


SNAKE_URL = (KEEPALIVE_URL.rstrip("/") + "/snake") if (KEEPALIVE_URL or "").startswith("https://") else None
_no_game = set()   # статусы, под которыми кнопку игры уже убрали (итог загрузки, ошибка)


def game_markup(chat):
    """Кнопка мини-игры под статусом загрузки. Кнопки Mini App работают только в личных чатах."""
    if not SNAKE_URL or getattr(chat, "type", None) != "private":
        return None
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(t("btn_snake"), web_app=WebAppInfo(SNAKE_URL)))
    return markup


def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    server = ThreadingHTTPServer(("0.0.0.0", port), SimpleHandler)
    server.serve_forever()


# --- Вспомогательные функции ---
def extract_url(text):
    match = re.search(r"https?://[^\s]+", text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?)»\"'")


def extract_urls(text, limit=None):
    """Все ссылки из сообщения по порядку, без повторов."""
    found = []
    for raw in re.findall(r"https?://[^\s]+", text or ""):
        url = raw.rstrip(".,;:!?)»\"'")
        if url and url not in found:
            found.append(url)
    return found[:limit] if limit else found


def is_tiktok(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def is_public_url(url):
    """Не даём заставить сервер ходить по внутренним адресам."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        for info in socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
            if not ip.is_global:
                return False
        return True
    except Exception:
        return False


def run_cmd(cmd, timeout):
    try:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        log.error("Таймаут команды: %s", cmd[0])
        raise UserError("err_timeout")
    except FileNotFoundError:
        log.error("Не найдена программа: %s", cmd[0])
        raise UserError("err_no_program")


def run_cmd_stream(cmd, timeout, on_line):
    """Как run_cmd, но построчно отдаёт вывод (для процентов загрузки). stderr сливается в stdout."""
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
        )
    except FileNotFoundError:
        log.error("Не найдена программа: %s", cmd[0])
        raise UserError("err_no_program")

    timed_out = threading.Event()

    def _kill():
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    lines = []
    try:
        for line in proc.stdout:
            lines.append(line)
            try:
                on_line(line)
            except Exception:
                pass
        proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
    if timed_out.is_set():
        log.error("Таймаут команды: %s", cmd[0])
        raise UserError("err_timeout")
    return subprocess.CompletedProcess(cmd, proc.returncode, "".join(lines), "")


def make_progress(status):
    state = {"t": 0.0, "p": -1}

    def on_line(line):
        m = re.search(r"\[\[PROGRESS\]\]\s*([\d.]+)%", line)
        if not m:
            return
        pct = int(float(m.group(1)))
        now = time.monotonic()
        if pct == state["p"] or now - state["t"] < PROGRESS_MIN_INTERVAL:
            return
        state["t"], state["p"] = now, pct
        set_status(status, t("st_progress", pct=pct))

    return on_line


PROGRESS_FLAGS = ["--progress", "--newline", "--progress-template", "download:[[PROGRESS]] %(progress._percent_str)s"]


def explain_ytdlp_error(stderr):
    """Возвращает UserError (его нужно raise) с понятной причиной."""
    text = (stderr or "").lower()
    if "does not pass filter" in text:
        return UserError("err_too_long_video", minutes=MAX_DURATION // 60)
    if "sign in to confirm" in text or "not a bot" in text:
        return UserError("err_youtube")
    if "unsupported url" in text:
        return UserError("err_unsupported")
    if "private" in text or "login required" in text or "members-only" in text:
        return UserError("err_private")
    if "unavailable" in text or "not available" in text or "removed" in text:
        return UserError("err_unavailable")
    if "larger than max-filesize" in text:
        return UserError("err_dl_big")
    return UserError("fail_dl")


def prepare_cookies(workdir):
    """Копия cookies во временной папке: yt-dlp пытается перезаписать файл, а секреты Render только для чтения."""
    for candidate in COOKIE_CANDIDATES:
        if candidate and os.path.isfile(candidate):
            target = os.path.join(workdir, "cookies.txt")
            shutil.copyfile(candidate, target)
            return target
    return None


def ytdlp_base_cmd(workdir, max_duration=None):
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-warnings",
        "--restrict-filenames",
        "--socket-timeout", "30",
        "--retries", "3",
        # "?" после оператора: если длительность неизвестна, ролик не отклоняем
        "--match-filter", f"duration<=?{max_duration or MAX_DURATION}",
        "-o", os.path.join(workdir, "%(id)s.%(ext)s"),
    ]
    cookies = prepare_cookies(workdir)
    if cookies:
        cmd += ["--cookies", cookies]
    return cmd


def pick_output(workdir, extensions=None):
    skip = (".part", ".ytdl", ".temp", ".txt", ".json")
    best = None
    for name in os.listdir(workdir):
        if name.endswith(skip):
            continue
        if extensions and not name.endswith(extensions):
            continue
        path = os.path.join(workdir, name)
        if best is None or os.path.getsize(path) > os.path.getsize(best):
            best = path
    return best


def probe_duration(path):
    proc = run_cmd(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        60,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return None


def ensure_fits(path, workdir, on_compress=None):
    """Если файл больше лимита Telegram, пережимаем его под нужный размер."""
    if os.path.getsize(path) <= MAX_UPLOAD_BYTES:
        return path

    duration = probe_duration(path)
    if not duration or duration <= 0:
        raise UserError("err_cant_compress")
    if duration > COMPRESS_MAX_SECONDS:
        raise UserError("err_compress_long")

    audio_bps = 96_000
    video_bps = int(TARGET_BYTES * 8 / duration) - audio_bps
    if video_bps < 350_000:
        raise UserError("err_too_long_50")

    height = 720 if video_bps >= 1_200_000 else 480 if video_bps >= 700_000 else 360
    if on_compress:
        on_compress()

    out = os.path.join(workdir, "compressed.mp4")
    proc = run_cmd(
        [
            "ffmpeg", "-y", "-i", path,
            "-vf", f"scale=-2:'min({height},ih)'",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-b:v", str(video_bps),
            "-maxrate", str(int(video_bps * 1.2)),
            "-bufsize", str(video_bps * 2),
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            out,
        ],
        FFMPEG_TIMEOUT,
    )
    if proc.returncode != 0 or not os.path.exists(out):
        log.error("ffmpeg завершился с ошибкой: %s", (proc.stderr or "")[-1500:])
        raise UserError("fail_compress")
    if os.path.getsize(out) > MAX_UPLOAD_BYTES:
        raise UserError("err_still_big")

    os.remove(path)
    return out


def download_file(url, dest, limit):
    """Скачивание по прямой ссылке с ограничением размера."""
    try:
        with requests.get(url, stream=True, timeout=HTTP_TIMEOUT,
                          headers={"User-Agent": USER_AGENT}) as resp:
            resp.raise_for_status()
            total = 0
            with open(dest, "wb") as f:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    total += len(chunk)
                    if total > limit:
                        raise UserError("err_file_big")
                    f.write(chunk)
        return dest
    except requests.RequestException as e:
        log.warning("Не удалось скачать %s: %s", url, e)
        raise UserError("fail_file")


def fetch_bytes(url, limit):
    try:
        with requests.get(url, stream=True, timeout=HTTP_TIMEOUT,
                          headers={"User-Agent": USER_AGENT, "Referer": "https://www.tiktok.com/"}) as resp:
            resp.raise_for_status()
            data = b""
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                data += chunk
                if len(data) > limit:
                    return None
            return data
    except requests.RequestException as e:
        log.warning("Не удалось скачать картинку: %s", e)
        return None


# --- TikTok через tikwm.com ---
def _abs_tikwm(link):
    if link and link.startswith("/"):
        return "https://www.tikwm.com" + link
    return link


def get_tiktok_data(url):
    headers = {"User-Agent": USER_AGENT}
    candidates = [url]
    try:
        resolved = tt_request("head", url, allow_redirects=True, timeout=HTTP_TIMEOUT, headers=headers).url
        if resolved and resolved != url:
            candidates.insert(0, resolved)
    except requests.RequestException:
        pass

    for candidate in candidates:
        try:
            resp = tt_request(
                "post", "https://www.tikwm.com/api/",
                data={"url": candidate, "hd": 1},
                headers=headers,
                timeout=HTTP_TIMEOUT,
            )
        except requests.RequestException as e:
            log.warning("tikwm: ошибка запроса: %s", e)
            continue

        try:
            payload = resp.json()
        except ValueError:
            snippet = (resp.text or "")[:200].replace("\n", " ")
            log.warning("tikwm: ответ не JSON (HTTP %s): %s", resp.status_code, snippet)
            continue

        if payload.get("code") == 0 and payload.get("data"):
            data = payload["data"]
            images = [_abs_tikwm(i) for i in (data.get("images") or [])]
            music_info = data.get("music_info") or {}
            audio = data.get("music") or music_info.get("play")
            result = {
                "type": "images" if images else "video",
                "images": images,
                "video": _abs_tikwm(data.get("hdplay") or data.get("play")),
                "audio": _abs_tikwm(audio),
            }
            if music_info.get("title"):
                result["audio_title"] = music_info["title"]
            if music_info.get("author"):
                result["audio_author"] = music_info["author"]
            return result
        log.warning("tikwm вернул: %s", str(payload)[:300])
    # tikwm часто отвечает 403 серверам хостингов: фото-карусели пробуем достать прямо со страницы TikTok,
    # а если TikTok отдал страницу без данных (защита от ботов) - через мобильный API
    data = get_tiktok_photos(candidates[0])
    if data:
        return data
    if "/photo/" in candidates[0]:
        data = get_tiktok_mobile(candidates[0])
        if data:
            return data
        # yt-dlp такие ссылки не умеет вообще: говорим честно, а не «ссылка не поддерживается»
        raise UserError("err_tiktok_photo")
    return None


def tiktok_scope(page):
    """Блок данных страницы TikTok (__DEFAULT_SCOPE__) или None."""
    m = re.search(r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', page or "", re.S)
    if not m:
        return None
    try:
        scope = json.loads(m.group(1))["__DEFAULT_SCOPE__"]
    except (ValueError, KeyError, TypeError):
        return None
    return scope if isinstance(scope, dict) else None


def find_item_struct(scope):
    """Ищет описание поста: сначала в привычном месте, потом в любом разделе страницы (TikTok иногда меняет названия)."""
    for key, val in (scope or {}).items():
        if not isinstance(val, dict):
            continue
        item = (val.get("itemInfo") or {}).get("itemStruct") if isinstance(val.get("itemInfo"), dict) else None
        if isinstance(item, dict) and item:
            return item
    return None


def describe_tiktok_page(page, resp):
    """Короткая сводка о том, что пришло со страницы TikTok, для лога (без самих данных пользователя)."""
    page = page or ""
    scope = tiktok_scope(page)
    parts = [f"HTTP {resp.status_code}", f"размер {len(page)}", f"итоговый адрес {urlparse(resp.url).path[:60]}"]
    parts.append("блок данных есть" if scope is not None else "блока данных нет")
    if scope is not None:
        parts.append("разделы: " + ", ".join(sorted(scope)[:8]))
        for key, val in scope.items():
            if isinstance(val, dict) and "statusCode" in val:
                parts.append(f"{key}.statusCode={val.get('statusCode')}")
    low = page.lower()
    for word in ("captcha", "verify", "access denied", "robot"):
        if word in low:
            parts.append(f"в тексте есть «{word}»")
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if title:
        parts.append("title: " + re.sub(r"\s+", " ", title.group(1)).strip()[:80])
    return "; ".join(parts)


def parse_tiktok_page(page):
    """Достаёт фото-карусель из HTML страницы TikTok. Возвращает словарь как у tikwm или None,
    если на странице нет фото (обычное видео оставляем yt-dlp)."""
    scope = tiktok_scope(page)
    item = find_item_struct(scope)
    if not item:
        return None
    images = []
    for img in ((item.get("imagePost") or {}).get("images") or []):
        urls = [u for u in ((img.get("imageURL") or {}).get("urlList") or []) if u]
        if urls:
            # jpeg-вариант надёжнее для Telegram, чем webp/heic
            images.append(next((u for u in urls if ".jpeg" in u or ".jpg" in u), urls[0]))
    if not images:
        return None
    music = item.get("music") or {}
    result = {
        "type": "images",
        "images": images,
        "video": None,
        "audio": music.get("playUrl") or None,
    }
    if music.get("title"):
        result["audio_title"] = music["title"]
    if music.get("authorName"):
        result["audio_author"] = music["authorName"]
    return result


def get_tiktok_photos(url):
    try:
        resp = tt_request(
            "get", url, timeout=HTTP_TIMEOUT, allow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        )
    except requests.RequestException as e:
        log.warning("TikTok: страница не открылась: %s", e)
        return None
    data = parse_tiktok_page(resp.text)
    if not data:
        log.info("TikTok: на странице нет фото-карусели (%s)", describe_tiktok_page(resp.text, resp))
    return data


TIKTOK_APP_HOSTS = (
    "api22-normal-c-useast2a.tiktokv.com",
    "api16-normal-c-useast1a.tiktokv.com",
    "api31-normal-useast2a.tiktokv.com",
)
TIKTOK_APP_UA = ("com.ss.android.ugc.trill/260103 (Linux; U; Android 13; en_US; Pixel 7; "
                 "Build/TD1A.220804.031;tt-ok/3.12.13.4-tiktok)")


def parse_tiktok_aweme(item):
    """Пост из мобильного API TikTok (aweme) -> словарь как у tikwm, или None, если в нём нет фото."""
    if not isinstance(item, dict):
        return None
    images = []
    for img in ((item.get("image_post_info") or {}).get("images") or []):
        urls = [u for u in (((img or {}).get("display_image") or {}).get("url_list") or []) if u]
        if urls:
            images.append(next((u for u in urls if ".jpeg" in u or ".jpg" in u), urls[0]))
    if not images:
        return None
    music = item.get("music") or {}
    audio_urls = (music.get("play_url") or {}).get("url_list") or []
    result = {"type": "images", "images": images, "video": None, "audio": audio_urls[0] if audio_urls else None}
    if music.get("title"):
        result["audio_title"] = music["title"]
    if music.get("author"):
        result["audio_author"] = music["author"]
    return result


def get_tiktok_mobile(url):
    """Запасной способ для фото-каруселей: неофициальный мобильный API TikTok. Может не сработать
    (TikTok его регулярно закрывает), поэтому любые сбои тихо дают None, а причина пишется в лог."""
    m = re.search(r"/(?:photo|video)/(\d+)", urlparse(url).path)
    if not m:
        return None
    aweme_id = m.group(1)
    now = int(time.time())
    params = {
        "aweme_id": aweme_id, "version_name": "26.1.3", "version_code": "260103", "build_number": "26.1.3",
        "manifest_version_code": "260103", "update_version_code": "260103",
        "openudid": os.urandom(8).hex(), "uuid": "".join(str(b % 10) for b in os.urandom(16)),
        "_rticket": now * 1000, "ts": now, "device_brand": "Google", "device_type": "Pixel 7",
        "device_platform": "android", "resolution": "1080*2400", "dpi": 420, "os_version": "13", "os_api": "33",
        "carrier_region": "US", "sys_region": "US", "region": "US", "app_name": "trill", "app_language": "en",
        "language": "en", "timezone_name": "America/New_York", "timezone_offset": "-18000",
        "channel": "googleplay", "ac": "wifi", "mcc_mnc": "310260", "is_my_cn": 0, "aid": "1180", "ssmix": "a",
    }
    for host in TIKTOK_APP_HOSTS:
        try:
            resp = tt_request("get", f"https://{host}/aweme/v1/feed/", params=params, timeout=HTTP_TIMEOUT,
                              headers={"User-Agent": TIKTOK_APP_UA, "Accept": "application/json"})
            payload = resp.json()
        except (requests.RequestException, ValueError) as e:
            log.info("TikTok (мобильный API, %s): %s", host, e)
            continue
        items = payload.get("aweme_list") if isinstance(payload, dict) else None
        item = next((i for i in (items or []) if isinstance(i, dict) and str(i.get("aweme_id")) == aweme_id), None)
        data = parse_tiktok_aweme(item)
        if data:
            log.info("TikTok: фото получены через мобильный API (%s)", host)
            return data
        log.info("TikTok (мобильный API, %s): HTTP %s, постов %s, фото в посте нет",
                 host, resp.status_code, len(items or []))
    return None


# --- Отправка статусов ---
def set_status(status, text):
    try:
        key = (status.chat.id, status.message_id)
        markup = None if key in _no_game else game_markup(status.chat)
        bot.edit_message_text(text, chat_id=status.chat.id, message_id=status.message_id, reply_markup=markup)
    except Exception as e:
        log.debug("Не удалось обновить статус: %s", e)


def finish_status(status, text):
    """Итоговый статус (ошибка, перезапуск): кнопку игры убираем."""
    try:
        _no_game.add((status.chat.id, status.message_id))
    except Exception:
        pass
    set_status(status, text)
    if len(_no_game) > 2000:
        _no_game.clear()


def delete_status(status):
    try:
        bot.delete_message(status.chat.id, status.message_id)
    except Exception as e:
        log.debug("Не удалось удалить статус: %s", e)


def with_flood_retry(func, attempts=4):
    """Telegram отвечает 429, если отправлять слишком часто (например, много частей подряд).
    В таком случае ждём, сколько он просит, и пробуем снова. Другие ошибки не повторяем,
    чтобы не отправить один и тот же файл дважды."""
    for attempt in range(attempts):
        try:
            return func()
        except ApiTelegramException as e:
            if e.error_code != 429 or attempt == attempts - 1:
                raise
            try:
                wait = int(((e.result_json or {}).get("parameters") or {}).get("retry_after", 5))
            except (TypeError, ValueError):
                wait = 5
            log.warning("Telegram просит подождать %s сек (429)", wait)
            time.sleep(min(wait + 1, 60))


def send_video_file(chat_id, path, caption=None):
    """Отправляет видео и возвращает file_id (для кэша) или None."""
    def _send():
        with open(path, "rb") as f:
            return bot.send_video(chat_id, f, caption=caption, supports_streaming=True, timeout=300)
    msg = with_flood_retry(_send)
    return getattr(getattr(msg, "video", None), "file_id", None)


def send_audio_file(chat_id, path, title=None, performer=None, duration=None, thumb_path=None):
    """Отправляет аудио (с названием, исполнителем и обложкой, если они известны) и возвращает file_id."""
    def _send():
        kwargs = {k: v for k, v in (("title", title), ("performer", performer), ("duration", duration)) if v}
        thumb = open(thumb_path, "rb") if thumb_path else None
        try:
            if thumb:
                kwargs["thumbnail"] = thumb
            with open(path, "rb") as f:
                return bot.send_audio(chat_id, f, timeout=300, **kwargs)
        finally:
            if thumb:
                thumb.close()
    msg = with_flood_retry(_send)
    return getattr(getattr(msg, "audio", None), "file_id", None)


def make_audio_thumb(workdir):
    """Квадратная обложка 320x320 до 200 КБ для Telegram из картинки, которую скачал yt-dlp. None, если не вышло."""
    cover = audiometa.find_cover(workdir)
    if not cover:
        return None
    out = os.path.join(workdir, "thumb_tg.jpg")
    for quality in ("5", "12", "25"):
        try:
            proc = run_cmd(
                ["ffmpeg", "-y", "-i", cover, "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=320:320",
                 "-frames:v", "1", "-q:v", quality, out], 30)
        except UserError:
            return None
        if proc.returncode != 0 or not os.path.exists(out):
            return None
        if os.path.getsize(out) <= 200 * 1024:
            return out
    return None


def send_animation_file(chat_id, path):
    """Отправляет GIF (в Telegram это беззвучное mp4) и возвращает file_id."""
    def _send():
        with open(path, "rb") as f:
            return bot.send_animation(chat_id, f, timeout=300)
    msg = with_flood_retry(_send)
    anim = getattr(msg, "animation", None) or getattr(msg, "document", None)
    return getattr(anim, "file_id", None)


def make_gif(path, workdir):
    """Первые GIF_SECONDS секунд видео -> маленькое беззвучное mp4, которое Telegram показывает как GIF."""
    out = os.path.join(workdir, "gif.mp4")
    proc = run_cmd(
        ["ffmpeg", "-y", "-i", path, "-t", str(GIF_SECONDS), "-an",
         "-vf", f"scale='trunc(min({GIF_WIDTH},iw)/2)*2':-2,fps=15",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "27", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", out],
        FFMPEG_TIMEOUT,
    )
    if proc.returncode != 0 or not os.path.exists(out):
        log.error("ffmpeg (GIF) завершился с ошибкой: %s", (proc.stderr or "")[-1500:])
        raise UserError("fail_gif")
    if os.path.getsize(out) > MAX_UPLOAD_BYTES:
        raise UserError("err_still_big")
    return out


def resend_cached(chat_id, items):
    """Отправляет уже загруженные ранее файлы по file_id. False, если не получилось."""
    try:
        for kind, file_id, caption in items:
            if kind == "audio":
                with_flood_retry(lambda: bot.send_audio(chat_id, file_id))
            elif kind == "animation":
                with_flood_retry(lambda: bot.send_animation(chat_id, file_id))
            else:
                with_flood_retry(lambda: bot.send_video(chat_id, file_id, caption=caption, supports_streaming=True))
            if len(items) > 1:
                time.sleep(1)
        return True
    except Exception as e:
        log.warning("Не удалось отправить из кэша: %s", e)
        return False


# --- Сценарии скачивания ---
def deliver_tiktok(chat_id, status, url, kind, workdir, height=None):
    data = get_tiktok_data(url)
    if not data:
        # tikwm.com недоступен (часто блокирует серверы хостингов) - пробуем yt-dlp
        log.info("tikwm не дал данных, пробую yt-dlp для %s", url)
        deliver_generic(chat_id, status, url, kind, workdir, height)
        return

    set_status(status, t("st_loading"))

    if kind == "dl_gif":
        if data["type"] == "images" or not data["video"]:
            raise UserError("err_gif_photos")
        path = download_file(data["video"], os.path.join(workdir, "video.mp4"), MAX_SOURCE_BYTES)
        set_status(status, t("st_making_gif"))
        send_animation_file(chat_id, make_gif(path, workdir))
        return

    if kind in ("dl_audio", "dl_m4a"):
        if not data["audio"]:
            raise UserError("fail_audio_extract")
        path = download_file(data["audio"], os.path.join(workdir, "audio.mp3"), MAX_UPLOAD_BYTES)
        set_status(status, t("st_sending_audio"))
        send_audio_file(chat_id, path, title=data.get("audio_title"), performer=data.get("audio_author"))
        return

    if data["type"] == "images":
        blobs = []
        for img_url in data["images"][:MAX_ALBUM_PHOTOS]:
            blob = fetch_bytes(img_url, MAX_PHOTO_BYTES)
            if blob:
                blobs.append(blob)
        if not blobs:
            raise UserError("fail_photos")
        set_status(status, t("st_sending_photo"))
        if len(blobs) == 1:
            bot.send_photo(chat_id, blobs[0])
        else:
            for i in range(0, len(blobs), 10):
                chunk = blobs[i:i + 10]
                if len(chunk) == 1:
                    bot.send_photo(chat_id, chunk[0])
                else:
                    bot.send_media_group(chat_id, [InputMediaPhoto(b) for b in chunk])
        return

    if not data["video"]:
        raise UserError("fail_video_get")
    path = download_file(data["video"], os.path.join(workdir, "video.mp4"), MAX_SOURCE_BYTES)
    path = ensure_fits(path, workdir, lambda: set_status(status, t("st_compressing")))
    set_status(status, t("st_sending_video"))
    send_video_file(chat_id, path)


def run_ytdlp(cmd, deadline, on_progress=None):
    remaining = int(deadline - time.monotonic())
    if remaining < 20:
        raise UserError("err_timeout")
    if on_progress:
        return run_cmd_stream(cmd, remaining, on_progress)
    return run_cmd(cmd, remaining)


def _output_text(proc):
    return ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()


def _height_steps(first):
    """Сначала выбранное качество, потом (если не влезает по размеру) ступеньки ниже."""
    return [first] + [h for h in (720, 480, 360) if MIN_HEIGHT <= h < first]


def _fetch(workdir, url, height, max_filesize, deadline, dim="height", on_progress=None, section=None):
    cmd = ytdlp_base_cmd(workdir, TRIM_SOURCE_MAX if section else None)
    if on_progress:
        cmd += PROGRESS_FLAGS
    if section:
        # качаем только нужный кусок; границы режем точно (перекодируется лишь он)
        cmd += ["--download-sections", f"*{section[0]}-{section[1]}", "--force-keyframes-at-cuts"]
    cmd += [
        "-f", f"bv*[{dim}<={height}]+ba/b[{dim}<={height}]/b",
        "-S", "res,vcodec:h264,acodec:aac",
        "--merge-output-format", "mp4",
    ]
    if max_filesize and not section:   # размер всего ролика к фрагменту не относится
        cmd += ["--max-filesize", max_filesize]
    cmd += ["--", url]
    proc = run_ytdlp(cmd, deadline, on_progress)
    text = _output_text(proc)
    return pick_output(workdir), text, proc.returncode


def download_video(workdir, url, deadline, height=None, dim="height", on_progress=None, section=None):
    """Скачивает видео в выбранном качестве (по умолчанию TARGET_HEIGHT).

    1. Если видео помещается в лимит Telegram, возвращаем один небольшой файл.
    2. Если нет, скачиваем то же качество целиком (до SPLIT_MAX_MB), и вызывающий код режет его на части.
    3. Если и так слишком большое, понижаем качество, пока не влезет в SPLIT_MAX_MB.
    """
    steps = _height_steps(height or TARGET_HEIGHT)

    if section:
        path, text, code = _fetch(workdir, url, steps[0], None, deadline, dim, on_progress, section)
        if path:
            return path
        log.error("yt-dlp код %s для %s (фрагмент): %s", code, url, text[-1500:])
        raise explain_ytdlp_error(text)

    path, text, code = _fetch(workdir, url, steps[0], FIT_MAX_FILESIZE, deadline, dim, on_progress)
    if path:
        return path
    if "max-filesize" not in text:
        log.error("yt-dlp код %s для %s: %s", code, url, text[-1500:])
        raise explain_ytdlp_error(text)

    for height in steps:
        path, text, code = _fetch(workdir, url, height, SPLIT_MAX_FILESIZE, deadline, dim, on_progress)
        if path:
            return path
        if "max-filesize" in text:
            continue
        log.error("yt-dlp код %s для %s: %s", code, url, text[-1500:])
        raise explain_ytdlp_error(text)

    raise UserError("err_video_huge", h=steps[-1], mb=SPLIT_MAX_MB)


def split_video(path, workdir, on_start=None):
    """Режет видео на части без перекодирования, каждая часть не больше лимита Telegram."""
    duration = probe_duration(path)
    if not duration or duration <= 0:
        raise UserError("fail_duration")

    size = os.path.getsize(path)
    parts_count = max(2, math.ceil(size / (MAX_UPLOAD_BYTES * 0.8)))
    seg = duration / parts_count
    if on_start:
        on_start()

    pattern = os.path.join(workdir, "part_%03d.mp4")
    for _ in range(4):
        for old in glob.glob(os.path.join(workdir, "part_*.mp4")):
            os.remove(old)

        proc = run_cmd(
            [
                "ffmpeg", "-y", "-i", path,
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy",
                "-f", "segment",
                "-segment_time", f"{seg:.2f}",
                "-reset_timestamps", "1",
                "-segment_format_options", "movflags=+faststart",
                pattern,
            ],
            SPLIT_TIMEOUT,
        )
        parts = sorted(glob.glob(os.path.join(workdir, "part_*.mp4")))
        if proc.returncode != 0 or not parts:
            log.error("ffmpeg (резка) завершился с ошибкой: %s", (proc.stderr or "")[-1500:])
            raise UserError("fail_split")
        if all(os.path.getsize(p) <= MAX_UPLOAD_BYTES for p in parts):
            os.remove(path)
            return parts
        seg *= 0.7  # часть получилась больше лимита: режем мельче

    raise UserError("fail_split_size")


def deliver_generic(chat_id, status, url, kind, workdir, height=None, dim="height", section=None):
    if not is_public_url(url):
        raise UserError("err_link_unavailable")

    deadline = time.monotonic() + YTDLP_TIMEOUT
    on_progress = make_progress(status)
    mode = cache_mode(kind, height or TARGET_HEIGHT, section)

    if kind == "dl_gif":
        # качаем только первые секунды, а не весь ролик
        path = download_video(workdir, url, deadline, 480, dim, on_progress, (0, GIF_SECONDS))
        set_status(status, t("st_making_gif"))
        file_id = send_animation_file(chat_id, make_gif(path, workdir))
        if file_id:
            cache_put(url, mode, [("animation", file_id, None)])
        return

    if kind in ("dl_audio", "dl_m4a"):
        fmt, quality = ("m4a", "0") if kind == "dl_m4a" else ("mp3", "5")
        cmd = ytdlp_base_cmd(workdir) + PROGRESS_FLAGS + [
            "-x", "--audio-format", fmt, "--audio-quality", quality,
            "--embed-metadata", "--write-info-json", "--write-thumbnail", "--convert-thumbnails", "jpg",
            "--max-filesize", "200M",
            "--", url,
        ]
        proc = run_ytdlp(cmd, deadline, on_progress)
        path = pick_output(workdir, ("." + fmt,))
        if not path:
            text = _output_text(proc)
            log.error("yt-dlp код %s для %s: %s", proc.returncode, url, text[-1500:])
            raise explain_ytdlp_error(text)
        if os.path.getsize(path) > MAX_UPLOAD_BYTES:
            raise UserError("err_audio_big")
        set_status(status, t("st_sending_audio"))
        title, performer, duration = audiometa.read_meta(workdir)
        file_id = send_audio_file(chat_id, path, title=title, performer=performer, duration=duration,
                                  thumb_path=make_audio_thumb(workdir))
        if file_id:
            cache_put(url, mode, [("audio", file_id, None)])
        return

    path = download_video(workdir, url, deadline, height, dim, on_progress, section)

    if os.path.getsize(path) <= MAX_UPLOAD_BYTES:
        set_status(status, t("st_sending_video"))
        file_id = send_video_file(chat_id, path)
        if file_id:
            cache_put(url, mode, [("video", file_id, None)])
        return

    parts = split_video(path, workdir, lambda: set_status(status, t("st_splitting")))
    total = len(parts)
    cached = []
    for i, part in enumerate(parts, 1):
        set_status(status, t("st_sending_part", i=i, total=total))
        caption = f"📦 {i}/{total}"   # без языка: подпись попадает в общий кэш
        file_id = send_video_file(chat_id, part, caption=caption)
        cached.append(("video", file_id, caption))
        time.sleep(1)
    if all(item[1] for item in cached):
        cache_put(url, mode, cached)


# --- Обработчики Telegram ---
@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    if is_banned(message.from_user):
        return
    set_lang(message.from_user)
    bot.reply_to(message, t("welcome", max_links=MAX_LINKS), parse_mode="HTML")


@bot.message_handler(commands=["id"])
def send_id(message):
    set_lang(message.from_user)
    bot.reply_to(message, t("id_text", id=message.from_user.id), parse_mode="HTML")


def stats_text():
    with _stats_lock:
        s = dict(_stats)
        top = _stats_hosts.most_common(5)
        users = _stats_users.most_common(5)
    if store.enabled:
        users = store.stat_top(5) or users   # из базы: считает все запуски, а не только с последнего
    with _cache_lock:
        cached = len(_cache)
    up = int(time.time() - STARTED_AT)
    lines = [
        f"📊 Статистика (с последнего запуска, {up // 3600} ч {up % 3600 // 60} мин назад)"
        + (" · база подключена" if store.enabled else " · базы нет, всё сбрасывается при перезапуске"),
        f"Запросов на скачивание: {s.get('requests', 0)}",
        f"Успешно: {s.get('ok', 0)}",
        f"Из кэша: {s.get('cache_hits', 0)}",
        f"Ошибок: {s.get('errors', 0)}",
        f"Файлов в кэше: {cached}",
    ]
    if top:
        lines.append("Сайты: " + ", ".join(f"{h} ({n})" for h, n in top))
    if users:
        lines.append("Самые активные (ID: запросов): " + ", ".join(f"{u} ({n})" for u, n in users))
    if _banned:
        lines.append(f"Заблокировано: {len(_banned)}")
    return "\n".join(lines)


@bot.message_handler(commands=["stats"])
def send_stats(message):
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    bot.reply_to(message, stats_text())


@bot.message_handler(commands=["history", "clear_history"])
def send_history(message):
    """Личная история: только в личном чате, чтобы чужие ссылки не светились в группе."""
    if is_banned(message.from_user):
        return
    set_lang(message.from_user)
    if getattr(message.chat, "type", None) != "private":
        bot.reply_to(message, t("history_private"))
        return
    cmd = (message.text or "").split()[0].split("@")[0].lower()
    if cmd == "/clear_history":
        history_clear(message.from_user.id)
        bot.reply_to(message, t("history_cleared"))
        return
    bot.reply_to(message, history_text(message.from_user.id), parse_mode="HTML", disable_web_page_preview=True)


# --- Панель владельца (/admin): статистика, топ людей и блокировки кнопками ---
def _admin_back():
    return InlineKeyboardButton("⬅️ Назад", callback_data="adm_home")


def admin_screen(name):
    """Текст и кнопки одного экрана панели."""
    markup = InlineKeyboardMarkup()
    if name == "stats":
        markup.add(_admin_back())
        return stats_text(), markup
    if name == "banned":
        for uid in sorted(_banned)[:20]:
            markup.add(InlineKeyboardButton(f"✅ Разбанить {uid}", callback_data=f"adm_unban:{uid}"))
        markup.add(_admin_back())
        return ("🚫 Заблокированные:" if _banned else "Заблокированных нет."), markup
    if name == "top":
        users = store.stat_top(8) if store.enabled else []
        if not users:
            with _stats_lock:
                users = _stats_users.most_common(8)
        users = [(u, n) for u, n in users if u != ADMIN_ID]
        for uid, n in users:
            if uid in _banned:
                markup.add(InlineKeyboardButton(f"✅ Разбанить {uid} ({n})", callback_data=f"adm_unban:{uid}"))
            else:
                markup.add(InlineKeyboardButton(f"🚫 Забанить {uid} ({n})", callback_data=f"adm_ban:{uid}"))
        markup.add(_admin_back())
        return ("👥 Самые активные (ID и число запросов). Нажми, чтобы заблокировать:" if users
                else "Пока нет данных о людях."), markup
    markup.add(InlineKeyboardButton("📊 Статистика", callback_data="adm_stats"),
               InlineKeyboardButton("👥 Люди", callback_data="adm_top"))
    markup.add(InlineKeyboardButton(f"🚫 Заблокированные ({len(_banned)})", callback_data="adm_banned"))
    return "🛠 Панель владельца", markup


@bot.message_handler(commands=["admin"])
def admin_panel(message):
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    text, markup = admin_screen("home")
    bot.reply_to(message, text, reply_markup=markup)


@bot.callback_query_handler(func=lambda call: (call.data or "").startswith("adm_"))
def admin_callback(call):
    if not ADMIN_ID or call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id)
        return
    action, _, arg = (call.data or "").partition(":")
    screen = {"adm_home": "home", "adm_stats": "stats", "adm_top": "top", "adm_banned": "banned"}.get(action)
    note = None
    if action in ("adm_ban", "adm_unban") and arg.isdigit():
        uid = int(arg)
        if action == "adm_ban":
            if uid == ADMIN_ID:
                note = "Себя заблокировать нельзя."
            else:
                _banned.add(uid)
                note = f"🚫 {uid} заблокирован до перезапуска (навсегда: BANNED_IDS на Render)."
        else:
            _banned.discard(uid)
            note = f"✅ {uid} разблокирован."
        screen = "top" if action == "adm_ban" else "banned"
    if not screen:
        bot.answer_callback_query(call.id)
        return
    text, markup = admin_screen(screen)
    try:
        bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id,
                              reply_markup=markup)
    except Exception as e:   # например, «сообщение не изменилось»
        log.debug("Панель владельца: %s", e)
    bot.answer_callback_query(call.id, note)


@bot.message_handler(commands=["ban", "unban", "banned"])
def admin_ban(message):
    """Только для владельца: /ban ID, /unban ID, /banned. Блокировка живёт до перезапуска;
    чтобы сделать её постоянной, впиши ID в переменную BANNED_IDS на Render (через запятую)."""
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    cmd = parts[0].split("@")[0].lower()
    if cmd == "/banned":
        bot.reply_to(message, "Заблокированы: " + (", ".join(map(str, sorted(_banned))) or "никто"))
        return
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(message, f"Напиши так: {cmd} 123456789 (ID человека)")
        return
    uid = int(parts[1])
    if cmd == "/ban":
        if uid == ADMIN_ID:
            bot.reply_to(message, "Себя заблокировать нельзя.")
            return
        _banned.add(uid)
        bot.reply_to(message, f"🚫 {uid} заблокирован до перезапуска. Чтобы навсегда, добавь ID в BANNED_IDS на Render.")
    else:
        _banned.discard(uid)
        bot.reply_to(message, f"✅ {uid} разблокирован. Если он есть в BANNED_IDS на Render, удали его и оттуда.")


@bot.message_handler(commands=["donate"])
def send_donate(message):
    if is_banned(message.from_user):
        return
    set_lang(message.from_user)
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(t("donate_button"), url=LINKNI_URL))
    bot.reply_to(message, t("donate_text"), reply_markup=markup, parse_mode="HTML")


# --- Инлайн-режим (@bot <ссылка>) ---
@bot.inline_handler(func=lambda query: len(query.query) > 0)
def query_text(inline_query):
    try:
        if is_banned(inline_query.from_user):
            bot.answer_inline_query(inline_query.id, [])
            return
        set_lang(inline_query.from_user)
        url = extract_url(inline_query.query)
        if not url:
            bot.answer_inline_query(inline_query.id, [])
            return
        results = [
            InlineQueryResultArticle(
                id="1",
                title=t("inline_title"),
                description=t("inline_desc", url=url),
                input_message_content=InputTextMessageContent(url),
            )
        ]
        bot.answer_inline_query(inline_query.id, results)
    except Exception:
        log.exception("Ошибка инлайн-режима")


def probe_media(url):
    """Узнаёт, что реально есть у ролика: название, длительность и доступные качества.

    Возвращает None, если узнать не получилось (тогда показываем обычное меню).
    """
    if not is_public_url(url):
        return None
    os.makedirs(DOWNLOAD_ROOT, exist_ok=True)
    workdir = tempfile.mkdtemp(dir=DOWNLOAD_ROOT)
    if not probe_slots.acquire(timeout=20):
        shutil.rmtree(workdir, ignore_errors=True)
        return None   # слишком много проверок сразу: показываем обычное меню
    try:
        proc = run_cmd(ytdlp_base_cmd(workdir) + ["-J", "--", url], PROBE_TIMEOUT)
        info = json.loads(proc.stdout)
    except (UserError, ValueError):
        return None
    finally:
        probe_slots.release()
        shutil.rmtree(workdir, ignore_errors=True)

    formats = info.get("formats") or []
    videos = [
        f for f in formats
        if f.get("vcodec") not in (None, "none") and (f.get("height") or f.get("width"))
    ]

    def short_side(f):
        w, h = f.get("width"), f.get("height")
        return min(w, h) if w and h else (h or w)

    def fsize(f):
        return f.get("filesize") or f.get("filesize_approx") or 0

    result = {"title": info.get("title"), "duration": info.get("duration"), "qualities": [], "portrait": False}
    if not videos:
        return result

    best = max(videos, key=short_side)
    result["portrait"] = bool(best.get("width") and best.get("height") and best["width"] < best["height"])
    audio_size = max(
        (fsize(f) for f in formats
         if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")),
        default=0,
    )

    found = {}
    for tier in QUALITY_TIERS:
        candidates = [f for f in videos if short_side(f) <= tier]
        if not candidates:
            continue
        actual = max(short_side(f) for f in candidates)   # реальное качество, а не "округлённое"
        if actual in found:
            continue
        top = max((f for f in candidates if short_side(f) == actual), key=fsize)
        size = fsize(top)
        if size and top.get("acodec") in (None, "none"):
            size += audio_size
        found[actual] = size
    result["qualities"] = sorted(found.items(), reverse=True)[:4]
    return result


def format_duration(seconds):
    if not seconds:
        return None
    seconds = int(seconds)
    h, m, s = seconds // 3600, seconds % 3600 // 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_size(num_bytes):
    mb = num_bytes / (1024 * 1024)
    return t("size_gb", n=mb / 1024) if mb >= 1024 else t("size_mb", n=max(1, round(mb)))


_RANGE_RE = re.compile(r"\s*(\d+(?::\d+){0,2})\s*[-–—]\s*(\d+(?::\d+){0,2})\s*")


def _to_seconds(text):
    secs = 0
    for part in text.split(":"):
        secs = secs * 60 + int(part)
    return secs


def parse_range(text, duration=None):
    """«0:30-1:15», «1:02:03-1:05:00» или «30-75» (секунды) -> ((начало, конец), None) либо (None, ключ ошибки)."""
    m = _RANGE_RE.fullmatch(text or "")
    if not m:
        return None, "trim_bad"
    start, end = _to_seconds(m.group(1)), _to_seconds(m.group(2))
    if end <= start:
        return None, "trim_order"
    if end - start > TRIM_MAX_SECONDS:
        return None, "trim_long"
    if duration:
        if start >= duration:
            return None, "trim_beyond"
        end = min(end, int(duration))   # конец дальше конца ролика: просто берём до конца
        if end <= start:
            return None, "trim_beyond"
    return (start, end), None


def build_menu(info):
    """Текст и кнопки выбора. Качества показываем только те, что реально есть у ролика."""
    markup = InlineKeyboardMarkup()
    lines = []

    if info and info.get("title"):
        title = html.escape(info["title"][:90])
        duration = format_duration(info.get("duration"))
        lines.append(f"🎞 <b>{title}</b>" + (f"  ⏱ {duration}" if duration else ""))
        lines.append("")

    if info and info.get("qualities"):
        lines.append(t("menu_pick_quality"))
        buttons = []
        for height, size in info["qualities"]:
            label = f"🎬 {height}p"
            if size:
                label += f" · {format_size(size)}"
            if height >= 1000:
                label += " ⚠️"
            buttons.append(InlineKeyboardButton(label, callback_data=f"dl_q{height}"))
        markup.add(*buttons)
        markup.add(InlineKeyboardButton(t("btn_mp3"), callback_data="dl_audio"),
                   InlineKeyboardButton(t("btn_m4a"), callback_data="dl_m4a"))
        markup.add(InlineKeyboardButton(t("btn_trim"), callback_data="dl_trim"),
                   InlineKeyboardButton(t("btn_gif"), callback_data="dl_gif"))
        lines.append("")
        lines.append(t("menu_split_note"))
        if any(h >= 1000 for h, _ in info["qualities"]):
            lines.append(t("menu_warn_1080"))
    else:
        lines.append(t("menu_pick_format"))
        markup.add(
            InlineKeyboardButton(t("btn_video"), callback_data="dl_video"),
            InlineKeyboardButton(t("btn_mp3"), callback_data="dl_audio"),
        )
        markup.add(InlineKeyboardButton(t("btn_gif"), callback_data="dl_gif"))
    return "\n".join(lines), markup


@bot.message_handler(content_types=["text"])
def handle_message(message):
    if is_banned(message.from_user):
        return
    lang = set_lang(message.from_user)
    all_urls = extract_urls(message.text)
    wait_key = (message.chat.id, message.from_user.id if message.from_user else 0)
    if all_urls:
        with _trim_lock:
            _trim_wait.pop(wait_key, None)   # новая ссылка отменяет ожидание диапазона
    else:
        with _trim_lock:
            wait = _trim_wait.get(wait_key)
            if wait and time.monotonic() - wait["ts"] > TRIM_WAIT_SECONDS:
                del _trim_wait[wait_key]
                wait = None
        if wait:
            handle_trim_range(message, wait, wait_key, lang)
        elif message.chat.type == "private":
            bot.reply_to(message, t("need_link"))
        return
    urls = all_urls[:MAX_LINKS]

    others = []
    for url in urls:
        if is_tiktok(url):
            # для TikTok качество не выбирается (tikwm отдаёт одно), поэтому обычное меню
            text, markup = build_menu(None)
            sent = bot.reply_to(message, text, reply_markup=markup, parse_mode="HTML")
            remember_url(sent.chat.id, sent.message_id, url)
        else:
            others.append(url)

    if len(all_urls) > MAX_LINKS:
        bot.reply_to(message, t("too_many_links", n=MAX_LINKS))
    if not others:
        return

    if _shutdown.is_set():
        bot.reply_to(message, t("restarting"))
        return

    user_id = message.from_user.id if message.from_user else 0
    now = time.monotonic()
    with _probe_lock:
        if now - _last_probe.get(user_id, 0) < PROBE_COOLDOWN:
            too_fast = True
        else:
            too_fast = False
            _last_probe[user_id] = now
            if len(_last_probe) > 5000:   # чистим старые записи, чтобы словарь не рос бесконечно
                for uid in [u for u, ts in _last_probe.items() if now - ts > 3600]:
                    del _last_probe[uid]
    if too_fast:
        bot.reply_to(message, t("too_fast"))
        return

    for url in others:
        sent = bot.reply_to(message, t("looking"))
        threading.Thread(target=show_menu, args=(sent, url, lang), daemon=True).start()


def handle_trim_range(message, wait, wait_key, lang):
    section, err = parse_range(message.text, wait.get("duration"))
    if err:
        bot.reply_to(message, t(err, max=TRIM_MAX_SECONDS // 60, duration=format_duration(wait.get("duration")) or "?"),
                     parse_mode="HTML")
        return
    with _trim_lock:
        _trim_wait.pop(wait_key, None)
    enqueue_trim(message, wait, section, lang)


def enqueue_trim(message, wait, section, lang):
    """Ставит в очередь скачивание фрагмента (качество по умолчанию, чтобы укладываться в лимит Telegram)."""
    global _job_counter
    chat_id, user_id, url = message.chat.id, message.from_user.id, wait["url"]
    with _queue_lock:
        if _user_jobs[user_id] >= MAX_USER_JOBS:
            reason = t("al_user_limit", n=MAX_USER_JOBS)
        elif job_queue.qsize() >= MAX_QUEUE:
            reason = t("al_queue_full")
        else:
            reason = None
            _user_jobs[user_id] += 1
            ahead = job_queue.qsize() + _running_jobs
    if reason:
        bot.reply_to(message, reason)
        return
    stat_inc("requests", url)
    stat_user(user_id)
    try:
        text = t("st_queued", n=ahead - HEAVY_SLOTS + 1) if ahead >= HEAVY_SLOTS else t("st_starting")
        status = bot.send_message(chat_id, text, reply_markup=game_markup(message.chat))
    except Exception:
        with _queue_lock:
            _user_jobs[user_id] -= 1
        raise
    job = {
        "chat_id": chat_id, "status": status, "url": url, "kind": "dl_video", "height": TARGET_HEIGHT,
        "dim": "width" if wait.get("portrait") else "height", "user_id": user_id,
        "key": (chat_id, "trim", user_id), "lang": lang, "section": section,
    }
    with _queue_lock:
        _job_counter += 1
        job["id"] = _job_counter
        _active_jobs[job["id"]] = job
    job_queue.put(job)


@bot.callback_query_handler(func=lambda call: call.data == "dl_trim")
def trim_prompt(call):
    set_lang(call.from_user)
    chat_id, prompt_id = call.message.chat.id, call.message.message_id
    if is_banned(call.from_user):
        bot.answer_callback_query(call.id, t("al_banned"), show_alert=True)
        return
    if _shutdown.is_set():
        bot.answer_callback_query(call.id, t("al_restarting"), show_alert=True)
        return
    link = get_link(chat_id, prompt_id)
    if not link:
        bot.answer_callback_query(call.id, t("al_expired"))
        return
    now = time.monotonic()
    with _trim_lock:
        if len(_trim_wait) > 1000:   # чистим просроченные ожидания
            for k in [k for k, v in _trim_wait.items() if now - v["ts"] > TRIM_WAIT_SECONDS]:
                del _trim_wait[k]
        _trim_wait[(chat_id, call.from_user.id)] = {
            "url": link["url"], "portrait": link.get("portrait"), "duration": link.get("duration"), "ts": now,
        }
    bot.answer_callback_query(call.id)
    bot.send_message(chat_id, t("trim_ask", max=TRIM_MAX_SECONDS // 60), parse_mode="HTML")


def show_menu(sent, url, lang=None):
    """Проверка форматов может занять до минуты, поэтому идёт в своём потоке."""
    global _pending_probes
    _ctx.lang = lang or "ru"
    with _probe_lock:
        overloaded = _pending_probes >= MAX_PENDING_PROBES
        if not overloaded:
            _pending_probes += 1
    info = None
    if not overloaded:   # слишком много проверок сразу: пропускаем и показываем обычное меню
        try:
            info = probe_media(url)
        except Exception:
            log.exception("Ошибка при проверке %s", url)
        finally:
            with _probe_lock:
                _pending_probes -= 1
    text, markup = build_menu(info)
    remember_url(sent.chat.id, sent.message_id, url, bool(info and info.get("portrait")),
                 info.get("duration") if info else None)
    try:
        bot.edit_message_text(
            text, chat_id=sent.chat.id, message_id=sent.message_id,
            reply_markup=markup, parse_mode="HTML",
        )
    except Exception:
        log.exception("Не удалось показать меню")


def _is_download_callback(call):
    data = call.data or ""
    return data in ("dl_video", "dl_audio", "dl_m4a", "dl_gif") or re.fullmatch(r"dl_q\d{3,4}", data) is not None


@bot.callback_query_handler(func=_is_download_callback)
def process_download(call):
    lang = set_lang(call.from_user)
    if is_banned(call.from_user):
        bot.answer_callback_query(call.id, t("al_banned"), show_alert=True)
        return
    chat_id = call.message.chat.id
    prompt_id = call.message.message_id
    user_id = call.from_user.id
    link = get_link(chat_id, prompt_id)

    if _shutdown.is_set():
        bot.answer_callback_query(call.id, t("al_restarting"), show_alert=True)
        return
    if not link:
        bot.answer_callback_query(call.id, t("al_expired"))
        return
    url = link["url"]
    dim = "width" if link.get("portrait") else "height"

    if call.data == "dl_audio":
        kind, height = "dl_audio", None
    elif call.data == "dl_m4a":
        kind, height = "dl_m4a", None
    elif call.data == "dl_gif":
        kind, height = "dl_gif", None
    elif call.data == "dl_video":
        kind, height = "dl_video", TARGET_HEIGHT
    else:
        kind, height = "dl_video", int(call.data[4:])

    key = (chat_id, prompt_id, call.data)
    with _in_progress_lock:
        if key in _in_progress:
            bot.answer_callback_query(call.id, t("al_busy"))
            return
        _in_progress.add(key)

    stat_user(user_id)
    queued = False
    try:
        mode = cache_mode(kind, height)

        # Быстрый путь: этот файл уже отправляли, берём его из кэша без очереди
        cached = cache_get(url, mode)
        if cached:
            bot.answer_callback_query(call.id)
            stat_inc("requests", url)
            if resend_cached(chat_id, cached):
                stat_inc("cache_hits")
                stat_inc("ok")
                history_add(user_id, url, kind)
                return
            cache_drop(url, mode)
            stat_inc("requests")  # уйдёт в обычную очередь ниже
            answered = True
        else:
            answered = False

        with _queue_lock:
            if _user_jobs[user_id] >= MAX_USER_JOBS:
                reason = t("al_user_limit", n=MAX_USER_JOBS)
            elif job_queue.qsize() >= MAX_QUEUE:
                reason = t("al_queue_full")
            else:
                reason = None
                _user_jobs[user_id] += 1
                ahead = job_queue.qsize() + _running_jobs

        if reason:
            if answered:
                bot.send_message(chat_id, reason)
            else:
                bot.answer_callback_query(call.id, reason, show_alert=True)
            return

        if not answered:
            bot.answer_callback_query(call.id)
            stat_inc("requests", url)
        try:
            if ahead >= HEAVY_SLOTS:
                text = t("st_queued", n=ahead - HEAVY_SLOTS + 1)
            else:
                text = t("st_starting")
            status = bot.send_message(chat_id, text, reply_markup=game_markup(call.message.chat))
        except Exception:
            with _queue_lock:
                _user_jobs[user_id] -= 1
            raise
        global _job_counter
        job = {
            "chat_id": chat_id, "status": status, "url": url, "kind": kind,
            "height": height, "dim": dim, "user_id": user_id, "key": key, "lang": lang,
        }
        with _queue_lock:
            _job_counter += 1
            job["id"] = _job_counter
            _active_jobs[job["id"]] = job
        job_queue.put(job)
        queued = True
    except Exception:
        log.exception("Не удалось поставить в очередь %s", url)
    finally:
        if not queued:
            with _in_progress_lock:
                _in_progress.discard(key)


def track_result(error_key, url):
    """Запоминает исход загрузки; если сбоев стало много, пишет владельцу."""
    try:
        host = (urlparse(url).hostname or "?").lower()
        if host.startswith("www."):
            host = host[4:]
        alert = monitor.record(error_key, host)
        if alert:
            notify_admin(alert)
    except Exception:
        log.exception("Не удалось учесть результат загрузки")


def run_job(job):
    chat_id, status, url = job["chat_id"], job["status"], job["url"]
    kind, height, dim = job["kind"], job["height"], job["dim"]
    workdir = None
    _ctx.lang = job.get("lang", "ru")
    sem_1080 = heavy_1080 if (kind == "dl_video" and height and height >= 1000) else None
    try:
        if sem_1080:
            if not sem_1080.acquire(blocking=False):
                set_status(status, t("st_wait_1080"))
                sem_1080.acquire()
        set_status(status, t("st_downloading"))

        os.makedirs(DOWNLOAD_ROOT, exist_ok=True)
        workdir = tempfile.mkdtemp(dir=DOWNLOAD_ROOT)

        if is_tiktok(url):
            deliver_tiktok(chat_id, status, url, kind, workdir, height)
        else:
            deliver_generic(chat_id, status, url, kind, workdir, height, dim, job.get("section"))

        stat_inc("ok")
        track_result(None, url)
        history_add(job.get("user_id"), url, kind)
        delete_status(status)
    except UserError as e:
        stat_inc("errors")
        track_result(e.key, url)
        finish_status(status, e.text())
        if e.notify:
            notify_admin(f"⚠️ {MESSAGES['ru'][e.key].format(**e.params)}\n{url}")
    except Exception:
        stat_inc("errors")
        log.exception("Ошибка при обработке %s", url)
        track_result("unexpected", url)
        finish_status(status, t("st_failed"))
        notify_admin(f"⚠️ Неожиданная ошибка\n{url}\n{traceback.format_exc()[-1500:]}")
    finally:
        if sem_1080:
            try:
                sem_1080.release()
            except ValueError:
                pass
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)


def job_worker():
    """Рабочий поток: берёт задачи из очереди по одной."""
    global _running_jobs
    while True:
        job = job_queue.get()
        with _queue_lock:
            _running_jobs += 1
        try:
            run_job(job)
        except Exception:
            log.exception("Сбой рабочего потока")
        finally:
            with _queue_lock:
                _running_jobs -= 1
                _active_jobs.pop(job.get("id"), None)
                _user_jobs[job["user_id"]] -= 1
                if _user_jobs[job["user_id"]] <= 0:
                    del _user_jobs[job["user_id"]]
            with _in_progress_lock:
                _in_progress.discard(job["key"])


def ytdlp_updater():
    """yt-dlp часто ломается из-за изменений на сайтах, поэтому обновляем его при старте и раз в 12 часов."""
    while True:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-U", "--no-cache-dir", "yt-dlp[default]"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                timeout=300,
            )
            if proc.returncode == 0:
                log.info("yt-dlp обновлён/проверен")
            else:
                log.warning("Не удалось обновить yt-dlp: %s", (proc.stderr or "")[-500:])
        except Exception:
            log.exception("Ошибка при обновлении yt-dlp")
        time.sleep(12 * 60 * 60)


def keepalive():
    """Раз в несколько минут обращается к собственному публичному адресу, чтобы бесплатный Render
    не усыплял сервис, даже если внешний монитор (UptimeRobot) перестал пинговать."""
    while not _shutdown.is_set():
        try:
            requests.get(KEEPALIVE_URL, timeout=15)
        except requests.RequestException as e:
            log.debug("Самопинг не удался: %s", e)
        _shutdown.wait(KEEPALIVE_INTERVAL)


def graceful_shutdown():
    """Render при обновлении шлёт SIGTERM. Перестаём брать новые сообщения (так новая версия
    не конфликтует с нами за getUpdates), даём текущим загрузкам шанс закончиться и
    предупреждаем тех, чьи загрузки не успели."""
    log.info("Получен сигнал остановки, завершаюсь")
    try:
        bot.stop_polling()
    except Exception:
        log.exception("Не удалось остановить опрос Telegram")

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with _queue_lock:
            busy = _running_jobs or job_queue.qsize()
        if not busy:
            break
        time.sleep(1)

    with _queue_lock:
        unfinished = list(_active_jobs.values())
    for job in unfinished:
        finish_status(job["status"], t("st_shutdown_job", job.get("lang", "ru")))
    _shutdown_done.set()


def handle_sigterm(signum, frame):
    if _shutdown.is_set():
        return
    _shutdown.set()
    threading.Thread(target=graceful_shutdown, daemon=True).start()


def setup_commands():
    try:
        for lang, code in (("ru", None), ("en", "en")):   # без кода — по умолчанию (русский)
            commands = [BotCommand(c, t(f"cmd_{c}", lang)) for c in ("start", "help", "donate", "history", "clear_history")]
            bot.set_my_commands(commands, language_code=code) if code else bot.set_my_commands(commands)
    except Exception:
        log.exception("Не удалось установить команды бота")


if __name__ == "__main__":
    shutil.rmtree(DOWNLOAD_ROOT, ignore_errors=True)
    os.makedirs(DOWNLOAD_ROOT, exist_ok=True)

    store.init(time.time())
    threading.Thread(target=run_web_server, daemon=True).start()
    if os.getenv("YTDLP_AUTO_UPDATE", "1") == "1":
        threading.Thread(target=ytdlp_updater, daemon=True).start()
    setup_commands()
    for _ in range(max(1, HEAVY_SLOTS)):
        threading.Thread(target=job_worker, daemon=True).start()
    if KEEPALIVE_URL and os.getenv("KEEPALIVE", "1") == "1":
        threading.Thread(target=keepalive, daemon=True).start()
    signal.signal(signal.SIGTERM, handle_sigterm)

    log.info("Бот запущен")
    bot.infinity_polling(
        allowed_updates=["message", "callback_query", "inline_query"],
        timeout=20,
        long_polling_timeout=30,
    )
    if _shutdown.is_set():
        _shutdown_done.wait(30)   # даём graceful_shutdown договорить, потом выходить
