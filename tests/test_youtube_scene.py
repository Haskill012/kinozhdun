import json
from unittest.mock import patch

from bot.services import youtube_scene as scene


def test_license_and_duration():
    meta = dict(id="a"*11, channel="Studio", license=scene.LICENSE, height=480,
                extractor_key="Youtube", duration=600)
    assert scene.eligible(meta)
    for change in [dict(license=None), dict(license="Standard YouTube License"),
                   dict(duration=3600), dict(is_live=True), dict(age_limit=18)]:
        assert not scene.eligible(meta | change)


def test_pause_and_escaping():
    words = [(2, 2.3, "ты"), (2.4, 2.7, "где"), (5, 6, r"{\pos(0,0)}")]
    assert scene.groups(words)[0] == [2, 2.7, "ты где"]
    ass = scene.captions(words, 1, 9, "Кто сейчас в доме?")
    assert r"\pos(0,0)" not in ass
    assert "0:00:01.00,0:00:01.95" in ass


@patch.object(scene, "api_key", return_value="test")
@patch.object(scene, "request")
def test_model_cannot_set_times_or_inject_styles(request, key):
    lines = [[i*4, i*4+3.9, "Это фраза из фильма"] for i in range(20)]
    good = dict(first=2, last=12, hook="Что он скрывает?")
    def respond(options):
        message = dict(content=json.dumps(dict(scenes=options)))
        request.return_value = json.dumps(dict(choices=[dict(message=message)]))
        return scene.choose(lines, 80)
    assert respond([good | dict(last=20), good | dict(first=-1),
                    good | dict(hook=r"{\an7}текст"), good | dict(last=4)]) is None
    assert respond([good]) == (7.9, 52, good["hook"])
    lines[6:9] = []
    assert respond([good]) is None

