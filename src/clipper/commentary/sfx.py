"""Sound effects for commentary Shorts (CLP-148a), synthesized in code: no file to license
(spec, "Settled during the 2026-11-24 review", item 5). Ported from the studio v5 sample's
`sfx.py` (numpy there; plain Python here, the sounds are a few thousand samples each).

`write_sfx(public_dir)` writes `sfx/{whoosh,pop,click,ding}.wav` (48 kHz, mono, 16-bit),
the same bytes every time (a fixed noise seed). `clipper.commentary.render_plan` places
them; the Remotion composition plays them.
"""

from __future__ import annotations

import math
import random
import struct
import wave
from collections.abc import Callable
from pathlib import Path

RATE = 48000
SEED = 7


def _normalize(x: list[float], peak: float) -> list[float]:
    top = max(abs(v) for v in x) or 1.0
    return [v / top * peak for v in x]


def _fade(x: list[float], ms: float) -> list[float]:
    n = max(1, int(RATE * ms / 1000))
    for i in range(n):
        x[i] *= i / n
        x[-1 - i] *= i / n
    return x


def whoosh(rng: random.Random, dur: float = 0.42) -> list[float]:
    """White noise through a one-pole low-pass (twice) whose cutoff sweeps 300 Hz -> 6 kHz
    -> 1.5 kHz, under a swelling envelope."""
    n = int(RATE * dur)
    out, y, z = [], 0.0, 0.0
    for i in range(n):
        t = i / (n - 1)
        cutoff = 300 + 5700 * (t / 0.6) ** 2 if t < 0.6 else 6000 - 4500 * (t - 0.6) / 0.4
        alpha = 1 - math.exp(-2 * math.pi * cutoff / RATE)
        y += alpha * (rng.gauss(0.0, 1.0) - y)
        z += alpha * (y - z)
        out.append(z * math.sin(math.pi * t) ** 1.5 * (0.4 + 0.6 * t))
    return _fade(_normalize(out, 0.55), 4)


def pop(rng: random.Random, dur: float = 0.12) -> list[float]:
    """A sine whose pitch falls 900 -> 350 Hz with a fast decay."""
    out, phase = [], 0.0
    for i in range(int(RATE * dur)):
        t = i / RATE
        phase += 2 * math.pi * (350 + 550 * math.exp(-t / 0.025)) / RATE
        out.append(math.sin(phase) * math.exp(-t / 0.03))
    return _fade(_normalize(out, 0.5), 2)


def ding(rng: random.Random, dur: float = 0.6) -> list[float]:
    """A bell: 1.32 kHz with inharmonic 2.64 and 3.99 kHz partials."""
    out = []
    for i in range(int(RATE * dur)):
        t = i / RATE
        out.append(
            math.sin(2 * math.pi * 1320 * t) * math.exp(-t / 0.18)
            + 0.45 * math.sin(2 * math.pi * 2640 * t) * math.exp(-t / 0.09)
            + 0.2 * math.sin(2 * math.pi * 3990 * t) * math.exp(-t / 0.05)
        )
    return _fade(_normalize(out, 0.45), 2)


def click(rng: random.Random, dur: float = 0.04) -> list[float]:
    """A short mouse click: a noise tick plus a 2.2 kHz blip."""
    out = []
    for i in range(int(RATE * dur)):
        t = i / RATE
        out.append(
            rng.gauss(0.0, 1.0) * math.exp(-t / 0.004)
            + math.sin(2 * math.pi * 2200 * t) * math.exp(-t / 0.006)
        )
    return _fade(_normalize(out, 0.4), 1)


SOUNDS: dict[str, Callable[[random.Random], list[float]]] = {
    "sfx/whoosh.wav": whoosh,
    "sfx/pop.wav": pop,
    "sfx/ding.wav": ding,
    "sfx/click.wav": click,
}
"""Public-dir path -> synthesizer; the paths `render_plan` uses."""


def _write_wav(path: Path, samples: list[float]) -> None:
    """16-bit PCM, little-endian as WAV requires (explicit, never the host's order)."""
    ints = [max(-32767, min(32767, round(v * 32767))) for v in samples]
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(RATE)
        fh.writeframes(struct.pack(f"<{len(ints)}h", *ints))


def write_sfx(public_dir: Path) -> list[Path]:
    """Write every sound under `public_dir`; returns their paths."""
    rng = random.Random(SEED)  # noqa: S311 - sound synthesis, not security
    written = []
    for name, make in SOUNDS.items():
        path = public_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_wav(path, make(rng))
        written.append(path)
    return written
