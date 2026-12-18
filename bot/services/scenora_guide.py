"""Render the shared short-video tutorial; Chrome runs in a separate offline worker."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

QUEUE = Path("/app/output/.scenora/queue")
VOICE = Path("/app/scenora/guide.wav")
DURATION = 7.65


def tracking_frames(directory, title, duration, series=False):
    """Short direct-link Telegram storyboard, rendered locally without a worker."""
    import math
    from PIL import Image, ImageDraw
    from .evening_trailer import font

    ink, lime = "#0d2424", "#d4fa58"
    label = title if len(title) <= 24 else title[:21].rstrip() + "…"
    for index in range(math.ceil(duration*15)+1):
        t = index / 15
        layer = Image.new("RGBA", (940, 990))
        draw = ImageDraw.Draw(layer)

        def center(y, text, size, color=ink):
            while size > 20 and draw.textlength(text, font=font(size)) > 790:
                size -= 1
            draw.text((470, y), text, fill=color, font=font(size), anchor="mm")

        top = round(330 + 95 * max(0, 1-t/.32)**3)
        draw.rounded_rectangle((34, top, 906, top+475), 50, "#c8e6dc")
        draw.rounded_rectangle((34, top, 906, top+126), 50, "#f3fcf8")
        draw.rectangle((34, top+70, 906, top+126), "#f3fcf8")
        draw.ellipse((68, top+18, 158, top+108), ink)
        draw.text((113, top+60), "К", font=font(53), fill=lime, anchor="mm")
        center(top+45, "КиноЖдун", 44)
        center(top+94, "бот в Telegram", 30, "#49736a")
        draw.rounded_rectangle((71, top+154, 869, top+284), 27, "white")
        center(top+216, label, 48)
        pressed = t >= 1.35
        d = round(10 * max(0, 1-abs(t-1.35)/.14))
        draw.rounded_rectangle((71+d, top+301+d, 869-d, top+431-d), 27, ink if pressed else "#1278b8")
        if pressed:
            draw.line([(163, top+363), (180, top+381), (213, top+342)], fill=lime, width=8)
        center(top+364, "В списке ожидания" if pressed else f"Отслеживать «{label}»", 41,
               lime if pressed else "white")
        if 1.05 < t < 1.65:
            r = int(14+80*abs(t-1.35))
            draw.ellipse((727-r, top+405-r, 727+r, top+405+r), outline="white", width=5)
        if t >= 2.55:
            y = round(48-285*max(0, 1-(t-2.55)/.27)**3)
            draw.rounded_rectangle((34,y,906,y+242), 40, "#f6fbff")
            center(y+53, "КиноЖдун   ·   Пример уведомления", 33, "#38736a")
            center(y+120, label, 44)
            center(y+187, "Вышла новая серия" if series else "Премьера состоялась", 42)
        if t >= .3:
            center(905, "Открой бота под видео", 51, lime)
        layer.save(directory / f"track-{index:03}.png", compress_level=1)


def append_guide(film, intro, length, trailer, timing, target):
    from bot.services.evening_trailer import ffmpeg
    premiere = bool(film.get("badge"))
    title = film["title"] if premiere else "Дом Дракона"
    series = not premiere or film.get("media_type") == "tv"
    with TemporaryDirectory(prefix="guide-", dir=QUEUE) as tmp:
        job = Path(tmp)
        os.chmod(job, 0o770)
        (job/"job.json").write_text(json.dumps(dict(title=title, series=series, duration=DURATION)))
        (job/"ready").touch()
        deadline = time.monotonic() + 210
        while not (job/"done").exists():
            if (job/"failed").exists() or time.monotonic() >= deadline:
                raise RuntimeError("Scenora worker failed or timed out")
            time.sleep(.5)
        start = max(0, min(24, timing[0] - DURATION - 1))
        # Use a small audio overlap at the cut and leave the last half-second free of UI.
        filters = (
            "[0:v]fps=30,scale=720:1280,setsar=1,setpts=PTS-STARTPTS[v0];"
            rf"[1:v]trim=duration={DURATION},setpts=PTS-STARTPTS,crop=trunc(min(iw\,ih*9/16)/2)*2:trunc(min(ih\,iw*16/9)/2)*2,"
            "scale=720:1280,setsar=1,fps=30,boxblur=3:1:enable='lt(t,7.15)'[bg];"
            "[2:v]format=rgba,fade=in:st=0:d=0.16:alpha=1,fade=out:st=6.87:d=0.28:alpha=1[layer];"
            "[bg][layer]overlay=(W-w)/2:(H-h)/2:shortest=1[v1];[v0][v1]concat=n=2:v=1:a=0[v];"
            f"[3:a]adelay={round(length*1000)}:all=1[guide];"
        )
        if timing[3]:
            filters += (f"[1:a]asetpts=PTS-STARTPTS,atrim=duration=8.1,volume=0.14,afade=in:d=0.45,"
                        f"afade=out:st=7.85:d=0.25,adelay={round((length-.45)*1000)}:all=1[bed];"
                        "[0:a][bed][guide]amix=inputs=3:normalize=0,alimiter=limit=0.94[a]")
        else:
            filters += "[0:a][guide]amix=inputs=2:normalize=0,apad[a]"
        ffmpeg("-loglevel","error","-filter_complex_threads",2,"-threads",2,"-i",intro,
               "-stream_loop",-1,"-ss",start,"-threads",2,"-i",trailer,
               "-framerate",30,"-threads",1,"-i",job/"frames/%03d.png","-i",VOICE,
               "-filter_complex",filters,"-map","[v]","-map","[a]","-t",length+DURATION,
               "-c:v","libx264","-threads",2,"-preset","veryfast","-crf",17,"-pix_fmt","yuv420p",
               "-c:a","aac","-b:a","160k","-movflags","+faststart",target,timeout=300)
    return length + DURATION
