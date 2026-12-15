"""Название, исполнитель и обложка для аудио (из info.json, который пишет yt-dlp)."""
import json
import os


def _clip(text, n=64):
    text = " ".join(str(text or "").split())
    return text[:n] or None


def meta_from_info(info):
    """(название, исполнитель) из словаря info.json. Исполнитель: artist/artists, иначе канал без « - Topic»."""
    info = info or {}
    title = info.get("track") or info.get("title")
    artists = info.get("artists")
    performer = info.get("artist") or (", ".join(artists) if isinstance(artists, list) and artists else None)
    performer = performer or info.get("uploader") or info.get("channel")
    if performer and performer.endswith(" - Topic"):
        performer = performer[: -len(" - Topic")]
    return _clip(title), _clip(performer)


def read_meta(workdir):
    """Ищет *.info.json в рабочей папке. Возвращает (название, исполнитель, длительность) или пустые значения."""
    try:
        for name in sorted(os.listdir(workdir)):
            if name.endswith(".info.json"):
                with open(os.path.join(workdir, name), encoding="utf-8") as f:
                    info = json.load(f)
                title, performer = meta_from_info(info)
                duration = info.get("duration")
                return title, performer, int(duration) if duration else None
    except (OSError, ValueError, TypeError):
        pass
    return None, None, None


def find_cover(workdir):
    """Путь к картинке-обложке (jpg), которую скачал yt-dlp, или None."""
    try:
        for name in sorted(os.listdir(workdir)):
            if name.lower().endswith((".jpg", ".jpeg")):
                return os.path.join(workdir, name)
    except OSError:
        pass
    return None
