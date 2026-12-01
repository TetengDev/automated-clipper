"""Commentary `voicing` stage (CLP-147).

Kokoro is faked at the synth seam: a line's "phonemes" are its letters, each spoken for
`STEP / speed` seconds, so every timing is known in advance. Stories are the rows the
scripting stage (CLP-146) stores. The real model runs in test_tts.py (`slow`).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import sqlite3
import wave
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from clipper.commentary.config import (
    Channel,
    CommentaryConfig,
    CommentaryOverrides,
    CommentarySettings,
    Game,
)
from clipper.config import AppConfig
from clipper.db import connect, migrate
from clipper.jobs.models import Job, JobStatus, to_iso
from clipper.jobs.queue import JobConflict
from clipper.jobs.stages import PermanentError, SkipJob, StageContext
from clipper.pipeline import commentary, tts
from clipper.pipeline import commentary_voice as cv
from clipper.pipeline.commentary_sources import ALERT_MARKER
from clipper.pipeline.common import MediaError
from clipper.urls import SourceRef

T0 = datetime(2026, 11, 26, 11, 0, tzinfo=UTC)
NOW = to_iso(T0)
ACCOUNT = "random_gaming_yt"
DAY = SourceRef("commentary", f"{ACCOUNT}:2026-11-26")
STEP = 0.06
SR = tts.SAMPLE_RATE


# --- the fake synthesiser ------------------------------------------------------------------


def phonemes(text: str) -> str:
    return " ".join("".join(c for c in w.lower() if c.isalpha()) for w in text.split()).strip()


def spoken_s(text: str, speed: float) -> float:
    """First to last phone of the fake's audio for `text` at `speed`."""
    return len(phonemes(text)) * STEP / speed


class FakeSynth:
    engine_version = "0.6.1"

    def __init__(
        self,
        *,
        errors: Sequence[str] = (),
        amplitude: float = 0.3,
        garbled: Sequence[str] = (),
        raises: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[list[int], str, float]] = []
        self.errors, self.amplitude, self.garbled, self.raises = errors, amplitude, garbled, raises

    def __call__(
        self, lines: Sequence[tts.LineRequest], voice: str, speed: float
    ) -> list[tts.LineAudio]:
        self.calls.append(([x.index for x in lines], voice, speed))
        if self.raises is not None:
            raise self.raises
        out = []
        for line in lines:
            if line.text in self.errors:
                out.append(tts.LineAudio(line.index, speed, None, error="Nothing to synthesize"))
                continue
            ph = phonemes(line.text)
            step, t, timings = STEP / speed, 0.05, []
            for ch in ph:
                timings.append((ch, t, t + step))
                t += step
            timings.append((".", t, t))
            audio = np.zeros(round((t + 0.05) * SR), dtype=np.float32)
            audio[round(0.05 * SR) : round(t * SR)] = self.amplitude
            tokens = tuple((w, phonemes(w)) for w in line.text.split())
            if line.text in self.garbled:  # the tokens' phonemes match nothing spoken
                tokens = tuple((w, "zzzzzzzzzz") for w in line.text.split())
            out.append(tts.LineAudio(line.index, speed, audio, tuple(timings), tokens, 0.2))
        return out


# --- fixtures ------------------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = connect(tmp_path / "state.db")
    migrate(c)
    c.execute(
        "INSERT INTO jobs (id, platform, item_id, creator, source_url, status, created_at,"
        " updated_at) VALUES (1, ?, ?, ?, '', 'voicing', ?, ?)",
        (DAY.platform, DAY.item_id, ACCOUNT, NOW, NOW),
    )
    yield c
    c.close()


@pytest.fixture
def media(tmp_path: Path) -> Path:
    path = tmp_path / "media" / DAY.key
    path.mkdir(parents=True)
    return path


def _job(attempts: int = 1) -> Job:
    return Job(
        id=1,
        ref=DAY,
        creator=ACCOUNT,
        source_url="",
        status=JobStatus.VOICING,
        is_stream=False,
        attempts=attempts,
    )


def _ctx(conn: sqlite3.Connection, media: Path, worker_id: str | None = None) -> StageContext:
    return StageContext(media, conn, AppConfig(), lambda: T0, worker_id=worker_id)


