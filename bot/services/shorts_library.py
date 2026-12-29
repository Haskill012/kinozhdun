"""Match source videos with original audio by TMDB type and id, never by a loose title."""
from pathlib import Path
import os
import re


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
