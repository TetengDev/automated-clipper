"""Render an EDL to a finished vertical clip: pre-cut -> Remotion -> loudnorm -> thumbnail.

Every external tool runs through `runner` (default `run_process`): an argument list, never a
shell, in its own session/process group so a timeout kills the whole tree (Remotion spawns
Chrome, a Rust compositor and ffmpeg), with a minimal environment (no API keys) and
captured stderr. Outputs land in `out_dir`, renamed into place only after every step
succeeded:

    clip.mp4         H.264 + AAC, 1080x1920 @ 30 fps, -14 LUFS, +faststart
    clip.jpg         thumbnail (mid-hook frame)
    clip.json        sidecar: EDL, file names, loudness measurements, timings

`edl.source.path` is resolved under `media_root` (and must stay inside it). The segment
[in_s, out_s] (with jump cuts, the span of all kept segments) is first cut out with ffmpeg
into a private work dir (frame-accurate, CFR 30 fps, at most 1080 px wide) written straight
into `work/public/`, Remotion's public dir; props, raw render and temp files live outside
it. (A symlink would be nicer, but Remotion's static server refuses symlinks with a 404.)
Remotion copies served media into its temp dir before decoding, so it must never see a
multi-GB VOD, and decoding a small 1080-wide segment keeps a 30 s clip well inside the
render budget. Children get TMPDIR=`work/tmp`, so the final rmtree of the work dir removes
Remotion's bundle and frame caches too.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import accumulate
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from clipper.edl import EDL, FPS, HEIGHT, WIDTH, frames, parse_edl
from clipper.pipeline.common import StageTimeout
from clipper.redact import redact

log = logging.getLogger(__name__)

Runner = Callable[..., subprocess.CompletedProcess[str]]

COMPOSITION_ID = "Clip"
SEGMENT_NAME = "segment.mp4"
SEGMENT_MAX_WIDTH = 1080
ZOOM_SEGMENT_MAX_WIDTH = 1920
"""A commentary landscape clip with a face zoom is pre-cut at up to this width (CLP-148b):
a 5x zoom into a corner facecam would otherwise be upscaled from 1080 px."""
SEGMENT_CRF = "18"
REMOTION_CLI = Path("node_modules/@remotion/cli/remotion-cli.js")
# Input hardening for every ffmpeg read: local files only, container demuxers we expect.
FFMPEG_INPUT_GUARD = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm",
)
# The commentary finalize also reads the limited mix back from a WAV file.
FFMPEG_WAV_INPUT_GUARD = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,wav",
)
# Variables passed through to children (besides PATH/HOME/TMPDIR/locale set explicitly).
_PASSTHROUGH_ENV = ("PATH", "HOME")
TARGET_LUFS = -14.0
TARGET_TRUE_PEAK = -1.5
TARGET_LRA = 11.0
AUDIO_BITRATE = "192k"
AUDIO_SAMPLE_RATE = "48000"
DEFAULT_RENDER_TIMEOUT_S = 900.0
DEFAULT_FFMPEG_TIMEOUT_S = 300.0
STDERR_TAIL_CHARS = 4000
KILL_WAIT_S = 10.0
"""After the SIGKILL, how long to wait for the output pipes to close (CLP-66)."""
# Below this the input is effectively silent; loudnorm cannot (and should not) boost it.
SILENCE_LUFS = -70.0
JOIN_FADE_S = 0.025
"""Audio fade out, then back in, on each side of a jump-cut join."""
JOINS_PER_FILTER = 40
"""ffmpeg's expression evaluator fails on one product of ~98 terms: one volume filter per
40 joins."""
COMMENTARY_COMPOSITION_ID = "CommentaryShort"
COMMENTARY_REMOTION_FLAGS = ("--offthreadvideo-cache-size-in-bytes=1073741824",)
"""Commentary renders only (render spike): several clips plus the narration overflow
Remotion's default frame cache, and evicting it re-extracts frames (slow, flaky)."""
THUMB_COMPOSITION_ID = "CommentaryThumb"
THUMB_FRAME_TIMEOUT_S = 30.0
"""The still's background frame: one keyframe-seek and one JPEG from a source clip."""
DEFAULT_STILL_TIMEOUT_S = 120.0
"""The thumbnail still: a second Chrome launch and bundle, one frame (CLP-148b). It takes
11-13 s in the worker container, so 120 s is ample and keeps the stage's per-Short
reserve small."""
MAX_THUMB_BYTES = 2_000_000
"""A still this size or larger is not used: YouTube's `thumbnails.set` takes at most 2 MB."""
THUMB_JPEG_QUALITY = 90
_JPEG_MAGIC = b"\xff\xd8\xff"
COMMENTARY_TARGET_LUFS = -13.0
COMMENTARY_MAX_TRUE_PEAK = -1.0
COMMENTARY_LOUDNORM_TP = -1.8
LIMITER_START_DB = -2.6
LIMITER_MARGIN_DB = 0.2
FINALIZE_ATTEMPTS = 3
GAIN_ITERATIONS = 4
GAIN_TOLERANCE_LU = 0.1
DEFAULT_FINALIZE_BUDGET_S = 600.0
PRECUT_PAD_S = 0.25
"""Commentary pre-cuts run this far past the segment, so the last frame never reads past
the end of the file."""
_VALIDATION_MARKERS = (
    "EdlValidationError: invalid clip props:",
    "CommentaryValidationError: invalid commentary props:",
    "ThumbValidationError: invalid thumbnail props:",
)
_EBUR128_I = re.compile(r"I:\s+(-?(?:[\d.]+|inf)) LUFS")
_EBUR128_PEAK = re.compile(r"Peak:\s+(-?(?:[\d.]+|inf)) dBFS")
_LOUDNORM_JSON = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)
_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")


