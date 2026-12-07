"""Mix platform-specific speech into the reserved ending without encoding video."""

import re
import subprocess

from bot.services.evening_trailer import SAMPLE_RATE, encoder, ffmpeg, narrate

OUTRO_SECONDS = 5
OUTRO_CUE = "kinozhdun_outro_start"
DEFAULT_LINE = "Больше подборок и премьер — на сайте Кинождун."
YOUTUBE_LINE = "Ссылка на бота — в описании канала."
INSTAGRAM_LINE = "Напишите «бот» в комментариях. Пришлём ссылку на бота в личку."
MAX_LINE = "Наш бот в Максе — по кнопке «Личные напоминания»."
VK_STORY_LINE = "Карточка на сайте — по ссылке в истории."


def add_outro(source, target, start, line):
    pcm = narrate(line)
    speech_seconds = len(pcm) / (2 * SAMPLE_RATE)
    # Leave a short pause on either side, even with a slower SpeechKit voice.
    tempo = max(1, speech_seconds / (OUTRO_SECONDS - 0.5))
    filters = (
        f"[0:a]atrim=end={start:.6f},asetpts=PTS-STARTPTS[body];"
        f"[1:a]atempo={tempo:.6f},loudnorm=I=-16:TP=-2:LRA=7,"
        f"aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo,"
        f"adelay=160:all=1,apad=whole_dur={OUTRO_SECONDS}[outro];"
        f"[body][outro]concat=n=2:v=0:a=1[a]"
    )
    ffmpeg("-loglevel", "error", "-filter_complex_threads", 1, "-i", source,
           "-f", "s16le", "-ar", SAMPLE_RATE, "-ac", 1, "-i", "pipe:0",
           "-filter_complex", filters, "-map", "0:v:0", "-map", "[a]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-t", f"{start + OUTRO_SECONDS:.6f}",
           "-metadata", f"{OUTRO_CUE}={start:.6f}",
           "-movflags", "+faststart+use_metadata_tags", target, input=pcm, timeout=45)


def platform_outro(source, target, line):
    # Older uploads and externally prepared videos have no cue and pass through.
    metadata = subprocess.run(
        [encoder(), "-hide_banner", "-nostdin", "-i", str(source)],
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, errors="replace",
        timeout=8,
    )
    cue = re.search(rf"^\s*{OUTRO_CUE}\s*:\s*(\d+(?:\.\d+)?)\s*$", metadata.stderr, re.MULTILINE)
    if cue is None:
        return source
    add_outro(source, target, float(cue[1]), line)
    return target
