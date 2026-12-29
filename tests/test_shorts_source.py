from datetime import date
import shutil

import pytest
from yt_dlp.utils import DownloadError

from bot.services import magazine as m
from bot.services import shorts_director as director
from bot.services import shorts_library as lib
from bot.services.premiere_trailer import HD_TRAILER_FORMAT


URL = "https://www.youtube.com/watch?v=xxxxxxxxxxx"


def real_media(path, *, audio):
    args = ["-f", "lavfi", "-i", "color=size=320x180:rate=30"]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    args += ["-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    args += ["-c:a", "aac"] if audio else ["-an"]
    director.ff(*args, path)


class Downloader:
    def __init__(self, info=None, error=None):
        self.info = info
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download):
        assert download is False
        if self.error:
            raise self.error
        return self.info(url)


def test_ordinary_tagged_official_trailer_reaches_real_audio_check(tmp_path, monkeypatch):
    import yt_dlp
    source = tmp_path/"audible.mp4"
    real_media(source, audio=True)
    calls = []
    rejected = []
    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: Downloader(lambda url: dict(
        id=url[-11:], title="Official Trailer", artist="Композитор", track="Main Theme", album="OST",
        formats=[dict(acodec="mp4a.40.2", vcodec="avc1.640028")])))
    monkeypatch.setattr(m, "reject", lambda key, hours: rejected.append((key, hours)))

    def download(url, path, format_selector):
        calls.append((url, format_selector))
        shutil.copyfile(source, path)
        return True

    monkeypatch.setattr(m.video, "download_trailer", download)
    destination = tmp_path/"downloaded.mp4"
    outcome = lib.fetch(URL, destination)
    assert outcome
    assert outcome.reason == lib.READY
    assert outcome.metadata == "music_tags"
    assert calls == [(URL, HD_TRAILER_FORMAT)] and "+ba" in calls[0][1]
    assert destination.stat().st_size > 1000
    assert rejected == []


def test_missing_metadata_is_attempted_but_silent_download_is_cached(tmp_path, monkeypatch):
    import yt_dlp
    source = tmp_path/"silent.mp4"
    real_media(source, audio=False)
    rejected = []
    monkeypatch.setattr(m, "reject", lambda key, hours: rejected.append((key, hours)))
    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: Downloader(
        lambda url: dict(id=url[-11:], title="Official Trailer")))
    calls = []

    def download(url, path, format_selector):
        calls.append(format_selector)
        shutil.copyfile(source, path)
        return True

    monkeypatch.setattr(m.video, "download_trailer", download)
    outcome = lib.fetch(URL, tmp_path/"downloaded.mp4")
    assert not outcome
    assert outcome.reason == lib.AUDIO_TOO_QUIET
    assert outcome.metadata == "unknown"
    assert calls == [HD_TRAILER_FORMAT]
    assert rejected == [("online:" + URL, 168)]


def test_explicitly_video_only_metadata_is_not_downloaded(tmp_path, monkeypatch):
    import yt_dlp
    rejected = []
    monkeypatch.setattr(m, "reject", lambda key, hours: rejected.append((key, hours)))
    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: Downloader(lambda url: dict(
        id=url[-11:], title="Official Trailer",
        formats=[dict(acodec="none", vcodec="avc1.640028")])))
    monkeypatch.setattr(m.video, "download_trailer",
                        lambda *a, **k: pytest.fail("video-only source must not be downloaded"))
    outcome = lib.fetch(URL, tmp_path/"never.mp4")
    assert outcome.reason == lib.AUDIO_MISSING
    assert outcome.metadata == "unknown"
    assert rejected == [("online:" + URL, 168)]


@pytest.mark.parametrize("message,reason,hours", [
    ("ERROR: [youtube] Video is private", lib.SOURCE_RESTRICTED, 168),
    ("ERROR: The uploader has not made this video available in your country", lib.SOURCE_RESTRICTED, 168),
    ("ERROR: [youtube] Video unavailable", lib.SOURCE_UNAVAILABLE, 168),
    ("ERROR: Requested format is not available", lib.FORMAT_UNAVAILABLE, 168),
    ("ERROR: Unable to download webpage: timed out", lib.TECHNICAL_UNAVAILABLE, 6),
])
def test_source_failures_are_classified_and_cached_by_cause(tmp_path, monkeypatch, message, reason, hours):
    import yt_dlp
    rejected = []
    monkeypatch.setattr(m, "reject", lambda key, value: rejected.append((key, value)))
    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: Downloader(error=DownloadError(message)))
    outcome = lib.fetch(URL, tmp_path/"never.mp4")
    assert not outcome and outcome.reason == reason
    assert rejected == [("online:" + URL, hours)]


def test_failed_source_is_not_cached_and_next_candidate_is_tried(tmp_path, monkeypatch):
    first, second = "https://www.youtube.com/watch?v=aaaaaaaaaaa", "https://www.youtube.com/watch?v=bbbbbbbbbbb"
    items = [dict(id=1, title="Первый", media_type="movie"),
             dict(id=2, title="Второй", media_type="movie")]
    monkeypatch.setattr(m, "candidates", lambda *args: list(zip(items, [first, second])))
    outcomes = iter([lib.FetchResult(False, lib.TECHNICAL_UNAVAILABLE, "timeout"),
                     lib.FetchResult(True, lib.READY, metadata="unknown")])
    monkeypatch.setattr(lib, "fetch", lambda *args: next(outcomes))
    tried = []

    def render(item, *args):
        tried.append(item["id"])
        return item

    monkeypatch.setattr(m, "render", render)
    seen = {"movie": set(), "tv": set()}
    assert m.build(tmp_path, "story", seen, set(), date.today()) == items[1]
    assert tried == [2]
    assert seen["diagnostics"]["неподходящих или недоступных дорожек"] == 1
    assert seen["diagnostics"]["исходники: техническая недоступность"] == 1
    assert seen["diagnostics"]["метаданные: музыка не указана"] == 1
