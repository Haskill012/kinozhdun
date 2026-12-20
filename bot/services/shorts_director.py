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


def narration(synth):
    """One voice per export. Reuse unchanged paragraphs across Scenora versions."""
    from .shorts_quality import PROFILE

    @lru_cache(maxsize=24)
    def block(lines):
        try:
            pcm = trim_edges(synth(" ".join(lines), profile=PROFILE))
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
        logo = rating = None
        if facts.get("tmdb_id"):
            from .shorts_credits import enrich
            try:
                facts, logo, rating = enrich(facts)
            except (KeyError, RuntimeError, ValueError, OSError, TypeError) as error:
                logging.getLogger(__name__).warning("Optional credits unavailable: %s", type(error).__name__)
        beats = reviewed(facts)
        assets = dict(logo=logo, rating=rating)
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
    voice = edge_tts.Communicate(text, "ru-RU-DmitryNeural", rate=rate, boundary="WordBoundary")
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


def analyze(source, *, magazine=False):
    import cv2
    import numpy as np
    raw = ff("-threads", 2, "-i", source, "-t", 210, "-vf", "fps=5,scale=160:90,format=gray",
             "-an", "-f", "rawvideo", "-")
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 90, 160)[:, 14:76]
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
            if magazine and (end >= limit or np.mean(frames[i:end] < 18, axis=(1, 2)).max() > .86):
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


def stamp(t):
    n = round(t * 100)
    return f"0:{n//6000:02}:{n//100%60:02}.{n%100:02}"