class RenderError(Exception):
    """A render step failed. `stderr_tail` holds the end of the tool's stderr."""

    def __init__(self, message: str, stderr_tail: str = "") -> None:
        self.stderr_tail = stderr_tail
        detail = f"\n--- stderr (tail) ---\n{stderr_tail}" if stderr_tail else ""
        super().__init__(f"{message}{detail}")


class InvalidClipError(RenderError):
    """The clip's own input is bad (EDL, source path escaping the media root, props Remotion
    rejects): rendering it again unchanged fails the same way. Other RenderErrors may be
    transient."""


@dataclass(frozen=True)
class RenderResult:
    video_path: Path
    thumbnail_path: Path
    sidecar_path: Path
    duration_s: float
    render_seconds: float


@dataclass(frozen=True)
class StagedClip:
    """A finished render whose files still wait in the work dir (`stage_clip`).

    `publish()` renames them to `result`'s paths; `discard()` removes the work dir and
    must always follow, also after a publish.
    """

    result: RenderResult
    video: Path
    """The staged video: what checks before publishing (the quality gates) look at."""
    work_dir: Path
    moves: tuple[tuple[Path, Path], ...]

    def publish(self) -> None:
        try:
            _publish(self.moves)
        except OSError as exc:
            raise RenderError(f"render I/O error: {exc}") from exc

    def discard(self) -> None:
        shutil.rmtree(self.work_dir, ignore_errors=True)


def default_render_dir() -> Path:
    """`render/` package location: $CLIPPER_RENDER_DIR, else the repo checkout's render/."""
    env = os.environ.get("CLIPPER_RENDER_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "render"


def _tail(text: str | bytes | None, limit: int = STDERR_TAIL_CHARS) -> str:
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    return text[-limit:].strip()


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _drain_killed(proc: subprocess.Popen[str]) -> tuple[Any, Any]:
    """(stdout, stderr) of a killed group, waiting at most KILL_WAIT_S for the pipes to
    close. A descendant that left the group (its own session) can hold them open long
    after the kill; then close our ends and keep what was read so far."""
    try:
        return proc.communicate(timeout=KILL_WAIT_S)
    except subprocess.TimeoutExpired as exc:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)  # the leader itself was killed: reaped at once
        return exc.output, exc.stderr


def run_process(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float,
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> subprocess.CompletedProcess[str]:
    """Run argv (no shell) in a new session; on timeout SIGKILL the whole process group.

    Raises subprocess.TimeoutExpired (with the captured stderr) after killing the group.
    The wait for the killed group's output is bounded too (KILL_WAIT_S).
    """
    proc = popen(
        list(argv),
        cwd=cwd,
        env=None if env is None else dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        stdout, stderr = _drain_killed(proc)
        raise subprocess.TimeoutExpired(list(argv), timeout, output=stdout, stderr=stderr) from None
    except BaseException:  # KeyboardInterrupt etc.: never leave Chrome/ffmpeg behind
        _kill_group(proc)
        _drain_killed(proc)
        raise
    # The leader exited; sweep anything it left running in its group (Chrome helpers etc.).
    # Residual risk: once every member is gone the pgid could in theory be reused by an
    # unrelated new group before we signal it. The window is microseconds and the probe
    # below skips the kill when the group no longer exists, which is the common case.
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, PermissionError):
        pass
    else:
        _kill_group(proc)
    return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)


def _raise_system_exit(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def sigterm_as_exit() -> Iterator[None]:
    """While rendering (or running another child, such as commentary face detection), turn
    SIGTERM (docker stop) into SystemExit so run_process kills the child process group and
    the work dir is cleaned up. Restores the previous handler."""
    try:
        previous = signal.signal(signal.SIGTERM, _raise_system_exit)
    except ValueError:  # not the main thread: leave signal handling to the owner
        yield
        return
    try:
        yield
    finally:
        # None means the old handler wasn't installed from Python; fall back to default.
        signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)


def child_env(tmp_dir: Path) -> dict[str, str]:
    """Minimal environment for render subprocesses: no secrets, private TMPDIR."""
    env = {key: os.environ[key] for key in _PASSTHROUGH_ENV if key in os.environ}
    env.setdefault("PATH", os.defpath)
    env.update(
        {
            "TMPDIR": str(tmp_dir),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "NO_COLOR": "1",
        }
    )
    return env


