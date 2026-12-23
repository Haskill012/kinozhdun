"""Регрессионные тесты рубрики «Трейлеры с субтитрами» (без сети)."""

import json
import subprocess

import pytest

from bot.services import trailer_subtitles as t
from bot.services.evening_trailer import encoder


@pytest.fixture(scope="module")
def sample_clip(tmp_path_factory):
    """Двухсекундный тестовый клип с видео и звуком."""
    out = tmp_path_factory.mktemp("media") / "sample.mp4"
    subprocess.run(
        [encoder(), "-nostdin", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=black:s=640x360:d=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
         str(out)], check=True, timeout=120)
    return out


def test_probe_reads_media(sample_clip):
    info = t.probe(sample_clip)
    assert info is not None
    assert info["width"] == 640 and info["height"] == 360
    assert 1.5 <= info["seconds"] <= 2.5
    assert info["audio"] is True


def test_gate_accepts_good_lines():
    meta = {"seconds": 120.0, "height": 1080, "audio": True}
    lines = [[i * 3.0, i * 3.0 + 2.0, "word " * 6] for i in range(8)]
    assert t.gate(meta, lines) == ""


def test_gate_rejects_duration_and_gaps():
    short = {"seconds": 20.0, "height": 1080, "audio": True}
    lines = [[i * 3.0, i * 3.0 + 2.0, "word " * 6] for i in range(8)]
    assert "duration" in t.gate(short, lines)
    lowres = {"seconds": 120.0, "height": 480, "audio": True}
    assert "height" in t.gate(lowres, lines)


def test_gate_rejects_thin_recognition():
    meta = {"seconds": 120.0, "height": 1080, "audio": True}
    lines = [[i, i + 1.0, "a"] for i in range(4)]
    reason = t.gate(meta, lines)
    assert "lines" in reason or "words" in reason


def test_ass_subtitles_escapes_and_brands():
    lines = [(1.0, 2.5, "Hello world"), (2.5, 4.0, "Second line here")]
    translated = {0: "Привет мир", 1: "Вторая строка {bad}"}
    text = t.ass_subtitles(lines, translated, 5.0)
    assert "[Events]" in text
    assert t.BRAND in text
    assert "Привет мир" in text
    assert "Вторая строка bad" in text
    assert "{bad}" not in text
    assert "Dialogue:" in text


