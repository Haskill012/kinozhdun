"""Find and verify trailer sources by TMDB type and id, never by a loose title."""
from dataclasses import dataclass
from pathlib import Path
import logging
import os
import re

LOG = logging.getLogger(__name__)

READY = "ready"
INVALID_URL = "invalid_url"
IDENTITY_MISMATCH = "identity_mismatch"
SOURCE_RESTRICTED = "rights_or_access_restricted"
SOURCE_UNAVAILABLE = "source_unavailable"
TECHNICAL_UNAVAILABLE = "technical_unavailable"
FORMAT_UNAVAILABLE = "format_unavailable"
AUDIO_MISSING = "audio_missing"
AUDIO_TOO_QUIET = "audio_too_quiet"
DOWNLOAD_FAILED = "download_failed"

MUSIC_TAGS = ("track", "artists", "artist", "album", "is_live")
REASON_LABELS = {
    READY: "готов",
    INVALID_URL: "недопустимая ссылка",
    IDENTITY_MISMATCH: "не совпал идентификатор видео",
    SOURCE_RESTRICTED: "ограничение доступа источника",
    SOURCE_UNAVAILABLE: "источник недоступен",
    TECHNICAL_UNAVAILABLE: "техническая недоступность",
    FORMAT_UNAVAILABLE: "нет подходящего Full HD формата",
    AUDIO_MISSING: "нет аудиопотока",
    AUDIO_TOO_QUIET: "звук отсутствует или слишком тихий",
    DOWNLOAD_FAILED: "ошибка загрузки",
}

# Only conclusive failures receive a long cooldown. A temporary network failure
# must not hide a usable trailer for a week.
COOLDOWN_HOURS = {
    IDENTITY_MISMATCH: 168,
    SOURCE_RESTRICTED: 168,
    SOURCE_UNAVAILABLE: 168,
    FORMAT_UNAVAILABLE: 168,
    AUDIO_MISSING: 168,
    AUDIO_TOO_QUIET: 168,
    TECHNICAL_UNAVAILABLE: 6,
    DOWNLOAD_FAILED: 6,
}

_MUSIC_FREE_LABEL = re.compile(
    r"(?i)(?:^|[|:(\[–—-])\s*(?:no music|without music|dialogue only|sound effects only|"
    r"sfx only|без музыки|только диалоги|только звуковые эффекты)\s*(?:$|[|)\]–—-])"
)


@dataclass(frozen=True)
class FetchResult:
    """Outcome of a source fetch without equating missing metadata with a ban."""
    ok: bool
    reason: str = READY
    detail: str = ""
    metadata: str = ""

    def __bool__(self):
        return self.ok


def classify_metadata(info):
    """Describe what YouTube metadata says about music; never treat it as a licence."""
    if not isinstance(info, dict) or not info:
        return "missing"
    if any(info.get(key) for key in MUSIC_TAGS):
        return "music_tags"
    text = "\n".join((str(info.get("title") or ""), str(info.get("description") or "")))
    return "music_free_label" if _MUSIC_FREE_LABEL.search(text) else "unknown"


def classify_source_error(error):
    """Separate explicit access restrictions and missing sources from transient errors."""
    text = str(error).casefold()
    if any(marker in text for marker in (
            "private video", "video is private", "members-only", "members only", "join this channel",
            "not made this video available in your country", "not available in your country",
            "blocked it in your country", "sign in to confirm your age", "confirm your age",
            "age-restricted", "copyright claim", "copyrighted", "copyright grounds",
            "authentication is required", "login required")):
        return SOURCE_RESTRICTED
    if any(marker in text for marker in (
            "video unavailable", "this video has been removed", "removed by the uploader",
            "no longer available", "does not exist", "account associated with this video has been terminated",
            "http error 404", "has been terminated")):
        return SOURCE_UNAVAILABLE
    if any(marker in text for marker in (
            "requested format is not available", "no video formats found", "no audio formats found",
            "requested merging of multiple formats")):
        return FORMAT_UNAVAILABLE
    return TECHNICAL_UNAVAILABLE


def _remember_rejection(url, reason):
    hours = COOLDOWN_HOURS.get(reason, 0)
    if not hours:
        return
    from .magazine import reject
    reject("online:" + url, hours)


def _failed(url, reason, detail="", metadata="", *, remember=True):
    clean = " ".join(str(detail).split())[:240]
    if remember:
        _remember_rejection(url, reason)
    LOG.warning("Trailer %s rejected: %s%s", str(url)[-11:], reason, f" ({clean})" if clean else "")
    return FetchResult(False, reason, clean, metadata)


def index():
    root = Path(os.getenv("SHORTS_LIBRARY", "/app/output/shorts-library"))
    paths = [*root.glob("tmdb-*/*.mp4"),
             *Path("/app/output/trailer-subtitles/work").glob("tmdb-*/trailer.mp4")]
    result = {}
    for path in sorted(paths):
        match = re.fullmatch(r"tmdb-(movie|tv)-(\d+)(?:-[a-zA-Z0-9_-]{11})?", path.parent.name)
        if match and path.is_file() and path.stat().st_size >= 100_000:
            kind, ident = match.groups()
            result.setdefault((kind, int(ident)), []).append(path)
    return result


