from datetime import date, datetime, timedelta
import json
import sqlite3
import time

import pytest

from bot.services import magazine as m, shorts_stock as stock, shorts_writer as writer


def test_budget_resets_and_warns_once(tmp_path, monkeypatch):
    monkeypatch.setenv("SHORTS_USAGE_DB", str(tmp_path/"director.sqlite3"))
    monkeypatch.delenv("SHORTS_MONTHLY_ATTEMPTS", raising=False)
    assert writer.budget()[:2] == (0, 350)
    writer.ledger().touch()
    writer.budget()
    with sqlite3.connect(writer.ledger()) as db:
        db.execute("INSERT INTO scripts VALUES (1,'past',NULL)")
        db.executemany("INSERT INTO scripts VALUES (?, 'new', NULL)", [(int(time.time()),)]*245)
    assert writer.budget(True) == (245, 350, 0, 70)
    assert writer.budget(True)[3] is None
    assert "new" in m.blocked()[1]
    with pytest.raises(ValueError, match="cooldown"):
        writer.reviewed({"title":"new"})
    m.reject("trailer", 168)
    assert "trailer" in m.blocked()[0]
    assert writer.budget()[0] == 245


def test_repair_json():
    assert writer.parse_reply('\x60\x60\x60json\n{"title":"a\nb"}\n\x60\x60\x60') == {"title":"a\nb"}
    with pytest.raises(ValueError):
        writer.parse_reply("[1]")


def test_target_and_priority():
    now = datetime(2026,12,29,18,30)
    goals = list(stock.plan(now))
    assert len(set(goals)) == 12
    assert goals[0] == ("story", now.date())
    assert goals[1] == ("premiere", date(2026,12,30))
    assert [kind for kind, _ in m.sources("fresh", now.date())] == ["movie","tv"]
    assert m.score({}, 1, 4, 20, True) > m.score({}, 45, 0, 20, True)
    assert m.score(dict(popularity=100, overview="a"*500), 0, 5, 20, True) == 100


def test_stock_filters_old_and_changed_dates(tmp_path, monkeypatch):
    monkeypatch.setattr(stock, "ROOT", tmp_path)
    monkeypatch.setattr(m, "ready", lambda *args: True)
    today = date(2026,12,29)
    seen = {"movie": set(), "tv":set()}
    for mode in ("fresh", "premiere"):
        folder = tmp_path/f"{today}_{mode}"/"item"
        folder.mkdir(parents=True)
        data = dict(item=dict(media_type="movie", id=4, title="Кит", release="2026-12-01"),
                    card=dict(edition="story" if mode == "fresh" else mode))
        (folder/"magazine.json").write_text(json.dumps(data))
        assert not stock.take(mode, seen, set(), today)
        data["item"]["release"] = str(today)
        (folder/"magazine.json").write_text(json.dumps(data))
        monkeypatch.setattr(m.video,"tmdb",lambda *a, **kw: {"release_date":"2027-01-03"})
        assert bool(stock.take(mode, seen, set(), today)) == (mode == "fresh")
        assert not stock.take(mode, seen, {"кит"}, today)


def test_no_second_spend_after_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("SHORTS_USAGE_DB", str(tmp_path/"db"))
    writer.ledger().touch()
    monkeypatch.setattr(writer,"budget",lambda: (350,350,0,None))
    monkeypatch.setattr(m,"candidates",lambda *a: pytest.fail("unexpected download"))
    assert m.build(tmp_path, "story", {}, set(), date.today()) is None


def test_sequel_needs_earlier_release(monkeypatch):
    today = date(2026,12,29)
    parts = []
    monkeypatch.setattr(m.video, "tmdb", lambda *a, **kw: {"parts": parts})
    item = dict(id=123, release_date="2027-01-10", belongs_to_collection={"id": 17})
    assert not m.sequel(item, today)
    parts.append(dict(id=1, release_date="2024-01-01"))
    assert m.sequel(item, today) == {"collection":17, "day":"2027-01-10"}


def test_story_distribution():
    today = date(2026,12,29)
    votes = [next(m.sources("story", today+timedelta(days=i)))[1]["vote_count.gte"] for i in range(10)]
    assert [votes.count(v) for v in (5,30,80,120)] == [4,3,2,1]


def test_invitation_repairs():
    assert not m.valid_invite("Введи название в КиноЖдун и узнай о новых сериалах.")
    assert not m.valid_invite("Подпишись на КиноЖдун и следи за новинками каждый день.")
    options = m.spare_invites([])
    assert len(options) > writer.HISTORY_SIZE
    assert all(m.valid_invite(line) for line in options)
    assert len({tuple(writer.tokens(line)[:3]) for line in options}) == len(options)