def spoken(text: str, at: float) -> dict[str, Any]:
    return {"text": text, "time_s": at, "kind": "spoken"}


def callout(text: str, at: float) -> dict[str, Any]:
    return {"text": text, "time_s": at, "kind": "callout"}


_slugs = iter(range(1000))


def _story(
    conn: sqlite3.Connection,
    rank: int,
    lines: Sequence[dict[str, Any]],
    *,
    runtime: float = 30.0,
    status: str = "re_rendering",
    version: int = 1,
) -> int:
    clip_id = int(
        conn.execute(
            "INSERT INTO clips (job_id, rank, status, current_version, created_at, updated_at)"
            " VALUES (1, ?, ?, ?, ?, ?)",
            (rank, status, version, NOW, NOW),
        ).lastrowid
        or 0
    )
    script = json.dumps({"lines": list(lines), "cards": []})
    for v in range(1, version + 1):
        conn.execute(
            "INSERT INTO clip_versions (clip_id, version, start_s, end_s, title, created_at)"
            " VALUES (?, ?, 0, ?, 't', ?)",
            (clip_id, v, runtime, NOW),
        )
        conn.execute(
            "INSERT INTO commentary_stories (clip_id, version, hook, script, excerpts,"
            " guardrails, created_at, format) VALUES (?, ?, 'hook', ?, '[]', '{}', ?, '{}')",
            (clip_id, v, script, NOW),
        )
    for _ in range(2):
        slug = f"Clip{next(_slugs)}"
        conn.execute(
            "INSERT INTO story_candidates (job_id, account_id, twitch_clip_id, broadcaster_id,"
            " broadcaster_login, url, view_count, duration_s, clip_created_at, score,"
            " used_by_clip_id, created_at, updated_at)"
            " VALUES (1, ?, ?, '1', 'kai', 'u', 1, 30, ?, 1, ?, ?, ?)",
            (ACCOUNT, slug, NOW, clip_id, NOW, NOW),
        )
    return clip_id


LINES = [
    spoken("Kai is about to lose them all", 0.2),
    callout("WAIT FOR IT", 3.0),
    spoken("Five cop cars and one bridge", 4.0),
    spoken("Chat thinks he is done here", 8.0),
]


def run(
    conn: sqlite3.Connection,
    media: Path,
    synth: FakeSynth,
    *,
    settings: CommentarySettings | None = None,
    alert: list[str] | None = None,
    worker_id: str | None = None,
    attempts: int = 1,
) -> None:
    config = _config(settings)
    cv.voice_stories(
        _job(attempts),
        _ctx(conn, media, worker_id),
        synth=synth,
        load=lambda ctx: config,
        alert=(alert.append if alert is not None else _no_alert),
    )


def _config(settings: CommentarySettings | None = None, **overrides: Any) -> CommentaryConfig:
    """The job's channel, with `settings` as the defaults and the channel's `overrides`."""
    channel = Channel(
        account=ACCOUNT,
        source="twitch_clips",
        prompt="commentary_gaming_v1",
        games=[Game(name="Grand Theft Auto VI", game_id="1867279146")],
        overrides=CommentaryOverrides(**overrides),
    )
    return CommentaryConfig(defaults=settings or CommentarySettings(), channels=[channel])


def _no_alert(text: str) -> None:
    raise AssertionError(f"unexpected alert: {text}")


def _voice(media: Path, rank: int = 1, version: int = 1) -> dict[str, Any]:
    return json.loads(
        (media / "clips" / str(rank) / "voice" / f"v{version}" / "voice.json").read_text()
    )


def _wav(media: Path, rank: int = 1, version: int = 1) -> tuple[Any, np.ndarray]:
    path = media / "clips" / str(rank) / "voice" / f"v{version}" / "narration.wav"
    with wave.open(str(path), "rb") as w:
        params = w.getparams()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    return params, pcm


def _status(conn: sqlite3.Connection, clip_id: int) -> str:
    return conn.execute("SELECT status FROM clips WHERE id = ?", (clip_id,)).fetchone()[0]


def _used(conn: sqlite3.Connection, clip_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM story_candidates WHERE used_by_clip_id = ?", (clip_id,)
    ).fetchone()
    return int(row[0])