def captions(title, words, duration, section=None, notes=()):
    header = """[Script Info]
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,Arial,78,&H00FFFFFF,&H00FFFFFF,&H0015100C,&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,78,153,480,1
Style: Brand,Arial,43,&H0058FAD4,&H00FFFFFF,&H0015100C,&H80000000,-1,0,0,0,100,100,0,0,1,2,1,7,64,120,155,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    def line(a, b, style, text):
        return f"Dialogue: 0,{stamp(a)},{stamp(b)},{style},,0,0,0,,{text}\n"
    title = title.translate(str.maketrans("", "", "{}\\\r\n"))
    if section:
        # Keep our subtitles entirely within the reserved lower matte.
        header = header.replace("78,153,480,1", "78,153,411,1")
        section = section.translate(str.maketrans("", "", "{}\\\r\n"))
        header += line(0, duration, "Brand", r"{\pos(64,122)\fs40}КиноЖдун   {\c&HFFFFFF&\fs32\fsp3}" + section)
        header += line(.3, duration, "Brand", r"{\move(64,204,64,177,0,300)\fad(200,0)\fs53\c&HFFFFFF&}" + title)
        header += line(0, duration, "Brand",
                       r"{\an7\pos(66,252)\bord0\shad0\p1\fscx0\t(0,%d,\fscx100)}m 0 0 l 866 0 866 5 0 5" % (duration*1000))
    else:
        header += line(0, duration, "Brand", "КиноЖдун")
        header += line(3, duration, "Brand", r"{\pos(64,218)\fs48\c&HFFFFFF&}" + title)
    for start, end, note in notes:
        label = note.translate(str.maketrans("", "", "{}\\\r\n"))
        header += line(start, min(end, duration), "Brand",
                       r"{\an5\pos(505,1570)\fs38\fsp2\fad(180,180)\bord3}" + label)
    group = []
    for i, (start, length, word) in enumerate(words):
        group.append((start, word))
        last = i == len(words) - 1
        if not last and not word.endswith((".", "!", "?")) and len(group) < 4 and words[i+1][0] - start - length < .15 and (
                sum(len(w) for _, w in group) + len(words[i+1][2]) <= 24):
            continue
        stop = duration if last else min(words[i+1][0], start + length + .28)
        for j, (a, _) in enumerate(group):
            b = group[j+1][0] if j+1 < len(group) else stop
            phrase = " ".join(r"{\c&H58FAD4&}" + w + r"{\r}" if k == j else w
                              for k, (_, w) in enumerate(group))
            header += line(a, b, "Main", phrase)
        group = []
    return header


def dub(beats, path, synth):
    words, pcm = [], bytearray()
    continuous = isinstance(synth, list)
    for index, beat in enumerate(beats):
        line = beat["speech"]
        audio = synth[index] if continuous else synth(line)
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


def produce(source, title, beats, target, *, synth=None, rate="+8%", exclude=(),
            guide=False, score=None, series=False, frames=None, logo=None, rating=None,
            starts=None, section=None, notes=(), focus=None):
    from .shorts_credits import panel
    from .scenora_guide import DURATION, tracking_frames
    source, target = source.resolve(), target.resolve()
    with TemporaryDirectory(dir=target.parent) as directory:
        work = Path(directory)
        voice = work / "voice.mp3"
        text = " ".join(b["speech"] for b in beats)
        if synth:
            voice = work / "voice.wav"
            words = dub(beats, voice, synth)
        else:
            words = asyncio.run(speech(text, voice, rate))
        duration = words[-1][0] + words[-1][1] + .45
        if not 12 < duration < (61 if section else 38):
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
        shots = [] if starts else [s for s in analyze(source, magazine=bool(section))
                 if all(s[0] >= b or s[0] + s[1] <= a for a, b in exclude)]
        try:
            parts = (timed_parts(starts, ends + [duration]) if starts else
                     plan(shots, beats, ends + [duration]))
        except ValueError:
            if starts:
                raise
            # Short trailer: pack consecutive safe intervals without gaps from greedy picks.
            parts = []
            remaining = duration
            for start, length, *_ in shots:
                if parts and start < sum(parts[-1]) - .001:
                    continue
                take = min(length, remaining)
                parts.append((start, take))
                remaining -= take
                if remaining <= .001:
                    break
            if remaining > .001:
                raise
        centers = frame_faces(source, [a for a, _ in parts])
        visible = [w for w in words if cue is None or w[0] < cue]
        (work / "sub.ass").write_text(captions(title, visible, cue or duration, section, notes), encoding="utf8")
        playlist = []
        for i, ((start, length), center) in enumerate(zip(parts, centers, strict=True)):
            name = f"{i}.mp4"
            center = (focus or {}).get(str(start), center)
            crop = f"crop=trunc(ih*9/32)*2:ih:(iw-ow)*{center or .5}:0,fps=30,setsar=1"
            if section:
                gamma = 1.42 if i == 0 and section in ("ДЕТАЛИ", "СЮЖЕТ") else 1.13
                crop += f",eq=gamma={gamma}:saturation=1.08"
            ff("-ss", start, "-threads", 2, "-i", source, "-t", length, "-vf", crop,
               "-af", f"afade=d=.05,afade=t=out:st={max(0,length-.10)}:d=.09".replace("=.", "=0."),
               "-c:v", "libx264", "-crf", 15, "-preset", "veryfast", "-threads", 2,
               "-c:a", "aac", "-ar", 48000, work / name)
            playlist.append(f"file '{name}'\nduration {length}")
        (work / "list.txt").write_text("\n".join(playlist), encoding="ascii")
        mix = ("[1:a]aformat=sample_rates=48000:channel_layouts=stereo,"
               "loudnorm=I=-16:TP=-2:LRA=7,apad,asplit=2[voice][key];"
               "[0:a]volume=0.32[bed];"
               "[bed][key]sidechaincompress=threshold=0.025:ratio=10:attack=12:release=180[duck];"
               f"[duck][voice]amix=inputs=2:duration=first:normalize=0,afade=t=out:st={duration-.32}:d=0.32,"
               "loudnorm=I=-15:TP=-1.5:LRA=8[a];"
               "[0:v]scale=1080:1920,setsar=1,fps=30,ass=sub.ass:fontsdir=/app/bot/assets/fonts,tpad=stop_mode=clone:stop_duration=0.5")
        if section:
            mix = mix.replace("fps=30,ass=", "fps=30,drawbox=y=0:w=iw:h=270:color=0x0b1017@0.86:t=fill,"
                              "drawbox=y=1260:w=iw:h=660:color=0x0b1017:t=fill,ass=")
        extra = []
        if guide:
            extra = ["-framerate", "30", "-i", str(frames.resolve()/"%03d.png")]
            mix += (f",boxblur=3:1:enable='gte(t,{cue})'[scene];"
                    f"[2:v]scale=930:-2,format=rgba,fade=in:d=0.16:alpha=1,fade=out:st=7.2:d=0.35:alpha=1,setpts=PTS+{cue}/TB[layer];"
                    f"[scene][layer]overlay=(W-w)/2:(H-h)/2:enable='gte(t,{cue})'")
        if logo or rating:
            panel(work/"credits.png", logo, rating)
            extra.extend(["-loop", "1", "-framerate", "30", "-i", "credits.png"])
            end = min(9, (cue or duration)-.8)
            mix += (f"[base];[{3 if guide else 2}:v]format=rgba,fade=in:st=3:d=0.3:alpha=1,"
                    f"fade=out:st={end-.3}:d=0.3:alpha=1[credits];"
                    f"[base][credits]overlay=x='65-130*max(0,1-(t-3)*3)':y=320:enable='between(t,3,{end})'")
        mix += "[picture]"
        subprocess.run([encoder(), "-nostdin", "-loglevel", "error", "-f", "concat", "-safe", "0",
                        "-i", "list.txt", "-i", voice.name, *extra,
                        "-filter_complex_threads", "3", "-filter_complex", mix, "-map", "[picture]", "-map", "[a]",
                        "-t", str(duration), "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                        "-threads", "4", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000",
                        "-movflags", "+faststart", "final.mp4"], cwd=work, check=True, timeout=240)
        ff("-xerror", "-i", work / "final.mp4", "-f", "null", "-")
        (work / "final.mp4").replace(target)
