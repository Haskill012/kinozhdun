"""Local two-title comparison. Ratings are dated snapshots, not production fallbacks."""
from voice_comparison import ROOT, SOURCE, TITLE, BEATS, cache
from pathlib import Path

OUT = Path("output/scenora-preview")
GANG = [
    ("Кто решает проблемы лондонской мафии?", "face"),
    ("В «Гангстерленде» этим занимается Гарри. Его играет Том Харди.", "action"),
    ("А во главе семьи — Пирс Броснан.", "face"),
    ("Когда два клана начинают войну, Гарри оказывается между ними.", "dark"),
    ("Как тут понять, кому ещё можно доверять?", "face"),
    ("Введи название в КиноЖдуне и нажми «Следить за продолжением». Бот сообщит, когда выйдет новая серия.", "wide"),
]
WHALE = [*BEATS[:4], dict(speech="В главной роли — Остин Абрамс. Фильм называется «Кит. Во тьме глубин».",shot="face"),
         dict(speech="Подпишись. Здесь выбираем триллеры на вечер.",shot="wide")]
SERIES = [dict(speech=line, shot=shot) for line,shot in GANG]

if __name__ == "__main__":
    from bot.services.shorts_director import produce
    import sys
    for slug in sys.argv[1:]:
        tv = slug == "gang"
        logo = "4r6rIxegOrrVeJwqRxpzNrCRQMD" if tv else "h0rjX5vjW5r8yEnUBStFarjcLT4"
        produce(Path("output/kinozhdun_series_gangsterland/trailer_raw.mp4") if tv else SOURCE,
                "Гангстерленд" if tv else TITLE, SERIES if tv else WHALE, OUT/(slug+".mp4"),
                synth=lambda line: cache("denis", line).read_bytes(), guide=tv, series=tv,
                frames=OUT/"gang" if tv else None, logo=(ROOT/(logo+".png")).read_bytes(),
                rating=8.68 if tv else 7.2)