# --- registration --------------------------------------------------------------------------


def test_voicing_is_built_and_rendering_is_still_a_placeholder() -> None:
    assert commentary.BUILT[JobStatus.VOICING] is cv.STAGE
    assert JobStatus.VOICING not in commentary.NOT_BUILT
    assert JobStatus.RENDERING in commentary.NOT_BUILT
    assert cv.STAGE.artifact is None  # the files are per clip; the stage checks them itself


# --- the artifact --------------------------------------------------------------------------


def test_narration_is_mono_16_bit_24k_and_exactly_the_runtime(conn, media) -> None:
    _story(conn, 1, LINES, runtime=29.5)
    run(conn, media, FakeSynth())

    params, pcm = _wav(media)
    assert (params.nchannels, params.sampwidth, params.framerate) == (1, 2, 24000)
    assert params.nframes == round(29.5 * 24000)
    peak = float(np.abs(pcm).max()) / 32767
    assert 0 < peak <= 10 ** (-1 / 20)


def test_each_spoken_line_starts_at_its_planned_time(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())

    _, pcm = _wav(media)
    data = _voice(media)
    for line in data["lines"]:
        if line["kind"] != "spoken":
            continue
        assert line["start_s"] == pytest.approx(line["planned_s"])
        assert line["words"][0]["start_s"] == pytest.approx(line["start_s"])
        assert line["words"][-1]["end_s"] == pytest.approx(line["end_s"])
        start = round(line["start_s"] * SR)
        assert np.abs(pcm[start : start + 200]).max() > 0  # speech at the planned start
        lead = round((line["start_s"] - 0.04) * SR)
        if lead > 0:
            assert np.abs(pcm[lead - 240 : lead - 10]).max() == 0  # silence before it
    # nothing but silence between the second and third spoken line
    second, third = data["lines"][2], data["lines"][3]
    gap = pcm[round((second["end_s"] + 0.05) * SR) : round((third["start_s"] - 0.05) * SR)]
    assert np.abs(gap).max() == 0


def test_voice_json_follows_the_contract(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())

    data = _voice(media)
    assert data["schema"] == 1
    assert data["engine"] == "kokoro-onnx"
    assert data["engine_version"] == "0.6.1"
    assert data["model_sha256"] == tts.MODEL.sha256
    assert data["voices_sha256"] == tts.VOICES.sha256
    assert (data["voice"], data["speed"]) == ("am_fenrir", 1.15)
    assert (data["sample_rate"], data["duration_s"]) == (24000, 30.0)
    assert data["timing_source"] == "kokoro"
    assert data["synth_s"] == pytest.approx(0.6)
    assert data["rtf"] > 0
    assert set(data) == {
        "schema", "engine", "engine_version", "model_sha256", "voices_sha256", "voice",
        "speed", "sample_rate", "duration_s", "script_sha256", "timing_source", "lines",
        "synth_s", "rtf",
    }  # fmt: skip
    assert [x["index"] for x in data["lines"]] == [0, 1, 2, 3]
    first, call, *_ = data["lines"]
    assert set(first) == {
        "index", "text", "kind", "planned_s", "start_s", "end_s", "speed_used", "words",
    }  # fmt: skip
    assert first["text"] == "Kai is about to lose them all"
    assert first["speed_used"] == 1.15
    assert [w["text"] for w in first["words"]] == first["text"].split(" ")
    words = first["words"]
    assert all(a["end_s"] <= b["start_s"] + 1e-9 for a, b in itertools.pairwise(words))
    assert words[0]["end_s"] - words[0]["start_s"] == pytest.approx(3 * STEP / 1.15, abs=1e-3)
    # a callout is listed, with no audio and no words
    assert call == {
        "index": 1, "text": "WAIT FOR IT", "kind": "callout", "planned_s": 3.0,
        "start_s": 3.0, "end_s": 3.0, "speed_used": None, "words": [],
    }  # fmt: skip
    vdir = media / "clips" / "1" / "voice" / "v1"
    assert sorted(p.name for p in vdir.iterdir()) == ["narration.wav", "voice.json"]


