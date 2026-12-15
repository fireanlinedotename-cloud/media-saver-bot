"""Оповещение владельцу, если бот массово не справляется (обычно это значит, что сайт что-то поменял)."""
import threading
import time
from collections import Counter, deque

# Ошибки, в которых виноват не человек (закрытое видео, слишком длинный ролик и т.п.), а сервер или сайт
SYSTEM_ERRORS = {
    "err_timeout", "err_no_program", "err_youtube", "err_cant_compress", "err_compress_long",
    "err_still_big", "fail_compress", "fail_file", "fail_audio_extract", "fail_photos", "fail_video_get",
    "fail_duration", "fail_split", "fail_split_size", "fail_dl", "unexpected",
}


class FailureMonitor:
    """Помнит исходы загрузок за последнее время. Когда системных сбоев много, возвращает текст тревоги,
    но не чаще одного раза за cooldown секунд."""

    def __init__(self, window=3600, min_jobs=6, ratio=0.5, cooldown=3 * 3600):
        self.window, self.min_jobs, self.ratio, self.cooldown = window, min_jobs, ratio, cooldown
        self._events = deque()          # (время, сбой ли, сайт, ключ ошибки)
        self._last_alert = None
        self._lock = threading.Lock()

    def record(self, error_key, host, now=None):
        """error_key: None для успеха, иначе ключ ошибки. Ошибки не по вине сервера в счёт не идут."""
        now = time.time() if now is None else now
        if error_key is not None and error_key not in SYSTEM_ERRORS:
            return None
        with self._lock:
            self._events.append((now, error_key is not None, host or "?", error_key))
            while self._events and now - self._events[0][0] > self.window:
                self._events.popleft()
            total = len(self._events)
            fails = [e for e in self._events if e[1]]
            if total < self.min_jobs or len(fails) / total < self.ratio:
                return None
            if self._last_alert is not None and now - self._last_alert < self.cooldown:
                return None
            self._last_alert = now
            hosts = Counter(e[2] for e in fails).most_common(3)
            reasons = Counter(e[3] for e in fails).most_common(3)
            return (
                f"🚨 Много сбоев: {len(fails)} из {total} загрузок за последний час.\n"
                f"Сайты: {', '.join(f'{h} ({n})' for h, n in hosts)}\n"
                f"Причины: {', '.join(f'{k} ({n})' for k, n in reasons)}\n"
                "Обычно это значит, что сайт изменился: обнови yt-dlp (перезапуск на Render) или проверь cookies. "
                "Следующее такое сообщение придёт не раньше чем через несколько часов."
            )
