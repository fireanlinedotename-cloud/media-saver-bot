"""Серверная часть Змейки: проверка подписи Telegram и приём рекордов."""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

MAX_SCORE = 21 * 21 - 3        # больше очков на поле 21x21 набрать нельзя
MAX_BODY = 4096
SUBMIT_COOLDOWN = 2.0          # не чаще одной отправки в 2 секунды от человека
_last_submit = {}


def verify_init_data(init_data, token, max_age=86400, now=None):
    """Проверяет initData мини-приложения по алгоритму Telegram. Возвращает словарь user или None."""
    try:
        pairs = dict(parse_qsl(init_data or "", keep_blank_values=True))
        got = pairs.pop("hash", "")
        if not got:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if (now or time.time()) - int(pairs.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(pairs.get("user", "null"))
        return user if isinstance(user, dict) and isinstance(user.get("id"), int) else None
    except (ValueError, TypeError):
        return None


def clean_name(user):
    name = (user.get("first_name") or user.get("username") or "Игрок").strip()
    return (name or "Игрок")[:20]


def submit_score(store, token, body, now=None):
    """Возвращает (HTTP-статус, словарь ответа)."""
    now = now or time.time()
    if len(body) > MAX_BODY:
        return 413, {"error": "too big"}
    try:
        payload = json.loads(body.decode("utf-8"))
        score = int(payload["score"])
        init_data = payload["initData"]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return 400, {"error": "bad request"}
    user = verify_init_data(init_data, token, now=now)
    if not user:
        return 403, {"error": "bad signature"}
    if not 0 <= score <= MAX_SCORE:
        return 400, {"error": "bad score"}
    uid = user["id"]
    if now - _last_submit.get(uid, 0) < SUBMIT_COOLDOWN:
        return 429, {"error": "too fast"}
    _last_submit[uid] = now
    if len(_last_submit) > 5000:
        for k in [k for k, v in _last_submit.items() if now - v > 3600]:
            del _last_submit[k]
    store.score_submit(uid, clean_name(user), score, now)
    return 200, {"top": top_list(store), "best": store.score_of(uid)}


def top_list(store, n=10):
    return [{"name": name, "best": best} for name, best in store.score_top(n)]
