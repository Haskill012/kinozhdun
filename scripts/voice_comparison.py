"""Local voice comparison on an owned trailer, without publication."""
from pathlib import Path
import sys
import hashlib
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.services.shorts_director import produce

ROOT = Path("output/voice-comparison")
SOURCE = Path("output/kinozhdun_movie_whalefall/trailer_raw.mp4")
TITLE = "Кит: Во тьме глубин"
LINES = [
    ("А если тебя проглотит кашалот?", "action", "curious"),
    ("У Джея в баллоне остался воздух. Всего на час.", "face", "tense"),
    ("Он нырнул, чтобы найти останки отца.", "wide", "quiet"),
    ("Теперь ему самому надо выбраться живым.", "dark", "urgent"),
    ("Фильм называется «Кит. Во тьме глубин».", "wide", "warm"),
    ("Нажми «Отслеживать». Бот напомнит о премьере.", "face", "warm"),
]
BEATS = [dict(speech=s, shot=k, tone=t) for s,k,t in LINES]
PROFILES = {"denis": "casual", "irina": "narrator", "filipp": "", "sofia": "casual"}


def cache(voice, line):
    return ROOT / (voice + "-" + hashlib.sha256(line.encode()).hexdigest()[:14] + ".pcm")


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:] == ["cast"]:
        import wave
        with wave.open(str(ROOT / "cast.wav"), "wb") as out:
            out.setparams((1, 2, 48000, 0, "NONE", ""))
            for speaker in PROFILES:
                for line, _, _ in LINES[:2]:
                    out.writeframes(cache(speaker, line).read_bytes())
                    out.writeframes(bytes(23040))
                out.writeframes(bytes(72000))
        sys.exit(0)
    for voice in sys.argv[1:] or PROFILES:
        produce(SOURCE, TITLE, BEATS, ROOT / (voice + ".mp4"),
                synth=lambda line: cache(voice, line).read_bytes(), guide=True,
                score="pulse" if voice in ("denis", "sofia") else "depth")
        print(voice, flush=True)