def test_script_sha256_is_the_script_voice_and_speed(conn, media) -> None:
    clip_id = _story(conn, 1, LINES)
    run(conn, media, FakeSynth())
    script = conn.execute(
        "SELECT script FROM commentary_stories WHERE clip_id = ?", (clip_id,)
    ).fetchone()[0]
    expected = hashlib.sha256(f"{script}\n{'am_fenrir'}\n{1.15!r}".encode()).hexdigest()
    assert _voice(media)["script_sha256"] == cv.script_sha256(script, "am_fenrir", 1.15)
    assert _voice(media)["script_sha256"] == expected


def test_voice_and_speed_come_from_the_channel_settings(conn, media) -> None:
    _story(conn, 1, LINES)
    synth = FakeSynth()
    run(conn, media, synth, settings=CommentarySettings(voice="am_michael", voice_speed=1.0))
    assert synth.calls[0] == ([0, 2, 3], "am_michael", 1.0)
    data = _voice(media)
    assert (data["voice"], data["speed"]) == ("am_michael", 1.0)


def test_the_channel_overrides_win_over_the_defaults(conn, media) -> None:
    _story(conn, 1, LINES)
    synth = FakeSynth()
    config = _config(CommentarySettings(), voice="am_michael", voice_speed=1.05)
    cv.voice_stories(
        _job(), _ctx(conn, media), synth=synth, load=lambda ctx: config, alert=_no_alert
    )
    assert synth.calls[0] == ([0, 2, 3], "am_michael", 1.05)
    assert (_voice(media)["voice"], _voice(media)["speed"]) == ("am_michael", 1.05)


def test_an_account_without_a_commentary_channel_skips_the_day(conn, media) -> None:
    _story(conn, 1, LINES)
    synth = FakeSynth()
    config = CommentaryConfig()
    with pytest.raises(SkipJob, match=f"no commentary channel for account {ACCOUNT}"):
        cv.voice_stories(
            _job(), _ctx(conn, media), synth=synth, load=lambda ctx: config, alert=_no_alert
        )
    assert not synth.calls


def test_the_current_version_is_voiced_into_its_own_dir(conn, media) -> None:
    _story(conn, 2, LINES, version=2)
    run(conn, media, FakeSynth())
    assert _voice(media, rank=2, version=2)["lines"]
    assert not (media / "clips" / "2" / "voice" / "v1").exists()


def test_clips_that_are_not_waiting_for_a_video_are_left_alone(conn, media) -> None:
    _story(conn, 1, LINES, status="archived")
    _story(conn, 2, LINES)
    synth = FakeSynth()
    run(conn, media, synth)
    assert len(synth.calls) == 1
    assert not (media / "clips" / "1").exists()
    assert _voice(media, rank=2)


def test_a_line_at_zero_keeps_no_lead_in_before_the_start(conn, media) -> None:
    _story(conn, 1, [spoken("Watch this", 0.0), *LINES[1:]])
    run(conn, media, FakeSynth())
    _, pcm = _wav(media)
    assert np.abs(pcm[:100]).max() > 0
    assert _voice(media)["lines"][0]["start_s"] == 0.0


def test_a_loud_line_is_turned_down_to_minus_1_dbfs_without_other_processing(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth(amplitude=1.4))
    _, pcm = _wav(media)
    peak = float(np.abs(pcm).max()) / 32767
    assert peak == pytest.approx(10 ** (-1 / 20), abs=1e-3)


def test_a_line_that_does_not_align_falls_back_to_proportional_timings(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth(garbled=["Five cop cars and one bridge"]))
    data = _voice(media)
    assert data["timing_source"] == "proportional"
    line = data["lines"][2]
    assert line["start_s"] == pytest.approx(4.0)
    assert line["end_s"] == pytest.approx(4.0 + spoken_s(line["text"], 1.15))
    assert [w["text"] for w in line["words"]] == line["text"].split()


# --- idempotency ---------------------------------------------------------------------------


def test_a_voiced_story_is_not_voiced_again(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())
    before = _voice(media)

    synth = FakeSynth()
    run(conn, media, synth)
    assert synth.calls == []
    assert _voice(media) == before


def test_a_changed_speed_voices_the_story_again(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())
    synth = FakeSynth()
    run(conn, media, synth, settings=CommentarySettings(voice_speed=1.1))
    assert synth.calls and _voice(media)["speed"] == 1.1


