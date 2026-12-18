from types import SimpleNamespace
import pytest
from bot.services import shorts_director as d, shorts_writer as w
from bot.services.evening_delivery import ranked


def test_cost():
    assert w.price(dict(prompt_tokens=300, completion_tokens=100), False) == pytest.approx(.000105)


def test_limits(monkeypatch, tmp_path):
    monkeypatch.setenv("SHORTS_USAGE_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("SHORTS_MONTHLY_ATTEMPTS", "1")
    beats = [{"speech":"вот и новый фильм на вечер", "shot":"face"}]*5 + [
        {"speech":"Подпишись ради новых фильмов на вечер", "shot":"face"}]
    monkeypatch.setattr(w, "write", lambda *a, **kw: dict(beats=beats, usage={}))
    assert w.reviewed(dict(title="Тест")) == beats
    with pytest.raises(ValueError):
        w.reviewed(dict(title="Тест"))


def test_no_key(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert not d.direct({}, None, None)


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
        w.validate({"beats":[{"shot":"face","speech":"http://test.ru привет"}]*6})


def test_separate_sentences():
    subs = d.captions("Кит", [(0, .3, "Он."), (.3, .4, "Следом")], 6)
    assert not any("Он." in line and "Следом" in line for line in subs.splitlines())
