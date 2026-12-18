"""Original underscoring and interface cues, generated at edit time."""
import wave
import numpy as np

RATE = 48000


def compose(path, duration, cuts, guide=None, style="pulse"):
    sound = np.zeros(round(RATE * duration), dtype=np.float32)
    rng = np.random.default_rng(486)
    pulse = style == "pulse"
    base = 55 if pulse else 49

    def note(at, seconds, hz, volume, decay=2, bend=0, attack=.015, noise=False):
        start = round(at * RATE)
        buf = sound[start:start + round(seconds * RATE)]
        if not len(buf):
            return
        t = np.arange(len(buf)) / RATE
        env = (1 - np.exp(-t / attack)) * np.exp(-decay*t/seconds)
        env *= np.clip((seconds-t)/.06, 0, 1)
        if noise:
            # Band-limited breath, no sampled sound effects.
            x = rng.standard_normal(len(t))
            y = np.convolve(x, np.ones(24)/5, mode="same")
        else:
            y = np.sin(2*np.pi*(hz*t + bend*(1-np.exp(-22*t))))
        buf += y * volume * env

    interval = .36 if pulse else .47
    for i, at in enumerate(np.arange(0, duration, interval)):
        if guide and at >= guide:
            break
        root = base * (1, .794, .891, .749)[(i//8) % 4]
        if i % 8 == 0:
            for ratio in (2, 3, 4.7568):
                note(at, interval*10, root*ratio, .068, 1.6, attack=.46)
            note(at, 1.2, 49, .22, 4, 4)
        if i % 2 == 0:
            note(at, .54, root, .16, 3, .6)
            note(at, .36, root*2, .09, 3)
        if pulse or i % 2:
            note(at, .72, root*(4,6,8,9.5136,6,4,6,8)[i%8], .064, 4)
        if i % 4 == 2:
            note(at, .19, 0, .022, 6, noise=True)
    for at in cuts:
        if at > .5 and (guide is None or at < guide):
            note(at-.26, .39, 0, .024, 1.1, attack=.2, noise=True)
            note(at, .35, 74, .11, 4, 1.4)
    if guide:
        note(guide, 3.8, 165, .085, 3, attack=.3)
        note(guide+1.35, .10, 820, .09, 8, .8, .002)
        for offset, hz in ((2.55, 880), (2.68, 1318.51)):
            note(guide+offset, .72, hz, .078, 5, attack=.004)
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", ""))
        out.writeframes((np.clip(sound, -1, 1)*32767).astype("<i2").tobytes())