def _run(
    runner: Runner,
    argv: Sequence[str],
    *,
    step: str,
    timeout_s: float,
    env: Mapping[str, str],
    cwd: Path | None = None,
    fail_level: int = logging.ERROR,
) -> subprocess.CompletedProcess[str]:
    """Run one step; RenderError when it fails or times out, logged at `fail_level` (the
    thumbnail still's steps log below WARNING: their caller warns once and goes on)."""
    log.info("render step %s: %s", step, " ".join(argv))
    try:
        proc = runner(list(argv), cwd=cwd, env=dict(env), timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        tail = _tail(exc.stderr)
        log.log(fail_level, "render step %s timed out after %ss\n%s", step, timeout_s, redact(tail))
        raise RenderError(f"{step} timed out after {timeout_s:g}s", tail) from exc
    except OSError as exc:
        raise RenderError(f"{step} could not start: {exc}") from exc
    tail = _tail(proc.stderr)
    if proc.returncode != 0:
        log.log(
            fail_level,
            "render step %s failed (exit %s)\n%s",
            step,
            proc.returncode,
            redact(tail),
        )
        raise RenderError(f"{step} failed with exit code {proc.returncode}", tail)
    if tail:
        log.debug("render step %s stderr:\n%s", step, redact(tail))
    return proc


def precut_argv(
    ffmpeg: str,
    src: Path,
    dst: Path,
    in_s: float,
    duration_s: float,
    *,
    max_width: int = SEGMENT_MAX_WIDTH,
) -> list[str]:
    """Frame-accurate cut (input seek + re-encode) to CFR 30 fps, <= `max_width` px wide."""
    return [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-y",
        "-ss",
        f"{in_s:.3f}",
        *FFMPEG_INPUT_GUARD,
        "-i",
        str(src),
        "-t",
        f"{duration_s:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        f"scale='min({max_width},iw)':-2,fps={FPS}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        SEGMENT_CRF,
        "-g",
        str(FPS),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        AUDIO_BITRATE,
        "-ar",
        AUDIO_SAMPLE_RATE,
        "-f",
        "mp4",
        str(dst),
    ]


def segment_props(edl: EDL) -> dict[str, Any]:
    """Composition props for the pre-cut segment: source starts at 0, words (and jump-cut
    segments) shifted to match. The span is pre-cut once, never per segment (lip-sync
    drift); Remotion plays the segments from it. The cut records stay in the sidecar.

    Words that end before the cut or start after it are dropped; boundary words are clamped.
    The result is re-validated, so Remotion never receives props pydantic would reject.
    """
    in_s, duration = edl.source.in_s, edl.source.duration_s
    words = []
    for word in edl.words:
        start, end = word.start_s - in_s, word.end_s - in_s
        if end <= 0 or start >= duration:
            continue
        start = max(0.0, start)
        words.append({"text": word.text, "start_s": start, "end_s": max(start, end)})
    props = edl.to_props()
    props["source"] = {"path": SEGMENT_NAME, "in_s": 0.0, "out_s": duration}
    props["words"] = words
    props["cuts"] = []
    if edl.segments is not None:
        props["segments"] = [
            {
                "in_s": max(0.0, s.in_s - in_s),
                "out_s": min(duration, s.out_s - in_s),
                **({"ai_generated": True} if s.ai_generated else {}),
            }
            for s in edl.segments
        ]
    return parse_edl(props).to_props()


def resolve_source(edl: EDL, media_root: Path) -> Path:
    root = media_root.resolve()
    source = (root / edl.source.path).resolve()
    if not source.is_relative_to(root):
        raise InvalidClipError(f"source path escapes media root: {edl.source.path}")
    if not source.is_file():  # retryable: the volume may be briefly unavailable
        raise RenderError(f"source media not found: {source}")
    return source


def remotion_argv(
    *,
    node: str,
    cli: Path,
    entry: str,
    output: Path,
    props_file: Path,
    public_dir: Path,
    concurrency: int | None,
    timeout_s: float,
    composition: str = COMPOSITION_ID,
    extra_flags: Sequence[str] = (),
) -> list[str]:
    # Invoke the CLI script with node directly (no npx/sh layers between us and the
    # process group we may have to kill).
    argv = [
        node,
        str(cli),
        "render",
        entry,
        composition,
        str(output),
        f"--props={props_file}",
        f"--public-dir={public_dir}",
        "--codec=h264",
        "--audio-codec=aac",
        "--enforce-audio-track",
        # Webpack's cache would live in render/node_modules/.cache, which is read-only in
        # the container; bundling from scratch takes ~3 s.
        "--bundle-cache=false",
        # Per-frame delayRender timeout (ms); generous, the overall timeout is ours.
        f"--timeout={int(min(timeout_s, 120) * 1000)}",
        "--log=info",
    ]
    if concurrency is not None:
        argv.append(f"--concurrency={concurrency}")
    argv.extend(extra_flags)
    return argv


def still_argv(
    *,
    node: str,
    cli: Path,
    entry: str,
    output: Path,
    props_file: Path,
    public_dir: Path,
    timeout_s: float,
    composition: str = THUMB_COMPOSITION_ID,
) -> list[str]:
    """`remotion still`: one JPEG frame of a still composition (the Short's thumbnail)."""
    return [
        node,
        str(cli),
        "still",
        entry,
        composition,
        str(output),
        f"--props={props_file}",
        f"--public-dir={public_dir}",
        "--image-format=jpeg",
        f"--jpeg-quality={THUMB_JPEG_QUALITY}",
        "--bundle-cache=false",
        f"--timeout={int(min(timeout_s, 120) * 1000)}",
        "--log=info",
    ]


def loudnorm_measure_argv(ffmpeg: str, src: Path) -> list[str]:
    return [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        *FFMPEG_INPUT_GUARD,
        "-i",
        str(src),
        "-map",
        "0:a:0",
        "-af",
        f"loudnorm=I={TARGET_LUFS:g}:TP={TARGET_TRUE_PEAK:g}:LRA={TARGET_LRA:g}:print_format=json",
        "-f",
        "null",
        "-",
    ]


def parse_loudnorm(stderr: str) -> dict[str, float]:
    """Parse the JSON block ffmpeg's loudnorm filter prints (first pass)."""
    # Values may be "-inf"/"inf" for silent input; callers must handle non-finite floats.
    matches = _LOUDNORM_JSON.findall(stderr or "")
    if not matches:
        raise RenderError("could not parse loudnorm measurement", _tail(stderr))
    try:
        raw = json.loads(matches[-1])
    except json.JSONDecodeError as exc:
        raise RenderError("could not parse loudnorm measurement", _tail(stderr)) from exc
    keys = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    try:
        return {key: float(raw[key]) for key in keys}
    except (KeyError, ValueError) as exc:
        raise RenderError(f"unexpected loudnorm output: {raw}") from exc


def join_times(edl: EDL) -> list[float]:
    """Output seconds of each jump-cut join (whole frames, as Remotion plays them)."""
    ends = list(accumulate(frames(b - a) for a, b in edl.spans))
    return [f / FPS for f in ends[:-1]]


def finalize_argv(
    ffmpeg: str,
    src: Path,
    dst: Path,
    measured: dict[str, float] | None,
    joins: Sequence[float] = (),
) -> list[str]:
    """Copy video, fade the audio out and back in over JOIN_FADE_S around each jump-cut
    join (a hard cut in a waveform clicks), loudness-normalize audio (2nd loudnorm pass),
    move moov to the front. The fade gain is evaluated per 1 ms block of samples."""
    argv = [ffmpeg, "-hide_banner", "-nostats", "-y", *FFMPEG_INPUT_GUARD, "-i", str(src)]
    argv += ["-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy"]
    filters = []
    if joins:
        filters.append("asetnsamples=n=48:p=0")
        for i in range(0, len(joins), JOINS_PER_FILTER):
            gain = "*".join(
                f"min(1,abs(t-{t:.6f})/{JOIN_FADE_S:g})" for t in joins[i : i + JOINS_PER_FILTER]
            )
            filters.append(f"volume='{gain}':eval=frame")
    if measured is not None:
        filters.append(
            f"loudnorm=I={TARGET_LUFS:g}:TP={TARGET_TRUE_PEAK:g}:LRA={TARGET_LRA:g}"
            f":measured_I={measured['input_i']:.2f}"
            f":measured_TP={measured['input_tp']:.2f}"
            f":measured_LRA={measured['input_lra']:.2f}"
            f":measured_thresh={measured['input_thresh']:.2f}"
            f":offset={measured['target_offset']:.2f}"
            ":linear=true:print_format=summary"
        )
    if filters:
        argv += ["-af", ",".join(filters)]
    argv += ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", AUDIO_SAMPLE_RATE]
    argv += ["-movflags", "+faststart", "-f", "mp4", str(dst)]
    return argv


def thumbnail_argv(ffmpeg: str, src: Path, dst: Path, at_s: float) -> list[str]:
    return [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-y",
        "-ss",
        f"{at_s:.3f}",
        *FFMPEG_INPUT_GUARD,
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-q:v",
        "3",
        "-f",
        "image2",
        str(dst),
    ]


def thumbnail_time(edl: EDL) -> float:
    """Middle of the hook card (it's the most clickable frame), else ~1 s in."""
    if edl.hook is not None:
        return edl.hook.duration_s / 2
    return min(1.0, edl.duration_s / 2)


def _write_json(path: Path, data: Any) -> None:
    """Strict JSON (NaN/Infinity raise ValueError instead of producing invalid JSON)."""
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
    )


