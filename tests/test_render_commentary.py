"""`clipper.render` for commentary Shorts (CLP-148a): the composition id and extra Remotion
flags, `finalize_commentary` (the render spike's limiter chain, -13 LUFS, true peak at most
-1 dBTP, `-aac_coder fast`) and `stage_commentary`. Every tool is faked at the runner seam."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from clipper import render
from clipper.edl import parse_edl
from clipper.pipeline.common import StageTimeout
from clipper.render import InvalidClipError, RenderError
from commentary_support import STILL_JPEG, Script, good_runner
from commentary_support import ebur128_stderr as _ebur128
from commentary_support import loudnorm_stderr as _loudnorm

TARGET = -13.0


def _good() -> Script:
    return good_runner()


# --- remotion argv ---------------------------------------------------------------------------


def test_remotion_argv_defaults_to_the_clip_composition() -> None:
    argv = render.remotion_argv(
        node="node", cli=Path("cli.js"), entry="src/index.ts", output=Path("o.mp4"),
        props_file=Path("p.json"), public_dir=Path("pub"), concurrency=None, timeout_s=60,
    )  # fmt: skip
    assert argv[4] == "Clip"
    assert not any(a.startswith("--offthreadvideo-cache") for a in argv)


def test_remotion_argv_takes_the_composition_and_extra_flags() -> None:
    argv = render.remotion_argv(
        node="node", cli=Path("cli.js"), entry="src/index.ts", output=Path("o.mp4"),
        props_file=Path("p.json"), public_dir=Path("pub"), concurrency=None, timeout_s=60,
        composition="CommentaryShort", extra_flags=render.COMMENTARY_REMOTION_FLAGS,
    )  # fmt: skip
    assert argv[4] == "CommentaryShort"
    assert "--offthreadvideo-cache-size-in-bytes=1073741824" in argv


# --- finalize ----------------------------------------------------------------------------------


def _finalize(tmp_path: Path, runner: Script, **kw: Any) -> dict[str, Any]:
    raw = tmp_path / "raw.mp4"
    raw.write_bytes(b"raw")
    return render.finalize_commentary(
        runner, "ffmpeg", raw, tmp_path / "final.mp4", tmp_path, env={}, **kw
    )


def test_finalize_limits_then_masters_to_minus_13_with_the_fast_aac_coder(tmp_path: Path) -> None:
    runner = _good()
    result = _finalize(tmp_path, runner)

    assert runner.steps() == ["measure", "limiter", "measure_wav", "mux", "ebur128"]
    limiter = runner.calls[1]["argv"]
    joined = " ".join(limiter)
    assert "aresample=192000" in joined and "aresample=48000" in joined
    assert "volume=7.00dB" in joined  # -13 - (-20)
    assert "alimiter=limit=0.7413" in joined  # -2.6 dB
    assert limiter[limiter.index("-c:a") + 1] == "pcm_f32le"
    assert "wav" in limiter[limiter.index("-format_whitelist") + 1]
    mux = runner.calls[3]["argv"]
    assert mux[mux.index("-aac_coder") + 1] == "fast"
    assert "+faststart" in mux and "-c:v" in mux and mux[mux.index("-c:v") + 1] == "copy"
    af = mux[mux.index("-af") + 1]
    assert af.startswith("loudnorm=I=-13:TP=-1.8:LRA=11:measured_I=-13.05")
    assert "linear=true" in af
    assert result["integrated"] == pytest.approx(-13.0)
    assert result["true_peak"] == pytest.approx(-2.2)
    assert result["normalized"] is True
    assert len(result["attempts"]) == 1


def test_finalize_iterates_the_gain_until_the_limited_mix_sits_at_target(tmp_path: Path) -> None:
    runner = _good()
    runner.answers["measure_wav"] = [_loudnorm(-14.0), _loudnorm(-13.02)]
    _finalize(tmp_path, runner)
    limiters = [c["argv"] for c in runner.calls if c["step"] == "limiter"]
    assert len(limiters) == 2
    assert "volume=8.00dB" in " ".join(limiters[1])  # 7 dB + the 1 dB still missing


def test_finalize_records_the_gain_it_applied_when_it_never_converges(
    tmp_path: Path,
) -> None:
    runner = _good()
    runner.answers["measure_wav"] = [_loudnorm(-14.0)]  # 1 LU short every time
    result = _finalize(tmp_path, runner)
    limiters = [c["argv"] for c in runner.calls if c["step"] == "limiter"]
    assert len(limiters) == render.GAIN_ITERATIONS
    assert "volume=10.00dB" in " ".join(limiters[-1])  # 7, 8, 9, then 10 dB
    assert result["attempts"][0]["gain_db"] == pytest.approx(10.0)


def test_finalize_lowers_the_ceiling_when_the_aac_overshoots(tmp_path: Path) -> None:
    runner = _good()
    runner.answers["ebur128"] = [_ebur128(-13.0, -0.6), _ebur128(-13.1, -1.4)]
    result = _finalize(tmp_path, runner)
    muxes = [c for c in runner.calls if c["step"] == "mux"]
    assert len(muxes) == 2
    second = next(
        c["argv"] for c in runner.calls if c["step"] == "limiter" and c is not runner.calls[1]
    )
    assert "alimiter=limit=0.6918" in " ".join(second)  # -2.6 - (0.4 + 0.2) dB = -3.2 dB
    assert result["true_peak"] == pytest.approx(-1.4)


def test_finalize_gives_up_after_three_tries_and_reports_the_peak(tmp_path: Path) -> None:
    runner = _good()
    runner.answers["ebur128"] = [_ebur128(-13.0, -0.5)]
    result = _finalize(tmp_path, runner)
    assert sum(1 for s in runner.steps() if s == "mux") == 3
    assert result["true_peak"] == pytest.approx(-0.5)  # the quality gate flags it


def test_finalize_leaves_silence_alone(tmp_path: Path) -> None:
    runner = Script(measure=[_loudnorm(-80.0)], ebur128=[_ebur128(-70.0, -60.0)])
    result = _finalize(tmp_path, runner)
    assert "limiter" not in runner.steps()
    assert result["normalized"] is False


def test_finalize_respects_its_budget(tmp_path: Path) -> None:
    runner = _good()
    with pytest.raises(RenderError, match="finalize budget"):
        _finalize(tmp_path, runner, budget_s=0.0)


def test_a_failing_finalize_step_raises_with_its_stderr(tmp_path: Path) -> None:
    runner = _good()
    runner.fail = "limiter"
    with pytest.raises(RenderError, match="limiter"):
        _finalize(tmp_path, runner)


# --- stage_commentary --------------------------------------------------------------------------


@pytest.fixture
def render_dir(tmp_path: Path) -> Path:
    d = tmp_path / "render"
    (d / "src").mkdir(parents=True)
    (d / "src" / "index.ts").write_text("// entry")
    cli = d / render.REMOTION_CLI
    cli.parent.mkdir(parents=True)
    cli.write_text("// cli")
    return d


@pytest.fixture
def sources(tmp_path: Path) -> Iterator[dict[str, Path]]:
    files = {}
    for name in ("a.mp4", "b.mp4", "narration.wav", "icon.png"):
        path = tmp_path / "in" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        files[name] = path
    yield files


SUMMARY = parse_edl(
    {
        "source": {"path": "clips/1/v1.mp4", "in_s": 0, "out_s": 28},
        "narration": {"kind": "generic_tts", "engine": "kokoro-onnx", "voice": "am_fenrir"},
    }
)
PROPS = {"schema_version": 1, "duration_s": 28.0}


THUMB_PROPS = {"schema_version": 1, "frame": "thumb/frame.jpg", "text": "Five Cops Behind"}


def _thumb(sources: dict[str, Path]) -> render.ThumbStill:
    return render.ThumbStill(
        source=sources["b.mp4"], at_s=6.5, frame="thumb/frame.jpg", props=THUMB_PROPS
    )


def _stage(tmp_path: Path, render_dir: Path, sources: dict[str, Path], runner: Script, **kw: Any):
    def write_public(public: Path) -> None:
        (public / "sfx").mkdir()
        (public / "sfx" / "pop.wav").write_bytes(b"pop")

    return render.stage_commentary(
        PROPS,
        tmp_path / "out" / "clips" / "1",
        precuts=[
            (sources["a.mp4"], "clips/0.mp4", 3.0, 14.0),
            (sources["b.mp4"], "clips/1.mp4", 2.0, 12.0),
        ],
        copies={"narration.wav": sources["narration.wav"], "brand/icon.png": sources["icon.png"]},
        write_public=write_public,
        edl=SUMMARY,
        sidecar_extra={"commentary": PROPS},
        thumbnail_at_s=1.0,
        runner=runner,
        render_dir=render_dir,
        basename="v1",
        **kw,
    )


def test_stage_commentary_renders_the_commentary_composition(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    runner = _good()
    staged = _stage(tmp_path, render_dir, sources, runner)
    try:
        assert runner.steps() == [
            "precut", "precut", "remotion", "measure", "limiter", "measure_wav", "mux",
            "ebur128", "thumb",
        ]  # fmt: skip
        precut = runner.calls[0]["argv"]
        assert precut[precut.index("-ss") + 1] == "3.000"
        assert float(precut[precut.index("-t") + 1]) > 14.0  # a little past the segment
        remotion = runner.calls[2]["argv"]
        assert remotion[4] == "CommentaryShort"
        assert "--offthreadvideo-cache-size-in-bytes=1073741824" in remotion
        assert runner.props == PROPS
        public = staged.work_dir / "public"
        assert (public / "narration.wav").read_bytes() == b"narration.wav"
        assert (public / "brand" / "icon.png").is_file() and not (
            public / "brand" / "icon.png"
        ).is_symlink()
        assert (public / "sfx" / "pop.wav").is_file()
        staged.publish()
    finally:
        staged.discard()
    out = tmp_path / "out" / "clips" / "1"
    sidecar = json.loads((out / "v1.json").read_text())
    assert sidecar["composition"] == "CommentaryShort"
    assert sidecar["loudness"]["target_lufs"] == TARGET
    assert sidecar["loudness"]["integrated"] == pytest.approx(-13.0)
    assert sidecar["commentary"] == PROPS
    assert parse_edl(sidecar["edl"]) == SUMMARY
    assert (out / "v1.mp4").read_bytes() == b"mux" and (out / "v1.jpg").is_file()
    assert staged.result.duration_s == 28.0


def test_every_step_takes_its_timeout_from_the_callers_budget(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    """The stage passes its deadline: each pre-cut, the render, the finalize budget and
    the thumbnail get what is left of it, not a fixed timeout each."""
    asked: list[float] = []

    def budget(wanted: float) -> float:
        asked.append(wanted)
        return min(wanted, 42.0)

    runner = _good()
    _stage(tmp_path, render_dir, sources, runner, step_timeout=budget).discard()
    by_step = [(c["step"], c["timeout"]) for c in runner.calls]
    assert by_step[:2] == [("precut", 42.0), ("precut", 42.0)]
    assert ("remotion", 42.0) in by_step
    assert all(t <= 42.0 for _, t in by_step)
    assert render.DEFAULT_FINALIZE_BUDGET_S in asked  # the finalize budget is capped too
    assert asked.count(render.DEFAULT_FFMPEG_TIMEOUT_S) == 3  # 2 pre-cuts + the thumbnail


def test_the_still_and_its_frame_take_their_timeouts_from_the_callers_budget(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    asked: list[float] = []

    def budget(wanted: float) -> float:
        asked.append(wanted)
        return min(wanted, 42.0)

    runner = _good()
    _stage(tmp_path, render_dir, sources, runner, step_timeout=budget, thumb=_thumb(sources))
    by_step = dict((c["step"], c["timeout"]) for c in runner.calls)
    assert by_step["frame"] == render.THUMB_FRAME_TIMEOUT_S == 30.0
    assert by_step["still"] == 42.0
    assert asked.count(render.DEFAULT_FFMPEG_TIMEOUT_S) == 3  # 2 pre-cuts + the frame grab
    assert render.THUMB_FRAME_TIMEOUT_S in asked
    assert render.DEFAULT_STILL_TIMEOUT_S in asked
    assert render.DEFAULT_STILL_TIMEOUT_S == 120.0


def test_a_spent_budget_stops_the_render_before_the_next_step(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    class Spent(Exception):
        pass

    calls = 0

    def budget(wanted: float) -> float:
        nonlocal calls
        calls += 1
        if calls > 2:
            raise Spent("stage budget spent")
        return wanted

    runner = _good()
    with pytest.raises(Spent):
        _stage(tmp_path, render_dir, sources, runner, step_timeout=budget)
    assert runner.steps() == ["precut", "precut"]


def test_props_remotion_rejects_are_an_invalid_clip(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    runner = _good()
    runner.fail = "remotion"
    runner.fail_stderr = (
        "Error: CommentaryValidationError: invalid commentary props: /segments: bad\nat x"
    )
    with pytest.raises(InvalidClipError, match="/segments: bad"):
        _stage(tmp_path, render_dir, sources, runner)
    assert not (tmp_path / "out" / "clips" / "1" / ".v1.work").exists()


def test_a_missing_input_file_is_a_render_error(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    sources["narration.wav"].unlink()
    with pytest.raises(RenderError, match="narration.wav"):
        _stage(tmp_path, render_dir, sources, _good())


# --- the custom thumbnail (CLP-148b) ----------------------------------------------------------


def _published(tmp_path: Path, staged: render.StagedClip) -> tuple[bytes, dict[str, Any]]:
    try:
        staged.publish()
    finally:
        staged.discard()
    out = tmp_path / "out" / "clips" / "1"
    return (out / "v1.jpg").read_bytes(), json.loads((out / "v1.json").read_text())


def test_the_still_replaces_the_frame_grab_after_the_video(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    runner = _good()
    staged = _stage(tmp_path, render_dir, sources, runner, thumb=_thumb(sources))
    assert runner.steps() == [
        "precut", "precut", "remotion", "measure", "limiter", "measure_wav", "mux",
        "ebur128", "thumb", "frame", "still",
    ]  # fmt: skip
    frame = next(c["argv"] for c in runner.calls if c["step"] == "frame")
    assert frame[frame.index("-ss") + 1] == "6.500"
    assert frame[frame.index("-i") + 1] == str(sources["b.mp4"])
    assert "-protocol_whitelist" in frame  # the input guard
    assert frame[-1] == str(staged.work_dir / "public" / "thumb" / "frame.jpg")
    still = next(c["argv"] for c in runner.calls if c["step"] == "still")
    assert still[2:5] == ["still", "src/index.ts", "CommentaryThumb"]
    assert "--image-format=jpeg" in still
    assert f"--public-dir={staged.work_dir / 'public'}" in still
    assert runner.thumb_props == THUMB_PROPS
    assert runner.props == PROPS  # the Short's own props are untouched
    jpg, sidecar = _published(tmp_path, staged)
    assert jpg == STILL_JPEG
    assert sidecar["files"]["thumbnail"] == "v1.jpg"
    assert sidecar["thumbnail"] == {"made_by": "still", "props": THUMB_PROPS}


def test_without_a_still_the_frame_grab_is_the_thumbnail(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    runner = _good()
    jpg, sidecar = _published(tmp_path, _stage(tmp_path, render_dir, sources, runner))
    assert "still" not in runner.steps() and "frame" not in runner.steps()
    assert jpg == b"thumb"
    assert sidecar["thumbnail"] == {"made_by": "frame_grab", "props": None}


def _fallback(
    tmp_path: Path,
    render_dir: Path,
    sources: dict[str, Path],
    runner: Script,
    caplog: pytest.LogCaptureFixture,
    **kw: Any,
) -> dict[str, Any]:
    with caplog.at_level(logging.WARNING, logger="clipper.render"):
        staged = _stage(tmp_path, render_dir, sources, runner, thumb=_thumb(sources), **kw)
    jpg, sidecar = _published(tmp_path, staged)
    assert jpg == b"thumb"  # the frame grab stays
    assert sidecar["thumbnail"]["made_by"] == "frame_grab"
    # One warning, and no error: the Short itself rendered fine.
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert warnings[0].levelno == logging.WARNING
    assert "keeping the frame grab" in warnings[0].getMessage()
    return sidecar


def test_a_failed_still_keeps_the_frame_grab(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    runner = _good()
    runner.fail = "still"
    _fallback(tmp_path, render_dir, sources, runner, caplog)


def test_props_the_still_rejects_keep_the_frame_grab(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    runner = _good()
    runner.fail = "still"
    runner.fail_stderr = "Error: ThumbValidationError: invalid thumbnail props: /text: bad"
    _fallback(tmp_path, render_dir, sources, runner, caplog)
    assert "/text: bad" in caplog.records[-1].getMessage()


def test_a_still_that_times_out_keeps_the_frame_grab(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    runner = _good()
    runner.hang = "still"
    _fallback(tmp_path, render_dir, sources, runner, caplog)


def test_a_failed_frame_cut_keeps_the_frame_grab(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    runner = _good()
    runner.fail = "frame"
    _fallback(tmp_path, render_dir, sources, runner, caplog)
    assert "still" not in runner.steps()


def test_a_still_of_2_mb_or_more_keeps_the_frame_grab(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    runner = _good()
    runner.still_bytes = STILL_JPEG + b"x" * (render.MAX_THUMB_BYTES - len(STILL_JPEG))
    _fallback(tmp_path, render_dir, sources, runner, caplog)
    assert "2 MB" in caplog.records[-1].getMessage()


def test_a_still_just_under_2_mb_is_used(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    runner = _good()
    runner.still_bytes = STILL_JPEG + b"x" * (render.MAX_THUMB_BYTES - len(STILL_JPEG) - 1)
    staged = _stage(tmp_path, render_dir, sources, runner, thumb=_thumb(sources))
    jpg, _ = _published(tmp_path, staged)
    assert jpg == runner.still_bytes


def test_a_still_that_is_not_a_jpeg_keeps_the_frame_grab(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    runner = _good()
    runner.still_bytes = b"\x89PNG\r\n\x1a\n"
    _fallback(tmp_path, render_dir, sources, runner, caplog)


def test_a_missing_frame_source_keeps_the_frame_grab(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    thumb = render.ThumbStill(
        source=tmp_path / "gone.mp4", at_s=1.0, frame="thumb/frame.jpg", props=THUMB_PROPS
    )
    runner = _good()
    with caplog.at_level(logging.WARNING, logger="clipper.render"):
        staged = _stage(tmp_path, render_dir, sources, runner, thumb=thumb)
    jpg, _ = _published(tmp_path, staged)
    assert jpg == b"thumb"
    assert "frame" not in runner.steps()


def test_a_budget_spent_before_the_still_stops_the_render(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    """A spent stage budget is not a thumbnail problem: it stops the render like any other
    step (the stage defers the Short) instead of costing only the custom thumbnail and
    then failing at the gates."""

    def budget(wanted: float) -> float:
        if wanted == render.DEFAULT_STILL_TIMEOUT_S:
            raise StageTimeout("stage exceeded its 100 min budget")
        return wanted

    runner = _good()
    with pytest.raises(StageTimeout):
        _stage(tmp_path, render_dir, sources, runner, step_timeout=budget, thumb=_thumb(sources))
    assert "still" not in runner.steps()
    assert not (tmp_path / "out" / "clips" / "1" / ".v1.work").exists()
    assert not (tmp_path / "out" / "clips" / "1" / "v1.jpg").exists()


def test_a_sigterm_during_the_still_stops_the_render_and_cleans_up(
    tmp_path: Path, render_dir: Path, sources: dict[str, Path]
) -> None:
    """SystemExit (docker stop) is never taken for a thumbnail problem."""

    class Stopped(Script):
        def __call__(self, argv: list[str], **kw: Any) -> Any:
            if self.step(argv) == "still":
                raise SystemExit(143)
            return super().__call__(argv, **kw)

    runner = Stopped(**_good().answers)
    with pytest.raises(SystemExit):
        _stage(tmp_path, render_dir, sources, runner, thumb=_thumb(sources))
    assert not (tmp_path / "out" / "clips" / "1" / ".v1.work").exists()