def test_translate_retries_missing_and_maps(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")
    calls = {"n": 0}

    def fake_request(url, auth, body):
        calls["n"] += 1
        rows = [{"i": 0, "text": "Привет"}]
        if calls["n"] > 1:
            assert "не хватало строк [1]" in body["messages"][0]["content"]
            rows.append({"i": 1, "text": "Вторая строка"})
        payload = {"choices": [{"message": {"content": json.dumps(
            {"lines": rows}, ensure_ascii=False)}}]}
        return json.dumps(payload, ensure_ascii=False).encode()

    monkeypatch.setattr(t, "request", fake_request)
    result = t.translate([[0, 1, "First line"], [1, 2, "Second line"]],
                         {"title": "Фильм"})
    assert result[0] == "Привет"
    assert result[1] == "Вторая строка"
    assert calls["n"] == 2


def test_translate_rejects_broken_response(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")

    def fake_request(url, auth, body):
        payload = {"choices": [{"message": {"content": '{"lines": []}'}}]}
        return json.dumps(payload).encode()

    monkeypatch.setattr(t, "request", fake_request)
    with pytest.raises(ValueError):
        t.translate([[0, 1, "First line"], [1, 2, "Second line"]],
                    {"title": "Фильм"})


def test_translate_repairs_only_missing_line(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")
    calls = []

    def fake_request(url, auth, body):
        calls.append(body)
        if len(calls) <= 2:
            rows = [{"i": 0, "text": "Привет"}]
        else:
            payload = json.loads(body["messages"][1]["content"])
            assert payload["lines"] == [
                {"i": 1, "text": "Second line", "before": "First line"}]
            rows = [{"i": 1, "text": "Вторая строка"}]
        content = json.dumps({"lines": rows}, ensure_ascii=False)
        return json.dumps({"choices": [{"message": {"content": content}}]},
                          ensure_ascii=False).encode()

    monkeypatch.setattr(t, "request", fake_request)
    result = t.translate([[0, 1, "First line"], [1, 2, "Second line"]],
                         {"title": "Фильм"})
    assert result == {0: "Привет", 1: "Вторая строка"}
    assert len(calls) == 3


def test_context_brief_returns_context_and_sends_lines(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")
    captured = {}

    def fake_request(url, auth, body):
        captured["body"] = body
        payload = {"choices": [{"message": {"content": json.dumps(
            {"context": "Краткий разбор"}, ensure_ascii=False)}}]}
        return json.dumps(payload, ensure_ascii=False).encode()

    monkeypatch.setattr(t, "request", fake_request)
    context = t.context_brief([[0, 1, "I saw it"]],
                              {"title": "Фильм", "genres": ["Ужасы"]})
    assert context == "Краткий разбор"
    user = json.loads(captured["body"]["messages"][1]["content"])
    assert user["lines"] == [{"i": 0, "text": "I saw it"}]
    assert user["genres"] == ["Ужасы"]


def test_polish_returns_edited_text_and_falls_back_for_missing(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")
    captured = {}

    def fake_request(url, auth, body):
        captured["body"] = body
        payload = {"choices": [{"message": {"content": json.dumps(
            {"lines": [{"i": 0, "text": "Я это увидела"},
                       {"i": 1, "text": "Он пришёл"}]}, ensure_ascii=False)}}]}
        return json.dumps(payload, ensure_ascii=False).encode()

    monkeypatch.setattr(t, "request", fake_request)
    result = t.polish([[0, 1, "I saw it"], [1, 2, "He came"]],
                      {0: "Я видел это", 1: "Он пришёл"},
                      {"title": "Фильм", "cast": []}, "контекст")
    assert result[0] == "Я это увидела"
    assert result[1] == "Он пришёл"
    user = json.loads(captured["body"]["messages"][1]["content"])
    assert user["context"] == "контекст"


def test_translate_screen_texts_maps(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")

    def fake_request(url, auth, body):
        payload = {"choices": [{"message": {"content": json.dumps(
            {"translations": [{"i": 0, "text": "В кино с 12 июня"}]}, ensure_ascii=False)}}]}
        return json.dumps(payload, ensure_ascii=False).encode()

    monkeypatch.setattr(t, "request", fake_request)
    result = t.translate_screen_texts(["In theaters June 12", "MARVEL STUDIOS"],
                                      {"title": "Фильм"})
    assert result[0] == "В кино с 12 июня"
    assert result[1] == "MARVEL STUDIOS"


def test_frame_observations_joins_lines():
    hits = [
        {"t": 1.0, "box": (100, 300, 200, 40), "text": "NAOMI", "score": 0.9},
        {"t": 1.0, "box": (100, 360, 200, 40), "text": "SCOTT", "score": 0.9},
        {"t": 1.0, "box": (50, 40, 300, 30), "text": "BRAND", "score": 0.9},
    ]
    obs = t.frame_observations(hits)
    assert obs[0]["text"] == "NAOMI SCOTT"
    assert obs[0]["key"] == "naomiscott"


def test_frame_observations_drops_side_signs():
    hits = [
        {"t": 1.0, "box": (846, 263, 139, 53), "text": "WHATIF", "score": 0.9},
        {"t": 1.0, "box": (786, 309, 249, 67), "text": "THE MAP", "score": 0.9},
        {"t": 1.0, "box": (391, 311, 195, 50), "text": "STATION", "score": 0.9},
        {"t": 1.0, "box": (1728, 443, 38, 19), "text": "CFFEE", "score": 0.8},
    ]
    obs = t.frame_observations(hits)
    assert obs[0]["text"] == "WHATIF THE MAP"


def test_screen_events_merges_identical_consecutive():
    segments = [
        {"start": 1.0, "end": 2.0, "text": "ONE"},
        {"start": 2.1, "end": 3.0, "text": "ONE"},
        {"start": 5.0, "end": 6.0, "text": "TWO"},
    ]
    translated = {0: "Один", 1: "Один", 2: "Два"}
    events = t.screen_events(segments, translated, 10.0)
    assert len(events) == 2
    assert "Один" in events[0] and "Два" in events[1]


def test_screen_segments_merge_and_gap():
    obs = [
        {"t": 0.0, "key": "hello", "text": "Hello"},
        {"t": 1.0, "key": "hello", "text": "Hello"},
        {"t": 2.0, "key": "", "text": ""},
        {"t": 3.0, "key": "hello", "text": "Hello"},
        {"t": 6.0, "key": "", "text": ""},
        {"t": 9.0, "key": "bye", "text": "Bye"},
    ]
    segs = t.screen_segments(obs, 20.0)
    assert len(segs) == 2
    assert segs[0]["start"] == 0.0 and segs[0]["end"] >= 4.0
    assert segs[1]["text"] == "Bye"


def test_screen_events_uses_bottom_zone_and_skips_untranslated():
    segments = [
        {"start": 0.0, "end": 2.0, "text": "NAOMI SCOTT", "key": "naomiscott"},
        {"start": 3.0, "end": 4.0, "text": "MARVEL STUDIOS", "key": "marvelstudios"},
        {"start": 5.0, "end": 6.0, "text": "RACMM", "key": "racmm"},
    ]
    translated = {0: "Наоми Скотт", 1: "MARVEL STUDIOS", 2: ""}
    events = t.screen_events(segments, translated, 10.0)
    assert len(events) == 1
    assert ",Screen," in events[0]
    assert "\\pos" not in events[0] and "\\p1" not in events[0]
    assert "Наоми Скотт" in events[0]


def test_wrap_screen_splits_long_text():
    lines = t._wrap_screen("А ЧТО ЕСЛИ БЫ ВЫ СМОГЛИ ВЕРНУТЬСЯ В ПРОШЛОЕ?", 24)
    assert len(lines) >= 2 and all(len(line) <= 24 for line in lines)


def test_journal_persists(tmp_path):
    journal = t.Journal(tmp_path)
    journal.record({"youtube_key": "abc123def45", "title": "Тест"})
    reloaded = t.Journal(tmp_path)
    assert "abc123def45" in reloaded.seen()
    assert (tmp_path / "journal.json").is_file()


def test_is_upcoming_rejects_released_and_unknown():
    from datetime import date

    today = date(2026, 12, 22)
    assert t.is_upcoming({"release_date": "2026-12-23"}, today) is True
    assert t.is_upcoming({"release_date": "2026-12-22"}, today) is False
    assert t.is_upcoming({"release_date": "2026-07-29"}, today) is False
    assert t.is_upcoming({"release_date": ""}, today) is False
    assert t.is_upcoming({"release_date": "кривая-дата"}, today) is False


def test_discover_only_upcoming_with_fresh_trailer(monkeypatch):
    from datetime import date, timedelta

    today = date.today()
    recent = (today - timedelta(days=1)).isoformat() + "T10:00:00.000Z"
    old = (today - timedelta(days=100)).isoformat() + "T10:00:00.000Z"

    def trailer(key, published):
        return {"official": True, "site": "YouTube", "type": "Trailer",
                "key": key, "published_at": published}

    def fake_tmdb(path, **params):
        if path.endswith("/changes"):
            return {"results": []}
        if path == "discover/movie":
            # TMDB Discover ждёт параметры с точками — с подчёркиваниями он их молча
            # игнорирует и отдаёт уже вышедшие фильмы.
            assert "primary_release_date.gte" in params
            assert "primary_release_date_gte" not in params
            if params.get("page") == 1:
                return {"results": [{"id": 1}, {"id": 2}, {"id": 3}],
                        "total_pages": 1}
            return {"results": [], "total_pages": 1}
        if path == "movie/1":
            return {"title": "Будущий фильм",
                    "release_date": (today + timedelta(days=30)).isoformat()}
        if path == "movie/2":
            return {"title": "Уже вышел",
                    "release_date": (today - timedelta(days=1)).isoformat()}
        if path == "movie/3":
            return {"title": "Будущий фильм со старым трейлером",
                    "release_date": (today + timedelta(days=30)).isoformat()}
        if path == "movie/1/videos":
            return {"results": [trailer("AAAAAAAAAA1", recent)]}
        if path == "movie/2/videos":
            return {"results": [trailer("AAAAAAAAAA2", recent)]}
        if path == "movie/3/videos":
            return {"results": [trailer("AAAAAAAAAA3", old)]}
        if path.endswith("/credits"):
            return {"cast": []}
        return {}

    monkeypatch.setattr(t, "tmdb", fake_tmdb)
    items = list(t.discover_candidates(set(), 3))
    assert [item["detail"]["tmdb_id"] for item in items] == [1]
    assert items[0]["trailer"]["key"] == "AAAAAAAAAA1"


def test_discover_tv_only_fresh_seasons_and_skips_talk(monkeypatch):
    from datetime import date, timedelta

    today = date.today()
    recent = (today - timedelta(days=2)).isoformat() + "T10:00:00.000Z"
    seasons_meta = {
        10: [{"season_number": 3, "air_date": (today - timedelta(days=10)).isoformat()}],
        11: [{"season_number": 1, "air_date": (today - timedelta(days=400)).isoformat()}],
        12: [{"season_number": 5, "air_date": (today + timedelta(days=5)).isoformat()}],
    }

    def fake_tmdb(path, **params):
        if path == "trending/tv/week":
            return {"results": [
                {"id": 10, "genre_ids": [18]},
                {"id": 11, "genre_ids": [18]},
                {"id": 12, "genre_ids": [10767]},  # ток-шоу — сразу мимо
                {"id": 13, "genre_ids": [18]},
            ]}
        if path in ("trending/tv/day", "trending/movie/week", "trending/movie/day"):
            return {"results": []}
        if path == "discover/movie":
            return {"results": [], "total_pages": 1}
        if path == "discover/tv":
            return {"results": [], "total_pages": 1}
        for tid in (10, 11, 12, 13):
            if path == f"tv/{tid}":
                return {"name": f"Сериал {tid}", "first_air_date": "2020-01-01",
                        "seasons": seasons_meta[tid]}
            if path == f"tv/{tid}/videos":
                if tid == 13:
                    # У этого сериала нет свежего трейлера
                    return {"results": []}
                return {"results": [{"official": True, "site": "YouTube",
                                     "type": "Teaser", "key": f"TVKEY{tid:05d}".ljust(11, "A"),
                                     "published_at": recent}]}
            if path == f"tv/{tid}/credits":
                return {"cast": []}
        return {}

    monkeypatch.setattr(t, "tmdb", fake_tmdb)
    items = list(t.discover_candidates(set(), 3))
    # 10 — свежий сезон; 12 — ток-шоу (отсеяно); 11 — старый сезон; 13 — нет трейлера.
    assert [item["detail"]["tmdb_id"] for item in items] == [10]
    assert items[0]["trailer"]["type"] == "Teaser"


def test_discover_picks_one_main_trailer_per_title(monkeypatch):
    from datetime import date, timedelta

    today = date.today()
    recent = (today - timedelta(days=1)).isoformat() + "T10:00:00.000Z"
    old = (today - timedelta(days=100)).isoformat() + "T10:00:00.000Z"

    def fake_tmdb(path, **params):
        if path == "discover/movie":
            return {"results": [{"id": 7}], "total_pages": 1}
        if path == "discover/tv":
            return {"results": [], "total_pages": 1}
        if path.startswith("trending/"):
            return {"results": []}
        if path == "movie/7":
            return {"title": "Фильм-7",
                    "release_date": (today + timedelta(days=30)).isoformat()}
        if path == "movie/7/videos":
            return {"results": [
                {"official": True, "site": "YouTube", "type": "Teaser",
                 "key": "TEASERAAAA1", "name": "TV Spot", "size": 1080,
                 "published_at": recent},
                {"official": True, "site": "YouTube", "type": "Trailer",
                 "key": "TRAILERAAA1", "name": "Official Trailer", "size": 2160,
                 "published_at": recent},
                {"official": True, "site": "YouTube", "type": "Trailer",
                 "key": "OLDKEYAAAA1", "name": "Old Trailer", "size": 2160,
                 "published_at": old},
            ]}
        if path == "movie/7/credits":
            return {"cast": []}
        return {}

    monkeypatch.setattr(t, "tmdb", fake_tmdb)
    items = list(t.discover_candidates(set(), 3))
    assert len(items) == 1
    assert items[0]["trailer"]["key"] == "TRAILERAAA1"
    assert items[0]["sibling_keys"] == ["TEASERAAAA1"]


def test_journal_remember_skipped(tmp_path):
    journal = t.Journal(tmp_path)
    journal.record({"youtube_key": "MAINKEYAAAA", "title": "Тест"})
    journal.remember_skipped(["SIBLINGAAAA", "MAINKEYAAAA"])
    assert {"MAINKEYAAAA", "SIBLINGAAAA"} <= t.Journal(tmp_path).seen()


def test_caption_new_heading_and_hook():
    from bot.services import trailer_publish as tp

    text = tp.caption({"title": "Тест", "tmdb_id": 1, "media_type": "movie",
                       "caption_hook": "Живое описание."})
    assert text.startswith("🔥 <b>Тест</b> — уже с русскими субтитрами")
    assert "Живое описание." in text
    assert "Официальный трейлер" not in text
    assert "Смотреть трейлер:" in text


def test_trailer_hook_parses_response(monkeypatch):
    from bot.services import trailer_publish as tp
    from bot.services import shorts_writer, youtube_scene

    monkeypatch.setattr(shorts_writer, "api_key", lambda: "sk-test")

    def fake_request(url, auth, body):
        content = json.dumps({"hook": "Живое описание."}, ensure_ascii=False)
        return json.dumps({"choices": [{"message": {"content": content}}]},
                          ensure_ascii=False).encode()

    monkeypatch.setattr(youtube_scene, "request", fake_request)
    assert tp.trailer_hook({"title": "Фильм"}) == "Живое описание."
