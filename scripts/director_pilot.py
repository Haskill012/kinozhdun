"""Offline publication-free pilot, run from the directory containing existing trailer assets."""
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.services.shorts_writer import write

ROOT = Path("output/director-preview")
SOURCES = {
    "whale": ("output/kinozhdun_movie_whalefall/trailer_raw.mp4", "Кит: Во тьме глубин", "Джей ныряет за останками отца. Его проглатывает кашалот. Воздуха в баллоне на час."),
    "gang": ("output/kinozhdun_series_gangsterland/trailer_raw.mp4", "Гангстерленд", "Сериал. В Лондоне воюют семьи Харриганов и Стивенсонов. Гарри Да Соуза решает проблемы и попадает под перекрёстный огонь."),
    "below": ("output/kinozhdun_series_below/trailer_raw.mp4", "Вглубь", "Сериал. В рыбацком городке Ньюфаундленда морское существо угрожает жителям. Рыбак защищает семью и соседей."),
    "animals": ("output/social-pilot-2026-10-07/trailer-source.mp4", "Энималс", "Триллер Бена Аффлека. У кандидата в мэры похищают сына, ради спасения ребёнка родителям придётся раскрыть секреты."),
    "dune": ("tmp/shorts-pilot/dune-source.mp4", "Дюна: Часть третья", "Пол Атрейдес стал императором. Вокруг него плетут заговоры, идёт священная война. Цена победы и власти."),
}


# Human copy edit of the five first drafts. Keep raw responses for cost accounting.
EDITS = {
    "whale": ["Сколько воздуха осталось в баллоне?", "У Джея есть час. А вокруг него — кашалот.", "В фильме «Кит: Во тьме глубин» парень нырнул за останками отца.", "И кашалот проглотил его целиком.", "Если боишься тесных пространств, даже вдохнуть будет трудно.", "Подпишись. Здесь выбираем триллеры на вечер."],
    "gang": ["Его работа — решать чужие проблемы.", "А кто теперь вытащит самого Гарри?", "В «Гангстерленде» две лондонские семьи начинают войну.", "И Гарри оказывается между ними.", "Любишь криминальные истории, где страшнее всего довериться своим?", "Подпишись. Подберём тебе ещё один такой сериал."],
    "below": ["Что делать, если боишься выйти в море?", "А ведь ты рыбак. И весь город живёт у воды.", "В сериале «Вглубь» у берегов Ньюфаундленда появляется морское существо.", "Под угрозой и семья рыбака, и соседи.", "Вот что посмотреть, если любишь ужасы у воды.", "Подпишись, чтобы не пропускать такие находки."],
    "animals": ["У кандидата в мэры похитили сына.", "Что он готов рассказать, чтобы вернуть ребёнка?", "В триллере «Энималс» свои тайны придётся раскрыть обоим родителям.", "Режиссёр — Бен Аффлек. И он же играет главную роль.", "Советую, если тебя пугают семейные секреты больше, чем погони.", "Подпишись. Здесь подбирают триллеры на вечер."],
    "dune": ["Пол победил. Почему же война продолжается?", "В третьей «Дюне» Пол Атрейдес уже император.", "Вокруг него плетут заговоры.", "А священная война идёт своим ходом.", "Мне здесь интереснее всего, чего эта победа будет стоить самому Полу.", "Подпишись, если любишь разбирать фантастику вместе."],
}


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    writing = sys.argv[1] == "write"
    if writing or sys.argv[1] == "review":
        key = os.getenv("DEEPSEEK_API_KEY") or getpass.getpass("DeepSeek: ")
    for slug, (source, title, overview) in SOURCES.items():
        if sys.argv[2:] and slug not in sys.argv[2:]:
            continue
        path = ROOT / (slug + ".json")
        if sys.argv[1] == "review":
            dst = ROOT / (slug + ".review.json")
            if not dst.exists():
                draft = json.loads(path.read_text(encoding="utf8"))["beats"]
                result = write(dict(title=title, overview=overview), key, draft=draft)
                dst.write_text(json.dumps(result, ensure_ascii=False), encoding="utf8")
            continue
        if writing and not path.exists():
            result = write(dict(title=title, overview=overview), key)
            path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf8")
            print(slug, result["model"], result["usage"], flush=True)
        if not writing:
            from bot.services.shorts_director import produce
            beats = json.loads(path.read_text(encoding="utf8"))["beats"]
            for beat, line in zip(beats, EDITS[slug], strict=True):
                beat["speech"] = line
            def cached(line):
                return (ROOT / (hashlib.sha256(line.encode()).hexdigest() + ".pcm")).read_bytes()
            if slug == "animals":
                from bot.services.shorts_director import ff
                muxed = ROOT / "animals-source.mkv"
                ff("-i", source, "-i", Path(source).parent / "reel-v2/trailer-audio.m4a",
                   "-c", "copy", "-shortest", muxed)
                source = muxed
            produce(Path(source), title, beats, ROOT / (slug + ".mp4"),
                    synth=cached if sys.argv[1] == "cached" else None,
                    exclude={"animals": [(12.6, 15.2), (34.7, 36.1), (53.7, 80)],
                             "dune": [(0, 6), (45, 50), (75, 80), (94, 98),
                                      (104, 106), (112, 114), (135, 165)]}.get(slug, ()))
            print(slug, flush=True)
