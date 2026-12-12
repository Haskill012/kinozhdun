"""Build or preview a full-screen premiere card using the shared trailer renderer."""

import argparse
from datetime import date
import json
import logging
from pathlib import Path
import re
from tempfile import TemporaryDirectory

if __package__:
    from . import evening_trailer as video
else:
    import evening_trailer as video


MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря")


HD_TRAILER_FORMAT = (
    "bv[height=1080][vcodec^=avc1]+ba[ext=m4a]/b[height=1080][vcodec^=avc1]/"
    "bv[height=1080][vcodec^=vp9]+ba/"
    "bv[height>1080][height<=2160][vcodec!^=av01]+ba/"
    "b[height>=1080][height<=2160][vcodec!^=av01]"
)
logger = logging.getLogger(__name__)


def russian_release(payload, media_type, tmdb_id, *, today=None):
    """Read an explicitly sourced RU date, or look up a future theatrical date in Russia."""
    try:
        if announced := payload.get("ru_release_date"):
            return date.fromisoformat(announced), payload.get("ru_platform")
    except (ValueError, TypeError):
        pass
    if media_type != "movie" or not tmdb_id:
        return None, None
    try:
        regional = video.tmdb(f"movie/{tmdb_id}/release_dates").get("results", [])
    except (RuntimeError, ValueError):
        logger.warning("Не удалось проверить даты российского проката TMDB %s.", tmdb_id)
        return None, None
    today = today or date.today()
    theatrical = []
    for region in regional:
        if region.get("iso_3166_1") != "RU":
            continue
        for entry in region.get("release_dates", []):
            if entry.get("type") not in (2, 3):
                continue
            try:
                day = date.fromisoformat((entry.get("release_date") or "")[:10])
            except ValueError:
                continue
            if day >= today:
                theatrical.append(day)
    return (min(theatrical), "В кино") if theatrical else (None, None)


def post_payload(post):
    try:
        decoded = json.loads(post.payload) if post.payload else None
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def make_card(title, media_type, overview, *, ru_release_date=None, ru_platform=None, season=None):
    """Only explicitly confirmed Russian release metadata may appear in the card or voiceover."""
    is_series = media_type == "tv"
    returning = is_series and season is not None and season > 1
    badge = ("НОВЫЙ СЕЗОН" if returning else "ПРЕМЬЕРА СЕРИАЛА" if season == 1 else "СЕРИАЛ") if is_series else "ПРЕМЬЕРА ФИЛЬМА"
    display_title = f"{title} · {season}-й сезон" if returning else title
    if ru_release_date:
        day = date.fromisoformat(ru_release_date) if isinstance(ru_release_date, str) else ru_release_date
        release = f"{day.day} {MONTHS[day.month - 1]}"
        release_event = "Старт сезона" if returning else "Выход" if is_series and season != 1 else "Премьера"
        release_line = f"{release_event} в России — {release}."
    else:
        release = "Скоро"
        release_line = ""
    sentences = re.split(r"(?<=[.!?])\s+", " ".join((overview or "").split()))
    premise_parts = []
    premise_words = 0
    for sentence in sentences:
        count = len(sentence.split())
        if count < 4:
            continue
        if premise_parts and premise_words + count > 55:
            break
        premise_parts.append(sentence)
        premise_words += count
        if premise_words >= 35 or len(premise_parts) >= 3:
            break
    premise = " ".join(premise_parts)
    has_premise = bool(premise)
    if has_premise:
        words = premise.split()
        teaser = " ".join(words[:13]).rstrip(",;:…")
        if len(words) > 13:
            teaser += "…"
    else:
        premise = display_title + "."
        teaser = f"{display_title}\n{release}"
    spoken_title = f"{title}. Сезон {season}." if returning else f"{title}."
    beats = [
        {"caption": teaser, "speech": premise},
        {"caption": display_title, "speech": " ".join(part for part in (spoken_title, release_line) if part)},
        {"caption": "Не пропусти премьеру", "speech": "Поставь напоминание в Кинождуне, чтобы не пропустить премьеру."},
    ]
    return {
        "title": title, "media_type": media_type, "badge": badge, "release": release,
        "label": (" · ".join(part.upper() for part in ("Россия", ru_platform) if part) if ru_release_date
                  else "СКОРО"),
        "cta": "Поставь напоминание", "beats": beats,
    }


def card_from_post(post):
    overview = getattr(post, "overview", None)
    payload = post_payload(post)
    # post.air_date and post.network can describe overseas releases.
    # Use only metadata explicitly verified for Russia, including for the current season.
    return make_card(
        post.title, post.media_type, overview or payload.get("overview"),
        ru_release_date=payload.get("ru_release_date"), ru_platform=payload.get("ru_platform"),
        season=post.season_number,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--card", required=True, type=Path)
    parser.add_argument("--trailer", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    details = json.loads(args.card.read_text(encoding="utf-8"))
    url = details.pop("trailer_url", None)
    card = make_card(**details)
    with TemporaryDirectory() as directory:
        trailer = args.trailer or (Path(directory) / "trailer.mp4")
        if not args.trailer and (not url or not video.download_trailer(url, trailer, format_selector=HD_TRAILER_FORMAT)):
            raise SystemExit("An official HD trailer is required.")
        duration = video.render(card, trailer, args.output, None)
    print(f"{args.output.resolve()} ({duration:.2f} s)")


if __name__ == "__main__":
    main()
