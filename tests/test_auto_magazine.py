import json
from datetime import date, datetime, timezone
from unittest.mock import Mock
import pytest
from bot.config import Settings
from bot.scheduler.jobs import setup_scheduler
from bot.services import magazine as m, shorts_writer as w

DAY = date(2026,12,19)


def test_magazine_excludes_trailer_credits(monkeypatch):
    import numpy as np
    frames = np.broadcast_to(np.arange(160, dtype=np.uint8)+40, (400,90,160)).copy()
    frames[::2] += 5
    monkeypatch.setattr(m.director, "ff", lambda *a: frames.tobytes())
    shots = m.director.analyze("trailer", magazine=True)
    assert shots and max(a+b for a,b,*_ in shots) <= 80*.78
    assert "78,153,411,1" in m.director.captions("Кино", [], 35, "СЮЖЕТ")
    assert "78,153,480,1" in m.director.captions("Кино", [], 35)


def returning(day="2027-01-03", season=2, episode=1):
    return dict(status="Returning Series", last_episode_to_air={"id":1},
                next_episode_to_air=dict(season_number=season,episode_number=episode,air_date=day))


def test_magazine_schedule():
    settings = Settings(TELEGRAM_BOT_TOKEN="dummy", TMDB_API_KEY="dummy")
    scheduler = setup_scheduler(Mock(), Mock(), Mock(), settings)
    now = datetime(2026,12,19,0,tzinfo=timezone.utc)
    for job_id, hour, minute, edition in [
        ("channel_daily_shorts_0",10,0,None), ("channel_daily_shorts_1",12,30,"news"),
        ("channel_daily_shorts_2",19,0,"story"), ("magazine_prepare_news",11,45,"news"),
        ("magazine_prepare_story",18,15,"story")]:
        job = scheduler.get_job(job_id)
        t = job.trigger.get_next_fire_time(None,now).astimezone(m.MSK)
        assert (t.hour,t.minute) == (hour,minute)
        assert job.kwargs.get("edition",job.kwargs.get("mode")) == edition


def test_no_unconfirmed_dates(monkeypatch):
    for item in [returning(None),returning("2026-12-18"),returning("2027-12-01"),
                 returning(season=1),dict(returning(),status="Canceled")]:
        assert m.upcoming(item, DAY) is None
    event = m.upcoming(returning(), DAY)
    assert m.event_text(event) == "Сезон 2 · Серия 1 · 03.01.2027"
    data = dict(card=dict(edition="news"),item=dict(id=23,event=event),telegram=True)
    monkeypatch.setattr(m.video,"tmdb",lambda *a,**kw:returning("2027-01-04"))
    assert not m.still_valid(data, DAY)


def test_editor_and_history():
    beats = [dict(speech=f"Вечером герой уезжает далеко из дома искать друга {word}.",
                  shot="face",tone="quiet") for word in "раз два три четыре пять шесть семь восемь девять десять".split()]
    beats[6].update(speech="Как спасти друга, если время истекает?",tone="curious")
    beats[-1].update(speech="Подпишись — подберём ещё фантастику на вечер.",tone="warm")
    assert m.validate(beats,dict(recent_scripts=[]))
    compact = [dict(b, speech=b["speech"].replace("далеко из дома ", "")) for b in beats]
    assert len(" ".join(b["speech"] for b in compact).split()) < 75
    assert m.validate(compact,dict(recent_scripts=[]))
    with pytest.raises(ValueError):
        m.validate(beats,dict(recent_scripts=[w.history_lines(beats)]))
    assert len(m.shortlist([dict(hook=str(i), scores=[i]*7) for i in range(11)])) == 3


def test_editor_replaces_only_repeated_invite(monkeypatch):
    beats = [dict(speech=f"Вечером герой отправляется искать друга в город {word}.",
                  shot="face",tone="quiet") for word in "раз два три четыре пять шесть семь восемь девять десять".split()]
    beats[6].update(speech="Как спасти друга, если время истекает?",tone="curious")
    beats[-1].update(speech="Подпишись, чтобы получать новые рекомендации.")
    history = [["Другой сюжет"]*5 + ["Подпишись, чтобы получать обзоры."]]
    replacement = "Любишь детективы? Тогда подписывайся на наши подборки."
    responses = iter([dict(ideas=[dict(hook="Заход",scores=[9]*7)]), dict(beats=beats),
                      dict(beats=beats,verified=True,endings=[replacement])])
    monkeypatch.setattr(m,"ask",lambda *a:(next(responses),{}))
    final, _ = m.editorial(dict(edition="story",recent_scripts=history))
    assert final[-1]["speech"] == replacement


@pytest.mark.parametrize("mode", ["news","story"])
def test_stage_no_publish(tmp_path, monkeypatch, mode):
    from bot.services.shorts_publisher import ShortsPublisher
    calls = []
    monkeypatch.setattr(m.writer, "reviewed", lambda *a,**kw: [
        dict(speech="Поворот сюжета",shot="wide",tone="warm") for _ in range(10)])
    monkeypatch.setattr(m,"fetch_mark",lambda item:None)
    monkeypatch.setattr(ShortsPublisher,"validate_short",staticmethod(lambda p:p.is_file()))
    def produce(source,title,beats,target,**kw):
        calls.append((beats,kw))
        target.write_bytes(b"media")
    monkeypatch.setattr(m.director,"produce",produce)
    item = dict(title="Загадка",id=2,overview="Загадка",studio="studio",
                media_type="tv" if mode=="news" else "movie",
                event=m.upcoming(returning(),DAY) if mode=="news" else None)
    monkeypatch.setattr(m,"candidates",lambda *a:[(item,"https://www.youtube.com/watch?v=abcdefghijk")])
    monkeypatch.setattr(m.video,"speech_kit",lambda *a,**kw:bytes(12*96000))
    monkeypatch.setattr(m.video,"download_trailer",lambda *a,**kw:True)
    folder = tmp_path/"slot"
    for _ in range(2):
        m.prepare(folder,mode,{},set(),DAY)
    data = json.loads((folder/"magazine.json").read_text())
    assert data["card"]["edition"] == mode and m.ready(folder,data)
    assert len(calls) == (2 if mode=="news" else 1)
    if mode == "news":
        assert calls[1][1]["guide"] and calls[1][1]["series"]
        assert calls[1][0][-1]["speech"] == m.GUIDE
        assert "Новый сезон" in calls[0][0][-2]["speech"]
    assert m.director.timed_parts([[2,6]],[4]) == [(2,2),(6,2)]