def _finite_or_none(values: Mapping[str, float]) -> dict[str, float | None]:
    return {key: (value if math.isfinite(value) else None) for key, value in values.items()}


def _publish(moves: Sequence[tuple[Path, Path]]) -> None:
    """Rename staged files into place in order (sidecar last: it implies a complete set).
    If a rename fails, unlink the ones already published, then re-raise."""
    done: list[Path] = []
    try:
        for staged, final in moves:
            done.append(final)  # before replace: a rename that half-happened is undone too
            os.replace(staged, final)
    except BaseException:
        for final in done:
            with contextlib.suppress(OSError):
                final.unlink(missing_ok=True)
        raise


def _prepare_work_dir(work_dir: Path) -> None:
    """Fresh, private (0700) work dir. A symlink at that path is removed, never followed."""
    try:
        if work_dir.is_symlink() or work_dir.is_file():
            work_dir.unlink()
        elif work_dir.exists():
            shutil.rmtree(work_dir)
        work_dir.mkdir(mode=0o700)
        (work_dir / "public").mkdir(mode=0o700)
        (work_dir / "tmp").mkdir(mode=0o700)
    except OSError as exc:
        raise RenderError(f"cannot prepare work dir {work_dir}: {exc}") from exc


def _remotion(
    runner: Runner,
    argv: Sequence[str],
    *,
    timeout_s: float,
    env: Mapping[str, str],
    cwd: Path,
    step: str = "remotion render",
    fail_level: int = logging.ERROR,
) -> None:
    """Run the Remotion render. Props the composition rejects are an InvalidClipError:
    validate.ts throws EdlValidationError("invalid clip props: <errors>"),
    commentary/validate.ts CommentaryValidationError("invalid commentary props: <errors>")
    and commentary/thumbValidate.ts ThumbValidationError("invalid thumbnail props: ..."),
    each on one line."""
    try:
        _run(runner, argv, step=step, timeout_s=timeout_s, env=env, cwd=cwd, fail_level=fail_level)
    except RenderError as exc:
        for marker in _VALIDATION_MARKERS:
            line = next((ln for ln in exc.stderr_tail.splitlines() if marker in ln), None)
            if line is not None:
                detail = line.split(marker, 1)[1].strip()[:500]
                raise InvalidClipError(
                    f"Remotion rejected the clip props: {detail}", exc.stderr_tail
                ) from exc
        raise


def _render_entry(render_dir: Path | None) -> tuple[Path, str, Path]:
    """(render dir, entry point, Remotion CLI); RenderError if the package is missing."""
    render_dir = (render_dir or default_render_dir()).resolve()
    entry = "src/index.ts"
    if not (render_dir / entry).is_file():
        raise RenderError(f"Remotion entry point not found: {render_dir / entry}")
    cli = render_dir / REMOTION_CLI
    if not cli.is_file():
        raise RenderError(f"Remotion CLI not found: {cli} (run `npm ci` in {render_dir})")
    return render_dir, entry, cli


def render_clip(
    edl: EDL | dict[str, Any],
    media_root: Path,
    out_dir: Path,
    **kw: Any,
) -> RenderResult:
    """Render `edl` to `out_dir/<basename>.{mp4,jpg,json}` (`stage_clip`, then publish).

    Use a distinct basename per clip version (e.g. ``basename=f"v{version}"``) so a
    re-render never overwrites the files an earlier clip_versions row points at.
    If a rename fails, the files already moved are removed again (best effort).
    Raises RenderError on any failure.
    """
    staged = stage_clip(edl, media_root, out_dir, **kw)
    try:
        staged.publish()
    finally:
        staged.discard()
    return staged.result


