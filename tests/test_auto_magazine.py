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
    monkeypatch.setattr(m.director, "ff", lambda *a: np.repeat(frames[..., None], 3, axis=3).tobytes())
    shots = m.director.analyze("trailer", magazine=True)
    assert shots and max(a+b for a,b,*_ in shots) <= 80*.78
    green = np.zeros((*frames.shape, 3), dtype=np.uint8)
    green[..., 1] = frames
    monkeypatch.setattr(m.director, "ff", lambda *a: green.tobytes())
    assert not m.director.analyze("trailer", magazine=True)


def test_quote_strips_and_burned_captions():
    import numpy as np
    proxy = np.zeros((20, 90, 160), dtype=np.uint8)
    proxy[5:9, 42:48, 35:125] = 230
    proxy[10:16, 74:77, 45:107:2] = 185
    slates, embedded = m.director.trailer_graphics(proxy, 10)
    assert embedded and list(np.flatnonzero(slates)) == [5, 6, 7, 8]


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


def example():
    return [dict(speech=line, shot="face", tone="quiet") for line in [
        "Джокер обещает убивать по человеку каждый день, пока Бэтмен не снимет маску.",
        "А ведь недавно Готэм был в шаге от победы над преступностью.",
        "Лейтенант Гордон и прокурор Харви Дент добились ареста сотен членов мафии.",
        "Брюс Уэйн уже подумывал уйти на покой.",
        "Теперь те, кто считал его героем, требуют, чтобы он сдался полиции.",
        "А сам Джокер уже выбрал новую цель.",
        "Это Харви Дент — человек, которому Брюс собирался доверить город.",
        "«Тёмный рыцарь» Кристофера Нолана.",
        "В главных ролях Кристиан Бэйл и Хит Леджер.",
        "Подпишись на КиноЖдун, чтобы узнавать о премьерах и получать рекомендации на вечер.",
    ]]


def test_editor_and_history():
    beats = example()
    facts = dict(title="Тёмный рыцарь", recent_scripts=[], required_names=["Хит Леджер"])
    assert m.validate(beats, facts)
    assert len(w.history_lines(beats)) == len(beats)
    alternate = example()
    alternate[6]["speech"] = "Герои собирают братство кольца и отправляются в путь."
    alternate[7]["speech"] = "Фильм «Властелин колец: Братство кольца»."
    assert m.validate(alternate, dict(title="Властелин колец: Братство кольца", recent_scripts=[]))
    alternate[7]["speech"] *= 2
    with pytest.raises(ValueError):
        m.validate(alternate, dict(title="Властелин колец: Братство кольца", recent_scripts=[]))
    with pytest.raises(ValueError):
        m.validate(beats, dict(facts, recent_scripts=[w.history_lines(beats)]))
    with pytest.raises(ValueError):
        m.validate(beats, dict(facts, required_names=["Майкл Кейн"]))
    assert len(m.shortlist([dict(hook=str(i), scores=[i]*5) for i in range(11)])) == 3
    assert m.ending_issues(["Ирония на грани риска.", "Ирония и риск — подпишись на КиноЖдун."])
    assert m.ending_issues(["Вдвоём они меняют прошлое, рискуя настоящим.",
                            "Как исправить прошлое, не сломав настоящее?"])


def test_editor_exhausted_invites_still_require_original_opening_and_audit(monkeypatch):
    history = [["Другой сюжет", line] for line in m.INVITES]
    fresh = "Ищешь кино на вечер? Подпишись на КиноЖдун ради премьер и рекомендаций."
    replies = iter([dict(ideas=[dict(hook="Заход", scores=[9]*5)]),
                    dict(invites=[m.INVITES[0], fresh]), dict(beats=example()),
                    dict(beats=example(), verified=True), dict(errors=[])])
    ask = Mock(side_effect=lambda *args: (next(replies), {}))
    monkeypatch.setattr(m, "ask", ask)
    result, _ = m.editorial(dict(title="Тёмный рыцарь", overview="Готэм", edition="story",
                                 recent_scripts=history))
    assert result[-1]["speech"] == fresh
    assert ask.call_args.args[1]["lines"][-1] == fresh


def test_editor_rechecks_repeated_invite(monkeypatch):
    beats = example()
    old = "Подпишись на КиноЖдун, чтобы узнавать о новинках и получать рекомендации."
    retry = dict(beats[-1], speech=m.INVITES[1])
    responses = iter([dict(ideas=[dict(hook="Заход", scores=[9]*5)]), dict(beats=beats),
                      dict(beats=beats, verified=True), dict(errors=["Исправь оборот"]),
                      dict(beats=beats[:-1]+[retry], verified=True), dict(errors=[])])
    monkeypatch.setattr(m, "ask", lambda *a: (next(responses), {}))
    final, _ = m.editorial(dict(title="Тёмный рыцарь", overview="Готэм", edition="story", recent_scripts=[["Другой сюжет"]*5+[old]]))
    assert final[-1]["speech"] == m.INVITES[1]
    assert m.ending_issues(["Рассказываем о новинках и даём новые рекомендации."])


@pytest.mark.parametrize("mode", ["news","story"])
def test_stage_no_publish(tmp_path, monkeypatch, mode):
    from bot.services.shorts_publisher import ShortsPublisher
    calls = []
    def reviewed(facts, **kw):
        beats = example()
        if facts.get("date_line"):
            beats.insert(-1, dict(speech=facts["date_line"], shot="wide", tone="warm"))
        return beats
    monkeypatch.setattr(m.writer, "reviewed", reviewed)
    monkeypatch.setattr(ShortsPublisher,"validate_short",staticmethod(lambda p:p.is_file()))
    def produce(source,title,beats,target,**kw):
        calls.append((beats,kw))
        target.write_bytes(b"media")
    monkeypatch.setattr(m.director,"produce",produce)
    monkeypatch.setattr(m.director, "check_bed", lambda *a: -18)
    monkeypatch.setattr(m.director, "analyze", lambda *a, **kw: [(0, 45)])
    item = dict(title="Загадка",id=2,overview="Загадка",studio="studio",
                media_type="tv" if mode=="news" else "movie",
                event=m.upcoming(returning(),DAY) if mode=="news" else None)
    monkeypatch.setattr(m,"candidates",lambda *a:[(item,"https://www.youtube.com/watch?v=abcdefghijk")])
    monkeypatch.setattr(m.video,"speech_kit",lambda *a,**kw:bytes(12*96000))
    monkeypatch.setattr("bot.services.shorts_library.fetch", lambda *a,**kw:True)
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
