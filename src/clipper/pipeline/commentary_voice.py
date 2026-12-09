"""Commentary stage `voicing` (CLP-147): speak each scripted story's lines with Kokoro.

Input: the job's clips in status `re_rendering` (the stories scripting stored, CLP-146),
each with the `commentary_stories` row of its current version (`script`: lines with
`text`, `time_s` and `kind`) and the runtime (`clip_versions.end_s`). The channel's
`voice` and `voice_speed` come from commentary.yaml, read as scripting reads it.

Output, per clip (no DB write but a drop; the files are the contract CLP-148 renders
from), in `<job media>/clips/<rank>/voice/v<version>/`:

- `narration.wav`: mono, 16-bit, 24 000 Hz (Kokoro's rate), exactly the runtime long,
  each spoken line at its placed start; peak at most -1 dBFS (a gain only when a peak is
  above it); no loudness normalisation (rendering masters to -13 LUFS).
- `voice.json`, written last and atomically: `schema` 1, `engine`, `engine_version`,
  `model_sha256`, `voices_sha256`, `voice`, `speed`, `sample_rate`, `duration_s`,
  `script_sha256` (of the stored script, the voice and the speed: the idempotency key),
  `timing_source` (`kokoro`, or `proportional` when any line fell back), `lines[]`
  (`index` in the script, `text`, `kind`, `planned_s`, `start_s`, `end_s`, `speed_used`,
  `words[]` of `{text, start_s, end_s}`; a callout is listed with `start_s` = `end_s` =
  `planned_s`, `speed_used` null and no words), `synth_s` and `rtf`. Every time is in
  seconds on the Short's timeline.

A clip whose `voice.json` has the same `script_sha256` and whose wav is there is done: a
retry or a re-claimed run skips it (the stage declares no artifact).

Placement. Each spoken line is synthesised on its own (`tts.KokoroSynth`), cut to its
first word's start and last word's end with 0.04 s of edge, and placed so its first word
starts at `time_s`. Scripting budgets 3.8 words/s; when a line's last word ends after the
next spoken line's start + 0.1 s, or after the end of the Short, it is synthesised again
0.05 faster at a time, up to 1.35. A line still too long at 1.35 moves earlier, keeping
its 1.35 audio, at most to 0.1 s before the previous spoken line's real end (as placed,
after its own speed-up or move; owner, 2026-11-29) and never before 0 s. Overlapping
lines are summed in the mix. When even that does not fit, the story is dropped.

Failures. A story that can never be voiced (an overrun, a line Kokoro cannot speak, an
unreadable script) is dropped in one transaction fenced on the job's lease: its clip goes
to `archived` and its candidates' `used_by_clip_id` is cleared, so the rotation history
(`commentary_script.recent_formats`) ignores it and the clips are free again. When stories
existed but none is left, the day is skipped with the reason and one alert, as the other
commentary stages do. A TTS crash, timeout or model fetch failure is raised: the worker
retries the stage (stories already voiced are kept) and, after its last attempt, fails
the job with its own alert. A voice missing from the voices file fails the day.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import sqlite3
import tempfile
import wave
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from clipper.commentary import discovery
from clipper.commentary import script as sc
from clipper.commentary.config import MAX_VOICE_SPEED, CommentaryConfig
from clipper.db import transaction
from clipper.jobs.models import Job, to_iso
from clipper.jobs.queue import hold_lease
from clipper.jobs.stages import SkipJob, StageContext, StageDef
from clipper.notify import Notify
from clipper.pipeline import tts
from clipper.pipeline.commentary_sources import _alert
from clipper.pipeline.common import write_json_atomic

logger = logging.getLogger(__name__)

CLIPS_DIR = "clips"
VOICE_DIR = "voice"
WAV_NAME = "narration.wav"
META_NAME = "voice.json"
TMP_DIR = ".tts_tmp"
"""In the job's media dir: the TTS child's TMPDIR (the container's /tmp is noexec)."""
SCHEMA = 1
STATUS = "re_rendering"
"""A scripted story waiting for its video (commentary_script.STATUS)."""
SPEED_STEP = 5
"""Hundredths: the overrun ladder speeds a line up 0.05 at a time ..."""
MAX_SPEED = round(MAX_VOICE_SPEED * 100)
"""... up to 1.35."""
SLACK_S = sc.SPOKEN_SLACK_S
"""A spoken line may end this far after the next one starts (scripting's rule). The same
overlap bounds a line moved earlier: it may start this far before the previous line's
end (owner, 2026-11-29)."""
EDGE_S = 0.04
"""Audio kept before a line's first word and after its last."""
PEAK_DBFS = -1.0
_EPS = 1e-6
_ROUND = 6


class _Drop(Exception):
    """This story can never be voiced; the message is why."""


class Synth(Protocol):
    engine_version: str

    def __call__(
        self, lines: Sequence[tts.LineRequest], voice: str, speed: float
    ) -> list[tts.LineAudio]: ...


def voice_dir(media_dir: Path, rank: int, version: int) -> Path:
    return media_dir / CLIPS_DIR / str(rank) / VOICE_DIR / f"v{version}"


def script_sha256(script: str, voice: str, speed: float) -> str:
    """The idempotency key: the stored script text, the voice and the speed."""
    return hashlib.sha256(f"{script}\n{voice}\n{speed!r}".encode()).hexdigest()


# --- placement ----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Line:
    index: int
    text: str
    kind: str
    planned_s: float


@dataclass(frozen=True)
class _Take:
    """One synthesis of a line, with its words' spans in its own audio."""

    audio: tts.LineAudio
    tokens: list[str]
    spans: list[tts.Span]
    source: tts.TimingSource

    @property
    def first(self) -> float:
        return self.spans[0][0]

    @property
    def last(self) -> float:
        return self.spans[-1][1]

    @property
    def length(self) -> float:
        return self.last - self.first


@dataclass(frozen=True)
class _Placed:
    line: _Line
    take: _Take
    start_s: float

    @property
    def end_s(self) -> float:
        return self.start_s + self.take.length


@dataclass
class _Narration:
    placed: list[_Placed]
    synth_s: float = 0.0
    audio_s: float = 0.0


def _take(result: tts.LineAudio, text: str) -> _Take:
    tokens = [t for t, _ in result.tokens] or text.split()
    phonemes = [p for _, p in result.tokens] or [""] * len(tokens)
    spans, source = tts.word_spans(tokens, phonemes, result.timings, result.audio)
    return _Take(result, tokens, spans, source)


def place_narration(
    lines: Sequence[_Line], runtime_s: float, voice: str, speed: float, synth: Synth
) -> _Narration:
    """Synthesise and place the spoken lines (see the module doc); `_Drop` when a line
    cannot be spoken or cannot fit."""
    spoken = sorted((x for x in lines if x.kind == "spoken"), key=lambda x: x.planned_s)
    out = _Narration([])
    takes: dict[int, _Take] = {}

    def synthesise(todo: Sequence[_Line], at: float) -> None:
        if not todo:
            return
        by_index = {x.index: x for x in todo}
        results = synth([tts.LineRequest(x.index, x.text) for x in todo], voice, at)
        for result in results:
            out.synth_s += result.synth_s
            line = by_index[result.index]
            if result.error is not None or result.audio is None:
                raise _Drop(f"line {line.index + 1} cannot be spoken: {result.error}")
            out.audio_s += len(result.audio) / tts.SAMPLE_RATE
            takes[line.index] = _take(result, line.text)

    def limit(i: int) -> float:
        nxt = spoken[i + 1].planned_s + SLACK_S if i + 1 < len(spoken) else math.inf
        return min(nxt, runtime_s)

    def overruns(i: int) -> bool:
        return spoken[i].planned_s + takes[spoken[i].index].length > limit(i) + _EPS

    synthesise(spoken, speed)
    pending = [i for i in range(len(spoken)) if overruns(i)]
    tried = round(speed * 100)
    while pending and tried < MAX_SPEED:
        # 0.05 steps from the channel's speed; the last try is exactly MAX_SPEED, also
        # from a speed off the 0.05 grid (1.17 tries 1.22, 1.27, 1.32, 1.35).
        tried = min(tried + SPEED_STEP, MAX_SPEED)
        synthesise([spoken[i] for i in pending], tried / 100)
        pending = [i for i in pending if overruns(i)]
    prev_end = 0.0
    for i, line in enumerate(spoken):
        take = takes[line.index]
        start = line.planned_s
        over = start + take.length - limit(i)
        if over > _EPS:
            if start - over < max(0.0, prev_end - SLACK_S) - _EPS:
                raise _Drop(
                    f"the spoken line at {line.planned_s:.1f} s is {over:.2f} s too long even"
                    f" at speed {take.audio.speed:g} with no room before it"
                )
            start -= over
        placed = _Placed(line, take, start)
        out.placed.append(placed)
        prev_end = placed.end_s
    return out


def mix(placed: Sequence[_Placed], runtime_s: float) -> Any:
    """The narration track: each line's audio (with its edges) at its start, limited to
    PEAK_DBFS by a plain gain."""
    import numpy as np

    rate = tts.SAMPLE_RATE
    track = np.zeros(round(runtime_s * rate), dtype=np.float32)
    for p in placed:
        audio = np.asarray(p.take.audio.audio, dtype=np.float32)
        a0 = max(0.0, p.take.first - EDGE_S)
        a1 = min(len(audio) / rate, p.take.last + EDGE_S)
        seg = audio[round(a0 * rate) : round(a1 * rate)]
        at = round((p.start_s - (p.take.first - a0)) * rate)
        if at < 0:
            seg, at = seg[-at:], 0
        seg = seg[: max(0, len(track) - at)]
        track[at : at + len(seg)] += seg
    peak = float(np.abs(track).max()) if len(track) else 0.0
    ceiling = 10 ** (PEAK_DBFS / 20)
    if peak > ceiling:
        track *= ceiling / peak
    return track


def write_wav(path: Path, track: Any) -> None:
    """16-bit mono WAV at Kokoro's rate, through a temp file renamed into place."""
    import numpy as np

    pcm = np.round(np.clip(track, -1.0, 1.0) * 32767.0).astype("<i2")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    try:
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(tts.SAMPLE_RATE)
            w.writeframes(pcm.tobytes())
        with open(tmp, "rb") as f:  # on disk before voice.json can name it
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _t(value: float) -> float:
    return round(value, _ROUND)


def voice_json(
    lines: Sequence[_Line],
    narration: _Narration,
    *,
    runtime_s: float,
    voice: str,
    speed: float,
    key: str,
    engine_version: str,
) -> dict[str, Any]:
    by_index = {p.line.index: p for p in narration.placed}
    out_lines = []
    for line in lines:
        p = by_index.get(line.index)
        if p is None:  # a callout: shown, not spoken
            out_lines.append(
                {
                    "index": line.index,
                    "text": line.text,
                    "kind": line.kind,
                    "planned_s": line.planned_s,
                    "start_s": line.planned_s,
                    "end_s": line.planned_s,
                    "speed_used": None,
                    "words": [],
                }
            )
            continue
        shift = p.start_s - p.take.first
        out_lines.append(
            {
                "index": line.index,
                "text": line.text,
                "kind": line.kind,
                "planned_s": line.planned_s,
                "start_s": _t(p.start_s),
                "end_s": _t(p.end_s),
                "speed_used": p.take.audio.speed,
                "words": [
                    {"text": text, "start_s": _t(a + shift), "end_s": _t(b + shift)}
                    for text, (a, b) in zip(p.take.tokens, p.take.spans, strict=True)
                ],
            }
        )
    proportional = any(p.take.source == "proportional" for p in narration.placed)
    return {
        "schema": SCHEMA,
        "engine": tts.ENGINE,
        "engine_version": engine_version,
        "model_sha256": tts.MODEL.sha256,
        "voices_sha256": tts.VOICES.sha256,
        "voice": voice,
        "speed": speed,
        "sample_rate": tts.SAMPLE_RATE,
        "duration_s": runtime_s,
        "script_sha256": key,
        "timing_source": "proportional" if proportional else "kokoro",
        "lines": out_lines,
        "synth_s": round(narration.synth_s, 3),
        "rtf": round(narration.synth_s / narration.audio_s, 3) if narration.audio_s else 0.0,
    }


# --- stories ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Clip:
    id: int
    rank: int
    status: str
    version: int


def _clips(conn: sqlite3.Connection, job_id: int) -> list[_Clip]:
    rows = conn.execute(
        "SELECT id, rank, status, current_version FROM clips WHERE job_id = ? ORDER BY rank, id",
        (job_id,),
    ).fetchall()
    return [_Clip(int(i), int(r), str(s), int(v)) for i, r, s, v in rows]


def _story(conn: sqlite3.Connection, clip: _Clip) -> tuple[str, float]:
    row = conn.execute(
        "SELECT s.script, v.end_s FROM commentary_stories s"
        " JOIN clip_versions v ON v.clip_id = s.clip_id AND v.version = s.version"
        " WHERE s.clip_id = ? AND s.version = ?",
        (clip.id, clip.version),
    ).fetchone()
    if row is None:
        raise _Drop(f"no story for version {clip.version}")
    return str(row[0]), float(row[1])


def parse_lines(script: str) -> list[_Line]:
    try:
        data = json.loads(script)
        lines = [
            _Line(i, str(x["text"]), str(x["kind"]), float(x["time_s"]))
            for i, x in enumerate(data["lines"])
        ]
    except (ValueError, TypeError, KeyError):
        raise _Drop("the stored script is unreadable") from None
    for line in lines:
        if line.kind not in ("spoken", "callout") or not math.isfinite(line.planned_s):
            raise _Drop("the stored script is unreadable")
        if line.kind == "spoken" and not line.text.strip():
            raise _Drop(f"line {line.index + 1} has no text")
    return lines


def _voiced(out_dir: Path, key: str) -> bool:
    try:
        data = json.loads((out_dir / META_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("script_sha256") != key:
        return False
    try:  # a wav cut short (a crash, a full disk) is voiced again
        with wave.open(str(out_dir / WAV_NAME), "rb") as w:
            frames = w.getnframes()
        return frames == round(float(data["duration_s"]) * tts.SAMPLE_RATE)
    except (OSError, EOFError, wave.Error, KeyError, TypeError, ValueError):
        return False


def _drop(ctx: StageContext, job: Job, clip: _Clip, reason: str) -> None:
    """Archive the clip and free its candidates, fenced on the job's lease."""
    logger.warning("job %s: story %s (clip %s) dropped: %s", job.id, clip.rank, clip.id, reason)
    stamp = to_iso(ctx.clock())
    with transaction(ctx.conn):
        if ctx.worker_id is not None:
            hold_lease(ctx.conn, job.id, ctx.worker_id, ctx.clock())
        ctx.conn.execute(
            "UPDATE clips SET status = 'archived', updated_at = ?"
            " WHERE id = ? AND job_id = ? AND status = ?",
            (stamp, clip.id, job.id, STATUS),
        )
        ctx.conn.execute(
            "UPDATE story_candidates SET used_by_clip_id = NULL, updated_at = ?"
            " WHERE used_by_clip_id = ? AND job_id = ?",
            (stamp, clip.id, job.id),
        )


def make_synth(media_dir: Path) -> Synth:
    """Kokoro in a child, with the verified model and its TMPDIR on the media volume."""
    return tts.KokoroSynth(tts.ensure_model(), media_dir / TMP_DIR)


load_config = discovery.load_commentary_config


def voice_story(
    media_dir: Path,
    out_dir: Path,
    script: str,
    runtime: float,
    voice: str,
    speed: float,
    engine: list[Synth],
) -> str | None:
    """Voice one stored script into `out_dir` (`narration.wav`, then `voice.json`). Returns
    a short note for the log, or None when `out_dir` already holds this script's voice.
    `engine` holds the synth, made on first use (`make_synth`); the caller removes the TTS
    temp dir. Raises _Drop when the story can never be voiced. Shared by the stage and by
    a regenerated story (CLP-149b)."""
    key = script_sha256(script, voice, speed)
    if _voiced(out_dir, key):
        return None
    lines = parse_lines(script)
    if not engine:
        engine.append(make_synth(media_dir))
    narration = place_narration(lines, runtime, voice, speed, engine[0])
    meta = voice_json(
        lines,
        narration,
        runtime_s=runtime,
        voice=voice,
        speed=speed,
        key=key,
        engine_version=engine[0].engine_version,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / META_NAME).unlink(missing_ok=True)
    write_wav(out_dir / WAV_NAME, mix(narration.placed, runtime))
    write_json_atomic(out_dir / META_NAME, meta)
    speeds = sorted({p.take.audio.speed for p in narration.placed})
    return f"{meta['timing_source']} timings, speeds {speeds}, synth {narration.synth_s:.1f} s"


def voice_stories(
    job: Job,
    ctx: StageContext,
    *,
    synth: Synth | None = None,
    load: Callable[[StageContext], CommentaryConfig] | None = None,
    alert: Notify | None = None,
) -> None:
    """The stage. `synth` (Kokoro), `load` (commentary.yaml) and `alert` are seams."""
    clips = _clips(ctx.conn, job.id)
    if not clips:
        raise SkipJob("no scripted story to voice")
    config = (load or load_config)(ctx)
    channel = next((c for c in config.channels if c.account == job.creator), None)
    if channel is None:
        raise SkipJob(f"no commentary channel for account {job.creator}")
    settings = config.settings_for(channel)
    voice, speed = settings.voice, settings.voice_speed
    tmp_root = ctx.media_dir / TMP_DIR
    shutil.rmtree(tmp_root, ignore_errors=True)
    engine: list[Synth] = [synth] if synth is not None else []
    voiced, dropped = 0, []
    try:
        for clip in (c for c in clips if c.status == STATUS):
            try:
                script, runtime = _story(ctx.conn, clip)
                out_dir = voice_dir(ctx.media_dir, clip.rank, clip.version)
                done = voice_story(ctx.media_dir, out_dir, script, runtime, voice, speed, engine)
            except _Drop as exc:
                _drop(ctx, job, clip, str(exc))
                dropped.append(str(exc))
                continue
            voiced += 1
            if done is None:
                logger.info("job %s: story %s already voiced", job.id, clip.rank)
            else:
                logger.info("job %s: story %s voiced (%s)", job.id, clip.rank, done)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    if voiced:
        return
    first = f"; first: {dropped[0]}" if dropped else ""
    reason = f"no story could be voiced ({len(dropped)} dropped{first})"
    _alert(job, ctx.media_dir, reason, alert)
    raise SkipJob(reason)


STAGE = StageDef(voice_stories)