def test_a_missing_wav_voices_the_story_again(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())
    (media / "clips" / "1" / "voice" / "v1" / "narration.wav").unlink()
    synth = FakeSynth()
    run(conn, media, synth)
    assert synth.calls
    assert (media / "clips" / "1" / "voice" / "v1" / "narration.wav").is_file()


def test_a_truncated_wav_voices_the_story_again(conn, media) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())
    path = media / "clips" / "1" / "voice" / "v1" / "narration.wav"
    with wave.open(str(path), "rb") as w:
        params, frames = w.getparams(), w.readframes(SR)  # the first second only
    with wave.open(str(path), "wb") as w:
        w.setparams(params)
        w.writeframes(frames)
    synth = FakeSynth()
    run(conn, media, synth)
    assert synth.calls
    _, track = _wav(media)
    assert len(track) == round(30.0 * SR)


def test_the_wav_is_flushed_to_disk_before_it_is_renamed_into_place(
    conn, media, monkeypatch
) -> None:
    import os

    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def replace(src: Any, dst: Any) -> None:
        events.append(f"replace {Path(dst).name}")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())
    wav_at = events.index("replace narration.wav")
    assert "fsync" in events[:wav_at]


# --- overrun ladder ------------------------------------------------------------------------


LONG = "Kai floors it past five cop cars on the bridge"


def _overrun(fits_at: float, *, at: float = 2.0) -> list[dict[str, Any]]:
    """A long line at `at` whose next spoken line starts just early enough for it to fit
    at `fits_at` (and not faster than that). "Go" before it ends at 0.30 s."""
    nxt = at + spoken_s(LONG, fits_at) - 0.1 + 0.002
    return [spoken("Go", 0.2), spoken(LONG, at), spoken("Chat is not ready", round(nxt, 3))]


def _no_room() -> list[dict[str, Any]]:
    """Too long even at 1.35, with too little free time before it to move earlier."""
    return _overrun(1.8, at=0.4)


def test_an_overrunning_line_is_sped_up_in_steps_until_it_fits(conn, media) -> None:
    _story(conn, 1, _overrun(1.25))
    synth = FakeSynth()
    run(conn, media, synth)

    assert [(idx, speed) for idx, _, speed in synth.calls] == [
        ([0, 1, 2], 1.15),
        ([1], 1.2),
        ([1], 1.25),
    ]
    lines = _voice(media)["lines"]
    assert [x["speed_used"] for x in lines] == [1.15, 1.25, 1.15]
    assert lines[1]["start_s"] == pytest.approx(2.0)
    assert lines[1]["end_s"] <= lines[2]["start_s"] + 0.1


@pytest.mark.parametrize(
    ("base", "tried"),
    [(1.17, [1.17, 1.22, 1.27, 1.32, 1.35]), (1.33, [1.33, 1.35])],
)
def test_the_ladder_ends_at_exactly_1_35_from_a_base_off_the_step_grid(
    conn, media, base: float, tried: list[float]
) -> None:
    _story(conn, 1, _overrun(1.35))
    synth = FakeSynth()
    run(conn, media, synth, settings=CommentarySettings(voice_speed=base))

    assert [speed for _, _, speed in synth.calls] == tried
    lines = _voice(media)["lines"]
    assert lines[1]["speed_used"] == 1.35
    assert lines[1]["start_s"] == pytest.approx(2.0)  # fits at 1.35: no shift


def test_a_line_too_long_at_1_35_moves_earlier_into_the_free_gap(conn, media) -> None:
    lines = _overrun(1.42)  # needs ~1.42: 1.35 plus a shift
    _story(conn, 1, lines)
    synth = FakeSynth()
    run(conn, media, synth)

    assert [speed for _, _, speed in synth.calls] == [1.15, 1.2, 1.25, 1.3, 1.35]
    out = _voice(media)["lines"]
    assert out[1]["speed_used"] == 1.35
    assert out[1]["start_s"] < 2.0
    assert out[1]["start_s"] >= out[0]["end_s"]
    assert out[1]["end_s"] == pytest.approx(out[2]["start_s"] + 0.1)
    assert out[1]["words"][0]["start_s"] == pytest.approx(out[1]["start_s"])


