"""Постоянное хранилище (Postgres, например Neon) для кэша файлов, статистики и рекордов Змейки.
Без DATABASE_URL всё работает в памяти, как раньше: бот не падает, если база недоступна."""
import json
import logging
import sqlite3
import threading

log = logging.getLogger("media-saver-bot")

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS file_cache (url TEXT NOT NULL, mode TEXT NOT NULL, items TEXT NOT NULL,"
    " updated BIGINT NOT NULL, PRIMARY KEY (url, mode))",
    "CREATE TABLE IF NOT EXISTS user_stats (user_id BIGINT PRIMARY KEY, requests BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS snake_scores (user_id BIGINT PRIMARY KEY, name TEXT NOT NULL,"
    " best INTEGER NOT NULL, updated BIGINT NOT NULL)",
    # личная история загрузок: видна только самому человеку (см. /history)
    "CREATE TABLE IF NOT EXISTS user_history (user_id BIGINT NOT NULL, url TEXT NOT NULL, kind TEXT NOT NULL,"
    " ts BIGINT NOT NULL, PRIMARY KEY (user_id, url, kind))",
)
CACHE_TTL_DAYS = 90
HISTORY_KEEP = 10          # сколько последних загрузок хранится на человека
HISTORY_TTL_DAYS = 90


class Store:
    def __init__(self, url=None, sqlite_path=None):
        self.url = url
        self.sqlite_path = sqlite_path
        self.kind = "pg" if url else ("sqlite" if sqlite_path else None)
        self._lock = threading.Lock()   # sqlite не любит параллельную запись

    @property
    def enabled(self):
        return self.kind is not None

    def _connect(self):
        if self.kind == "pg":
            import psycopg2
            return psycopg2.connect(self.url, connect_timeout=8)
        return sqlite3.connect(self.sqlite_path, timeout=5)

    def _run(self, sql, params=(), fetch=False):
        """Выполняет запрос. Любая ошибка базы логируется и даёт None: бот продолжает работать."""
        if not self.enabled:
            return None
        if self.kind == "pg":
            sql = sql.replace("?", "%s")
        try:
            with self._lock:
                conn = self._connect()
                try:
                    cur = conn.cursor()
                    cur.execute(sql, params)
                    rows = cur.fetchall() if fetch else True
                    conn.commit()
                    return rows
                finally:
                    conn.close()
        except Exception as e:
            log.warning("База данных: %s", str(e)[:200])
            return None

    def bg(self, func, *args):
        """Запись в базу не задерживает ответ пользователю."""
        if self.enabled:
            threading.Thread(target=func, args=args, daemon=True).start()

    def init(self, now):
        for sql in SCHEMA:
            self._run(sql)
        self._run("DELETE FROM file_cache WHERE updated < ?", (int(now) - CACHE_TTL_DAYS * 86400,))
        self._run("DELETE FROM user_history WHERE ts < ?", (int(now) - HISTORY_TTL_DAYS * 86400,))

    # --- кэш file_id ---
    def cache_load(self, url, mode):
        rows = self._run("SELECT items FROM file_cache WHERE url = ? AND mode = ?", (url, mode), fetch=True)
        if not rows:
            return None
        try:
            return [tuple(i) for i in json.loads(rows[0][0])]
        except ValueError:
            return None

    def cache_save(self, url, mode, items, now):
        self._run(
            "INSERT INTO file_cache (url, mode, items, updated) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (url, mode) DO UPDATE SET items = excluded.items, updated = excluded.updated",
            (url, mode, json.dumps(items), int(now)),
        )

    def cache_delete(self, url, mode):
        self._run("DELETE FROM file_cache WHERE url = ? AND mode = ?", (url, mode))

    # --- статистика по людям ---
    def stat_add(self, user_id):
        self._run(
            "INSERT INTO user_stats (user_id, requests) VALUES (?, 1) "
            "ON CONFLICT (user_id) DO UPDATE SET requests = user_stats.requests + 1",
            (user_id,),
        )

    def stat_top(self, n=5):
        rows = self._run("SELECT user_id, requests FROM user_stats ORDER BY requests DESC LIMIT ?", (n,), fetch=True)
        return [(int(u), int(r)) for u, r in rows] if rows else []

    # --- рекорды Змейки ---
    def score_submit(self, user_id, name, score, now):
        self._run(
            "INSERT INTO snake_scores (user_id, name, best, updated) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET name = excluded.name, updated = excluded.updated, "
            "best = CASE WHEN excluded.best > snake_scores.best THEN excluded.best ELSE snake_scores.best END",
            (user_id, name, score, int(now)),
        )

    def score_top(self, n=10):
        rows = self._run("SELECT name, best FROM snake_scores ORDER BY best DESC, updated ASC LIMIT ?", (n,), fetch=True)
        return [(str(a), int(b)) for a, b in rows] if rows else []

    def score_of(self, user_id):
        rows = self._run("SELECT best FROM snake_scores WHERE user_id = ?", (user_id,), fetch=True)
        return int(rows[0][0]) if rows else 0

    # --- личная история загрузок ---
    def history_add(self, user_id, url, kind, now):
        self._run(
            "INSERT INTO user_history (user_id, url, kind, ts) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id, url, kind) DO UPDATE SET ts = excluded.ts",
            (user_id, url, kind, int(now)),
        )
        # оставляем только последние HISTORY_KEEP записей этого человека
        self._run(
            "DELETE FROM user_history WHERE user_id = ? AND ts < "
            "(SELECT MIN(ts) FROM (SELECT ts FROM user_history WHERE user_id = ? ORDER BY ts DESC LIMIT ?) AS last_ones)",
            (user_id, user_id, HISTORY_KEEP),
        )

    def history_list(self, user_id, n=HISTORY_KEEP):
        rows = self._run("SELECT url, kind, ts FROM user_history WHERE user_id = ? ORDER BY ts DESC LIMIT ?",
                         (user_id, n), fetch=True)
        return [(str(u), str(k), int(t)) for u, k, t in rows] if rows else []

    def history_clear(self, user_id):
        self._run("DELETE FROM user_history WHERE user_id = ?", (user_id,))