def stage_clip(
    edl: EDL | dict[str, Any],
    media_root: Path,
    out_dir: Path,
    *,
    runner: Runner = run_process,
    timeout_s: float = DEFAULT_RENDER_TIMEOUT_S,
    ffmpeg_timeout_s: float = DEFAULT_FFMPEG_TIMEOUT_S,
    render_dir: Path | None = None,
    basename: str = "clip",
    concurrency: int | None = None,
    node: str = "node",
    ffmpeg: str = "ffmpeg",
) -> StagedClip:
    """Render `edl` into the private work dir `out_dir/.<basename>.work`, ready to be
    published as `out_dir/<basename>.{mp4,jpg,json}`.

    Validates the EDL (pydantic) before any subprocess runs; the Remotion side validates
    the props again (ajv) before rendering a frame. Nothing reaches `out_dir` until
    `publish()`, so the caller can check the clip and record it first (the clip insert is
    fenced on the job's lease, CLP-66). On failure the work dir is removed and RenderError
    is raised.
    """
    if not _BASENAME.fullmatch(basename):
        raise ValueError(f"invalid basename: {basename!r}")
    if not isinstance(edl, EDL):
        try:
            edl = parse_edl(edl)
        except ValidationError as exc:
            raise InvalidClipError(f"invalid EDL: {exc}") from exc
    source = resolve_source(edl, media_root)
    render_dir, entry, cli = _render_entry(render_dir)

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RenderError(f"cannot create output dir {out_dir}: {exc}") from exc
    out_dir = out_dir.resolve()
    work_dir = out_dir / f".{basename}.work"
    props_file = work_dir / "props.json"
    segment = work_dir / "public" / SEGMENT_NAME
    raw_video = work_dir / "raw.mp4"
    staged_video = work_dir / "final.mp4"
    staged_thumb = work_dir / "thumb.jpg"
    staged_sidecar = work_dir / "sidecar.json"
    video = out_dir / f"{basename}.mp4"
    thumb = out_dir / f"{basename}.jpg"
    sidecar = out_dir / f"{basename}.json"

    with sigterm_as_exit():
        started = time.monotonic()
        _prepare_work_dir(work_dir)
        env = child_env(work_dir / "tmp")
        try:
            _run(
                runner,
                precut_argv(ffmpeg, source, segment, edl.source.in_s, edl.source.duration_s),
                step="pre-cut",
                timeout_s=ffmpeg_timeout_s,
                env=env,
            )
            _write_json(props_file, segment_props(edl))
            _remotion(
                runner,
                remotion_argv(
                    node=node,
                    cli=cli,
                    entry=entry,
                    output=raw_video,
                    props_file=props_file,
                    public_dir=work_dir / "public",
                    concurrency=concurrency,
                    timeout_s=timeout_s,
                ),
                timeout_s=timeout_s,
                env=env,
                cwd=render_dir,
            )
            remotion_seconds = time.monotonic() - started  # includes the pre-cut

            measure = _run(
                runner,
                loudnorm_measure_argv(ffmpeg, raw_video),
                step="loudnorm measure",
                timeout_s=ffmpeg_timeout_s,
                env=env,
            )
            measured = parse_loudnorm(measure.stderr)
            silent = not math.isfinite(measured["input_i"]) or measured["input_i"] < SILENCE_LUFS
            if silent:
                log.warning(
                    "clip audio is silent (%.1f LUFS); skipping loudnorm", measured["input_i"]
                )
            _run(
                runner,
                finalize_argv(
                    ffmpeg,
                    raw_video,
                    staged_video,
                    None if silent else measured,
                    join_times(edl),
                ),
                step="loudnorm + faststart",
                timeout_s=ffmpeg_timeout_s,
                env=env,
            )
            _run(
                runner,
                thumbnail_argv(ffmpeg, staged_video, staged_thumb, thumbnail_time(edl)),
                step="thumbnail",
                timeout_s=ffmpeg_timeout_s,
                env=env,
            )

            render_seconds = time.monotonic() - started
            _write_json(
                staged_sidecar,
                {
                    "sidecar_version": 1,
                    "rendered_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "composition": COMPOSITION_ID,
                    "width": WIDTH,
                    "height": HEIGHT,
                    "fps": FPS,
                    "duration_s": edl.duration_s,
                    "duration_in_frames": edl.duration_in_frames,
                    "files": {"video": video.name, "thumbnail": thumb.name},
                    "loudness": {
                        "target_lufs": TARGET_LUFS,
                        "target_true_peak": TARGET_TRUE_PEAK,
                        "measured": _finite_or_none(measured),
                        "normalized": not silent,
                    },
                    "timings": {
                        "remotion_seconds": round(remotion_seconds, 2),
                        "total_seconds": round(render_seconds, 2),
                    },
                    "edl": edl.to_props(),
                },
            )
        except (OSError, ValueError) as exc:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise RenderError(f"render I/O error: {exc}") from exc
        except BaseException:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise

        log.info("rendered %s in %.1fs", video, render_seconds)
        return StagedClip(
            result=RenderResult(
                video_path=video,
                thumbnail_path=thumb,
                sidecar_path=sidecar,
                duration_s=edl.duration_s,
                render_seconds=render_seconds,
            ),
            video=staged_video,
            work_dir=work_dir,
            # Sidecar last: it implies a complete set.
            moves=((staged_thumb, thumb), (staged_video, video), (staged_sidecar, sidecar)),
        )


# --- commentary Shorts (CLP-148a) -------------------------------------------------------------


def parse_ebur128(stderr: str) -> tuple[float, float]:
    """(integrated LUFS, true peak dBFS) from ffmpeg's `ebur128=peak=true` summary."""
    text = stderr or ""
    summary = text[text.rfind("Summary:") :]
    i, peak = _EBUR128_I.search(summary), _EBUR128_PEAK.search(summary)
    if i is None or peak is None:
        raise RenderError("could not parse the ebur128 summary", _tail(stderr))
    return float(i.group(1)), float(peak.group(1))


