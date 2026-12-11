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
from telebot.apihelper import ApiTelegramException
from telebot.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputMediaPhoto,
    InputTextMessageContent,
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
HTTP_TIMEOUT = (5, 30)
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


class UserError(Exception):
    """Ошибка, текст которой безопасно показать пользователю."""


# --- Хранилище ссылок: ключ = (chat_id, id сообщения с кнопками) ---
_urls = OrderedDict()
_urls_lock = threading.Lock()
_URLS_MAX = 1000

_in_progress = set()
_in_progress_lock = threading.Lock()


def remember_url(chat_id, message_id, url, portrait=False):
    with _urls_lock:
        _urls[(chat_id, message_id)] = {"url": url, "portrait": portrait}
        while len(_urls) > _URLS_MAX:
            _urls.popitem(last=False)


def get_link(chat_id, message_id):
    with _urls_lock:
        return _urls.get((chat_id, message_id))


# --- Кэш уже отправленных файлов: повторная ссылка уходит мгновенно по file_id Telegram ---
_cache = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_MAX = 500


def cache_mode(kind, height):
    return "audio" if kind == "dl_audio" else f"v{height}"


def cache_get(url, mode):
    with _cache_lock:
        items = _cache.get((url, mode))
        if items:
            _cache.move_to_end((url, mode))
        return items


def cache_put(url, mode, items):
    with _cache_lock:
        _cache[(url, mode)] = items
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)


def cache_drop(url, mode):
    with _cache_lock:
        _cache.pop((url, mode), None)


# --- Простая статистика (живёт до перезапуска сервиса) ---
_stats = Counter()
_stats_hosts = Counter()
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

    def do_GET(self):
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
        raise UserError("⏱ Обработка заняла слишком много времени. Попробуй другую ссылку.")
    except FileNotFoundError:
        log.error("Не найдена программа: %s", cmd[0])
        raise UserError("❌ На сервере не хватает нужной программы. Напиши автору бота.")


def run_cmd_stream(cmd, timeout, on_line):
    """Как run_cmd, но построчно отдаёт вывод (для процентов загрузки). stderr сливается в stdout."""
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
        )
    except FileNotFoundError:
        log.error("Не найдена программа: %s", cmd[0])
        raise UserError("❌ На сервере не хватает нужной программы. Напиши автору бота.")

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
        raise UserError("⏱ Обработка заняла слишком много времени. Попробуй другую ссылку.")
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
        set_status(status, f"⏳ Скачиваю… {pct}%")

    return on_line


PROGRESS_FLAGS = ["--progress", "--newline", "--progress-template", "download:[[PROGRESS]] %(progress._percent_str)s"]


def explain_ytdlp_error(stderr):
    text = (stderr or "").lower()
    if "does not pass filter" in text:
        return f"❌ Видео длиннее {MAX_DURATION // 60} минут, такое бот не скачивает."
    if "sign in to confirm" in text or "not a bot" in text:
        return "❌ YouTube не отдаёт видео серверу бота. Попробуй другую ссылку или позже."
    if "unsupported url" in text:
        return "❌ Эта ссылка не поддерживается."
    if "private" in text or "login required" in text or "members-only" in text:
        return "❌ Видео закрытое или требует входа в аккаунт."
    if "unavailable" in text or "not available" in text or "removed" in text:
        return "❌ Видео недоступно."
    if "larger than max-filesize" in text:
        return "❌ Файл слишком большой для скачивания."
    return "❌ Не удалось скачать. Проверь ссылку и попробуй ещё раз."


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
        raise UserError("❌ Файл больше 50 МБ, и сжать его не получилось.")
    if duration > COMPRESS_MAX_SECONDS:
        raise UserError(
            "❌ Видео длинное и не помещается в 50 МБ (лимит Telegram для ботов). "
            "Сжимать его на этом сервере слишком долго. Попробуй ролик покороче."
        )

    audio_bps = 96_000
    video_bps = int(TARGET_BYTES * 8 / duration) - audio_bps
    if video_bps < 350_000:
        raise UserError("❌ Видео слишком длинное: в 50 МБ (лимит Telegram для ботов) оно не помещается в нормальном качестве.")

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
        raise UserError("❌ Не удалось сжать видео.")
    if os.path.getsize(out) > MAX_UPLOAD_BYTES:
        raise UserError("❌ Даже после сжатия видео больше 50 МБ.")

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
                        raise UserError("❌ Файл слишком большой.")
                    f.write(chunk)
        return dest
    except requests.RequestException as e:
        log.warning("Не удалось скачать %s: %s", url, e)
        raise UserError("❌ Не удалось скачать файл.")