def test_the_last_line_must_end_by_the_end_of_the_short(conn, media) -> None:
    runtime = 10.0
    at = runtime - spoken_s(LONG, 1.3) + 0.001  # fits at 1.35 only
    _story(conn, 1, [spoken("Go", 0.2), spoken(LONG, round(at, 3))], runtime=runtime)
    run(conn, media, FakeSynth())
    out = _voice(media)["lines"]
    assert out[1]["speed_used"] == 1.35
    assert out[1]["end_s"] <= runtime


GO_END = 0.2 + spoken_s("Go", 1.15)
"""Where "Go" (at 0.2 s, at the base speed) ends."""


def _into_go(overlap: float) -> list[dict[str, Any]]:
    """LONG at 0.6 s, too long at 1.35 by the gap back to "Go"'s end plus `overlap`: it
    fits only by starting `overlap` seconds before "Go" ends."""
    nxt = GO_END + spoken_s(LONG, 1.35) - 0.1 - overlap
    return [spoken("Go", 0.2), spoken(LONG, 0.6), spoken("Chat is not ready", round(nxt, 6))]


def test_a_line_may_move_into_the_previous_line_by_up_to_the_slack(conn, media) -> None:
    clip = _story(conn, 1, _into_go(0.05))
    run(conn, media, FakeSynth())

    assert _status(conn, clip) == "re_rendering"
    go, long, _ = _voice(media)["lines"]
    assert long["speed_used"] == 1.35
    assert long["start_s"] == pytest.approx(GO_END - 0.05, abs=1e-5)
    assert go["end_s"] - long["start_s"] == pytest.approx(0.05, abs=1e-5)


def test_a_line_needing_more_than_the_slack_into_the_previous_line_is_dropped(conn, media) -> None:
    clip = _story(conn, 1, _into_go(0.15))
    with pytest.raises(SkipJob, match=r"line at 0\.6 s is 0\.45 s too long"):
        run(conn, media, FakeSynth(), alert=[])
    assert _status(conn, clip) == "archived"


def test_the_overlap_is_measured_from_the_previous_lines_real_end(conn, media) -> None:
    """The middle line is sped up to 1.2 (no shift), so it ends ~0.1 s earlier than at
    1.15. The last line, 0.07 s too long at 1.35 for the end of the Short, may start
    0.08 s before that real end; measured from the 1.15 end it would need 0.18 s."""
    nxt = 2.0 + spoken_s(LONG, 1.15) - 0.11  # LONG overruns at 1.15 by 0.01, fits at 1.2
    real_end = 2.0 + spoken_s(LONG, 1.2)
    last = "Chat is not ready"
    runtime = nxt + spoken_s(last, 1.35) - 0.07
    lines = [spoken("Go", 0.2), spoken(LONG, 2.0), spoken(last, round(nxt, 6))]
    clip = _story(conn, 1, lines, runtime=runtime)
    run(conn, media, FakeSynth())

    assert _status(conn, clip) == "re_rendering"
    _, long, end = _voice(media)["lines"]
    assert (long["speed_used"], long["start_s"]) == (1.2, 2.0)
    assert long["end_s"] == pytest.approx(real_end, abs=1e-5)
    assert end["speed_used"] == 1.35
    assert real_end - end["start_s"] == pytest.approx(0.08, abs=1e-5)
    assert end["end_s"] == pytest.approx(runtime, abs=1e-5)


def test_a_line_after_a_moved_line_has_no_room_left(conn, media) -> None:
    """A moved line ends at the next line's start plus the slack, so that next line
    cannot move earlier too (guard: same before and after the overlap rule)."""
    lines = _into_go(0.05)
    last = lines[2]["text"]
    runtime = lines[2]["time_s"] + spoken_s(last, 1.35) - 0.02
    clip = _story(conn, 1, lines, runtime=runtime)
    at = f"{lines[2]['time_s']:.1f}".replace(".", r"\.")
    with pytest.raises(SkipJob, match=rf"line at {at} s is 0\.02 s too long"):
        run(conn, media, FakeSynth(), alert=[])
    assert _status(conn, clip) == "archived"


