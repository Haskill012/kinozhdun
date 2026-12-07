"""Generate a local movie or TV recommendation from a trailer and Yandex SpeechKit."""

import argparse
import base64
from datetime import date
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import wave

from PIL import Image, ImageDraw, ImageFont

SIZE = (1080, 1920)
FPS = 30
SAMPLE_RATE = 48000
LIME = "#d4fa58"
WHITE = "#fffdf6"
ROOT = Path(__file__).resolve().parent
TRAILER_HOSTS = {"youtu.be", "www.youtube.com", "youtube.com"}
MIN_TRAILER_HEIGHT = 1080
EVENING_TEMPO = 1.08
MIN_EVENING_SECONDS = 24
SYNOPSIS_BREAK = re.compile(
    r"(?:(?<!\.)(?<!\b[А-ЯЁA-Z])(?<!\bг)(?<!\bим)(?<!\bул)(?<!\bдр)\.(?!\.)|[!?])"
    r"\s+(?=[«\"„]?[А-ЯЁA-Z])"
)


def encoder():
    if executable := shutil.which("ffmpeg"):
        return executable
    from imageio_ffmpeg import get_ffmpeg_exe
    return get_ffmpeg_exe()


def tmdb(path, **params):
    headers = {"Accept": "application/json"}
    if token := os.getenv("TMDB_READ_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    elif key := os.getenv("TMDB_API_KEY"):
        params["api_key"] = key
    else:
        raise RuntimeError("Set TMDB_READ_TOKEN or TMDB_API_KEY.")
    base = os.getenv("TMDB_BASE_URL", "https://api.themoviedb.org/3").rstrip("/")
    # The established bot configuration may provide a host without the API version.
    if not base.endswith("/3"):
        base += "/3"
    request = Request(f"{base}/{path}?{urlencode(params)}", headers=headers)
    try:
        with urlopen(request, timeout=20) as response:
            return json.load(response)
    except OSError as error:
        raise RuntimeError(f"TMDB request failed ({getattr(error, 'code', 'network error')}).") from None


def ffmpeg(*args, **kwargs):
    return subprocess.run([encoder(), "-hide_banner", "-nostdin", "-y", *map(str, args)],
                          check=True, **kwargs)


def speech_kit(text):
    key = os.environ.get("YANDEX_SPEECHKIT_API_KEY")
    if not key:
        raise ValueError("Set YANDEX_SPEECHKIT_API_KEY or supply --speech-directory for this card.")
    voice = os.getenv("YANDEX_SPEECHKIT_VOICE", "filipp").strip()
    speed = float(os.getenv("YANDEX_SPEECHKIT_SPEED", "1.08"))
    model = os.getenv("YANDEX_SPEECHKIT_MODEL", "general").strip().lower()
    role = os.getenv("YANDEX_SPEECHKIT_ROLE", "").strip()
    if voice == "filipp":
        model, role = "general", ""
    hints = [{"voice": voice}]
    if role:
        hints.append({"role": role})
    if model != "livetts" and abs(speed - 1) > 0.01:
        hints.append({"speed": speed})
    payload = {
        "text": text,
        "model": model,
        "hints": hints,
        "outputAudioSpec": {"rawAudio": {"audioEncoding": "LINEAR16_PCM",
                                         "sampleRateHertz": str(SAMPLE_RATE)}},
        "loudnessNormalizationType": "LUFS",
    }
    headers = {"Authorization": f"Api-Key {key}", "Content-Type": "application/json"}
    if folder := os.getenv("YANDEX_SPEECHKIT_FOLDER_ID"):
        headers["x-folder-id"] = folder
    request = Request("https://tts.api.cloud.yandex.net/tts/v3/utteranceSynthesis",
                      data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers)
    try:
        with urlopen(request, timeout=25) as response:
            pcm = bytearray()
            for line in response:
                if not line.strip():
                    continue
                message = json.loads(line)
                result = message.get("result") or message
                if error := message.get("error") or result.get("error"):
                    raise RuntimeError(f"SpeechKit v3: {error.get('message', 'synthesis failed')}")
                if encoded := (result.get("audioChunk") or {}).get("data"):
                    pcm.extend(base64.b64decode(encoded, validate=True))
    except HTTPError as error:
        try:
            reason = json.loads(error.read(4096))["error"]["message"]
        except (ValueError, TypeError, KeyError):
            reason = "synthesis failed"
        raise RuntimeError(f"SpeechKit v3 HTTP {error.code}: {reason}") from None
    if len(pcm) < 2000 or len(pcm) % 2:
        raise RuntimeError("SpeechKit v3 returned an empty or malformed PCM stream.")
    print(f"SpeechKit v3: model={model}, voice={voice}, audio={len(pcm) / (2 * SAMPLE_RATE):.2f}s", flush=True)
    return bytes(pcm)


def narrate(text):
    """Retry only the provider's length rejection, keeping every word and its order."""
    try:
        return speech_kit(text)
    except RuntimeError as exc:
        if "too long text" not in str(exc).lower():
            raise
        stops = [m.end() for m in re.finditer(r"(?<=[.!?])\s+", text)]
        if not stops:
            stops = [m.end() for m in re.finditer(r"\s+", text)]
        stops = [offset for offset in stops if 0 < offset < len(text)]
        if not stops:
            raise
    split = min(stops, key=lambda i: abs(i - len(text) / 2))
    return narrate(text[:split].rstrip()) + narrate(text[split:].lstrip())


def prepare_audio(beats, path, cache, *, outro_seconds=0, tempo=1):
    lengths = []
    timings = []
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for index, beat in enumerate(beats):
            if cache:
                with wave.open(str(cache / f"speech-{index}.wav"), "rb") as source:
                    if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, SAMPLE_RATE):
                        raise ValueError("Cached SpeechKit clips must be 48 kHz mono PCM16 WAV.")
                    pcm = source.readframes(source.getnframes())
            else:
                pcm = narrate(beat["speech"])
            if len(pcm) < 2000 or len(pcm) % 2:
                raise ValueError(f"Invalid SpeechKit audio for block {index + 1}.")
            if tempo != 1:
                pcm = ffmpeg("-loglevel", "error", "-f", "s16le", "-ar", SAMPLE_RATE,
                             "-ac", 1, "-i", "pipe:0", "-af", f"atempo={tempo}", "-f", "s16le",
                             "pipe:1", input=pcm, capture_output=True, timeout=15).stdout
            lead = 0 if beat.get("is_title") else round((0.08 if index == 0 else 0.10) * SAMPLE_RATE)
            tail = round((0.75 if index == len(beats) - 1 else 0.18) * SAMPLE_RATE)
            if index == len(beats) - 1:
                tail += outro_seconds * SAMPLE_RATE
            # Align visual and audio boundaries on 30 fps frames.
            video_frames = math.ceil((lead + len(pcm) // 2 + tail) * FPS / SAMPLE_RATE)
            audio_frames = video_frames * (SAMPLE_RATE // FPS)
            output.writeframesraw(bytes(lead * 2) + pcm + bytes((audio_frames - lead) * 2 - len(pcm)))
            lengths.append(video_frames)
            timings.append({"speech": "" if beat.get("is_title") else beat["speech"], "lead": lead / SAMPLE_RATE,
                            "spoken": len(pcm) / (2 * SAMPLE_RATE)})
    return lengths, timings


def ass_timestamp(seconds):
    centis = round(seconds * 100)
    hours, centis = divmod(centis, 360000)
    minutes, centis = divmod(centis, 6000)
    secs, centis = divmod(centis, 100)
    return f"{hours}:{minutes:02}:{secs:02}.{centis:02}"


# ASS with explicit PlayRes matching the canvas: SRT conversion would keep the
# default 384x288 PlayRes, so margins/font size would scale unpredictably.
ASS_HEADER = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1080\n"
    "PlayResY: 1920\n"
    "ScaledBorderAndShadow: yes\n"
    "WrapStyle: 2\n"
    "\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
    "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
    "MarginL, MarginR, MarginV, Encoding\n"
    "Style: Sub,Segoe UI,54,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
    "-1,0,0,0,100,100,0,0,1,3.5,0,2,70,70,220,1\n"
    "\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)


def write_subtitles(timings, lengths, path):
    """Burn-in cues of up to 4 words, spread across each beat's spoken time."""
    entries = []
    offset = 0.0
    for timing, frames in zip(timings, lengths):
        words = timing["speech"].split()
        chunks = [" ".join(words[i:i + 4]) for i in range(0, len(words), 4)]
        weights = [max(1, len(chunk)) for chunk in chunks]
        total = sum(weights)
        start = offset + timing["lead"]
        for chunk, weight in zip(chunks, weights):
            end = start + timing["spoken"] * weight / total
            entries.append((start, end, chunk))
            start = end
        offset += frames / FPS
    with open(path, "w", encoding="utf-8") as ass:
        ass.write(ASS_HEADER)
        for start, end, chunk in entries:
            chunk = chunk.replace("\n", " ").replace("\\", "")
            ass.write(f"Dialogue: 0,{ass_timestamp(start)},{ass_timestamp(end)},"
                      f"Sub,,0,0,0,,{chunk}\n")


@lru_cache(maxsize=48)
def font(size, weight="bold"):
    names = {"bold": ("segoeuib.ttf", "arialbd.ttf"),
             "regular": ("segoeui.ttf", "arial.ttf"),
             "semibold": ("seguisb.ttf", "segoeuib.ttf", "arialbd.ttf")}[weight]
    for directory in (Path(os.getenv("KINOJDUN_FONT_DIR", "/app/bot/assets/fonts")),
                      Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts"):
        for name in names:
            path = directory / name
            if path.is_file():
                return ImageFont.truetype(str(path), size)
    default_name = "DejaVuSans.ttf" if weight == "regular" else "DejaVuSans-Bold.ttf"
    return ImageFont.truetype(f"/usr/share/fonts/truetype/dejavu/{default_name}", size)


def fit(draw, text, max_width, max_lines, size):
    for height in range(size, 31, -2):
        face = font(height)
        lines = []
        for paragraph in text.splitlines():
            line = ""
            for word in paragraph.split():
                joined = f"{line} {word}".strip()
                if line and draw.textlength(joined, font=face) > max_width:
                    lines.append(line)
                    line = word
                else:
                    line = joined
            if line:
                lines.append(line)
        if len(lines) <= max_lines and all(draw.textlength(line, font=face) <= max_width for line in lines):
            return face, lines
    raise ValueError("The title or caption is too long for the vertical layout.")


def card_overlay(film, beat, index, path):
    alpha = Image.new("L", (1, SIZE[1]))
    alpha.putdata([int(max(130 * max(0, 1 - y / 420),
                           255 * min(1, max(0, (y - 880) / 850)) ** 0.8))
                   for y in range(SIZE[1])])
    canvas = Image.new("RGBA", SIZE, "#0c1010")
    canvas.putalpha(alpha.resize(SIZE))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((72, 139, 84, 183), radius=4, fill=LIME)
    draw.text((108, 161), "КиноЖдун", font=font(40), fill=WHITE, anchor="lm")
    badge = film.get("badge") or ("СЕРИАЛ НА ВЕЧЕР" if film.get("media_type") == "tv" else "КИНО НА ВЕЧЕР")
    draw.text((108, 207), badge, font=font(27, "semibold"), fill=WHITE, anchor="lm")
    has_meta = (beat.get("is_title") if film.get("is_evening") else
                index == len(film["beats"]) - (2 if film.get("cta") and not film.get("scenora") else 1))
    release = film.get("release") if has_meta else None
    face, lines = fit(draw, beat["caption"].replace("\n", " "), 830, 3, 91 if has_meta else 86)
    line_height = round(face.size * 1.13)
    bottom = 1350 if release else (1446 if has_meta else 1490)
    y = bottom - line_height * len(lines)
    draw.rounded_rectangle((72, y - 32, 137, y - 25), radius=3, fill=LIME)
    for line in lines:
        draw.text((73, y + 3), line, font=face, fill="#0c1010", anchor="lt")
        draw.text((72, y), line, font=face, fill=WHITE, anchor="lt")
        y += line_height
    if release:
        release_face, lines = fit(draw, release.upper(), 830, 1, 105)
        draw.text((69, 1370), lines[0], font=release_face, fill=LIME, anchor="lt")
    if has_meta and film.get("label"):
        studio_face, lines = fit(draw, film["label"], 825, 2, 39)
        for number, line in enumerate(lines):
            baseline = 1508 if release else 1480
            draw.text((75, baseline + number * (studio_face.size + 6)), line, font=studio_face,
                      fill=WHITE if release else LIME, anchor="lt")
    if film.get("cta") and not film.get("scenora") and index in (0, len(film["beats"]) - 1):
        button = film["cta"] + "  →"
        button_font = font(32, "semibold")
        width = max(286, round(draw.textlength(button, font=button_font)) + 72)
        draw.rounded_rectangle((72, 1534, 72 + width, 1614), radius=40, fill=LIME)
        draw.text((107, 1574), button, font=button_font, fill="#151910", anchor="lm")
    canvas.save(path)


def inspect_trailer(trailer):
    result = ffmpeg("-threads", 2, "-i", trailer,
                    "-vf", "scale=256:-2,scdet=t=12,blackdetect=d=0.12:pix_th=0.10",
                    "-an", "-f", "null", "-", capture_output=True, text=True,
                    errors="replace", timeout=240).stderr
    size = re.search(r"Stream [^\n]* Video: [^\n]*?\b(\d{3,5})x(\d{3,5})\b", result)
    if not size:
        raise ValueError("The trailer has no readable video track.")
    width, height = map(int, size.groups())
    if height < MIN_TRAILER_HEIGHT or width < 1000:
        raise ValueError(f"Trailer is {width}×{height}; full-screen crop requires a 1080p source or better.")
    hours, minutes, seconds = re.search(r"Duration: (\d+):(\d+):([\d.]+)", result).groups()
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    cuts = [float(value) for value in re.findall(r"lavfi\.scd\.time:\s*([\d.]+)", result)]
    dark = [(float(start), float(end)) for start, end in
            re.findall(r"black_start:([\d.]+)\s+black_end:([\d.]+)", result)]
    return duration, cuts, dark, bool(re.search(r"Stream .* Audio:", result))


def frame_faces(trailer, starts):
    """Optionally keep the largest consistently detected face in the crop."""
    try:
        import cv2
        cascade = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        storage = cv2.FileStorage(cascade.read_text(encoding="utf-8"),
                                  cv2.FILE_STORAGE_READ | cv2.FILE_STORAGE_MEMORY)
        detector = cv2.CascadeClassifier()
        if not detector.read(storage.getFirstTopLevelNode()):
            return [None] * len(starts)
        capture = cv2.VideoCapture(str(trailer))
    except (ImportError, AttributeError, OSError):
        return [None] * len(starts)
    positions = []
    try:
        for start in starts:
            faces = []
            for offset in (0.2, 0.65, 1.15):
                capture.set(cv2.CAP_PROP_POS_MSEC, (start + offset) * 1000)
                ok, frame = capture.read()
                if not ok:
                    continue
                h, w = frame.shape[:2]
                grey = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (480, max(1, round(480 * h / w))))
                matches = detector.detectMultiScale(grey, scaleFactor=1.1, minNeighbors=5, minSize=(39, 39))
                if len(matches):
                    x, _, width, _ = max(matches, key=lambda box: box[2] * box[3])
                    faces.append((float(x) + width / 2) / 480)
            if len(faces) < 2 or max(faces) - min(faces) > 0.22:
                positions.append(None)
            else:
                crop_width = min(1.0, h / w * 9 / 16)
                positions.append(max(0, min(1, (median(faces) - crop_width / 2) / (1 - crop_width)))
                                 if crop_width < 1 else 0.5)
    finally:
        capture.release()
    return positions


def choose_shots(trailer, timing, pieces, *, prefer_opening_face=False, shot_seconds=2.35):
    duration, cuts, dark, _ = timing
    left, right = max(3, duration * 0.09), duration * 0.85
    if right - left < 5:
        raise ValueError("Trailer is too short for automatic editing.")
    latest_start = right - shot_seconds - 0.05
    gap = min(1.3, max(0.7, (latest_start - left) / pieces * 0.72))
    starts = []
    for index in range(pieces):
        middle = left + (right - left) * (index + 0.5) / pieces
        # Consider cuts as well as a nearby grid for trailers with long takes.
        candidates = cuts + [middle + shift for shift in (0, -1, 1, -2, 2, -3, 3, -4, 4)]
        candidates += [left + index * 0.5 for index in range(int((latest_start - left) * 2) + 1)]
        clean = [start for start in candidates if left <= start <= latest_start
                 and all(min(b, start + shot_seconds) - max(a, start) < 0.12 for a, b in dark)]
        available = [start for start in clean if all(abs(start - used) > gap for used in starts)]
        if not available and prefer_opening_face:
            available = [start for start in clean if all(abs(start - used) > 0.7 for used in starts)]
        if not available:
            raise ValueError("Too few distinct trailer frames outside black sections.")
        starts.append(min(available, key=lambda start: abs(start - middle)))
    centers = frame_faces(trailer, starts)
    # Search around three visibly important shots when the center crop missed the subject.
    for index in (0, pieces // 4, pieces // 2):
        if centers[index] is not None:
            continue
        base = starts[index]
        alternatives = [value for value in (base + 1.1, base - 1.1, base + 2.3, base - 2.3)
                        if left <= value <= latest_start
                        and all(abs(value - used) > gap for used in starts if used != base)
                        and all(min(b, value + shot_seconds) - max(a, value) < 0.12 for a, b in dark)]
        if alternatives:
            for value, center in zip(alternatives, frame_faces(trailer, alternatives)):
                if center is not None:
                    starts[index], centers[index] = value, center
                    break
    if prefer_opening_face and centers[0] is None:
        for index in range(1, min(4, pieces)):
            if centers[index] is not None:
                starts[0], starts[index] = starts[index], starts[0]
                centers[0], centers[index] = centers[index], centers[0]
                break
    return iter((start + 0.04, center if center is not None else 0.5)
                for start, center in zip(starts, centers))


def render_piece(trailer, overlay, path, start, center, frames, has_audio):
    filters = (f"crop=w='trunc(min(iw,ih*9/16)/2)*2':h='trunc(min(ih,iw*16/9)/2)*2':"
               f"x='(iw-ow)*{center}':y='(ih-oh)*0.42',scale=1080:1920:flags=lanczos,"
               "setsar=1,fps=30[full];[full][1:v]overlay=format=auto,format=yuv420p[v]")
    duration = frames / FPS
    audio = [] if has_audio else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    ffmpeg("-loglevel", "error", "-filter_complex_threads", 2, "-ss", f"{start:.3f}", "-threads", 2,
           "-i", trailer, "-i", overlay, *audio, "-filter_complex", filters,
           "-map", "[v]", "-map", "0:a:0" if has_audio else "2:a:0",
           "-frames:v", frames, "-pix_fmt", "yuv420p",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", 0, "-threads", 2,
           "-af", f"afade=d=0.04,afade=t=out:st={duration - 0.08:.3f}:d=0.08,apad,atrim=duration={duration:.6f}",
           "-ac", 2, "-ar", 48000, "-c:a", "aac", "-b:a", "192k", path, timeout=55)


def render(film, trailer, target, speech_directory):
    from bot.services.shorts_outro import DEFAULT_LINE, OUTRO_SECONDS, add_outro

    guide_enabled = film.get("is_premiere") and os.environ.get("SCENORA_GUIDE_ENABLED") == "1"
    is_evening = film.get("is_evening", False)
    outro_seconds = OUTRO_SECONDS if speech_directory is None and not is_evening else 0
    if guide_enabled:
        film = {**film, "scenora": True, "beats": film["beats"][:-1]}
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as directory:
        work = Path(directory).resolve()
        voice = work / "voice.wav"
        beats = film["beats"]
        timing = inspect_trailer(trailer)
        lengths, timings = prepare_audio(beats, voice, speech_directory,
                                         outro_seconds=0 if guide_enabled else outro_seconds,
                                         tempo=EVENING_TEMPO if is_evening and speech_directory is None else 1)
        length = sum(lengths) / FPS
        if is_evening and speech_directory is None and length < MIN_EVENING_SECONDS:
            raise ValueError(f"Evening narration is too short ({length:.2f}s).")
        shot_seconds = 2.85 if is_evening else 2.35
        counts = [math.ceil(frames / (shot_seconds * FPS)) for frames in lengths]
        automatic = choose_shots(trailer, timing, sum(counts), prefer_opening_face=is_evening,
                                 shot_seconds=shot_seconds)
        parts = []
        for index, (beat, frames, count) in enumerate(zip(beats, lengths, counts)):
            overlay = work / f"overlay-{index}.png"
            card_overlay(film, beat, index, overlay)
            for cut_index in range(count):
                start, center = next(automatic)
                piece_frames = round((cut_index + 1) * frames / count) - round(cut_index * frames / count)
                part = work / f"shot-{len(parts):03}.mp4"
                render_piece(trailer, overlay, part, start, center, piece_frames, timing[3])
                parts.append(part)
        playlist = work / "shots.txt"
        playlist.write_text("".join(f"file '{part.name}'\n" for part in parts), encoding="ascii")
        mix = ("[1:a]aformat=sample_rates=48000:channel_layouts=stereo,"
               "loudnorm=I=-16:TP=-2:LRA=7,asplit=2[voice][key];"
               "[0:a]volume=0.32[bed];"
               "[bed][key]sidechaincompress=threshold=0.025:ratio=10:attack=12:release=180[duck];"
               f"[duck][voice]amix=inputs=2:normalize=0,afade=t=out:"
               f"st={length - (0 if guide_enabled else outro_seconds) - 0.32:.3f}:d=0.32,"
               "loudnorm=I=-15:TP=-1.5:LRA=8[a]")
        # Burned subtitles keep the voiceover readable on muted autoplay.
        cues = work / "subtitles.ass"
        write_subtitles(timings, lengths, cues)
        video_chain = (f"[0:v]setpts=N/(30*TB),tpad=stop_mode=clone:stop_duration=0.45,"
                       f"subtitles={cues.name}[base]")
        end_card_input = []
        if outro_seconds and not guide_enabled:
            from bot.services.shorts_outro import end_card
            card_png = work / "end-card.png"
            end_card(card_png)
            end_card_input = ["-loop", "1", "-t", f"{outro_seconds}", "-i", card_png]
            start = length - outro_seconds
            video_chain += (f";[2:v]format=rgba,fade=in:st=0:d=0.3:alpha=1,"
                            f"setpts=PTS+{start:.3f}/TB[card];"
                            f"[base][card]overlay=0:0:eof_action=pass[v]")
        else:
            video_chain = video_chain.replace("[base]", "[v]")
        staged = work / "staged.mp4"
        ffmpeg("-loglevel", "error", "-f", "concat", "-safe", 0, "-i", playlist, "-i", voice,
               *end_card_input,
               "-filter_complex", f"{mix};{video_chain}", "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "fast", "-crf", 15, "-threads", 2,
               "-t", f"{length:.6f}", "-ar", 48000, "-ac", 2, "-c:a", "aac", "-b:a", "192k",
               "-movflags", "+faststart", staged.resolve(), cwd=work, timeout=240)
        ffmpeg("-loglevel", "error", "-xerror", "-i", staged, "-f", "null", "-", timeout=90)
        if guide_enabled:
            from bot.services.scenora_guide import append_guide
            finished = work / "guided.mp4"
            length = append_guide(film, staged, length, trailer, timing, finished,
                                  outro_seconds=outro_seconds)
            staged = finished
        if outro_seconds:
            finished = work / "with-outro.mp4"
            add_outro(staged, finished, length - outro_seconds, DEFAULT_LINE)
            staged = finished
        staged.replace(target)
    return length


def download_trailer(url, target, *, format_selector=None):
    if urlsplit(url).scheme != "https" or urlsplit(url).hostname not in TRAILER_HOSTS:
        raise ValueError("Expected an official YouTube trailer URL from TMDB.")
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    options = {
        "format": format_selector or (f"bv[height>={MIN_TRAILER_HEIGHT}][height<=2160]+ba/"
                   f"b[height>={MIN_TRAILER_HEIGHT}][height<=2160]"),
        "outtmpl": str(target), "merge_output_format": "mp4", "ffmpeg_location": encoder(),
        "quiet": True, "noprogress": True, "noplaylist": True, "socket_timeout": 15, "retries": 1,
    }
    if source := os.getenv("SHORTS_YOUTUBE_SOURCE"):
        options["source_address"] = source
    try:
        with YoutubeDL(options) as downloader:
            downloader.download([url])
    except DownloadError:
        return False
    return target.is_file()


def trailer_urls(media_type, item, today):
    path = f"{media_type}/{item['id']}"
    paths = []
    if media_type == "tv":
        seasons = [season for season in item.get("seasons", [])
                   if season.get("season_number", 0) > 0 and season.get("air_date")]
        aired = sorted((season for season in seasons if season["air_date"] <= today),
                       key=lambda season: season["season_number"])
        if aired:
            # Prefer the freshest aired season; the first season is only a fallback.
            paths.append(f"{path}/season/{aired[-1]['season_number']}/videos")
            if len(aired) > 1:
                paths.append(f"{path}/season/{aired[0]['season_number']}/videos")
        # A series-wide video feed can advertise a season that has yet to air.
        if len(aired) == len(seasons):
            paths.append(f"{path}/videos")
    else:
        paths.append(f"{path}/videos")
    seen = set()
    for endpoint in paths:
        videos = tmdb(endpoint, language="ru-RU", include_video_language="ru,en")
        official = [video for video in videos.get("results", []) if video.get("official")
                    and video.get("site") == "YouTube" and video.get("type") == "Trailer"
                    and (video.get("published_at") or "")[:10] <= today
                    and re.fullmatch(r"[A-Za-z0-9_-]{11}", video.get("key") or "")]
        for video in sorted(official, key=lambda candidate: candidate.get("iso_639_1") != "ru"):
            if video["key"] not in seen:
                seen.add(video["key"])
                yield f"https://www.youtube.com/watch?v={video['key']}"


def automatic_candidates(output_dir, media_type, excluded=()):
    is_tv = media_type == "tv"
    date_key = "first_air_date" if is_tv else "release_date"
    discover_date = "first_air_date" if is_tv else "primary_release_date"
    max_age = int(os.getenv("EVENING_MAX_TV_AGE_YEARS" if is_tv else "EVENING_MAX_MOVIE_AGE_YEARS",
                            "5" if is_tv else "3"))
    now = date.today()
    today = now.isoformat()
    earliest = now.replace(year=now.year - max_age,
                           day=28 if (now.month, now.day) == (2, 29) else now.day).isoformat()
    for page in range(1, 4):
        results = tmdb(f"discover/{media_type}", language="ru-RU", sort_by="popularity.desc",
                       page=page, include_adult="false",
                       **{f"{discover_date}.gte": earliest, f"{discover_date}.lte": today,
                          "vote_count.gte": 250})
        for item in results.get("results", []):
            item_id = int(item["id"])
            prefix = "tmdb-tv" if is_tv else "tmdb"
            if item_id in excluded or (output_dir / f"{prefix}-{item_id}.mp4").exists():
                continue
            details = tmdb(f"{media_type}/{item_id}", language="ru-RU")
            title = details.get("name" if is_tv else "title") or ""
            air_date = details.get(date_key) or ""
            if not earliest <= air_date <= today or not details.get("overview"):
                continue
            if not re.search("[А-Яа-яЁё]", title):
                continue
            if not any(company.get("name") for company in details.get("production_companies", [])):
                continue
            for url in trailer_urls(media_type, details, today):
                yield {**details, "title": title, "media_type": media_type, "output_prefix": prefix}, url
        if page >= results.get("total_pages", page):
            break


def from_tmdb(item):
    title = item["title"]
    format_name = "сериал" if item["media_type"] == "tv" else "фильм"
    studio = next(company["name"].strip() for company in item["production_companies"]
                  if company.get("name", "").strip())
    overview = " ".join(item["overview"].split())
    # An ellipsis inside a sentence should not create a separate spoken block.
    overview = re.sub(r"(?:\.{3}|…)\s+(?=[а-яёa-z])", " ", overview)
    sentences = SYNOPSIS_BREAK.split(overview)
    beats = []
    if 4 <= len(sentences[0].split()) <= 13 and len(sentences[0]) <= 95:
        hook = sentences.pop(0)
        beats.append({"caption": hook, "speech": hook})
    beats.append({"caption": title, "speech": f"«{title}».", "is_title": True})
    # Keep room for the setup, its development, and the payoff before the CTA.
    body_words = 0
    for sentence in sentences[:3]:
        words = len(sentence.split())
        if 4 <= words <= 24 and body_words + words <= 52:
            beats.append({"caption": sentence if len(sentence) <= 95 else title, "speech": sentence})
            body_words += words
    genres = {genre["id"] for genre in item.get("genres", [])}
    if {35, 10751} <= genres:
        ending = "Если хочется семейной комедии"
    elif 9648 in genres:
        ending = "Если хочется разгадать загадку"
    elif 53 in genres:
        ending = "Если хочется триллера"
    elif 35 in genres:
        ending = "Если хочется комедии"
    else:
        ending = None
    if ending:
        beats.append({"caption": title, "speech": f"{ending} — «{title}»."})
    else:
        beats[-1]["caption"] = title
    return {"id": item["id"], "title": title, "beats": beats, "studio": studio, "media_type": item["media_type"],
            "is_evening": True, "label": f"{format_name.upper()}  ·  {studio}"}


def available_candidates(output_dir, kind, excluded, *, prefer=None):
    if kind != "both":
        yield from automatic_candidates(output_dir, kind, excluded)
        return
    tv_count = len(list(output_dir.glob("tmdb-tv-*.mp4")))
    movie_count = len(list(output_dir.glob("tmdb-*.mp4"))) - tv_count
    tv_first = prefer == "tv" if prefer else tv_count < movie_count
    kinds = ("tv", "movie") if tv_first else ("movie", "tv")
    for media_type in kinds:
        yield from automatic_candidates(output_dir, media_type, excluded)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--card", type=Path)
    parser.add_argument("--trailer", type=Path)
    parser.add_argument("--speech-directory", type=Path)
    parser.add_argument("--kind", choices=("both", "movie", "tv"), default="both")
    parser.add_argument("--exclude-tmdb-id", type=int, action="append", default=[])
    parser.add_argument("--output-dir", type=Path, default=ROOT / "evening-output")
    args = parser.parse_args()
    if args.card or args.trailer or args.speech_directory:
        if not args.card or not args.trailer:
            parser.error("--card and --trailer must be given together")
        film = json.loads(args.card.read_text(encoding="utf-8"))
        target = args.output_dir / f"kino-na-vecher-hd-{film['id']}.mp4"
        duration = render(film, args.trailer, target, args.speech_directory)
        print(f"{target.resolve()} ({duration:.2f} s)")
        return
    with TemporaryDirectory() as directory:
        for item, url in available_candidates(args.output_dir, args.kind, args.exclude_tmdb_id):
            try:
                film = from_tmdb(item)
            except ValueError:
                continue
            trailer = Path(directory) / f"{item['output_prefix']}-{item['id']}-{url[-11:]}.mp4"
            print(f"Trying TMDB {item['media_type']} #{item['id']}: {item['title']} · {film['studio']} — {url}",
                  flush=True)
            if not download_trailer(url, trailer):
                continue
            target = args.output_dir / f"{item['output_prefix']}-{film['id']}.mp4"
            try:
                duration = render(film, trailer, target, None)
            except ValueError as error:
                print(f"Skipping TMDB #{film['id']}: {error}")
                continue
            print(f"{target.resolve()} ({duration:.2f} s)")
            return
    raise SystemExit("No unused released titles with a named studio and a usable official trailer.")


if __name__ == "__main__":
    main()
