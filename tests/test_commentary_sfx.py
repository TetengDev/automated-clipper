"""Synthesized SFX for commentary Shorts (CLP-148a): made in code, so they need no licence
(spec, "Settled during the 2026-11-24 review", item 5)."""

from __future__ import annotations

import wave
from array import array
from pathlib import Path

import numpy as np
import pytest

from clipper.commentary import render_plan as rp
from clipper.commentary import sfx


def _read(path: Path) -> tuple[int, int, np.ndarray]:
    with wave.open(str(path), "rb") as fh:
        rate, channels = fh.getframerate(), fh.getnchannels()
        assert fh.getsampwidth() == 2
        data = np.frombuffer(fh.readframes(fh.getnframes()), dtype="<i2")
    return rate, channels, data.astype(np.float64) / 32768


def test_writes_every_sound_the_plan_uses(tmp_path: Path) -> None:
    written = sfx.write_sfx(tmp_path)
    names = {p.relative_to(tmp_path).as_posix() for p in written}
    assert names == set(rp.SFX_GAIN)


def test_sounds_are_short_quiet_mono_48k(tmp_path: Path) -> None:
    for path in sfx.write_sfx(tmp_path):
        rate, channels, data = _read(path)
        assert (rate, channels) == (48000, 1)
        assert 0.02 < len(data) / rate < 1.0
        assert 0.2 < np.abs(data).max() <= 0.6


def test_pcm_is_little_endian_whatever_the_host_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WAV data is little-endian: a big-endian host's native `array` bytes must not leak."""

    class BigEndianArray(array):  # type: ignore[type-arg]
        def tobytes(self) -> bytes:
            swapped = array(self.typecode, self)
            swapped.byteswap()
            return swapped.tobytes()

    monkeypatch.setattr(sfx, "array", BigEndianArray, raising=False)
    path = tmp_path / "x.wav"
    sfx._write_wav(path, [0.5, -0.25, 1.5])
    with wave.open(str(path), "rb") as fh:
        frames = fh.readframes(fh.getnframes())
    assert frames == (16384).to_bytes(2, "little", signed=True) + (-8192).to_bytes(
        2, "little", signed=True
    ) + (32767).to_bytes(2, "little", signed=True)


def test_sounds_are_the_same_every_time(tmp_path: Path) -> None:
    a = [p.read_bytes() for p in sfx.write_sfx(tmp_path / "a")]
    b = [p.read_bytes() for p in sfx.write_sfx(tmp_path / "b")]
    assert a == b
