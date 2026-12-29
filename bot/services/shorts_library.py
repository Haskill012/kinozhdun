"""Match source videos with original audio by TMDB type and id, never by a loose title."""
from pathlib import Path
import os
import logging
import re

LOG = logging.getLogger(__name__)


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
    """Accept explicitly music-free trailers. A missing track field alone proves nothing."""
    if not info or any(info.get(k) for k in ("track", "artists", "artist", "album", "is_live")):
        return False
    label = r"(?:no music|without music|dialogue only|sound effects only|sfx only|без музыки|только диалоги|только звуковые эффекты)"
    title = str(info.get("title") or "")
    if re.search(r"(?i)(?:^|[|:(\[–—-])\s*"+label+r"\s*(?:$|[|)\]–—-])", title):
        return True
    return bool(re.search(r"(?im)^\s*(?:(?:audio|звук)\s*:\s*)?"+label+r"[.!]?\s*$",
                          str(info.get("description") or "")))


def fetch(url, destination):
    from . import evening_trailer as video
    from .premiere_trailer import HD_TRAILER_FORMAT
    from .shorts_director import check_bed
    from .magazine import reject
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError
    if not re.fullmatch(r"https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}", url):
        return False
    opts = dict(quiet=True, no_warnings=True, noplaylist=True, skip_download=True,
                socket_timeout=10, retries=1, extractor_retries=1)
    if source := os.getenv("SHORTS_YOUTUBE_SOURCE"):
        opts["source_address"] = source
    try:
        with YoutubeDL(opts) as downloader:
            info = downloader.extract_info(url, download=False)
        if not has_original_effects(info) or info.get("id") != url[-11:]:
            reject("online:"+url, 168)
            return False
        if video.download_trailer(url, destination, format_selector=HD_TRAILER_FORMAT):
            check_bed(destination)
            return True
    except (DownloadError, OSError, ValueError, RuntimeError) as exc:
        LOG.warning("Trailer %s failed (%s)", url[-11:], type(exc).__name__)
    reject("online:"+url, 6)
    return False


def premiere_source(kind, ident, work):
    from . import evening_trailer as video
    from .magazine import blocked, MSK
    from datetime import datetime
    from itertools import islice
    from tempfile import TemporaryDirectory
    keys, _ = blocked()
    item = dict(id=ident, premiere=True)
    try:
        links = video.trailer_urls(kind, item, str(datetime.now(MSK).date()))
        for url in islice((u for u in links if "online:"+u not in keys), 3):
            with TemporaryDirectory(dir=work) as tmp:
                path = Path(tmp)/"source.mp4"
                if fetch(url, path):
                    return path.replace(work/"trailer_hd.mp4")
    except (RuntimeError, OSError, ValueError):
        return None
    return None