def fetch_bytes(url, limit):
    try:
        with requests.get(url, stream=True, timeout=HTTP_TIMEOUT,
                          headers={"User-Agent": USER_AGENT}) as resp:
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
        resolved = requests.head(url, allow_redirects=True, timeout=HTTP_TIMEOUT, headers=headers).url
        if resolved and resolved != url:
            candidates.insert(0, resolved)
    except requests.RequestException:
        pass

    for candidate in candidates:
        try:
            resp = requests.post(
                "https://www.tikwm.com/api/",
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
            audio = data.get("music") or (data.get("music_info") or {}).get("play")
            return {
                "type": "images" if images else "video",
                "images": images,
                "video": _abs_tikwm(data.get("hdplay") or data.get("play")),
                "audio": _abs_tikwm(audio),
            }
        log.warning("tikwm вернул: %s", str(payload)[:300])
    return None


# --- Отправка статусов ---
def set_status(status, text):
    try:
        bot.edit_message_text(text, chat_id=status.chat.id, message_id=status.message_id)
    except Exception as e:
        log.debug("Не удалось обновить статус: %s", e)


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


def send_audio_file(chat_id, path):
    def _send():
        with open(path, "rb") as f:
            return bot.send_audio(chat_id, f, timeout=300)
    msg = with_flood_retry(_send)
    return getattr(getattr(msg, "audio", None), "file_id", None)


def resend_cached(chat_id, items):
    """Отправляет уже загруженные ранее файлы по file_id. False, если не получилось."""
    try:
        for kind, file_id, caption in items:
            if kind == "audio":
                with_flood_retry(lambda: bot.send_audio(chat_id, file_id))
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

    set_status(status, "📥 Загружаю...")

    if kind == "dl_audio":
        if not data["audio"]:
            raise UserError("❌ Не удалось извлечь аудио.")
        path = download_file(data["audio"], os.path.join(workdir, "audio.mp3"), MAX_UPLOAD_BYTES)
        set_status(status, "📤 Отправляю аудио...")
        send_audio_file(chat_id, path)
        return

    if data["type"] == "images":
        blobs = []
        for img_url in data["images"][:MAX_ALBUM_PHOTOS]:
            blob = fetch_bytes(img_url, MAX_PHOTO_BYTES)
            if blob:
                blobs.append(blob)
        if not blobs:
            raise UserError("❌ Не удалось загрузить фото.")
        set_status(status, "📤 Отправляю фото...")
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
        raise UserError("❌ Не удалось получить видео.")
    path = download_file(data["video"], os.path.join(workdir, "video.mp4"), MAX_SOURCE_BYTES)
    path = ensure_fits(path, workdir, lambda: set_status(status, "⚙️ Файл больше 50 МБ. Сжимаю видео..."))
    set_status(status, "📤 Отправляю видео...")
    send_video_file(chat_id, path)


def run_ytdlp(cmd, deadline, on_progress=None):
    remaining = int(deadline - time.monotonic())
    if remaining < 20:
        raise UserError("⏱ Обработка заняла слишком много времени. Попробуй другую ссылку.")
    if on_progress:
        return run_cmd_stream(cmd, remaining, on_progress)
    return run_cmd(cmd, remaining)


def _output_text(proc):
    return ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()


def _height_steps(first):
    """Сначала выбранное качество, потом (если не влезает по размеру) ступеньки ниже."""
    return [first] + [h for h in (720, 480, 360) if MIN_HEIGHT <= h < first]


def _fetch(workdir, url, height, max_filesize, deadline, dim="height", on_progress=None):
    cmd = ytdlp_base_cmd(workdir)
    if on_progress:
        cmd += PROGRESS_FLAGS
    cmd += [
        "-f", f"bv*[{dim}<={height}]+ba/b[{dim}<={height}]/b",
        "-S", "res,vcodec:h264,acodec:aac",
        "--merge-output-format", "mp4",
        "--max-filesize", max_filesize,
        "--", url,
    ]
    proc = run_ytdlp(cmd, deadline, on_progress)
    text = _output_text(proc)
    return pick_output(workdir), text, proc.returncode


def download_video(workdir, url, deadline, height=None, dim="height", on_progress=None):
    """Скачивает видео в выбранном качестве (по умолчанию TARGET_HEIGHT).

    1. Если видео помещается в лимит Telegram, возвращаем один небольшой файл.
    2. Если нет, скачиваем то же качество целиком (до SPLIT_MAX_MB), и вызывающий код режет его на части.
    3. Если и так слишком большое, понижаем качество, пока не влезет в SPLIT_MAX_MB.
    """
    steps = _height_steps(height or TARGET_HEIGHT)

    path, text, code = _fetch(workdir, url, steps[0], FIT_MAX_FILESIZE, deadline, dim, on_progress)
    if path:
        return path
    if "max-filesize" not in text:
        log.error("yt-dlp код %s для %s: %s", code, url, text[-1500:])
        raise UserError(explain_ytdlp_error(text))

    for height in steps:
        path, text, code = _fetch(workdir, url, height, SPLIT_MAX_FILESIZE, deadline, dim, on_progress)
        if path:
            return path
        if "max-filesize" in text:
            continue
        log.error("yt-dlp код %s для %s: %s", code, url, text[-1500:])
        raise UserError(explain_ytdlp_error(text))

    raise UserError(
        f"❌ Видео слишком большое: даже в {steps[-1]}p оно весит больше {SPLIT_MAX_MB} МБ. "
        "Попробуй ролик покороче."
    )


def split_video(path, workdir, on_start=None):
    """Режет видео на части без перекодирования, каждая часть не больше лимита Telegram."""
    duration = probe_duration(path)
    if not duration or duration <= 0:
        raise UserError("❌ Не удалось определить длину видео.")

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
            raise UserError("❌ Не удалось разрезать видео на части.")
        if all(os.path.getsize(p) <= MAX_UPLOAD_BYTES for p in parts):
            os.remove(path)
            return parts
        seg *= 0.7  # часть получилась больше лимита: режем мельче

    raise UserError("❌ Не удалось разрезать видео на части нужного размера.")


def deliver_generic(chat_id, status, url, kind, workdir, height=None, dim="height"):
    if not is_public_url(url):
        raise UserError("❌ Эта ссылка недоступна для скачивания.")

    deadline = time.monotonic() + YTDLP_TIMEOUT
    on_progress = make_progress(status)
    mode = cache_mode(kind, height or TARGET_HEIGHT)

    if kind == "dl_audio":
        cmd = ytdlp_base_cmd(workdir) + PROGRESS_FLAGS + [
            "-x", "--audio-format", "mp3", "--audio-quality", "5",
            "--max-filesize", "200M",
            "--", url,
        ]
        proc = run_ytdlp(cmd, deadline, on_progress)
        path = pick_output(workdir, (".mp3",))
        if not path:
            text = _output_text(proc)
            log.error("yt-dlp код %s для %s: %s", proc.returncode, url, text[-1500:])
            raise UserError(explain_ytdlp_error(text))
        if os.path.getsize(path) > MAX_UPLOAD_BYTES:
            raise UserError("❌ Аудио больше 50 МБ: Telegram не позволяет ботам отправлять такие файлы.")
        set_status(status, "📤 Отправляю аудио...")
        file_id = send_audio_file(chat_id, path)
        if file_id:
            cache_put(url, mode, [("audio", file_id, None)])
        return

    path = download_video(workdir, url, deadline, height, dim, on_progress)

    if os.path.getsize(path) <= MAX_UPLOAD_BYTES:
        set_status(status, "📤 Отправляю видео...")
        file_id = send_video_file(chat_id, path)
        if file_id:
            cache_put(url, mode, [("video", file_id, None)])
        return

    parts = split_video(path, workdir, lambda: set_status(status, "✂️ Файл больше 50 МБ. Режу на части..."))
    total = len(parts)
    cached = []
    for i, part in enumerate(parts, 1):
        set_status(status, f"📤 Отправляю часть {i} из {total}...")
        caption = f"Часть {i}/{total}"
        file_id = send_video_file(chat_id, part, caption=caption)
        cached.append(("video", file_id, caption))
        time.sleep(1)
    if all(item[1] for item in cached):
        cache_put(url, mode, cached)


# --- Обработчики Telegram ---
@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    bot.reply_to(
        message,
        "👋 <b>Привет! Я твой универсальный загрузчик.</b>\n\n"
        "Отправь мне ссылку на видео (TikTok, VK, YouTube и другие сайты), "
        "и я скачаю его, сконвертирую в MP3 или соберу карусель фото!\n\n"
        "🎬 Для большинства сайтов я покажу, какие качества есть у ролика, и ты выберешь нужное "
        "(есть и 1080p, но он тяжёлый).\n"
        "✂️ Если файл больше 50 МБ (лимит Telegram), пришлю его несколькими частями в том же качестве.\n"
        "⚡ Если ты уже качал эту ссылку, повторно пришлю мгновенно.\n\n"
        "💡 <i>Совет:</i> меня можно вызывать прямо в любом чате: <code>@имя_бота ссылка</code>",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["id"])
def send_id(message):
    bot.reply_to(message, f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@bot.message_handler(commands=["stats"])
def send_stats(message):
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    with _stats_lock:
        s = dict(_stats)
        top = _stats_hosts.most_common(5)
    with _cache_lock:
        cached = len(_cache)
    up = int(time.time() - STARTED_AT)
    lines = [
        f"📊 Статистика (с последнего запуска, {up // 3600} ч {up % 3600 // 60} мин назад)",
        f"Запросов на скачивание: {s.get('requests', 0)}",
        f"Успешно: {s.get('ok', 0)}",
        f"Из кэша: {s.get('cache_hits', 0)}",
        f"Ошибок: {s.get('errors', 0)}",
        f"Файлов в кэше: {cached}",
    ]
    if top:
        lines.append("Сайты: " + ", ".join(f"{h} ({n})" for h, n in top))
    bot.reply_to(message, "\n".join(lines))


@bot.message_handler(commands=["donate"])
def send_donate(message):
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("🎁 Поддержать автора", url=LINKNI_URL))
    bot.reply_to(
        message,
        "🤝 <b>Поддержка проекта</b>\n\n"
        "Если тебе нравится сервис, ты можешь поддержать разработчика по кнопке ниже!",
        reply_markup=markup,
        parse_mode="HTML",
    )


# --- Инлайн-режим (@bot <ссылка>) ---
@bot.inline_handler(func=lambda query: len(query.query) > 0)
def query_text(inline_query):
    try:
        url = extract_url(inline_query.query)
        if not url:
            bot.answer_inline_query(inline_query.id, [])
            return
        results = [
            InlineQueryResultArticle(
                id="1",
                title="🎬 Скачать Видео / Медиа",
                description=f"Отправить ссылку на обработку: {url}",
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
    return f"~{mb / 1024:.1f} ГБ" if mb >= 1024 else f"~{max(1, round(mb))} МБ"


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
        lines.append("🎯 <b>Выбери качество:</b>")
        buttons = []
        for height, size in info["qualities"]:
            label = f"🎬 {height}p"
            if size:
                label += f" · {format_size(size)}"
            if height >= 1000:
                label += " ⚠️"
            buttons.append(InlineKeyboardButton(label, callback_data=f"dl_q{height}"))
        markup.add(*buttons)
        markup.add(InlineKeyboardButton("🎵 MP3 (Аудио)", callback_data="dl_audio"))
        lines.append("")
        lines.append("✂️ Файл больше 50 МБ пришлю несколькими частями.")
        if any(h >= 1000 for h, _ in info["qualities"]):
            lines.append(
                "⚠️ <b>1080p</b> очень тяжёлый: бот работает на слабом сервере, "
                "поэтому такое видео может скачиваться долго, а иногда не получится. "
                "Надёжнее 720p."
            )
    else:
        lines.append("🎯 <b>Выбери формат для скачивания:</b>")
        markup.add(
            InlineKeyboardButton("🎬 Видео / Фото", callback_data="dl_video"),
            InlineKeyboardButton("🎵 MP3 (Аудио)", callback_data="dl_audio"),
        )
    return "\n".join(lines), markup


@bot.message_handler(content_types=["text"])
def handle_message(message):
    url = extract_url(message.text)
    if not url:
        if message.chat.type == "private":
            bot.reply_to(message, "Пожалуйста, отправь корректную ссылку на видео.")
        return

    if is_tiktok(url):
        # для TikTok качество не выбирается (tikwm отдаёт одно), поэтому обычное меню
        text, markup = build_menu(None)
        sent = bot.reply_to(message, text, reply_markup=markup, parse_mode="HTML")
        remember_url(sent.chat.id, sent.message_id, url)
        return

    if _shutdown.is_set():
        bot.reply_to(message, "♻️ Бот перезапускается. Отправь ссылку ещё раз через минуту.")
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
                for uid in [u for u, t in _last_probe.items() if now - t > 3600]:
                    del _last_probe[uid]
    if too_fast:
        bot.reply_to(message, "⏳ Не так быстро, подожди пару секунд и отправь ссылку ещё раз.")
        return

    sent = bot.reply_to(message, "🔎 Смотрю, какие качества доступны...")
    threading.Thread(target=show_menu, args=(sent, url), daemon=True).start()


def show_menu(sent, url):
    """Проверка форматов может занять до минуты, поэтому идёт в своём потоке."""
    global _pending_probes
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
    remember_url(sent.chat.id, sent.message_id, url, bool(info and info.get("portrait")))
    try:
        bot.edit_message_text(
            text, chat_id=sent.chat.id, message_id=sent.message_id,
            reply_markup=markup, parse_mode="HTML",
        )
    except Exception:
        log.exception("Не удалось показать меню")


def _is_download_callback(call):
    data = call.data or ""
    return data in ("dl_video", "dl_audio") or re.fullmatch(r"dl_q\d{3,4}", data) is not None


@bot.callback_query_handler(func=_is_download_callback)
def process_download(call):
    chat_id = call.message.chat.id
    prompt_id = call.message.message_id
    user_id = call.from_user.id
    link = get_link(chat_id, prompt_id)

    if _shutdown.is_set():
        bot.answer_callback_query(call.id, "Бот перезапускается. Попробуй ещё раз через минуту.", show_alert=True)
        return
    if not link:
        bot.answer_callback_query(call.id, "Ссылка устарела. Отправь её ещё раз.")
        return
    url = link["url"]
    dim = "width" if link.get("portrait") else "height"

    if call.data == "dl_audio":
        kind, height = "dl_audio", None
    elif call.data == "dl_video":
        kind, height = "dl_video", TARGET_HEIGHT
    else:
        kind, height = "dl_video", int(call.data[4:])

    key = (chat_id, prompt_id, call.data)
    with _in_progress_lock:
        if key in _in_progress:
            bot.answer_callback_query(call.id, "Уже обрабатываю, подожди немного.")
            return
        _in_progress.add(key)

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
                return
            cache_drop(url, mode)
            stat_inc("requests")  # уйдёт в обычную очередь ниже
            answered = True
        else:
            answered = False

        with _queue_lock:
            if _user_jobs[user_id] >= MAX_USER_JOBS:
                reason = f"У тебя уже {MAX_USER_JOBS} загрузки в работе. Дождись их завершения."
            elif job_queue.qsize() >= MAX_QUEUE:
                reason = "Сейчас очень много запросов. Попробуй через несколько минут."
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
                text = f"🕒 Ты в очереди, впереди {ahead - HEAVY_SLOTS + 1}. Начну, как только освобожусь."
            else:
                text = "⏳ Начинаю обработку..."
            status = bot.send_message(chat_id, text)
        except Exception:
            with _queue_lock:
                _user_jobs[user_id] -= 1
            raise
        global _job_counter
        job = {
            "chat_id": chat_id, "status": status, "url": url, "kind": kind,
            "height": height, "dim": dim, "user_id": user_id, "key": key,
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


def run_job(job):
    chat_id, status, url = job["chat_id"], job["status"], job["url"]
    kind, height, dim = job["kind"], job["height"], job["dim"]
    workdir = None
    sem_1080 = heavy_1080 if (kind == "dl_video" and height and height >= 1000) else None
    try:
        if sem_1080:
            if not sem_1080.acquire(blocking=False):
                set_status(status, "🕒 Сейчас уже скачивается другое 1080p, жду своей очереди...")
                sem_1080.acquire()
        set_status(status, "⏳ Скачиваю...")

        os.makedirs(DOWNLOAD_ROOT, exist_ok=True)
        workdir = tempfile.mkdtemp(dir=DOWNLOAD_ROOT)

        if is_tiktok(url):
            deliver_tiktok(chat_id, status, url, kind, workdir, height)
        else:
            deliver_generic(chat_id, status, url, kind, workdir, height, dim)

        stat_inc("ok")
        delete_status(status)
    except UserError as e:
        stat_inc("errors")
        set_status(status, str(e))
        if "Не удалось" in str(e):
            notify_admin(f"⚠️ {e}\n{url}")
    except Exception:
        stat_inc("errors")
        log.exception("Ошибка при обработке %s", url)
        set_status(status, "❌ Что-то пошло не так при отправке. Попробуй ещё раз позже.")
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
        set_status(job["status"], "♻️ Бот обновляется, загрузка не успела закончиться. Отправь ссылку ещё раз через минуту.")
    _shutdown_done.set()


def handle_sigterm(signum, frame):
    if _shutdown.is_set():
        return
    _shutdown.set()
    threading.Thread(target=graceful_shutdown, daemon=True).start()


def setup_commands():
    try:
        bot.set_my_commands([
            BotCommand("start", "🚀 Перезапустить бота"),
            BotCommand("help", "❓ Как пользоваться"),
            BotCommand("donate", "☕ Поддержать проект"),
        ])
    except Exception:
        log.exception("Не удалось установить команды бота")


if __name__ == "__main__":
    shutil.rmtree(DOWNLOAD_ROOT, ignore_errors=True)
    os.makedirs(DOWNLOAD_ROOT, exist_ok=True)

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
        _shutdown_done.wait(30)   # даём graceful_shutdown договорить, потом выходим