def _commentary_loudnorm(measured: Mapping[str, float] | None = None) -> str:
    spec = f"loudnorm=I={COMMENTARY_TARGET_LUFS:g}:TP={COMMENTARY_LOUDNORM_TP:g}:LRA={TARGET_LRA:g}"
    if measured is None:
        return spec + ":print_format=json"
    return (
        spec + f":measured_I={measured['input_i']:.2f}"
        f":measured_TP={measured['input_tp']:.2f}"
        f":measured_LRA={measured['input_lra']:.2f}"
        f":measured_thresh={measured['input_thresh']:.2f}"
        f":offset={measured['target_offset']:.2f}"
        ":linear=true:print_format=summary"
    )


def commentary_measure_argv(ffmpeg: str, src: Path) -> list[str]:
    return [
        ffmpeg, "-hide_banner", "-nostats", *FFMPEG_WAV_INPUT_GUARD, "-i", str(src),
        "-vn", "-af", _commentary_loudnorm(), "-f", "null", "-",
    ]  # fmt: skip


def limiter_argv(ffmpeg: str, src: Path, dst: Path, gain_db: float, limit_lin: float) -> list[str]:
    """Gain, then a 4x-oversampled (192 kHz) brickwall limiter, so the true peak stays below
    the ceiling between samples too (studio finalize_v5 chain, render spike)."""
    return [
        ffmpeg, "-hide_banner", "-nostats", "-y", *FFMPEG_WAV_INPUT_GUARD, "-i", str(src),
        "-vn", "-af",
        f"aresample=192000,volume={gain_db:.2f}dB,"
        f"alimiter=limit={limit_lin:.4f}:attack=1:release=60:level=false,aresample=48000",
        "-c:a", "pcm_f32le", "-f", "wav", str(dst),
    ]  # fmt: skip


def commentary_mux_argv(
    ffmpeg: str, video: Path, audio: Path | None, dst: Path, measured: Mapping[str, float] | None
) -> list[str]:
    """Copy the video and take the audio from `audio` (the limited mix; None: the video's
    own, left as is) through a linear loudnorm pass. AAC uses the fast coder: the default
    twoloop coder of the image's ffmpeg 5.1 overshoots ~1.8 dB in the first 100 ms (render
    spike). moov goes first."""
    argv = [ffmpeg, "-hide_banner", "-nostats", "-y", *FFMPEG_WAV_INPUT_GUARD, "-i", str(video)]
    if audio is not None:
        argv += [*FFMPEG_WAV_INPUT_GUARD, "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0"]
    else:
        argv += ["-map", "0:v:0", "-map", "0:a:0"]
    argv += ["-c:v", "copy"]
    if measured is not None:
        argv += ["-af", _commentary_loudnorm(measured)]
    argv += ["-c:a", "aac", "-aac_coder", "fast", "-b:a", AUDIO_BITRATE, "-ar", AUDIO_SAMPLE_RATE]
    argv += ["-movflags", "+faststart", "-f", "mp4", str(dst)]
    return argv


def ebur128_argv(ffmpeg: str, src: Path) -> list[str]:
    return [
        ffmpeg, "-hide_banner", "-nostats", *FFMPEG_WAV_INPUT_GUARD, "-i", str(src),
        "-vn", "-af", "ebur128=peak=true", "-f", "null", "-",
    ]  # fmt: skip


def finalize_commentary(
    runner: Runner,
    ffmpeg: str,
    raw: Path,
    dst: Path,
    work_dir: Path,
    *,
    env: Mapping[str, str],
    timeout_s: float = DEFAULT_FFMPEG_TIMEOUT_S,
    budget_s: float = DEFAULT_FINALIZE_BUDGET_S,
) -> dict[str, Any]:
    """Master a commentary Short to -13 LUFS with the true peak at most -1 dBTP (render
    spike `render_run.py`, owner pick 2026-11-29).

    Gain plus an oversampled limiter at -2.6 dB, iterated until the limited mix sits within
    0.1 LU of -13 LUFS. A measured, linear loudnorm pass muxes it in as AAC. ebur128 reads
    the encoded file; if the AAC still overshoots -1 dBTP, the ceiling drops by the
    overshoot plus 0.2 dB and the chain runs again (at most 3 tries). A file that still
    overshoots is returned as is: the quality gate flags it. Silence is left alone. Every
    step shares one budget. Returns the measurements for the sidecar.
    """
    deadline = time.monotonic() + budget_s

    def ff(argv: list[str], step: str) -> str:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RenderError(f"finalize budget of {budget_s:g}s spent before {step}")
        return _run(runner, argv, step=step, timeout_s=min(timeout_s, left), env=env).stderr

    measured = parse_loudnorm(ff(commentary_measure_argv(ffmpeg, raw), "loudnorm measure"))
    if not math.isfinite(measured["input_i"]) or measured["input_i"] < SILENCE_LUFS:
        log.warning("Short audio is silent (%.1f LUFS); skipping the limiter", measured["input_i"])
        ff(commentary_mux_argv(ffmpeg, raw, None, dst, None), "faststart")
        integrated, peak = parse_ebur128(ff(ebur128_argv(ffmpeg, dst), "ebur128"))
        return {
            "measured": _finite_or_none(measured),
            "normalized": False,
            "integrated": integrated if math.isfinite(integrated) else None,
            "true_peak": peak if math.isfinite(peak) else None,
            "attempts": [],
        }

    limited = work_dir / "limited.wav"
    limit_db = LIMITER_START_DB
    attempts: list[dict[str, float]] = []
    integrated = peak = math.nan
    for _ in range(FINALIZE_ATTEMPTS):
        gain = applied = COMMENTARY_TARGET_LUFS - measured["input_i"]
        for _ in range(GAIN_ITERATIONS):
            applied = gain
            ff(limiter_argv(ffmpeg, raw, limited, gain, 10 ** (limit_db / 20)), "limiter")
            mix = parse_loudnorm(ff(commentary_measure_argv(ffmpeg, limited), "limiter measure"))
            if abs(mix["input_i"] - COMMENTARY_TARGET_LUFS) <= GAIN_TOLERANCE_LU:
                break
            gain += COMMENTARY_TARGET_LUFS - mix["input_i"]
        ff(commentary_mux_argv(ffmpeg, raw, limited, dst, mix), "loudnorm + mux")
        integrated, peak = parse_ebur128(ff(ebur128_argv(ffmpeg, dst), "ebur128"))
        attempts.append(
            {"limit_db": round(limit_db, 2), "gain_db": round(applied, 2), "integrated": integrated,
             "true_peak": peak}
        )  # fmt: skip
        if peak <= COMMENTARY_MAX_TRUE_PEAK:
            break
        limit_db -= peak - COMMENTARY_MAX_TRUE_PEAK + LIMITER_MARGIN_DB
    else:
        log.warning("true peak still %.1f dBTP after %d tries", peak, FINALIZE_ATTEMPTS)
    limited.unlink(missing_ok=True)
    return {
        "measured": _finite_or_none(measured),
        "normalized": True,
        "integrated": integrated,
        "true_peak": peak,
        "attempts": attempts,
    }