def test_the_first_line_never_moves_before_zero(conn, media) -> None:
    """Guard: the slack is an overlap with a previous line, never a start below 0."""
    runtime = 0.03 + spoken_s(LONG, 1.35) - 0.05
    clip = _story(conn, 1, [spoken(LONG, 0.03)], runtime=runtime)
    with pytest.raises(SkipJob, match=r"line at 0\.0 s is 0\.05 s too long"):
        run(conn, media, FakeSynth(), alert=[])
    assert _status(conn, clip) == "archived"


def test_a_story_that_cannot_fit_is_dropped_and_its_clips_freed(conn, media) -> None:
    dropped = _story(conn, 1, _no_room())  # no room before it either
    kept = _story(conn, 2, LINES)
    run(conn, media, FakeSynth(), alert=[])

    assert _status(conn, dropped) == "archived"
    assert _used(conn, dropped) == 0
    assert not (media / "clips" / "1" / "voice" / "v1" / "voice.json").exists()
    assert _status(conn, kept) == "re_rendering"
    assert _used(conn, kept) == 2
    assert _voice(media, rank=2)


def test_a_line_kokoro_cannot_speak_drops_its_story(conn, media) -> None:
    dropped = _story(conn, 1, [spoken("...", 0.2), *LINES[1:]])
    _story(conn, 2, LINES)
    run(conn, media, FakeSynth(errors=["..."]))
    assert _status(conn, dropped) == "archived"
    assert _used(conn, dropped) == 0


def test_an_unreadable_script_drops_its_story(conn, media) -> None:
    dropped = _story(conn, 1, LINES)
    conn.execute(
        "UPDATE commentary_stories SET script = '{\"lines\": 3}' WHERE clip_id = ?", (dropped,)
    )
    _story(conn, 2, LINES)
    run(conn, media, FakeSynth())
    assert _status(conn, dropped) == "archived"


def test_the_drop_is_fenced_on_the_lease(conn, media) -> None:
    clip_id = _story(conn, 1, _no_room())
    # nobody holds the lease
    with pytest.raises(JobConflict):
        run(conn, media, FakeSynth(), worker_id="w1")
    assert _status(conn, clip_id) == "re_rendering"
    assert _used(conn, clip_id) == 2


def test_the_drop_lands_under_a_held_lease(conn, media) -> None:
    clip_id = _story(conn, 1, _no_room())
    _story(conn, 2, LINES)
    until = to_iso(T0 + timedelta(minutes=30))
    conn.execute("UPDATE jobs SET worker_id = 'w1', lease_until = ? WHERE id = 1", (until,))
    run(conn, media, FakeSynth(), worker_id="w1")
    assert _status(conn, clip_id) == "archived"


def test_no_story_left_skips_the_day_with_one_alert(conn, media) -> None:
    _story(conn, 1, _no_room())
    _story(conn, 2, [spoken("...", 0.2), *LINES[1:]])
    alerts: list[str] = []
    with pytest.raises(SkipJob, match="no story could be voiced"):
        run(conn, media, FakeSynth(errors=["..."]), alert=alerts)
    assert len(alerts) == 1
    assert "No commentary Short today" in alerts[0]
    assert (media / ALERT_MARKER).is_file()

    with pytest.raises(SkipJob):  # a re-claimed run does not alert again
        run(conn, media, FakeSynth(errors=["..."]), alert=alerts)
    assert len(alerts) == 1


def test_no_scripted_story_is_a_quiet_skip(conn, media) -> None:
    with pytest.raises(SkipJob, match="no scripted story"):
        run(conn, media, FakeSynth())


# --- failures ------------------------------------------------------------------------------


def test_a_tts_crash_is_raised_for_the_worker_to_retry(conn, media) -> None:
    clip_id = _story(conn, 1, LINES)
    with pytest.raises(MediaError):
        run(conn, media, FakeSynth(raises=MediaError("tts failed (exit 1)")))
    assert _status(conn, clip_id) == "re_rendering"


def test_an_unknown_voice_fails_the_day(conn, media) -> None:
    _story(conn, 1, LINES)
    with pytest.raises(PermanentError):
        run(conn, media, FakeSynth(raises=PermanentError("voice 'am_x' is not in the file")))