def test_real_audio_required(tmp_path):
    sound = tmp_path/"source.wav"
    m.director.ff("-f","lavfi","-i","anullsrc","-t",2,sound)
    with pytest.raises(m.director.ShortTrailer):
        m.director.check_bed(sound)
    m.director.ff("-f","lavfi","-i","sine=frequency=470","-t",2,sound)
    assert -30 < m.director.check_bed(sound) < -10
    silent = tmp_path/"source.mp4"
    m.director.ff("-f","lavfi","-i","color=size=64x64","-an","-t",1,silent)
    with pytest.raises(m.director.ShortTrailer):
        m.director.check_bed(silent)


def test_library_matching(tmp_path, monkeypatch):
    from bot.services import shorts_library
    monkeypatch.setenv("SHORTS_LIBRARY", str(tmp_path))
    paths = []
    for name in ("tmdb-movie-17", "tmdb-tv-17", "unknown-17"):
        folder = tmp_path/name
        folder.mkdir()
        path = folder/"source.mp4"
        path.write_bytes(bytes(100001))
        paths.append(path)
    mapping = shorts_library.index()
    assert mapping["movie",17] == [paths[0]]
    assert mapping["tv",17] == [paths[1]]
    assert not any(paths[2] in files for files in mapping.values())


def test_short_narration_keeps_natural_speed():
    clips = [bytes(12*96000), bytes(13*96000)]
    assert m.director.speech_length(clips, compact=True) is clips
    with pytest.raises(ValueError):
        m.director.speech_length(clips)


def test_premiere_invite_does_not_repeat_date():
    options = m.compatible_endings(m.INVITES, "Премьера 21 января.")
    assert options and all("премье" not in line for line in options)


def test_discovery_without_local_media(monkeypatch, tmp_path):
    from bot.services import shorts_library as lib
    from bot.services.premiere_trailer import HD_TRAILER_FORMAT
    import yt_dlp
    today = date(2026,12,29)
    row = dict(id=343, title="Морской ветер", overview="Новый фильм о море. "*12,
               original_language="ru", vote_count=15, release_date="2027-01-01",
               production_companies=[dict(name="Кино")])
    def tmdb(path, **kwargs):
        if path == "discover/movie":
            assert kwargs["primary_release_date.lte"] == "2027-03-29"
            return {"results":[row]}
        if path == "movie/343":
            return row
        if path == "movie/343/videos":
            return dict(results=[dict(official=True, site="YouTube", type="Trailer", key="xxxxxxxxxxx")])
        return {}
    class Downloader:
        def __init__(self, opts):
            assert opts["skip_download"]
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def extract_info(self, url, download):
            assert not download
            return dict(id=url[-11:], title="Official Trailer", artist="Композитор", track="Main Theme",
                        formats=[dict(acodec="mp4a.40.2", vcodec="avc1.640028")])
    def download(url, path, format_selector):
        assert url.endswith("xxxxxxxxxxx") and format_selector == HD_TRAILER_FORMAT
        assert "+ba" in format_selector
        path.write_bytes(b"test")
        return True
    def render(item, trailer, work, today):
        assert trailer.read_bytes() == b"test"
        return item
    monkeypatch.setattr(lib,"index",lambda:{})
    monkeypatch.setattr(m.video,"tmdb",tmdb)
    monkeypatch.setattr(m.video,"download_trailer",download)
    monkeypatch.setattr(yt_dlp,"YoutubeDL",Downloader)
    monkeypatch.setattr(m.director,"check_bed",lambda *a: -18)
    monkeypatch.setattr(m,"render",render)
    monkeypatch.setenv("SHORTS_USAGE_DB",str(tmp_path/"budget.db"))
    result = m.build(tmp_path, "premiere", {"tv":set(),"movie":set()},set(),today)
    assert result["id"] == 343
    assert not list(tmp_path.rglob("*.mp4"))
    assert lib.premiere_source("movie",343,tmp_path).read_bytes() == b"test"


def test_metadata_does_not_gate_actual_sound():
    from bot.services.shorts_library import classify_metadata, has_original_effects
    music = dict(title="Official Trailer", artist="Композитор", track="Main Theme", album="OST",
                 formats=[dict(acodec="mp4a.40.2", vcodec="avc1.640028")])
    assert has_original_effects(music)
    assert classify_metadata(music) == "music_tags"
    assert has_original_effects(dict(title="Official Trailer"))
    assert classify_metadata(dict(title="Official Trailer")) == "unknown"
    assert classify_metadata(dict(title="Тизер — без музыки")) == "music_free_label"
    assert not has_original_effects(dict(title="Official Trailer",
                                         formats=[dict(acodec="none", vcodec="avc1.640028")]))


def test_cached_trailer_not_removed_on_failure(tmp_path, monkeypatch):
    path = tmp_path/"source.mp4"
    path.write_bytes(b"source")
    monkeypatch.setattr(m,"candidates",lambda *a:[(dict(id=2,media_type="tv"),path)])
    def skip(*args):
        raise m.director.ShortTrailer("too short")
    monkeypatch.setattr(m,"render",skip)
    monkeypatch.setenv("SHORTS_USAGE_DB",str(tmp_path/"budget.db"))
    assert not m.build(tmp_path,"news",{},set(),date.today())
    assert path.read_bytes() == b"source"
