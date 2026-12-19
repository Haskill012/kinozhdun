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


def test_translate_maps_and_falls_back(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")

    def fake_request(url, auth, body):
        payload = {"choices": [{"message": {"content": json.dumps(
            {"lines": [{"i": 0, "text": "Привет"}]}, ensure_ascii=False)}}]}
        return json.dumps(payload, ensure_ascii=False).encode()

    monkeypatch.setattr(t, "request", fake_request)
    lines = [("слово один",), ("оригинал два",)]
    result = t.translate([[0, 1, "First line"], [1, 2, "Second line"]],
                         {"title": "Фильм"})
    assert result[0] == "Привет"
    assert result[1] == "Second line"


def test_translate_rejects_broken_response(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")

    def fake_request(url, auth, body):
        payload = {"choices": [{"message": {"content": '{"lines": []}'}}]}
        return json.dumps(payload).encode()

    monkeypatch.setattr(t, "request", fake_request)
    with pytest.raises(ValueError):
        t.translate([[0, 1, "First line"], [1, 2, "Second line"]],
                    {"title": "Фильм"})


def test_polish_falls_back_for_missing(monkeypatch):
    monkeypatch.setattr(t, "deepseek_api_key", lambda: "sk-test")

    def fake_request(url, auth, body):
        payload = {"choices": [{"message": {"content": json.dumps(
            {"lines": [{"i": 0, "gender": "female"}, {"i": 1, "gender": "male"}]},
            ensure_ascii=False)}}]}
        return json.dumps(payload, ensure_ascii=False).encode()

    monkeypatch.setattr(t, "request", fake_request)
    result = t.polish([[0, 1, "I saw it"], [1, 2, "He came"]],
                      {0: "Я видел это", 1: "Он пришёл"}, {"title": "Фильм", "cast": []})
    assert result[0] == "Я видела это"
    assert result[1] == "Он пришёл"


def test_feminize_deterministic():
    assert t.feminize("Я видел это раньше") == "Я видела это раньше"
    assert t.feminize("Он сказал, что был рад") == "Он сказала, что была рада"
    assert t.feminize("Смысл не ясен") == "Смысл не ясен"
    assert t.feminize("Я испугался и вернулся.") == "Я испугалась и вернулась."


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


def test_cluster_texts_merges_same_text():
    hits = [
        {"t": 1.0, "box": (100, 200, 300, 40), "text": "JUNE 12", "score": 0.9},
        {"t": 3.5, "box": (102, 202, 300, 40), "text": "JUNE 12", "score": 0.8},
        {"t": 6.0, "box": (500, 500, 200, 30), "text": "Other", "score": 0.9},
    ]
    clusters = t.cluster_texts(hits, 10.0)
    assert len(clusters) == 2
    merged = next(c for c in clusters if c["text"] == "JUNE 12")
    assert merged["start"] <= 1.0 and merged["end"] >= 3.5


def test_filter_clusters_drops_small_and_brand_zone():
    clusters = [
        {"start": 0, "end": 5, "box": (50, 40, 300, 30), "text": "TITLE", "score": 0.9},
        {"start": 0, "end": 5, "box": (100, 200, 30, 20), "text": "SMALL", "score": 0.9},
        {"start": 0, "end": 5, "box": (100, 200, 300, 40), "text": "IN CINEMAS", "score": 0.9},
    ]
    kept = t.filter_clusters(clusters, 1920, 1080)
    assert [c["text"] for c in kept] == ["IN CINEMAS"]


def test_overlay_events_escape_text():
    clusters = [{"start": 1.0, "end": 3.0, "box": (100, 200, 300, 40)}]
    events = t.overlay_events(clusters, {0: "В кино {с 12}"}, 1920, 1080)
    assert len(events) == 2
    assert "\\p1" in events[0]
    assert "В кино с 12" in events[1]
    assert "{с 12}" not in events[1]
    assert "\\pos" in events[1]


def test_journal_persists(tmp_path):
    journal = t.Journal(tmp_path)
    journal.record({"youtube_key": "abc123def45", "title": "Тест"})
    reloaded = t.Journal(tmp_path)
    assert "abc123def45" in reloaded.seen()
    assert (tmp_path / "journal.json").is_file()
