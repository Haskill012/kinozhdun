"""Bind an approved DeepSeek/Vasily export to its exact bytes and TMDB title."""
import hashlib
import json
from pathlib import Path

VOICE = "vasily"
PROFILE = (VOICE, "livetts", "sales", 1)
FORMATS = {"premiere", "news", "story"}


def receipt(path):
    return Path(str(path) + ".quality.json")


def fingerprint(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def record(path, edition, kind, ident, *, guide=False):
    if edition not in FORMATS or not ident:
        raise ValueError("Unapproved short format or missing TMDB id")
    data = [1, "deepseek", VOICE, edition, kind, int(ident), guide, fingerprint(path)]
    receipt(path).write_text(json.dumps(data), encoding="utf8")


def approved(path, kind, ident, *, guide=False, editions=FORMATS):
    try:
        data = json.loads(receipt(path).read_text(encoding="utf8"))
        return (isinstance(data, list) and len(data) == 8 and data[3] in FORMATS
                and data[3] in editions and data == [
                    1, "deepseek", VOICE, data[3], kind, int(ident), guide, fingerprint(path)])
    except (ValueError, TypeError, OSError):
        return False