def discover(feeds, seen, recent, titles, keys):
    """Search TMDB independently of the contents of the local cache."""
    from . import evening_trailer as video
    from .evening_delivery import franchise
    from shared.audience import exclusion_reason, is_readable_title
    found = {}
    for kind, query in feeds:
        count = 0
        for page in range(1, 4):
            try:
                result = video.tmdb("discover/"+kind, language="ru-RU", page=page,
                                    include_adult="false", sort_by="popularity.desc", **query)
            except (ValueError, OSError, RuntimeError):
                LOG.warning("TMDB discovery unavailable for %s", kind)
                break
            for row in result.get("results", []):
                ident = row.get("id")
                title = row.get("name" if kind == "tv" else "title") or ""
                if (not ident or ident in seen[kind] or (kind,ident) in found
                        or f"catalog:{kind}:{ident}" in keys or row.get("adult")
                        or title in titles or franchise(title) in recent or not is_readable_title(title)
                        or not re.search("[А-Яа-яЁё]", title) or len(row.get("overview") or "") < 105
                        or exclusion_reason(dict(row, media_type=kind, title=title))):
                    continue
                found[kind, ident] = []
                count += 1
                if count >= 8:
                    break
            if count >= 8 or page >= result.get("total_pages", 1):
                break
    LOG.info("TMDB discovery: %d new candidates", len(found))
    return found


def has_original_effects(info):
    """Whether metadata explicitly offers an audio stream.

    Track, artist and album tags describe the advertised soundtrack, not a
    restriction and not whether the audio is audible. Missing format details
    are unknown, so callers must still download and measure the actual file.
    This returns False only when every known format explicitly has no audio.
    """
    if not isinstance(info, dict) or not info:
        return False
    formats = info.get("formats")
    if isinstance(formats, list) and formats:
        return any(
            isinstance(fmt, dict) and
            (fmt.get("acodec") is None or str(fmt.get("acodec")).casefold() != "none")
            for fmt in formats
        )
    return str(info.get("acodec") or "").casefold() != "none"


def fetch(url, destination):
    from . import evening_trailer as video
    from .premiere_trailer import HD_TRAILER_FORMAT
    from .shorts_director import ShortTrailer, check_bed
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError
    if not re.fullmatch(r"https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}", url):
        return _failed(url, INVALID_URL, "ожидается официальная ссылка YouTube из TMDB", remember=False)
    opts = dict(quiet=True, no_warnings=True, noplaylist=True, skip_download=True,
                socket_timeout=10, retries=1, extractor_retries=1)
    if source := os.getenv("SHORTS_YOUTUBE_SOURCE"):
        opts["source_address"] = source
    try:
        with YoutubeDL(opts) as downloader:
            info = downloader.extract_info(url, download=False)
    except (DownloadError, OSError, ValueError, RuntimeError) as exc:
        return _failed(url, classify_source_error(exc), f"{type(exc).__name__}: {exc}")
    if not isinstance(info, dict) or info.get("id") != url[-11:]:
        return _failed(url, IDENTITY_MISMATCH, "метаданные не подтверждают id видео")
    metadata = classify_metadata(info)
    if metadata == "unknown":
        LOG.info("Trailer %s has no music label; checking the actual soundtrack", url[-11:])
    elif metadata == "music_tags":
        LOG.info("Trailer %s has soundtrack tags; checking the actual soundtrack", url[-11:])
    if not has_original_effects(info):
        return _failed(url, AUDIO_MISSING, "в метаданных нет ни одного формата с аудио", metadata)
    try:
        downloaded = video.download_trailer(url, destination, format_selector=HD_TRAILER_FORMAT)
    except (DownloadError, OSError, ValueError, RuntimeError) as exc:
        return _failed(url, classify_source_error(exc), f"{type(exc).__name__}: {exc}", metadata)
    if not downloaded:
        return _failed(url, DOWNLOAD_FAILED, "yt-dlp не сохранил файл", metadata)
    try:
        check_bed(destination)
    except ShortTrailer as exc:
        # check_bed raises ShortTrailer(ValueError) for missing, silent or too
        # quiet audio. That is a property of this downloaded file, not metadata.
        return _failed(url, AUDIO_TOO_QUIET, str(exc), metadata)
    except (OSError, RuntimeError) as exc:
        return _failed(url, TECHNICAL_UNAVAILABLE, f"{type(exc).__name__}: {exc}", metadata)
    return FetchResult(True, READY, "", metadata)


def premiere_source(kind, ident, work):
    from . import evening_trailer as video
    from .magazine import blocked, MSK
    from datetime import datetime
    from itertools import islice
    from tempfile import TemporaryDirectory
    keys, _ = blocked()
    item = dict(id=ident, premiere=True)
    outcome = None
    try:
        links = video.trailer_urls(kind, item, str(datetime.now(MSK).date()))
        for url in islice((u for u in links if "online:"+u not in keys), 3):
            with TemporaryDirectory(dir=work) as tmp:
                path = Path(tmp)/"source.mp4"
                outcome = fetch(url, path)
                if outcome:
                    return path.replace(work/"trailer_hd.mp4")
                LOG.info("Premiere source %s/%s: next after %s", kind, ident, outcome.reason)
    except (RuntimeError, OSError, ValueError):
        return None
    if outcome is not None:
        LOG.info("Premiere source %s/%s unavailable: %s", kind, ident, outcome.reason)
    return None
