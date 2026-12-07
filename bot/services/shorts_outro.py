"""Mix platform-specific speech into the reserved ending without encoding video."""

import re
import subprocess

from bot.services.evening_trailer import LIME, SAMPLE_RATE, SIZE, WHITE, encoder, ffmpeg, font, narrate

OUTRO_SECONDS = 5
OUTRO_CUE = "kinozhdun_outro_start"
DEFAULT_LINE = "Больше подборок и премьер — на сайте Кинождун."
YOUTUBE_LINE = "Ссылка на бота — в описании канала."
INSTAGRAM_LINE = "Напишите «бот» в комментариях. Пришлём ссылку на бота в личку."
MAX_LINE = "Наш бот в Максе — по кнопке «Личные напоминания»."
VK_STORY_LINE = "Карточка на сайте — по ссылке в истории."


def end_card(path, *, site="kinojdun.ru", bot="@kinojdun_bot"):
    """Branded full-screen card shown while the outro line is spoken."""
    from PIL import Image, ImageDraw

    canvas = Image.new("RGB", SIZE, "#0c1010")
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((72, 660, 84, 724), radius=4, fill=LIME)
    draw.text((112, 692), "КиноЖдун", font=font(96), fill=WHITE, anchor="lm")
    draw.text((112, 810), "Больше подборок и премьер", font=font(44, "regular"), fill=WHITE, anchor="lm")
    draw.text((112, 990), site, font=font(84), fill=LIME, anchor="lm")
    draw.text((112, 1120), bot, font=font(52, "semibold"), fill=WHITE, anchor="lm")
    canvas.save(path)


def add_outro(source, target, start, line, *, outro_seconds=OUTRO_SECONDS):
    pcm = narrate(line)
    speech_seconds = len(pcm) / (2 * SAMPLE_RATE)
    # Leave a short pause on either side, even with a slower SpeechKit voice.
    tempo = max(1, speech_seconds / (outro_seconds - 0.5))
    filters = (
        f"[0:a]atrim=end={start:.6f},asetpts=PTS-STARTPTS[body];"
        f"[1:a]atempo={tempo:.6f},loudnorm=I=-16:TP=-2:LRA=7,"
        f"aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo,"
        f"adelay=160:all=1,apad=whole_dur={outro_seconds}[outro];"
        f"[body][outro]concat=n=2:v=0:a=1[a]"
    )
    ffmpeg("-loglevel", "error", "-filter_complex_threads", 1, "-i", source,
           "-f", "s16le", "-ar", SAMPLE_RATE, "-ac", 1, "-i", "pipe:0",
           "-filter_complex", filters, "-map", "0:v:0", "-map", "[a]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-t", f"{start + outro_seconds:.6f}",
           "-metadata", f"{OUTRO_CUE}={start:.6f}",
           "-metadata", f"kinozhdun_outro_seconds={outro_seconds}",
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
    duration = re.search(r"^\s*kinozhdun_outro_seconds\s*:\s*(\d+(?:\.\d+)?)\s*$",
                         metadata.stderr, re.MULTILINE)
    add_outro(source, target, float(cue[1]), line,
              outro_seconds=float(duration[1]) if duration else OUTRO_SECONDS)
    return target
