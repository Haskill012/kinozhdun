"""Content gate for unattended trailer shorts."""
import json
import re

_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_PROMO = re.compile(
    r"^(?:смотрите|смотри|подпишитесь|подпишись|не пропусти(?:те)?|"
    r"поставь(?:те)?|включи(?:те)?|введи(?:те)?|добавь(?:те)?|"
    r"скоро(?: в кино)?|описание (?:отсутствует|недоступно)|"
    r"подробности (?:скоро|позже)|трейлер\b|премьера\b|дата выхода\b)"
    r"(?:\b|$)", re.IGNORECASE
)


def story_sentences(title, overview):
    if not isinstance(overview, str):
        return []
    title_words = set(_WORD.findall((title or "").casefold()))
    text = " ".join(overview.split())
    parts = re.split(r"(?<=[.!?…])\s+|\s*[|•]\s*", text)
    out = []
    for part in parts:
        phrase = part.strip(' «»"“”')
        words = _WORD.findall(phrase.casefold())
        if len(words) >= 4 and len(set(words) - title_words) >= 3 and not _PROMO.match(phrase):
            out.append(phrase)
    return out


def post_overview(post):
    direct = getattr(post, "overview", None)
    if isinstance(direct, str) and direct.strip():
        return direct
    try:
        payload = json.loads(getattr(post, "payload", None) or "{}")
    except (TypeError, ValueError):
        return None
    return payload.get("overview") if isinstance(payload, dict) else None


def story_caption(text):
    """Keep real story words visible even when the source sentence is long."""
    words = text.split()
    return " ".join(words[:12]).rstrip(",;:…") + ("…" if len(words) > 12 else "")