def _public_target(public: Path, rel: str) -> Path:
    path = Path(rel)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise InvalidClipError(f"invalid public path: {rel!r}")
    return public / path


@dataclass(frozen=True)
class ThumbStill:
    """The custom thumbnail of a commentary Short (CLP-148b): the `CommentaryThumb` still
    over one frame of a used clip."""

    source: Path
    """The clip file the background frame is cut from."""
    at_s: float
    """Where, in seconds of that file."""
    frame: str
    """The frame's public path, as `props` name it."""
    props: Mapping[str, Any]
    """The still's props (`clipper.commentary.thumb.ThumbProps`, validated)."""


def _still_thumbnail(
    runner: Runner,
    thumb: ThumbStill,
    dst: Path,
    *,
    work_dir: Path,
    render_dir: Path,
    entry: str,
    cli: Path,
    env: Mapping[str, str],
    cap: Callable[[float], float],
    node: str,
    ffmpeg: str,
) -> bool:
    """Cut the background frame, render the `CommentaryThumb` still and put it at `dst`.
    False, with one warning, when anything fails (a missing source, a step failing or
    timing out, a still of MAX_THUMB_BYTES or more, a file that is not a JPEG): `dst`
    keeps the frame grab. A thumbnail problem never fails the Short.

    A spent stage budget is not a thumbnail problem: StageTimeout from `cap` is raised, so
    the stage defers the Short instead of finishing it with a frame grab and then running
    out at the gates. SystemExit (SIGTERM) and other BaseExceptions are raised too."""
    public = work_dir / "public"
    still = work_dir / "still.jpg"
    try:
        if not thumb.source.is_file():
            raise RenderError(f"input not found: {thumb.source}")
        frame = _public_target(public, thumb.frame)
        frame.parent.mkdir(parents=True, exist_ok=True)
        _run(
            runner,
            thumbnail_argv(ffmpeg, thumb.source, frame, thumb.at_s),
            step="thumbnail frame",
            timeout_s=cap(THUMB_FRAME_TIMEOUT_S),
            env=env,
            fail_level=logging.INFO,
        )
        props_file = work_dir / "thumb_props.json"
        _write_json(props_file, dict(thumb.props))
        timeout_s = cap(DEFAULT_STILL_TIMEOUT_S)
        _remotion(
            runner,
            still_argv(
                node=node,
                cli=cli,
                entry=entry,
                output=still,
                props_file=props_file,
                public_dir=public,
                timeout_s=timeout_s,
            ),
            timeout_s=timeout_s,
            env=env,
            cwd=render_dir,
            step="remotion still",
            fail_level=logging.INFO,
        )
        size = still.stat().st_size
        if size >= MAX_THUMB_BYTES:
            raise RenderError(f"the still is {size} bytes (the limit is under 2 MB)")
        with still.open("rb") as fh:
            if fh.read(len(_JPEG_MAGIC)) != _JPEG_MAGIC:
                raise RenderError("the still is not a JPEG")
        os.replace(still, dst)
    except StageTimeout:
        raise
    except Exception as exc:  # never BaseException: SIGTERM (SystemExit) still stops us
        lines = str(exc).splitlines()
        reason = redact(lines[0] if lines else type(exc).__name__)
        log.warning("custom thumbnail failed, keeping the frame grab: %s", reason)
        return False
    return True


