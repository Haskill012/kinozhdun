from types import SimpleNamespace
import pytest
from bot.services import shorts_director as d, shorts_writer as w
from bot.services.evening_delivery import ranked


def test_title_asterisk_is_silent_only_in_speech(tmp_path):
    calls = []
    def synth(text, profile):
        calls.append(text)
        return bytes(96000)

    beats = [dict(speech="В фильме «Громовержцы*» играет Флоренс Пью."), dict(speech="Финал.")]
    clips = d.narration(synth)(beats)
    words = d.dub(beats, tmp_path / "voice.wav", clips)
    assert calls == ["В фильме «Громовержцы» играет Флоренс Пью.", "Финал."]
    assert words[2][2] == "«Громовержцы*»"


@pytest.mark.parametrize("guide", [False, True])
def test_export_ducks_trailer_during_speech(tmp_path, monkeypatch, guide):
    import numpy as np
    from PIL import Image
    from bot.services import shorts_titles

    source = tmp_path / "source.mp4"
    target = tmp_path / "short.mp4"
    d.ff("-f", "lavfi", "-i", "color=size=320x180:rate=30",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-t", 15, "-c:v", "libx264", "-c:a", "aac", source)
    monkeypatch.setattr(d, "frame_faces", lambda source, starts: [None] * len(starts))
    frame = tmp_path / "000.png"
    Image.new("RGBA", (32, 32)).save(frame)
    monkeypatch.setattr(shorts_titles, "animation", lambda words, duration: frame.read_bytes())
    rate = 48000
    voice = np.zeros(13 * rate, dtype="<i2")
    voice[rate:3*rate] = 9000 * np.sin(2*np.pi*1000*np.arange(2*rate)/rate)
    beats = [dict(speech="Завязка."), dict(speech="Финал.")]
    d.produce(source, "Громовержцы*", beats, target, guide=guide, frames=tmp_path,
              synth=[voice[:5*rate].tobytes(), voice[5*rate:].tobytes()], starts=[[1], [6]])
    pcm = np.frombuffer(d.ff("-i", target, "-ac", 1, "-ar", rate, "-f", "f32le", "-"), "<f4")

    def amplitude(second, hz):
        window = pcm[second*rate:(second+1)*rate]
        return 2 * abs(np.fft.rfft(window)[hz]) / rate

    assert amplitude(2, 1000) > .05
    assert amplitude(4, 440) > .01
    assert amplitude(2, 440) < amplitude(4, 440) / 2
    assert amplitude(7, 440) > .01


def _write_audio(path, values):
    import wave
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        output.writeframes((values * 32767).astype("<i2").tobytes())


def test_verify_mix_requires_real_ducked_background_and_dominant_voice(tmp_path):
    import numpy as np
    seconds = np.arange(4 * 48000) / 48000
    speaking = (seconds >= 1) & (seconds < 2.5)
    voice = np.where(speaking, .22 * np.sin(2*np.pi*1000*seconds), 0)
    bed = np.where(speaking, .02, .05) * np.sin(2*np.pi*440*seconds)
    voice_file, bed_file, final_file = tmp_path/"voice.wav", tmp_path/"bed.wav", tmp_path/"final.wav"
    _write_audio(voice_file, voice)
    _write_audio(bed_file, bed)
    _write_audio(final_file, voice + bed)
    levels = d.verify_mix(final_file, voice_file, bed_file, 4)
    assert levels["bed_in_pauses_db"] > levels["bed_under_voice_db"]
    assert levels["final_voice_db"] > levels["bed_under_voice_db"]

    _write_audio(final_file, voice)
    with pytest.raises(d.ShortTrailer, match="фоновый звук"):
        d.verify_mix(final_file, voice_file, bed_file, 4)

    _write_audio(final_file, bed)
    with pytest.raises(d.ShortTrailer, match="голос диктора"):
        d.verify_mix(final_file, voice_file, bed_file, 4)


def test_vasily_block_timing_and_cache(tmp_path):
    import wave
    calls = []
    pcm = b"\x01\x04" * 48000
    def synth(line, profile):
        assert profile == ("vasily", "livetts", "sales", 1)
        calls.append(line)
        return pcm

    prepare = d.narration(synth)
    beats = [dict(speech=t) for t in ("Один.", "Два.", "Три.", "Четыре.")]
    clips = prepare(beats)
    prepare([*beats[:-1], dict(speech="Пять.")])
    assert calls == ["Один. Два.", "Три. Четыре.", "Три. Пять."]
    path = tmp_path / "voice.wav"
    assert len(d.dub(beats, path, clips)) == 4
    with wave.open(str(path), "rb") as stream:
        assert stream.readframes(stream.getnframes()) == pcm + bytes(210*96) + pcm


def test_vasily_only_splits_provider_length_errors():
    def synth(line, profile):
        if " " in line:
            raise RuntimeError("SpeechKit v3 HTTP 400: Too long text")
        if line == "Ошибка":
            raise RuntimeError("Unauthorized")
        return bytes(96000)

    prepare = d.narration(synth)
    beats = [dict(speech=t) for t in ("Один", "Два", "Три", "Четыре")]
    assert len(prepare(beats)) == 4
    with pytest.raises(RuntimeError, match="Unauthorized"):
        prepare([*beats[:-1], dict(speech="Ошибка")])


def test_cost():
    assert w.price(dict(prompt_tokens=300, completion_tokens=100), False) == pytest.approx(.000105)


def script():
    return [dict(speech=text, shot="face", tone=tone) for text, tone in zip([
        "Ты бы открыл дверь бункера?", "В «Фоллауте» Люси впервые выходит на поверхность.",
        "Она всю жизнь провела под землёй.", "А наверху теперь свои правила.",
        "Как сохранить вежливость, когда вокруг Пустоши?",
        "Подпишись — подберём ещё фантастику на вечер."],
        ["curious", "quiet", "quiet", "tense", "curious", "warm"])]


def test_limits(monkeypatch, tmp_path):
    monkeypatch.setattr(w, "rubric", lambda: "evening")
    monkeypatch.setenv("SHORTS_USAGE_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("SHORTS_MONTHLY_ATTEMPTS", "1")
    beats = script()
    monkeypatch.setattr(w, "write", lambda *a, **kw: dict(beats=beats, usage={}))
    assert w.reviewed(dict(title="Тест")) == beats
    with pytest.raises(ValueError):
        w.reviewed(dict(title="Тест"))


def test_history_rewrite_across_rubrics(monkeypatch, tmp_path):
    monkeypatch.setattr(w, "rubric", lambda: "evening")
    import sqlite3
    path = tmp_path / "director.sqlite3"
    monkeypatch.setenv("SHORTS_USAGE_DB", str(path))
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE scripts (ts INTEGER, title TEXT, usage TEXT)")
        db.execute("INSERT INTO scripts VALUES (0, 'legacy', NULL)")
    seen = []
    def fake(facts, *args, **kwargs):
        seen.append(facts["recent_scripts"])
        beats = script()
        if facts["premiere"]:
            beats = [dict(b, speech=line) for b, line in zip(beats, [
                "Один звук выдаст всю семью.", "В фильме «Тихое место» опасно шуметь.",
                "Даже дети общаются жестами.", "Шорох привлекает монстров.",
                "Как ей сохранить тишину, если дети заплачут?",
                "Добавь в КиноЖдун — напомним о премьере."])]
            if any("повторяет вопрос" in f for f in kwargs.get("feedback", [])):
                beats[4]["speech"] = "Чем отвлечь монстров, если дети заплачут?"
        return dict(beats=beats, usage={})
    monkeypatch.setattr(w, "write", fake)
    first = w.reviewed(dict(title="Фоллаут", premiere=False))
    second = w.reviewed(dict(title="Тихое место", premiere=True))
    assert second[4]["speech"].startswith("Чем отвлечь")
    assert seen[0] == [] and seen[-1] == [[b["speech"] for b in first]]
    with sqlite3.connect(path) as db:
        assert len(w.recent_scripts(db)) == 2
        assert db.execute("SELECT count(*) FROM scripts").fetchone()[0] == 3


def test_repeated_constructions():
    old = [b["speech"] for b in script()]
    old[4] = "Кому довериться, если ресурсы важнее человека?"
    new = old.copy()
    new[4] = "КОМУ же ему довериться, когда дома ждут?"
    new[0] = "Ты бы открыл окно?"
    new[-1] = "Подпишись! Подберем ещё комедию."
    assert len(w.repetition_issues(new, [old])) == 6
    new[4] = "Кому оставить ключи, если пора уходить?"
    assert len(w.repetition_issues(new, [old])) == 5


def test_no_key(monkeypatch):
    monkeypatch.delenv("SHORTS_KEY_FILE", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert not d.direct({}, None, None)


def test_secret_file(tmp_path, monkeypatch):
    secret = tmp_path / "key"
    monkeypatch.setenv("SHORTS_DIRECTOR_ENABLED", "1")
    monkeypatch.setenv("SHORTS_KEY_FILE", str(secret))
    assert not w.enabled()
    secret.write_text("dummy\n")
    assert w.enabled() and w.api_key() == "dummy"


def test_slots_and_source(monkeypatch):
    assert [w.rubric(h) for h in (10, 14, 19)] == ["premiere", "discovery", "evening"]
    monkeypatch.setenv("SHORTS_DIRECTOR_ENABLED", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy")
    assert w.attributed("/?from=vk", SimpleNamespace(id=17)) == "/?from=vk&utm_campaign=short_17"


def test_rank(monkeypatch):
    monkeypatch.setenv("SHORTS_DIRECTOR_ENABLED", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy")
    items = [({"title":"Дюна: часть вторая"}, "a"),
             ({"title":"Шоу","genres":[{"id":10762}]}, "b"), ({"title":"Кит"}, "c")]
    assert list(ranked(items, {"дюна"})) == [items[2]]


def test_shots():
    parts = d.plan([(1, 2, 5, 40, 14), (5, 2, 15, 80, 16)],
                   [{"shot":"action"}, {"shot":"wide"}], [1, 3])
    assert parts == [(5, 1), (1, 2)]


def test_reject_scripts():
    with pytest.raises(ValueError):
        w.validate({"beats":[{"shot":"face","speech":"Смотри если любишь клаустрофобию и борьбу за жизнь"}]*6})
    with pytest.raises(ValueError):
        w.validate({"beats":[{"shot":"face","speech":"http://test.ru привет"}]*6})


def test_separate_sentences():
    from bot.services.shorts_titles import phrases
    assert [p[2] for p in phrases([(0, .3, "Он."), (.3, .4, "Следом")])] == [["Он."], ["Следом"]]


def test_three_drafts_and_edit(monkeypatch):
    calls = []
    def fake(facts, key, **kwargs):
        calls.append(kwargs)
        beats = script()
        if len(calls) == 5:
            beats[-1]["speech"] = "Подпишись, чтобы находить жанровые находки."
        return {"beats": beats, "usage": {}}
    monkeypatch.setattr(w, "write", fake)
    beats, usage = w.editorial({"title": "Фоллаут"})
    assert len(usage) == 6 and beats == script()
    assert len({c["angle"] for c in calls[:3]}) == 3
    assert calls[3]["draft"] == [script()] * 3
    assert calls[4]["polish"] and "повтор" in str(calls[5]["feedback"])


def test_climax_before_cta():
    beats = script()
    assert not w.issues(beats, False)
    beats[-3]["speech"] = "Рискнёшь выйти?"
    assert w.issues(beats, False)
    beats = script()
    for bad in ["Что она выберет, когда привычный мир рушится?", "Ты готов?", "Всё меняется."]:
        beats[-2]["speech"] = bad
        assert w.issues(beats, False)


def test_fallout_review():
    beats = script()
    beats[0]["speech"] = "Девушка покидает бункер спустя двести девятнадцать лет."
    beats[-1]["speech"] = "Подпишись — соберём для тебя подборку постапокалипсиса на вечер."
    assert len(w.issues(beats, False)) >= 2


def test_cta_and_contrast():
    beats = script()
    assert w.issues(beats, True)
    beats[-1]["speech"] = "Добавь в КиноЖдун — напомним о премьере."
    assert not w.issues(beats, True)
    assert w.issues(beats, False)
    assert w.issues([dict(b, tone="warm") for b in beats], True)


def test_denis_takes(monkeypatch):
    import numpy as np
    def tone(freq):
        return (8000*np.sin(np.arange(24000)*freq*2*np.pi/48000)).astype("<i2").tobytes()
    flat = tone(120)*2
    assert len(flat) < len(d.trim_edges(bytes(48000)+flat+bytes(48000))) < len(flat)+15000
    lively = tone(120)+tone(190)
    assert d.pitch_span(flat) < 1 and 7 < d.pitch_span(lively) < 9
    assert d.question_distance(tone(200)+tone(105)) < d.question_distance(lively)
    variants = []
    def read(line, **kwargs):
        variants.append(line)
        return flat if "," in line else tone(200)+tone(105)
    selected = d.perform("Что выберешь, если времени нет?", "denis", "curious", read)
    assert any("—" in text for text in variants)
    assert d.pitch_span(selected) > 7
    takes = iter([flat, lively])
    result = d.perform("Выйдешь наружу?", "denis", "curious", lambda *a, **kw: next(takes))
    assert d.pitch_span(result) > 6
    def same(*a, **kw):
        return flat
    assert len(d.perform("Беги!", "denis", "urgent", same)) < len(d.perform("Тише.", "denis", "quiet", same))


def test_telegram_edition(monkeypatch, tmp_path):
    from bot.services import evening_trailer
    monkeypatch.setattr(w, "enabled", lambda: True)
    monkeypatch.setattr(w, "reviewed", lambda facts: [{"speech": "Завязка"}, {"speech": "Финал"}])
    calls = []
    monkeypatch.setenv("SHORTS_HOST", "filipp")
    monkeypatch.setenv("YANDEX_SPEECHKIT_VOICE", "filipp")
    def speak(line, profile):
        assert profile == ("vasily", "livetts", "sales", 1)
        calls.append(line)
        return bytes(96000)
    monkeypatch.setattr(evening_trailer, "speech_kit", speak)
    videos = {}
    def render(source, title, beats, target, synth, guide=False, **kwargs):
        videos[target] = (guide, synth)
    monkeypatch.setattr(d, "produce", render)
    assert d.direct({"overview":"Фильм", "title":"Кит"}, None, "generic", "tg")
    assert not videos["generic"][0] and videos["tg"][0]
    assert calls.count("Завязка") == 1 and "Следить за премьерой" in calls[-1]


def test_rating_needs_votes_and_release():
    from datetime import date
    from bot.services.shorts_credits import rating_for, talent
    today = date(2026,12,18)
    info = dict(first_air_date="2026-12-19", vote_count=20, vote_average=7.6)
    assert rating_for(info, today) is None
    info["first_air_date"] = "2026-11-01"
    assert rating_for(info, today) == 7.6
    assert rating_for(dict(info, vote_count=0), today) is None
    assert talent({"credits":{"crew":[{"name":"А", "job":"Producer"}]}})["directors"] == []


def test_credits_require_attribution(monkeypatch):
    def fake(*args, **kwargs):
        return {"beats":[{"speech":"От создателей сериала"}], "usage":{}}
    monkeypatch.setattr(w, "write", fake)
    with pytest.raises(ValueError):
        w.editorial({"title":"Кит"})


def test_audio_and_voice(tmp_path):
    import wave
    from bot.services.shorts_score import compose
    assert d.delivery("denis", "warm")[1:3] == ("livetts", "casual")
    assert d.delivery("filipp", "quiet")[3] < d.delivery("filipp", "urgent")[3]
    track = tmp_path / "mix.wav"
    compose(track, 6, [0, 1], 2)
    with wave.open(str(track)) as audio:
        assert audio.getnframes() == 6 * 48000
        assert any(audio.readframes(1000))