def test_a_retry_resumes_after_the_stories_already_voiced(conn, media) -> None:
    _story(conn, 1, LINES)
    _story(conn, 2, [spoken("Second story here", 0.2), *LINES[1:]])

    class FailSecond(FakeSynth):
        def __call__(self, lines, voice, speed):  # type: ignore[no-untyped-def]
            if any(x.text == "Second story here" for x in lines):
                raise MediaError("tts failed (exit 1)")
            return super().__call__(lines, voice, speed)

    with pytest.raises(MediaError):
        run(conn, media, FailSecond())
    assert _voice(media, rank=1)
    synth = FakeSynth()
    run(conn, media, synth)
    assert len(synth.calls) == 1  # only the second story
    assert _voice(media, rank=2)


# --- the default synthesiser ---------------------------------------------------------------


def test_the_default_synth_uses_the_verified_model_and_a_tmpdir_on_the_media_volume(
    conn, media, monkeypatch
) -> None:
    _story(conn, 1, LINES)
    seen: dict[str, Any] = {}
    paths = tts.ModelPaths(Path("/models/kokoro/kokoro-v1.0.onnx"), Path("/models/v.bin"))
    monkeypatch.setattr(tts, "ensure_model", lambda: paths)

    def fake_kokoro(model_paths: tts.ModelPaths, tmp_root: Path) -> FakeSynth:
        seen["paths"], seen["tmp_root"] = model_paths, tmp_root
        tmp_root.mkdir(parents=True, exist_ok=True)
        (tmp_root / "leftover").write_text("x")
        return FakeSynth()

    monkeypatch.setattr(tts, "KokoroSynth", fake_kokoro)
    config = _config()
    cv.voice_stories(_job(), _ctx(conn, media), load=lambda ctx: config, alert=_no_alert)

    assert seen == {"paths": paths, "tmp_root": media / ".tts_tmp"}
    assert not (media / ".tts_tmp").exists()  # removed when the stage ends
    assert _voice(media)


def test_the_model_is_not_checked_when_every_story_is_voiced(conn, media, monkeypatch) -> None:
    _story(conn, 1, LINES)
    run(conn, media, FakeSynth())

    def no_model() -> None:
        raise AssertionError("ensure_model must not run")

    monkeypatch.setattr(tts, "ensure_model", no_model)
    config = _config()
    cv.voice_stories(_job(), _ctx(conn, media), load=lambda ctx: config, alert=_no_alert)


# --- the worker ----------------------------------------------------------------------------


def test_the_worker_voices_a_day_and_moves_it_on_to_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real stage map: voicing runs under the worker's lease, the job advances to
    rendering, whose placeholder skips the day until CLP-148 ships."""
    from clipper.jobs.worker import Worker
    from clipper.pipeline import build_commentary_stages, build_stages

    db = connect(tmp_path / "worker.db")
    migrate(db)
    db.execute(
        "INSERT INTO jobs (id, platform, item_id, creator, source_url, status, created_at,"
        " updated_at) VALUES (1, ?, ?, ?, '', 'voicing', ?, ?)",
        (DAY.platform, DAY.item_id, ACCOUNT, NOW, NOW),
    )
    _story(db, 1, LINES)
    dropped = _story(db, 2, _no_room())
    monkeypatch.setattr(cv, "make_synth", lambda media_dir: FakeSynth())
    monkeypatch.setattr(cv, "load_config", lambda ctx: _config())
    alerts: list[str] = []
    worker = Worker(
        conn=db,
        config=AppConfig(),
        worker_id="w1",
        stages=build_stages(),
        media_root=tmp_path / "media",
        alert=alerts.append,
        commentary_stages=build_commentary_stages(),
    )

    assert worker.run_once()
    assert db.execute("SELECT status FROM jobs WHERE id = 1").fetchone()[0] == "rendering"
    assert _status(db, dropped) == "archived"
    assert _voice(tmp_path / "media" / DAY.key)

    assert worker.run_once()
    status, reason = db.execute("SELECT status, skip_reason FROM jobs WHERE id = 1").fetchone()
    assert (status, reason) == ("skipped", "commentary rendering is not built yet (CLP-148)")
    assert alerts == []
