import ipaddress
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import requests
import telebot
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
YTDLP_TIMEOUT = 600
FFMPEG_TIMEOUT = 900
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

# Одновременно выполняем не больше 3 тяжёлых задач (скачивание/ffmpeg)
heavy_slots = threading.BoundedSemaphore(3)


class UserError(Exception):
    """Ошибка, текст которой безопасно показать пользователю."""


# --- Хранилище ссылок: ключ = (chat_id, id сообщения с кнопками) ---
_urls = OrderedDict()
_urls_lock = threading.Lock()
_URLS_MAX = 1000

_in_progress = set()
_in_progress_lock = threading.Lock()


def remember_url(chat_id, message_id, url):
    with _urls_lock:
        _urls[(chat_id, message_id)] = url
        while len(_urls) > _URLS_MAX:
            _urls.popitem(last=False)


def get_url(chat_id, message_id):
    with _urls_lock:
        return _urls.get((chat_id, message_id))


# --- Мини-сервер для Render / UptimeRobot ---
class SimpleHandler(BaseHTTPRequestHandler):
    def _respond(self, with_body):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        if with_body:
            self.wfile.write(b"Bot is running!")

    def do_GET(self):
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


def explain_ytdlp_error(stderr):
    text = (stderr or "").lower()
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


def ytdlp_base_cmd(workdir):
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-warnings",
        "--restrict-filenames",
        "--socket-timeout", "30",
        "--retries", "3",
        "--max-filesize", "500M",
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

    audio_bps = 96_000
    video_bps = int(TARGET_BYTES * 8 / duration) - audio_bps
    if video_bps < 120_000:
        raise UserError("❌ Видео слишком длинное: в 50 МБ (лимит Telegram для ботов) оно не помещается.")

    height = 720 if video_bps >= 1_200_000 else 480 if video_bps >= 500_000 else 360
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


def send_video_file(chat_id, path):
    with open(path, "rb") as f:
        bot.send_video(chat_id, f, supports_streaming=True, timeout=300)


def send_audio_file(chat_id, path):
    with open(path, "rb") as f:
        bot.send_audio(chat_id, f, timeout=300)


# --- Сценарии скачивания ---
def deliver_tiktok(chat_id, status, url, kind, workdir):
    data = get_tiktok_data(url)
    if not data:
        # tikwm.com недоступен (часто блокирует серверы хостингов) - пробуем yt-dlp
        log.info("tikwm не дал данных, пробую yt-dlp для %s", url)
        deliver_generic(chat_id, status, url, kind, workdir)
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


def deliver_generic(chat_id, status, url, kind, workdir):
    if not is_public_url(url):
        raise UserError("❌ Эта ссылка недоступна для скачивания.")

    cmd = ytdlp_base_cmd(workdir)
    if kind == "dl_audio":
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "5"]
    else:
        cmd += [
            "-f", "bv*+ba/b",
            "-S", "res:720,vcodec:h264,acodec:aac",
            "--merge-output-format", "mp4",
        ]
    cmd += ["--", url]

    proc = run_cmd(cmd, YTDLP_TIMEOUT)
    if proc.returncode != 0:
        log.error("yt-dlp код %s для %s: %s", proc.returncode, url, (proc.stderr or "")[-1500:])

    if kind == "dl_audio":
        path = pick_output(workdir, (".mp3",))
        if not path:
            raise UserError(explain_ytdlp_error(proc.stderr))
        if os.path.getsize(path) > MAX_UPLOAD_BYTES:
            raise UserError("❌ Аудио больше 50 МБ: Telegram не позволяет ботам отправлять такие файлы.")
        set_status(status, "📤 Отправляю аудио...")
        send_audio_file(chat_id, path)
        return

    path = pick_output(workdir)
    if not path:
        raise UserError(explain_ytdlp_error(proc.stderr))
    path = ensure_fits(path, workdir, lambda: set_status(status, "⚙️ Файл больше 50 МБ. Сжимаю видео..."))
    set_status(status, "📤 Отправляю видео...")
    send_video_file(chat_id, path)


# --- Обработчики Telegram ---
@bot.message_handler(commands=["start"])
def send_welcome(message):
    bot.reply_to(
        message,
        "👋 <b>Привет! Я твой универсальный загрузчик.</b>\n\n"
        "Отправь мне ссылку на видео (TikTok, VK, YouTube), "
        "и я скачаю его, сконвертирую в MP3 или соберу карусель фото!\n\n"
        "💡 <i>Совет:</i> меня можно вызывать прямо в любом чате: <code>@имя_бота ссылка</code>",
        parse_mode="HTML",
    )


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


@bot.message_handler(content_types=["text"])
def handle_message(message):
    url = extract_url(message.text)
    if not url:
        if message.chat.type == "private":
            bot.reply_to(message, "Пожалуйста, отправь корректную ссылку на видео.")
        return

    markup = InlineKeyboardMarkup()
    markup.add(
        InlineKeyboardButton("🎬 Видео / Фото", callback_data="dl_video"),
        InlineKeyboardButton("🎵 MP3 (Аудио)", callback_data="dl_audio"),
    )
    sent = bot.reply_to(
        message,
        "🎯 <b>Выбери формат для скачивания:</b>",
        reply_markup=markup,
        parse_mode="HTML",
    )
    remember_url(sent.chat.id, sent.message_id, url)


@bot.callback_query_handler(func=lambda call: call.data in ("dl_video", "dl_audio"))
def process_download(call):
    chat_id = call.message.chat.id
    prompt_id = call.message.message_id
    url = get_url(chat_id, prompt_id)

    if not url:
        bot.answer_callback_query(call.id, "Ссылка устарела. Отправь её ещё раз.")
        return

    key = (chat_id, prompt_id, call.data)
    with _in_progress_lock:
        if key in _in_progress:
            bot.answer_callback_query(call.id, "Уже обрабатываю, подожди немного.")
            return
        _in_progress.add(key)

    bot.answer_callback_query(call.id)

    status = None
    workdir = None
    slot_taken = False
    try:
        status = bot.send_message(chat_id, "⏳ Начинаю обработку...")

        if not heavy_slots.acquire(blocking=False):
            set_status(status, "🕒 Много запросов, ты в очереди...")
            heavy_slots.acquire()
        slot_taken = True
        set_status(status, "⏳ Скачиваю...")

        os.makedirs(DOWNLOAD_ROOT, exist_ok=True)
        workdir = tempfile.mkdtemp(dir=DOWNLOAD_ROOT)

        if is_tiktok(url):
            deliver_tiktok(chat_id, status, url, call.data, workdir)
        else:
            deliver_generic(chat_id, status, url, call.data, workdir)

        delete_status(status)
    except UserError as e:
        if status:
            set_status(status, str(e))
    except Exception:
        log.exception("Ошибка при обработке %s", url)
        if status:
            set_status(status, "❌ Что-то пошло не так при отправке. Попробуй ещё раз позже.")
    finally:
        if slot_taken:
            heavy_slots.release()
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        with _in_progress_lock:
            _in_progress.discard(key)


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


def setup_commands():
    try:
        bot.set_my_commands([
            BotCommand("start", "🚀 Перезапустить бота"),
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

    log.info("Бот запущен")
    bot.infinity_polling(
        allowed_updates=["message", "callback_query", "inline_query"],
        timeout=20,
        long_polling_timeout=30,
    )
