"""Cinema Red. Portrait header and speech-synchronised lower thirds."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import re

from PIL import Image, ImageDraw, ImageFilter, ImageFont

FONTS = Path(__file__).resolve().parents[1] / "assets" / "fonts"
RED = "#ff4934"
IVORY = "#fff9ed"
FPS = 30


@lru_cache(maxsize=64)
def font(name, size):
    face = ImageFont.truetype(str(FONTS / name), size)
    if name == "Oswald[wght].ttf":
        face.set_variation_by_axes([700])
    return face


def header(path, title, year, genre, rating):
    panel = Image.new("RGBA", (1080, 1920), "#030609")
    alpha = Image.new("L", (1, 1920))
    alpha.putdata([round(224 * (1 - y/680)**1.25) if y < 680 else
                   round(214 * max(0, (y-970)/950)**1.4) for y in range(1920)])
    panel.putalpha(alpha.resize(panel.size))
    draw = ImageDraw.Draw(panel)
    draw.polygon([(69+x, 120+y) for x, y in
                  [(0,0),(14,0),(14,22),(36,0),(54,0),(28,25),
                   (54,51),(36,51),(14,30),(14,51),(0,51)]], fill=RED)
    draw.text((144, 145), "КИНОЖДУН", font=font("arialbd.ttf", 40), anchor="lm", fill="white",
              stroke_width=1, stroke_fill="white")
    title = " ".join(title.upper().split())
    for size in range(99, 35, -3):
        face = font("Oswald[wght].ttf", size)
        lines = [""]
        for word in title.split():
            candidate = (lines[-1] + " " + word).strip()
            if lines[-1] and face.getlength(candidate) > 864:
                lines.append(word)
            else:
                lines[-1] = candidate
        if len(lines) <= 2 and max(map(face.getlength, lines)) <= 864:
            break
    y = 228
    for line in lines:
        draw.text((112, y+5), line, font=face, fill="#000000aa", anchor="lt")
        draw.text((112, y), line, font=face, fill="white", anchor="lt")
        y += size + 12
    fields = [str(year or ""), genre or ""]
    if rating:
        fields.append(f"TMDB {rating:.1f}".replace(".", ","))
    x = 114
    meta = font("arialbd.ttf", 40)
    width = sum(meta.getlength(field) for field in fields) + 64*(len(fields)-1)
    if width > 860:
        meta = font("arialbd.ttf", round(40*800/width))
    for value in filter(None, fields):
        if x > 114:
            draw.rectangle((x+30, y+3, x+32, y+36), fill="#ffffffbb")
            x += 64
        draw.text((x, y+19), value, font=meta, anchor="lm", fill="white",
                  stroke_width=2, stroke_fill="#00000055")
        x += round(meta.getlength(value))
    draw.rectangle((69, 222, 80, y+42), fill=RED)
    panel.save(path)


CONNECTORS = {"и", "а", "в", "из", "к", "с", "за", "на", "по", "от", "но", "не", "о", "для",
              "под", "при", "над", "со", "без", "как", "или", "что", "чтобы", "у"}


def phrases(words):
    """Balance whole sentences across cues, keeping names and prepositions together."""
    start = 0
    for index, (_, _, text) in enumerate(words):
        if index + 1 < len(words) and not re.search(r'[.!?…][»"]?$', text):
            continue
        end = index + 1
        cost = {end: 0}
        breaks = {}
        for i in reversed(range(start, end)):
            def penalty(j):
                part = " ".join(w[2] for w in words[i:j])
                last = words[j-1][2]
                score = abs(len(part)-17) + max(0, len(part)-25)*4
                if j-i == 1:
                    score += 14
                if j < end:
                    if last.lower() in CONNECTORS:
                        score += 50
                    if last[0].isupper() and words[j][2][0].isupper():
                        score += 12
                    if last.endswith((",", ":", "—")):
                        score -= 9
                return score + cost[j]
            stop = min(range(i+1, min(end, i+5)+1), key=penalty)
            breaks[i], cost[i] = stop, penalty(stop)
        while start < end:
            stop = breaks[start]
            at, length, _ = words[stop-1]
            yield words[start][0], at+length, [word[2] for word in words[start:stop]]
            start = stop


def layout(group, index):
    if len(group) == 1 or (len(group) == 2 and group[0].lower() in CONNECTORS):
        return [(" ".join(group).upper(), "Oswald[wght].ttf", 128, IVORY)]
    def cost(split):
        widths = [len(" ".join(part)) for part in (group[:split], group[split:])]
        return abs(widths[0]-widths[1]) + 25 * (group[split-1].lower() in CONNECTORS)
    split = min(range(1, len(group)), key=cost)
    top, bottom = " ".join(group[:split]), " ".join(group[split:])
    if index % 3 == 1:
        return [(top, "PT_Serif-Web-Italic.ttf", 83, IVORY),
                (bottom.upper(), "Oswald[wght].ttf", 124, IVORY)]
    return [(top.upper(), "arialbd.ttf", 74, IVORY),
            (bottom.upper(), "Oswald[wght].ttf", 135, RED)]


def sprite(rows, index, frame, remaining):
    canvas = Image.new("RGBA", (1080, 450))
    anchor = ("l", "r", "m", "m")[index % 4]
    x = {"l": 92, "r": 948, "m": 516}[anchor]
    for n, (text, name, size, color) in enumerate(rows):
        progress = 1 - (1 - min(1, max(0, (frame + 1 - 2*n)/5)))**3
        opacity = progress * min(1, remaining/3)
        if not opacity:
            continue
        face = font(name, size)
        if face.getlength(text) > 850:
            face = font(name, max(12, int(size*846/face.getlength(text))))
        mask = Image.new("L", canvas.size)
        y = 216 if len(rows) == 1 else (132, 274)[n]
        shift = round((1-progress) * (34 if anchor == "r" else -34))
        ImageDraw.Draw(mask).text((x+shift, y), text, anchor=anchor+"m",
                                  font=face, fill=round(255*opacity))
        shadow = Image.new("RGBA", canvas.size)
        shadow.putalpha(mask.filter(ImageFilter.GaussianBlur(9)))
        canvas.alpha_composite(shadow, (0, 7))
        canvas.paste(color, (0, 0, *canvas.size), mask)
    buf = BytesIO()
    canvas.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def animation(words, duration):
    """Repeat identical PNG packets between transitions, without storing raw frames."""
    blank = sprite([], 0, 0, 1)
    result = bytearray()
    cursor = 0
    total = round(duration*FPS)
    for index, (start, end, group) in enumerate(phrases(words)):
        first, last = round(start*FPS), min(total, round(end*FPS))
        result.extend(blank * max(0, first-cursor))
        rows = layout(group, index)
        still = sprite(rows, index, 8, 4)
        for frame in range(first, last):
            elapsed, left = frame-first, last-frame
            result.extend(still if elapsed >= 6 and left >= 3 else sprite(rows, index, elapsed, left))
        cursor = last
    result.extend(blank * max(0, total-cursor))
    return result
