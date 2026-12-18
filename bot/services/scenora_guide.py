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
    """Collect the original offline Chrome recording through the Scenora job queue."""
    with TemporaryDirectory(prefix="guide-", dir=QUEUE) as tmp:
        job = Path(tmp)
        os.chmod(job, 0o770)
        (job/"job.json").write_text(json.dumps(dict(title=title, series=series, duration=duration)))
        (job/"ready").touch()
        deadline = time.monotonic() + 210
        while not (job/"done").exists():
            if (job/"failed").exists() or time.monotonic() >= deadline:
                raise RuntimeError("Scenora worker failed or timed out")
            time.sleep(.5)
        import shutil
        shutil.copytree(job/"frames", directory)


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
