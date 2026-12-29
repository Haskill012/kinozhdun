"""Opt-in editorial shorts."""
import asyncio
from functools import lru_cache
import logging
import wave
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .evening_trailer import encoder, frame_faces


def delivery(voice, tone):
    speed = {"quiet": .97, "tense": .94, "curious": 1.01, "urgent": 1.10, "warm": 1.03}[tone]
    if voice == "filipp":
        return voice, "general", "", speed
    if voice == "vasily":
        return voice, "livetts", "sales", 1
    roles = {"irina": "narrator", "denis": "casual", "sofia": "casual"}
    return voice, "livetts", roles[voice], 1


def pitch_track(pcm):
    """Voiced frames as (relative time, Hz) for mono 48 kHz PCM."""
    import numpy as np
    samples = np.frombuffer(pcm, dtype="<i2").astype(float)
    samples = samples[:len(samples)//6*6].reshape(-1, 6).mean(axis=1)
    pitches = []
    for i in range(0, len(samples)-320, 160):
        frame = samples[i:i+320]
        frame = frame - frame.mean()
        corr = np.correlate(frame, frame, mode="full")[319:]
        if corr[0] < 320 * 120**2:
            continue
        peaks = np.flatnonzero((corr[30:107] > corr[29:106]) &
                               (corr[30:107] >= corr[31:108])) + 30
        if len(peaks):
            lag = peaks[corr[peaks].argmax()]
            if corr[lag] > .45 * corr[0]:
                pitches.append(((i + 160) / len(samples), 8000 / lag))
    return pitches


def pitch_span(pcm):
    import numpy as np
    pitches = [hz for _, hz in pitch_track(pcm)]
    if len(pitches) < 6:
        return 0.
    low, high = np.percentile(pitches, [12, 88])
    return float(12 * np.log2(high / low))


def trim_edges(pcm):
    import numpy as np
    active = np.flatnonzero(np.abs(np.frombuffer(pcm, dtype="<i2").astype(float)) > 140)
    if not active.size:
        return pcm
    return pcm[max(0, int(active[0])-2400)*2:(int(active[-1])+4800)*2]


def question_distance(pcm):
    """Match early peaks and a quieter low tail, without forcing absolute pitch."""
    import numpy as np
    pcm = trim_edges(pcm)
    track = pitch_track(pcm)
    # Relative to the final register in the approved Fallout question.
    if len(track) < 12:
        return 100.
    bins = [[hz for t, hz in track if a <= t < b]
            for a, b in ((0, .21), (.21, .31), (.31, .46), (.46, .73), (.73, 1))]
    if not bins[-1]:
        return 100.
    base = np.median(bins[-1])
    error = 0.
    for values, target, quantile in zip(bins, (13, 1, 10, 3), (80, 30, 80, 50)):
        if not values:
            error += 5
            continue
        actual = 12*np.log2(np.percentile(values, quantile)/base)
        error += abs(actual-target)
    x = np.frombuffer(pcm, dtype="<i2").astype(float)
    half = len(x)//2
    drop = 20*np.log10((1+x[:half].std())/(1+x[half:].std()))
    return float((error + abs(drop-4)) / 5)


def perform(line, voice, tone, synth):
    profile = delivery(voice, tone)
    first = synth(line, profile=profile)
    if voice != "denis" or len(first) < 4800:
        return first
    # LiveTTS has no speed hint. Keep the same voice and role across takes.
    best = first
    target = {"curious": 8, "urgent": 7, "warm": 6, "tense": 5, "quiet": 4}[tone]
    climax = tone == "curious" and "," in line and line.endswith("?")
    score = question_distance if climax else lambda pcm: abs(pitch_span(pcm) - target)
    distance = score(first)
    variants = ([line.replace(",", " —", 1), line, line.replace(",", "…", 1)]
                if climax else [line] * (2 if tone in ("curious", "urgent") else 1))
    for variant in variants:
        if distance < (1.5 if climax else .6):
            break
        try:
            take = synth(variant, profile=profile)
        except (RuntimeError, ValueError, OSError):
            break
        if take == first:
            if climax:
                continue
            break
        if .8 * len(first) <= len(take) <= 1.2 * len(first):
            delta = score(take)
            if delta < distance:
                distance, best = delta, take
    tempo = {"quiet": .96, "tense": .93, "curious": 1.035, "urgent": 1.105, "warm": 1.02}[tone]
    # A small register shift (under one semitone), independent of speaking rate.
    pitch = {"quiet": .98, "tense": .955, "curious": 1.05, "urgent": 1.025, "warm": 1.}[tone]
    filters = f"asetrate={round(48000*pitch)},aresample=48000,atempo={tempo/pitch}"
    raw = ["-f", "s16le", "-ar", "48000", "-ac", "1"]
    return subprocess.run([encoder(), "-loglevel", "error", *raw, "-i", "pipe:0",
                           "-af", filters, *raw, "pipe:1"],
                          input=trim_edges(best), stdout=subprocess.PIPE, check=True, timeout=15).stdout


def split_block(pcm, lines):
    """Estimate caption boundaries near quiet frames without cutting audio or adding pauses."""
    import numpy as np
    if len(pcm) < 9600 * len(lines) or len(pcm) % 2:
        raise ValueError("Incomplete LiveTTS block")
    samples = np.frombuffer(pcm, dtype="<i2")
    n = len(samples) // 480
    energy = samples[:n*480].reshape(-1, 480).std(axis=1)
    silence = np.convolve(energy, np.ones(7)/7, "same")
    weights = np.array([len(line)+5 for line in lines])
    durations = n * weights / weights.sum()
    # Jointly align all phrases, so two subtitles never select the same pause.
    prev, cost, path = np.array([0]), np.array([0.]), []
    for i, end in enumerate(np.cumsum(durations)[:-1]):
        frames = np.arange(max(5, int(end)-120), min(n-5, int(end)+121))
        delta = frames[:, None] - prev[None, :]
        scores = cost + ((delta-durations[i])/34)**2 + (delta < 30)*1e4
        best = scores.argmin(axis=1)
        cost = scores.min(axis=1) + ((frames-end)/90)**2 + 3*np.log1p(silence[frames]/38)
        path.append((frames, best))
        prev = frames
    cuts = [len(pcm)]
    j = cost.argmin()
    for frames, best in reversed(path):
        cuts.insert(0, int(frames[j])*960)
        j = best[j]
    edges = [0, *cuts]
    if any(b-a < 4800 for a, b in zip(edges, cuts)):
        raise ValueError("Invalid LiveTTS timing")
    return [pcm[a:b] for a, b in zip(edges, cuts)]


def spoken_text(text):
    # Keep the exact title in editorial checks, captions and artwork.
    return text.replace("*", "")


def narration(synth):
    """One voice per export. Reuse unchanged paragraphs across Scenora versions."""
    from .shorts_quality import PROFILE

    @lru_cache(maxsize=24)
    def block(lines):
        try:
            pcm = trim_edges(synth(spoken_text(" ".join(lines)), profile=PROFILE))
        except RuntimeError as exc:
            if len(lines) == 1 or "too long text" not in str(exc).lower():
                raise
            mid = len(lines)//2
            return block(lines[:mid]) + block(lines[mid:])
        return split_block(pcm, lines)

    def prepare(beats):
        lines = tuple(b["speech"] for b in beats)
        mid = max(1, len(lines)//2)
        clips = list(block(lines[:mid]))
        if lines[mid:]:
            clips[-1] += bytes(210*96)
            clips.extend(block(lines[mid:]))
        return clips

    return prepare


def direct(facts, source, target, telegram=None):
    from .shorts_writer import enabled, reviewed
    from .evening_trailer import speech_kit
    if not enabled() or not facts.get("overview"):
        return False
    try:
        rating = None
        if facts.get("tmdb_id"):
            from .shorts_credits import enrich
            try:
                facts, _, rating = enrich(facts)
            except (KeyError, RuntimeError, ValueError, OSError, TypeError) as error:
                logging.getLogger(__name__).warning("Optional credits unavailable: %s", type(error).__name__)
        from datetime import date
        from .magazine import dated_line
        facts = dict(facts, edition="premiere")
        if facts.get("ru_release_date"):
            facts["date_line"] = dated_line("Премьера в России", date.fromisoformat(facts["ru_release_date"]))
        beats = reviewed(facts)
        assets = dict(year=facts.get("year"), genre=facts.get("genre"), rating=rating)
        speak = narration(speech_kit)
        produce(source, facts["title"], beats, target, synth=speak(beats), **assets)
        if telegram:
            line = ("Введи название в КиноЖдуне и нажми «Следить за продолжением». Бот сообщит, когда выйдет новая серия."
                    if facts.get("format") == "tv" else
                    "Введи название в КиноЖдуне и нажми «Следить за премьерой». Бот напомнит о выходе фильма.")
            last = dict(speech=line, shot="wide", tone="warm")
            try:
                variant = [*beats[:-1], last]
                produce(source, facts["title"], variant, telegram,
                        synth=speak(variant), guide=True, series=facts.get("format") == "tv", **assets)
            except Exception as error:
                logging.getLogger(__name__).warning("Telegram guide fallback: %s", type(error).__name__)
        return True
    except Exception as error:
        logging.getLogger(__name__).warning(
            "Director rejected TMDB %s: %s %s", facts.get("tmdb_id"), type(error).__name__,
            str(error)[:220] if isinstance(error, ValueError) else "")
        return False


def ff(*args):
    return subprocess.run([encoder(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                           *map(str, args)], check=True, timeout=240, stdout=subprocess.PIPE).stdout


async def speech(text, path, rate):
    import edge_tts
    voice = edge_tts.Communicate(spoken_text(text), "ru-RU-DmitryNeural", rate=rate, boundary="WordBoundary")
    words = []
    with path.open("wb") as stream:
        async for event in voice.stream():
            if event["type"] == "audio":
                stream.write(event["data"])
            elif event["type"] == "WordBoundary":
                words.append((event["offset"] / 1e7, event["duration"] / 1e7, event["text"]))
    if not words:
        raise ValueError("Missing speech timing")
    return words


def trailer_graphics(gray, border):
    """Find review strips and embedded subtitles on the 160x90 proxy."""
    import cv2
    import numpy as np
    slates = np.zeros(len(gray), dtype=bool)
    subtitles = 0
    bottom = 90 - border
    for i, frame in enumerate(gray):
        if (frame[20:62, 28:132] > 220).sum(axis=1).max() >= 80:
            slates[i] = True
        contours, _ = cv2.findContours((frame[18:70] > 185).astype("uint8"),
                                        cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, width, height = cv2.boundingRect(contour)
            if width >= 40 and 2 <= height <= 12 and x < 90 and x+width > 70:
                slates[i] = True
                break
        band = frame[bottom-12:bottom, 18:-18].astype("int16")
        transitions = np.count_nonzero(np.abs(np.diff(band, axis=1)) > 58, axis=1)
        if np.any((transitions >= 12) & ((band > 116).sum(axis=1) >= 10)):
            subtitles += 1
    return slates, subtitles >= max(4, len(gray)*.018)


def analyze(source, *, magazine=False, framing=None):
    import cv2
    import numpy as np
    raw = ff("-threads", 2, "-i", source, "-t", 210, "-vf", "fps=5,scale=160:90,format=rgb24",
             "-an", "-f", "rawvideo", "-")
    frames_rgb = np.frombuffer(raw, np.uint8).reshape(-1, 90, 160, 3)
    border = 0
    if framing is not None and len(frames_rgb):
        # Remove persistent letterboxing only, ignoring dark individual scenes.
        active = np.percentile(frames_rgb[::5, :, ::4].max(axis=(2, 3)), 90, axis=0) > 28
        if active.any():
            border = min(int(active.argmax()), int(active[::-1].argmax()), 15)
    graphics, subtitles = trailer_graphics(frames_rgb.mean(axis=3).astype(np.uint8), border)
    if framing is not None:
        framing["height"] = (90 - 2 * border - (11 if subtitles else 0)) / 90
        framing["top"] = border / 90
    rgb = frames_rgb[:, 14:76]
    r, g, b = rgb.transpose(3, 0, 1, 2)
    slate = ((g > 50) & (r < g*.48) & (b < g*.55)).mean((1, 2)) > .55
    slate |= np.convolve(graphics.astype(int), [1, 1, 1], mode="same")[:len(slate)] > 0
    frames = rgb.mean(axis=3).astype(np.uint8)
    light = frames.mean((1, 2))
    detail = frames.std((1, 2))
    movement = np.abs(np.diff(frames.astype(np.int16), axis=0)).mean((1, 2))
    # Score whole continuous intervals, not just their first frame.
    shots = []
    # Trailers frequently finish with a release date, logos and end screens.
    limit = int(len(frames) * .78) if magazine else len(frames)
    for i in range(6, min(limit, int(len(frames) * .87))):
        for length in (14, 11, 9, 7, 5):
            end = i + length
            if magazine and (end >= limit or slate[i:end].any() or np.mean(frames[i:end] < 18, axis=(1, 2)).max() > .86):
                continue
            motion = movement[i:end]
            if (end >= len(frames) or min(light[i:end]) < 10 or min(detail[i:end]) < 9
                    or max(motion) > 55 or motion.mean() < .7):
                continue
            edges = cv2.Canny(frames[i + length // 2], 70, 140)
            # Penalize title slates and prefer central detail within a portrait crop.
            if edges.mean() > 48:
                continue
            shots.append((i / 5, length / 5, float(motion.mean()), float(light[i:end].mean()),
                          float(edges[:, 59:101].mean())))
            break
    return shots


class ShortTrailer(ValueError):
    """Insufficient usable footage. Try a different trailer before generating a script."""


def continuous_parts(shots, duration):
    """Pack safe intervals for trailers with too few high-scoring scene matches."""
    parts = []
    remaining = duration
    for start, length, *_ in shots:
        if parts and start < sum(parts[-1]) - .001:
            continue
        take = min(length, remaining)
        parts.append((start, take))
        remaining -= take
        if remaining <= .001:
            return parts
    raise ShortTrailer(f"Only {duration-remaining:.1f}s of clean trailer footage")


def plan(shots, beats, ends):
    parts = []
    cursor = 0
    for beat, end in zip(beats, ends, strict=True):
        kind = beat["shot"]
        target = {"action": 1.25, "wide": 2.3, "dark": 2, "face": 2.1}[kind]
        while end - cursor > .01:
            remain = end - cursor
            length = remain / max(1, round(remain / target))
            def score(s):
                start, _, motion, light, edges = s
                match = {"action": motion, "wide": light / 10, "dark": -light / 9,
                         "face": min(edges, 24) - motion / 3}[kind]
                return match + min(edges, 15) * .45 - abs(start / shots[-1][0] - cursor / ends[-1]) * 12
            choices = [s for s in shots if all(s[0] >= a + d or s[0] + s[1] <= a
                                               for a, d in parts)]
            while length > .65 and not any(s[1] >= length for s in choices):
                length *= .75
            if not choices:
                raise ValueError("No unused shots")
            start, *_ = max((s for s in choices if s[1] >= length), key=score)
            parts.append((start, length))
            cursor += length
    return parts


def speech_length(clips, compact=False):
    """Keep the narrator's pitch when adjusting a slightly slow or fast delivery."""
    duration = sum(map(len, clips)) / 96000
    low, high = (23.6, 25.1) if compact else (34.55, 44.55)
    if low <= duration <= high:
        return clips
    speed = duration / (high if duration > high else low)
    if not .85 <= speed <= 1.17:
        raise ValueError(f"Requires shorter narration: {duration:.1f}s")
    pcm = subprocess.run([encoder(), "-v", "error", "-f", "s16le", "-ar", "48000", "-ac", "1",
                          "-i", "-", "-af", f"atempo={speed}", "-f", "s16le", "-"],
                         input=b"".join(clips), capture_output=True, check=True, timeout=30).stdout
    edges = [0]
    for clip in clips:
        edges.append(edges[-1]+len(clip))
    cuts = [round(pos * len(pcm) / edges[-1] / 2)*2 for pos in edges]
    return [pcm[a:b] for a, b in zip(cuts, cuts[1:])]


def dub(beats, path, synth):
    words, pcm = [], bytearray()
    continuous = isinstance(synth, list)
    for index, beat in enumerate(beats):
        line = beat["speech"]
        audio = synth[index] if continuous else synth(spoken_text(line))
        if len(audio) < 4800:
            raise ValueError("Empty speech")
        tokens = line.split()
        units = sum(len(t) + 2 for t in tokens)
        sec = len(audio) / 96000 / units
        offset = len(pcm) / 96000
        for token in tokens:
            length = (len(token) + 2) * sec
            words.append((offset, length, token))
            offset += length
        pcm.extend(audio)
        if continuous:
            continue
        gap_ms = {"tense": 440, "urgent": 90, "curious": 390, "quiet": 260}.get(beat.get("tone"), 170)
        if beat.get("tone") == "curious" and "," in line and line.endswith("?"):
            gap_ms = 490
        pcm.extend(bytes(gap_ms * 96))
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 48000, 0, "NONE", ""))
        out.writeframes(pcm)
    return words


def timed_parts(starts, ends):
    """Distribute each narrated scene across its own source cues at frame boundaries."""
    frame = 0
    parts = []
    for cues, end in zip(starts, ends, strict=True):
        count = round(end*30)-frame
        if not cues or min(cues) < 0 or count < 1:
            raise ValueError("Invalid scene cues")
        n = min(len(cues), max(1, count//30))
        for j, start in enumerate(cues[:n]):
            size = count//n + int(j < count % n)
            parts.append((start, size/30))
            frame += size
    return parts


def check_bed(path, *, concat=False):
    """Require audible program audio before adding any voice-over."""
    import numpy as np
    args = ["-f", "concat", "-safe", "0"] if concat else []
    try:
        source = Path(path).resolve()
        raw = subprocess.run([encoder(), "-hide_banner", "-loglevel", "error", "-nostdin",
                              *args, "-i", source.name, "-map", "0:a:0", "-t", "300", "-ac", "1",
                              "-ar", "8000", "-f", "f32le", "-"], cwd=source.parent, capture_output=True,
                             check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ShortTrailer("Нет читаемой звуковой дорожки") from exc
    pcm = np.frombuffer(raw, dtype="<f4")
    blocks = pcm[:len(pcm)//2000*2000].reshape(-1, 2000)
    rms = np.sqrt(np.mean(blocks**2, axis=1))
    if len(rms) < 4 or np.mean(rms > .00316) < .30 or not np.isfinite(rms).all():
        raise ShortTrailer("Звуковая дорожка отсутствует или слишком тихая")
    return float(20*np.log10(np.sqrt(np.mean(rms**2))))


def verify_mix(path, voice, bed, duration=None):
    """Verify the encoded mix and the exact ducked bed branch before it is kept.

    ``bed`` is rendered from the same sidechain filter that feeds the final
    mix. This proves that the soundtrack survived ducking while the narrator
    was speaking, that it recovers in pauses, and that the narrator dominates
    without clipping. All checks use decoded PCM, not metadata or guesses.
    """
    import numpy as np
    rate = 8000

    def decode(item):
        raw = ff("-i", item, "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(rate),
                 "-f", "f32le", "-")
        return np.frombuffer(raw, dtype="<f4")

    try:
        final = decode(path)
        narrator = decode(voice)
        ducked = decode(bed)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ShortTrailer("Итоговый микс не читается как аудио") from exc
    if not (np.isfinite(final).all() and np.isfinite(narrator).all() and np.isfinite(ducked).all()):
        raise ShortTrailer("Итоговый микс содержит недопустимые отсчёты звука")
    total = min(len(final), round(float(duration or len(final) / rate) * rate))
    if total < rate:
        raise ShortTrailer("Итоговый микс слишком короткий для звуковой проверки")
    peak = float(np.max(np.abs(final[:total])))
    if peak > .999:
        raise ShortTrailer(f"Итоговый микс перегружен (peak {peak:.3f})")

    block = rate // 20  # 50 ms
    blocks = total // block
    if blocks < 4:
        raise ShortTrailer("Недостаточно аудиоданных для проверки микса")
    used = blocks * block

    def blocks_rms(samples):
        missing = max(0, used - len(samples))
        padded = np.pad(samples[:used], (0, missing))
        return np.sqrt(np.mean(padded.reshape(blocks, block) ** 2, axis=1))

    voice_blocks = blocks_rms(narrator)
    final_blocks = blocks_rms(final)
    bed_blocks = blocks_rms(ducked)
    top = float(np.percentile(voice_blocks, 95))
    active = voice_blocks > max(.0015, top * .04)
    if active.sum() / 20 < .30:
        raise ShortTrailer("В итоговом миксе не найден голос диктора")
    pauses = ~active
    if not pauses.any():
        raise ShortTrailer("В итоговом миксе нет паузы для проверки фонового звука")

    # Quantiles tolerate natural loudness changes while refusing an absent or
    # permanently over-ducked bed.
    bed_under_voice = float(np.percentile(bed_blocks[active], 75))
    bed_in_pauses = float(np.percentile(bed_blocks[pauses], 75))
    voice_in_final = float(np.median(final_blocks[active]))
    final_in_pauses = float(np.percentile(final_blocks[pauses], 75))
    if bed_under_voice < .00316 or bed_in_pauses < .00316 or final_in_pauses < .00316:
        raise ShortTrailer("Итоговый микс: фоновый звук не слышен под речью или в паузах")
    if bed_in_pauses < bed_under_voice * 1.05:
        raise ShortTrailer("Итоговый микс: фон не приглушается во время речи")
    if voice_in_final < max(.01, bed_under_voice * 1.6):
        raise ShortTrailer("Итоговый микс: голос диктора не преобладает над фоном")

    return {
        "bed_under_voice_db": round(float(20 * np.log10(bed_under_voice)), 2),
        "bed_in_pauses_db": round(float(20 * np.log10(bed_in_pauses)), 2),
        "final_voice_db": round(float(20 * np.log10(voice_in_final)), 2),
        "peak_db": round(float(20 * np.log10(max(peak, 1e-9))), 2),
    }


def produce(source, title, beats, target, *, synth=None, rate="+8%", exclude=(),
            guide=False, score=None, series=False, frames=None, logo=None, rating=None,
            starts=None, section=None, notes=(), focus=None, year=None, genre=None, analysis=None, compact=False):
    from . import shorts_titles
    from .scenora_guide import DURATION, tracking_frames
    source, target = source.resolve(), target.resolve()
    with TemporaryDirectory(dir=target.parent) as directory:
        work = Path(directory)
        voice = work / "voice.mp3"
        text = " ".join(b["speech"] for b in beats)
        if synth:
            voice = work / "voice.wav"
            words = dub(beats, voice, speech_length(synth, compact) if isinstance(synth, list) and not starts else synth)
        else:
            words = asyncio.run(speech(text, voice, rate))
        duration = words[-1][0] + words[-1][1] + .45
        if not 12 < duration < 61:
            raise ValueError(f"Speech duration {duration}")
        ends = []
        count = 0
        for beat in beats[:-1]:
            count += len(beat["speech"].split())
            index = count if synth else round(count * len(words)/len(text.split()))
            ends.append(words[min(len(words)-1, index)][0])
        cue = ends[-1] if guide else None
        if guide:
            duration = max(duration, cue + DURATION)
            if frames is None:
                frames = work / "frames"
                tracking_frames(frames, title, DURATION, series)
        framing = {}
        if analysis is not None:
            shots, framing = analysis
        else:
            shots = [] if starts else analyze(source, magazine=True, framing=framing)
        shots = [s for s in shots
                 if all(s[0] >= b or s[0] + s[1] <= a for a, b in exclude)]
        try:
            parts = (timed_parts(starts, ends + [duration]) if starts else
                     plan(shots, beats, ends + [duration]))
        except ValueError:
            if starts:
                raise
            parts = continuous_parts(shots, duration)
        centers = frame_faces(source, [a for a, _ in parts])
        visible = [w for w in words if cue is None or w[0] < cue]
        shorts_titles.header(work/"header.png", title, year, genre, rating)
        subtitles = shorts_titles.animation(visible, duration)
        playlist = []
        for i, ((start, length), center) in enumerate(zip(parts, centers, strict=True)):
            name = f"{i}.mov"
            center = (focus or {}).get(str(start), center)
            height = framing.get("height", 1)
            crop = (f"crop=trunc(ih*{height}*9/32)*2:trunc(ih*{height}/2)*2:"
                    f"(iw-ow)*{center if center is not None else .5}:ih*{framing.get('top', 0)},fps=30,setsar=1")
            if section:
                gamma = 1.42 if i == 0 and section in ("ДЕТАЛИ", "СЮЖЕТ") else 1.13
                crop += f",eq=gamma={gamma}:saturation=1.08"
            ff("-ss", start, "-threads", 2, "-i", source, "-t", length, "-vf", crop,
               "-map", "0:v:0", "-map", "0:a:0",
               "-af", f"afade=d=0.05,afade=t=out:st={max(0, length-.10)}:d=0.09",
               "-c:a", "pcm_s16le", "-ar", 48000, "-ac", 2,
               "-c:v", "libx264", "-crf", 15, "-preset", "veryfast", "-threads", 2,
               work / name)
            playlist.append(f"file '{name}'\nduration {length}")
        (work / "list.txt").write_text("\n".join(playlist), encoding="ascii")
        level = check_bed(work / "list.txt", concat=True)
        # Aim for -24 dBFS before ducking. Limit amplification of quiet sources.
        gain = min(3.0, 10 ** ((-24-level)/20))
        mix = ("[1:a]highpass=f=65,acompressor=threshold=0.12:ratio=2:attack=10:release=140,"
               "loudnorm=I=-16:TP=-2:LRA=7,aresample=48000,apad,asplit=2[voice][key];"
               f"[0:a]volume={gain:.5f}[bed];"
               "[bed][key]sidechaincompress=threshold=0.035:ratio=4:attack=12:release=180[duck];"
               "[duck]asplit=2[duckmix][bedcheck];"
               f"[duckmix][voice]amix=inputs=2:duration=first:normalize=0,afade=t=out:st={duration-.32}:d=0.32,"
               "alimiter=limit=0.93[a];"
               "[0:v]scale=1080:1920,setsar=1,fps=30,tpad=stop_mode=clone:stop_duration=1[back];"
               "[back][2:v]overlay=0:0[brand];[brand][3:v]overlay=0:1140:eof_action=pass")
        extra = []
        if guide:
            extra = ["-framerate", "30", "-i", str(frames.resolve()/"%03d.png")]
            mix += (f",boxblur=3:1:enable='gte(t,{cue})'[scene];"
                    f"[4:v]scale=930:-2,format=rgba,fade=in:d=0.16:alpha=1,fade=out:st=7.2:d=0.35:alpha=1,setpts=PTS+{cue}/TB[layer];"
                    f"[scene][layer]overlay=(W-w)/2:(H-h)/2:enable='gte(t,{cue})'")
        mix += f",fade=t=out:st={duration-.35}:d=0.35[picture]"
        subprocess.run([encoder(), "-nostdin", "-loglevel", "error", "-f", "concat", "-safe", "0",
                        "-i", "list.txt", "-i", voice.name, "-i", "header.png",
                        "-f", "image2pipe", "-framerate", "30", "-c:v", "png", "-i", "pipe:0", *extra,
                        "-filter_complex_threads", "3", "-filter_complex", mix, "-map", "[picture]", "-map", "[a]",
                        "-t", str(duration), "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                        "-threads", "4", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000",
                        "-movflags", "+faststart", "final.mp4",
                        "-map", "[bedcheck]", "-t", str(duration), "-vn", "-c:a", "pcm_s16le",
                        "-ar", "48000", "-ac", "1", "bed-check.wav"],
                       cwd=work, input=subtitles, check=True, timeout=300)
        ff("-xerror", "-i", work / "final.mp4", "-f", "null", "-")
        levels = verify_mix(work / "final.mp4", voice, work / "bed-check.wav", duration)
        logging.getLogger(__name__).info("Final mix verified: %s", levels)
        (work / "final.mp4").replace(target)