def stage_commentary(
    props: Mapping[str, Any],
    out_dir: Path,
    *,
    precuts: Sequence[tuple[Path, str, float, float]],
    copies: Mapping[str, Path],
    edl: EDL,
    write_public: Callable[[Path], object] | None = None,
    sidecar_extra: Mapping[str, Any] | None = None,
    wide_precuts: Collection[str] = frozenset(),
    thumbnail_at_s: float = 1.0,
    thumb: ThumbStill | None = None,
    runner: Runner = run_process,
    timeout_s: float = DEFAULT_RENDER_TIMEOUT_S,
    ffmpeg_timeout_s: float = DEFAULT_FFMPEG_TIMEOUT_S,
    step_timeout: Callable[[float], float] | None = None,
    render_dir: Path | None = None,
    basename: str = "clip",
    concurrency: int | None = None,
    node: str = "node",
    ffmpeg: str = "ffmpeg",
) -> StagedClip:
    """Render a commentary Short (the `CommentaryShort` composition) into the private work
    dir `out_dir/.<basename>.work`, ready to be published as
    `out_dir/<basename>.{mp4,jpg,json}`. Work dir and publish rules are `stage_clip`'s.

    `props` are the composition's props (`clipper.commentary.render_plan`, validated).
    `precuts` are (source, public path, in_s, duration_s): each streamer clip is cut to CFR
    30 fps into the public dir, at most SEGMENT_MAX_WIDTH px wide, or ZOOM_SEGMENT_MAX_WIDTH
    for the public paths in `wide_precuts` (CLP-148b face zooms). `copies` maps public
    paths to files copied there (the narration, the channel icon; copied, as Remotion
    refuses symlinks). `write_public`
    writes generated files (the SFX). `finalize_commentary` masters the audio. The sidecar
    holds the summary `edl` (what campaigns, posting and the review page read) and
    `sidecar_extra` (the full props under `commentary`).

    The thumbnail is a frame grab of the master at `thumbnail_at_s`. With `thumb`
    (CLP-148b), the `CommentaryThumb` still then replaces it, rendered after the video in
    the same process, never beside it; if the still fails the frame grab stays
    (`_still_thumbnail`). The sidecar's `thumbnail` says which one it is.

    `step_timeout(wanted_s)` caps each step's timeout (each pre-cut, the render, the
    finalize budget, the thumbnail, the still's frame and the still) to the caller's stage
    budget, asked just before the step; it may raise (StageTimeout) to stop the render
    when that budget is spent, the still's steps included.
    """
    cap = step_timeout or (lambda wanted_s: wanted_s)
    if not _BASENAME.fullmatch(basename):
        raise ValueError(f"invalid basename: {basename!r}")
    for src in [*(p[0] for p in precuts), *copies.values()]:
        if not src.is_file():  # retryable: the volume may be briefly unavailable
            raise RenderError(f"input not found: {src}")
    render_dir, entry, cli = _render_entry(render_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RenderError(f"cannot create output dir {out_dir}: {exc}") from exc
    out_dir = out_dir.resolve()
    work_dir = out_dir / f".{basename}.work"
    public = work_dir / "public"
    props_file = work_dir / "props.json"
    raw_video = work_dir / "raw.mp4"
    staged_video = work_dir / "final.mp4"
    staged_thumb = work_dir / "thumb.jpg"
    staged_sidecar = work_dir / "sidecar.json"
    video = out_dir / f"{basename}.mp4"
    thumb_path = out_dir / f"{basename}.jpg"
    sidecar = out_dir / f"{basename}.json"
    duration_s = float(props["duration_s"])

    with sigterm_as_exit():
        started = time.monotonic()
        _prepare_work_dir(work_dir)
        env = child_env(work_dir / "tmp")
        try:
            for src, rel, in_s, length_s in precuts:
                dst = _public_target(public, rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                _run(
                    runner,
                    precut_argv(
                        ffmpeg,
                        src,
                        dst,
                        in_s,
                        length_s + PRECUT_PAD_S,
                        max_width=ZOOM_SEGMENT_MAX_WIDTH
                        if rel in wide_precuts
                        else SEGMENT_MAX_WIDTH,
                    ),  # fmt: skip
                    step="pre-cut",
                    timeout_s=cap(ffmpeg_timeout_s),
                    env=env,
                )
            for rel, src in copies.items():
                dst = _public_target(public, rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            if write_public is not None:
                write_public(public)
            _write_json(props_file, dict(props))
            render_timeout_s = cap(timeout_s)
            _remotion(
                runner,
                remotion_argv(
                    node=node,
                    cli=cli,
                    entry=entry,
                    output=raw_video,
                    props_file=props_file,
                    public_dir=public,
                    concurrency=concurrency,
                    timeout_s=render_timeout_s,
                    composition=COMMENTARY_COMPOSITION_ID,
                    extra_flags=COMMENTARY_REMOTION_FLAGS,
                ),
                timeout_s=render_timeout_s,
                env=env,
                cwd=render_dir,
            )
            remotion_seconds = time.monotonic() - started  # includes the pre-cuts
            loudness = finalize_commentary(
                runner, ffmpeg, raw_video, staged_video, work_dir, env=env,
                timeout_s=ffmpeg_timeout_s, budget_s=cap(DEFAULT_FINALIZE_BUDGET_S),
            )  # fmt: skip
            _run(
                runner,
                thumbnail_argv(ffmpeg, staged_video, staged_thumb, thumbnail_at_s),
                step="thumbnail",
                timeout_s=cap(ffmpeg_timeout_s),
                env=env,
            )
            still = thumb is not None and _still_thumbnail(
                runner, thumb, staged_thumb, work_dir=work_dir, render_dir=render_dir,
                entry=entry, cli=cli, env=env, cap=cap, node=node, ffmpeg=ffmpeg,
            )  # fmt: skip
            render_seconds = time.monotonic() - started
            _write_json(
                staged_sidecar,
                {
                    "sidecar_version": 1,
                    "rendered_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "composition": COMMENTARY_COMPOSITION_ID,
                    "thumbnail": {
                        "made_by": "still" if still else "frame_grab",
                        "props": dict(thumb.props) if thumb is not None and still else None,
                    },
                    "width": WIDTH,
                    "height": HEIGHT,
                    "fps": FPS,
                    "duration_s": duration_s,
                    "duration_in_frames": round(duration_s * FPS),
                    "files": {"video": video.name, "thumbnail": thumb_path.name},
                    "loudness": {
                        "target_lufs": COMMENTARY_TARGET_LUFS,
                        "max_true_peak": COMMENTARY_MAX_TRUE_PEAK,
                        **loudness,
                    },
                    "timings": {
                        "remotion_seconds": round(remotion_seconds, 2),
                        "total_seconds": round(render_seconds, 2),
                    },
                    **(sidecar_extra or {}),
                    "edl": edl.to_props(),
                },
            )
        except (OSError, ValueError) as exc:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise RenderError(f"render I/O error: {exc}") from exc
        except BaseException:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise

        log.info("rendered %s in %.1fs", video, render_seconds)
        return StagedClip(
            result=RenderResult(
                video_path=video,
                thumbnail_path=thumb_path,
                sidecar_path=sidecar,
                duration_s=duration_s,
                render_seconds=render_seconds,
            ),
            video=staged_video,
            work_dir=work_dir,
            # Sidecar last: it implies a complete set.
            moves=((staged_thumb, thumb_path), (staged_video, video), (staged_sidecar, sidecar)),
        )
