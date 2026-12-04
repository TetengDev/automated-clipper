"""Commentary `rendering` stage (CLP-148a).

The scripting and voicing stages' output is seeded from `tests/fixtures/commentary`
(`commentary_support.seed_story`); the render tools are faked at the runner seam
(`commentary_support.Script`) and the quality gates at `check_clip`. No Remotion, no ffmpeg.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from clipper.campaigns import MAX_SIDECAR_BYTES, read_render_sidecar
from clipper.commentary.config import BRAND_ENV, Channel, CommentaryConfig, Game
from clipper.config import AppConfig, Settings
from clipper.db import connect, migrate
from clipper.edl import FPS, parse_edl, requires_ai_label
from clipper.jobs.models import Job, JobStatus, to_iso
from clipper.jobs.queue import MAX_ATTEMPTS, JobConflict
from clipper.jobs.stages import Deferred, PermanentError, StageContext
from clipper.pipeline import commentary
from clipper.pipeline import commentary_render as cr
from clipper.pipeline.common import STAGE_BUDGET_S, Deadline, StageTimeout
from clipper.pipeline.render_clips import FAILURES_MARKER, MAX_RENDER_FAILURES
from clipper.urls import SourceRef
from commentary_support import (
    STILL_JPEG,
    Script,
    fake_render_dir,
    good_runner,
    insert_job,
    seed_story,
)

T0 = datetime(2026, 11, 29, 11, 0, tzinfo=UTC)
ACCOUNT = "random_gaming_yt"
DAY = SourceRef("commentary", f"{ACCOUNT}:2026-11-29")


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = connect(tmp_path / "state.db")
    migrate(c)
    insert_job(c, 1, "2026-11-29")
    yield c
    c.close()


@pytest.fixture
def media(tmp_path: Path) -> Path:
    path = tmp_path / "media" / DAY.key
    path.mkdir(parents=True)
    return path


@pytest.fixture
def clips(tmp_path: Path) -> list[tuple[Path, str]]:
    files = []
    for name in ("caseoh.mp4", "speed.mp4"):
        path = tmp_path / "studio" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(name.encode())
        files.append((path, "vertical"))
    return files


@pytest.fixture
def brand(tmp_path: Path) -> Path:
    d = tmp_path / "brand"
    (d / ACCOUNT).mkdir(parents=True)
    (d / ACCOUNT / "icon.png").write_bytes(b"png")
    return d


@pytest.fixture(autouse=True)
def face_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The face model is 'there' (never fetched); the fake runner answers the child."""
    path = tmp_path / "models" / "blaze_face_short_range.tflite"
    path.parent.mkdir()
    path.write_bytes(b"model")
    monkeypatch.setattr(cr, "ensure_face_model", lambda timeout_s: path)
    return path


class Gates:
    """`check_clip` stand-in: records its arguments, answers `reasons`."""

    def __init__(self, reasons: tuple[str, ...] = ()) -> None:
        self.reasons = list(reasons)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, edl: Any, video: Path, **kw: Any) -> list[str]:
        self.calls.append({"edl": edl, "video": video, **kw})
        assert video.is_file()
        return list(self.reasons)


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch) -> Gates:
    fake = Gates()
    monkeypatch.setattr(cr, "check_clip", fake)
    return fake


def _channel(**over: Any) -> Channel:
    fields: dict[str, Any] = {
        "account": ACCOUNT,
        "source": "twitch_clips",
        "prompt": "commentary_gaming_v1",
        "games": [Game(name="Grand Theft Auto VI", game_id="1867279146")],
        "display_name": "Random Gaming",
        "watermark": True,
    }
    return Channel(**{**fields, **over})


def _ctx(conn: sqlite3.Connection, media: Path, worker_id: str | None = None) -> StageContext:
    return StageContext(
        media, conn, AppConfig(settings=Settings()), lambda: T0, worker_id=worker_id
    )


def _job(job_id: int = 1, ref: SourceRef = DAY) -> Job:
    return Job(
        id=job_id, ref=ref, creator=ACCOUNT, source_url="", status=JobStatus.RENDERING,
        is_stream=False, attempts=1,
    )  # fmt: skip


def _run(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    runner: Script | None = None,
    *,
    channel: Channel | None = None,
    job: Job | None = None,
    worker_id: str | None = None,
) -> Script:
    runner = runner or good_runner()
    cr.render_stories(
        job or _job(),
        _ctx(conn, media, worker_id),
        load=lambda ctx: CommentaryConfig(channels=[channel or _channel()]),
        brand_dir=brand,
        runner=runner,
        render_dir=fake_render_dir(media.parent.parent),
    )
    return runner


def _status(conn: sqlite3.Connection, clip_id: int) -> str:
    return str(conn.execute("SELECT status FROM clips WHERE id = ?", (clip_id,)).fetchone()[0])


def _format(conn: sqlite3.Connection, clip_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT format FROM commentary_stories WHERE clip_id = ?", (clip_id,))
    return dict(json.loads(row.fetchone()[0]))


# --- the happy path ------------------------------------------------------------------------------


def test_stage_is_registered_as_built() -> None:
    assert commentary.BUILT[JobStatus.RENDERING] is cr.STAGE
    assert JobStatus.RENDERING not in commentary.NOT_BUILT


def test_a_voiced_story_renders_into_review(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    runner = _run(conn, media, brand)

    assert _status(conn, clip_id) == "pending_review"
    row = conn.execute(
        "SELECT video_path, thumb_path, duration_s, gate_reasons FROM clip_versions"
        " WHERE clip_id = ?",
        (clip_id,),
    ).fetchone()
    out = media / "clips" / "1"
    assert row["video_path"] == str(out / "v1.mp4")
    assert row["thumb_path"] == str(out / "v1.jpg")
    assert row["duration_s"] == 28.0
    assert json.loads(row["gate_reasons"]) == []
    assert (out / "v1.mp4").is_file() and (out / "v1.jpg").is_file()
    assert not (out / ".v1.work").exists()

    remotion = next(c["argv"] for c in runner.calls if c["step"] == "remotion")
    assert remotion[4] == "CommentaryShort"
    props = runner.props
    assert [s["kind"] for s in props["segments"]] == ["clip", "card", "clip"]
    assert props["narration"] == "narration.wav"
    assert props["watermark"]["text"] == "Random Gaming"
    assert props["end_card"]["channel"] == "Random Gaming"
    assert props["palette"]["name"] == _format(conn, clip_id)["palette"]
    precuts = [c["argv"] for c in runner.calls if c["step"] == "precut"]
    assert [a[a.index("-ss") + 1] for a in precuts] == ["3.000", "2.000"]

    sidecar = json.loads((out / "v1.json").read_text())
    assert sidecar["composition"] == "CommentaryShort"
    assert sidecar["commentary"] == props
    edl = parse_edl(sidecar["edl"])
    assert edl.source.path == "clips/1/v1.mp4"
    # Posting reads it through campaigns (path resolution, the 1 MB cap, the full props).
    read = read_render_sidecar(media.parent, row["video_path"])
    assert read.problem is None and read.edl == edl
    assert (out / "v1.json").stat().st_size < MAX_SIDECAR_BYTES
    assert edl.narration is not None and edl.narration.kind == "generic_tts"
    assert requires_ai_label(edl) is False  # stock Kokoro voice: no platform AI label

    (call,) = gates.calls
    assert call["target_lufs"] == -13.0
    assert call["speech_start_max_s"] == 0.3
    assert call["edl"] == edl


def _voice(media: Path, rank: int = 1, **fields: Any) -> None:
    """Rewrite the story's voice.json; a field set to None is dropped."""
    path = media / "clips" / str(rank) / "voice" / "v1" / "voice.json"
    data = {**json.loads(path.read_text()), **fields}
    path.write_text(json.dumps({k: v for k, v in data.items() if v is not None}))


PINNED_VOICES = "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"


@pytest.mark.parametrize(
    "fields",
    [
        {"engine": "my-clone-tts", "voices_sha256": "0" * 64},
        {"engine": "my-clone-tts"},
        {"voices_sha256": "0" * 64},
        {"voices_sha256": None},
        {"voice": "owner_clone"},
    ],
    ids=["unknown-engine-and-voices", "unknown-engine", "unknown-voices", "no-voices", "voice"],
)
def test_a_voice_off_the_kokoro_allowlist_keeps_the_ai_label(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    fields: dict[str, Any],
) -> None:
    """Only the pinned stock Kokoro voices are generic TTS; anything else is labelled."""
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _voice(media, **fields)
    _run(conn, media, brand)
    video = conn.execute("SELECT video_path FROM clip_versions WHERE clip_id = ?", (clip_id,))
    read = read_render_sidecar(media.parent, video.fetchone()[0])
    assert read.edl is not None and read.edl.narration is not None
    assert read.edl.narration.kind == "cloned_voice"
    assert requires_ai_label(read.edl) is True


def test_a_voice_name_the_sidecar_cannot_hold_leaves_the_story_out(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _voice(media, voice="am fenrir!")
    with pytest.raises(PermanentError, match="no commentary Short could be rendered"):
        _run(conn, media, brand)
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0


class RealMaster(Script):
    """Writes a real 28 s master (black 1080x1920, a tone mastered to -13 LUFS) so the
    real `check_clip` measures it."""

    def __call__(self, argv: list[str], **kw: Any) -> Any:
        done = super().__call__(argv, **kw)
        if self.step(argv) == "mux":
            ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
            subprocess.run(  # noqa: S603
                [
                    ffmpeg, "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=black:s=1080x1920:r=30:d=28",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=28",
                    "-af", "loudnorm=I=-13:TP=-2:LRA=7", "-ar", "48000",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-b:a", "192k",
                    "-shortest", argv[-1],
                ],
                check=True, capture_output=True, timeout=120,
            )  # fmt: skip
        return done


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_real_quality_gates_pass_a_short_on_target(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any]
) -> None:
    """No `gates` stand-in: the real `check_clip` reads the summary EDL (speech within
    0.3 s, the hook) and measures the master's loudness against -13 LUFS."""
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _run(conn, media, brand, RealMaster(**good_runner().answers))
    row = conn.execute("SELECT gate_reasons FROM clip_versions WHERE clip_id = ?", (clip_id,))
    assert json.loads(row.fetchone()[0]) == []
    assert _status(conn, clip_id) == "pending_review"


def test_a_failed_gate_sends_the_short_to_needs_attention(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    gates.reasons = ["loudness"]
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _run(conn, media, brand)
    assert _status(conn, clip_id) == "needs_attention"


def test_a_landscape_clip_plays_over_the_blurred_fill(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    seed_story(conn, media, job_id=1, rank=1, sources=[clips[0], (clips[1][0], "landscape")])
    runner = _run(conn, media, brand)
    kinds = [s.get("orientation") for s in runner.props["segments"]]
    assert kinds == ["vertical", None, "landscape"]


def test_the_watermark_follows_the_channel(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    seed_story(conn, media, job_id=1, rank=1, sources=clips)
    runner = _run(conn, media, brand, channel=_channel(watermark=False, display_name=None))
    assert runner.props["watermark"] is None
    assert runner.props["end_card"]["channel"] == ACCOUNT


# --- the custom thumbnail (CLP-148b) -----------------------------------------------------------


def _peaks(
    conn: sqlite3.Connection, clip_id: int, *peaks: list[tuple[float, float]] | None
) -> None:
    """Set each of the story's candidates' `loudness_peaks` (clip time), in clip order."""
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM story_candidates WHERE used_by_clip_id = ? ORDER BY id", (clip_id,)
        )
    ]
    for cid, items in zip(ids, peaks, strict=True):
        raw = None if items is None else json.dumps([{"t_s": t, "lufs": v} for t, v in items])
        conn.execute("UPDATE story_candidates SET loudness_peaks = ? WHERE id = ?", (raw, cid))


def _thumb_text(conn: sqlite3.Connection, clip_id: int, words: str) -> None:
    row = conn.execute("SELECT script FROM commentary_stories WHERE clip_id = ?", (clip_id,))
    script = {**json.loads(row.fetchone()[0]), "thumb_text": words}
    conn.execute(
        "UPDATE commentary_stories SET script = ? WHERE clip_id = ?", (json.dumps(script), clip_id)
    )


def test_the_short_gets_a_custom_thumbnail_at_its_loudest_moment(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    sources = [clips[0], (clips[1][0], "landscape")]
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=sources)
    # Excerpts are 3.0-17.0 and 2.0-14.0 of their clips: the -2 peak at 20 s is outside.
    _peaks(conn, clip_id, [(9.0, -14.0), (20.0, -2.0)], [(6.25, -9.0)])
    _thumb_text(conn, clip_id, "Five Cops Behind")
    runner = _run(conn, media, brand)

    assert runner.steps()[-3:] == ["thumb", "frame", "still"]  # after the video, in its slot
    frame = next(c["argv"] for c in runner.calls if c["step"] == "frame")
    stored = conn.execute(
        "SELECT source_path FROM story_candidates WHERE used_by_clip_id = ? ORDER BY id",
        (clip_id,),
    ).fetchall()
    assert frame[frame.index("-i") + 1] == str((media / stored[1][0]).resolve())
    assert frame[frame.index("-ss") + 1] == "6.050"  # 0.2 s before the peak
    assert runner.thumb_props == {
        "schema_version": 1,
        "frame": "thumb/frame.jpg",
        "orientation": "landscape",
        "text": "Five Cops Behind",
        "palette": runner.props["palette"],  # the Short's own palette
        "icon": cr.ICON_PUBLIC,
    }
    thumb = conn.execute("SELECT thumb_path FROM clip_versions WHERE clip_id = ?", (clip_id,))
    path = Path(thumb.fetchone()[0])
    assert path == media / "clips" / "1" / "v1.jpg"  # the file thumb_path already names
    assert path.read_bytes() == STILL_JPEG
    sidecar = json.loads((media / "clips" / "1" / "v1.json").read_text())
    assert sidecar["thumbnail"]["made_by"] == "still"


# --- face zooms (CLP-148b part 2) -----------------------------------------------------------------

KAI_FACE = [0.3078, 0.1723, 0.2516, 0.1415, 0.9]


def _faces_everywhere(runner: Script, face: list[float] = KAI_FACE) -> list[dict[str, Any]]:
    """Make the detection child see `face` at every asked time; returns its calls."""
    calls: list[dict[str, Any]] = []

    def faces(source: str, orientation: str, times: list[float]) -> list[list[list[float]]]:
        calls.append({"source": source, "orientation": orientation, "times": times})
        return [[face] for _ in times]

    runner.faces = faces
    return calls


def test_a_loud_reaction_zooms_in_on_the_streamers_face(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], None)  # 6.0 s on the Short
    runner = good_runner()
    calls = _faces_everywhere(runner)
    _run(conn, media, brand, runner)

    assert _status(conn, clip_id) == "pending_review"
    (zoom,) = runner.props["zooms"]
    assert zoom["start_frame"] == 173 and zoom["duration_frames"] == 42  # 5.75 s, 1.4 s
    assert (zoom["ease_in_frames"], zoom["ease_out_frames"]) == (8, 7)
    assert zoom["scale"] == pytest.approx(1.5548, abs=1e-3)  # 0.22 / 0.1415
    assert zoom["face"] == pytest.approx(dict(zip("xywh", KAI_FACE[:4], strict=False)))
    assert any(
        e["src"] == "sfx/whoosh.wav" and e["at_s"] == pytest.approx(173 / FPS, abs=1e-3)
        for e in runner.props["sfx"]
    )
    # One child for the zoomed clip: its five sampled frames and the callout's own time.
    (call,) = calls
    source = conn.execute(
        "SELECT source_path FROM story_candidates WHERE used_by_clip_id = ? ORDER BY id",
        (clip_id,),
    ).fetchone()[0]
    assert call["source"] == str((media / source).resolve())
    assert call["orientation"] == "vertical"
    assert len(call["times"]) == 6
    assert runner.steps().index("faces") < runner.steps().index("precut")
    faces = next(c for c in runner.calls if c["step"] == "faces")
    assert faces["argv"][1] == "-I" and faces["timeout"] == 120.0
    sidecar = json.loads((media / "clips" / "1" / "v1.json").read_text())
    assert sidecar["commentary"]["zooms"] == runner.props["zooms"]


def test_a_short_without_loud_moments_looks_only_under_its_callouts(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    seed_story(conn, media, job_id=1, rank=1, sources=clips)  # no loudness peaks
    runner = good_runner()
    calls = _faces_everywhere(runner, [0.3, 0.3, 0.4, 0.15, 0.9])  # 29-45 %: middle slot
    _run(conn, media, brand, runner)
    (call,) = calls  # clip 0, under its one callout; clip 1 has neither
    assert len(call["times"]) == 1
    assert runner.props["zooms"] == []
    assert [c["slot"] for c in runner.props["callouts"]] == ["upper"]


def test_a_callout_over_a_zoomed_face_no_slot_clears_drops_that_zoom_only(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Owner, 2026-12-04: the callout ("NO MASK?!", 12.9-14.2 s) is our commentary. The
    zoom under it (12.5 s) would put the face high, under both slots, so that zoom goes;
    the one at 22.0 s (clip 1) stays."""
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(15.5, -10.0)], [(8.0, -10.0)])
    runner = good_runner()
    _faces_everywhere(runner, [0.3, 0.05, 0.4, 0.2, 0.9])
    with caplog.at_level(logging.INFO):
        _run(conn, media, brand, runner)
    (zoom,) = runner.props["zooms"]
    assert zoom["start_frame"] / FPS == pytest.approx(21.75, abs=0.05)
    assert [c["slot"] for c in runner.props["callouts"]] == ["middle"]
    assert any("dropped" in r.getMessage() and "NO MASK" in r.getMessage() for r in caplog.records)
    assert _status(conn, clip_id) == "pending_review"


def test_a_face_too_big_to_zoom_adds_no_whoosh_and_moves_no_callout(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], None)  # a zoom at 5.77 s, if there were one
    runner = good_runner()
    _faces_everywhere(runner, [0.3, 0.45, 0.4, 0.5, 0.9])  # half the frame high
    _run(conn, media, brand, runner)
    assert runner.props["zooms"] == []
    assert [c["slot"] for c in runner.props["callouts"]] == ["middle"]
    assert not any(
        e["src"] == "sfx/whoosh.wav" and abs(e["at_s"] - 173 / FPS) < 0.05
        for e in runner.props["sfx"]
    )


def test_a_landscape_clip_with_a_zoom_is_pre_cut_at_full_width(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    """A 5x zoom into a corner facecam needs the source's 1920 px (the studio cut its
    landscape clips at 1920x1080); other clips keep the 1080 px pre-cut."""
    sources = [clips[0], (clips[1][0], "landscape")]
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=sources)
    _peaks(conn, clip_id, None, [(8.0, -10.0)])
    runner = good_runner()
    _faces_everywhere(runner, [0.0814, 0.4909, 0.0343, 0.061, 0.9])  # the studio's Speed
    _run(conn, media, brand, runner)
    assert len(runner.props["zooms"]) == 1
    cuts = {Path(c["argv"][-1]).name: c["argv"] for c in runner.calls if c["step"] == "precut"}
    assert "scale='min(1920,iw)':-2,fps=30" in cuts["1.mp4"]
    assert "scale='min(1080,iw)':-2,fps=30" in cuts["0.mp4"]


def test_a_callout_over_a_zoomed_face_moves_up(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    # The callout ("NO MASK?!", 12.9-14.2 s) meets a zoom peaking at 12.5 s (clip 0 at
    # 15.5 s). The face sits low at rest (50-56 %), clear of both slots; zoomed, it covers
    # the middle one (around 38 %).
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(15.5, -10.0)], None)
    runner = good_runner()
    _faces_everywhere(runner, [0.4, 0.5, 0.2, 0.06, 0.9])
    _run(conn, media, brand, runner)
    assert len(runner.props["zooms"]) == 1
    assert [c["slot"] for c in runner.props["callouts"]] == ["upper"]


def test_without_a_face_there_is_no_zoom_and_the_callout_stays(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(15.5, -10.0)], None)
    runner = _run(conn, media, brand)  # the fake child sees no face
    assert runner.props["zooms"] == []
    assert [c["slot"] for c in runner.props["callouts"]] == ["middle"]
    assert _status(conn, clip_id) == "pending_review"


@pytest.mark.parametrize("trouble", ["fail", "hang", "garbage", "no-model"])
def test_a_failed_face_detection_never_fails_retries_or_archives_the_short(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    trouble: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], None)
    runner = good_runner()
    if trouble == "garbage":
        runner.faces = lambda source, orientation, times: [[[2.0]]]  # type: ignore[assignment]
    elif trouble == "no-model":
        monkeypatch.setattr(cr, "ensure_face_model", lambda timeout_s: None)
    else:
        setattr(runner, trouble, "faces")
    with caplog.at_level(logging.INFO):
        _run(conn, media, brand, runner)
    assert _status(conn, clip_id) == "pending_review"
    assert runner.props["zooms"] == []
    assert not (media / "clips" / "1" / FAILURES_MARKER).exists()
    loud = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.levelno for r in loud] == [logging.WARNING], [r.getMessage() for r in loud]
    assert "no face zooms" in loud[0].getMessage()


def test_face_detection_failures_in_several_clips_give_one_warning(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], [(8.0, -10.0)])
    runner = good_runner()
    runner.fail = "faces"
    runner.fail_stderr = "x" * 2000
    with caplog.at_level(logging.WARNING):
        _run(conn, media, brand, runner)
    assert runner.steps().count("faces") == 2
    (warning,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    message = warning.getMessage()
    assert "no face zooms" in message and "clip 1" in message
    assert len(message) <= len("Short 1: no face zooms in ") + cr.MAX_REASON_CHARS


def test_a_missing_face_model_is_told_once_per_stage_run(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[float] = []

    def missing(timeout_s: float) -> None:
        asked.append(timeout_s)

    monkeypatch.setattr(cr, "ensure_face_model", missing)
    for rank in (1, 2):
        clip_id = seed_story(conn, media, job_id=1, rank=rank, sources=clips)
        _peaks(conn, clip_id, [(9.0, -10.0)], None)
    with caplog.at_level(logging.WARNING):
        runner = _run(conn, media, brand)
    assert "faces" not in runner.steps()
    assert len(asked) == 1
    loud = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len([m for m in loud if "face" in m]) == 1, loud


def test_one_shorts_face_detection_children_share_one_budget(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FACE_DETECT_BUDGET_S across all of a Short's children: the first one took 200 s,
    so the second gets what is left (40 s), not another DETECT_TIMEOUT_S."""
    now = [0.0]
    monkeypatch.setattr(cr, "Deadline", lambda: Deadline(clock=lambda: now[0]))
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], [(8.0, -10.0)])
    runner = good_runner()

    def slow(source: str, orientation: str, times: list[float]) -> list[list[list[float]]]:
        now[0] += 200.0
        return [[] for _ in times]

    runner.faces = slow
    _run(conn, media, brand, runner)
    assert cr.FACE_DETECT_BUDGET_S == 240.0
    timeouts = [c["timeout"] for c in runner.calls if c["step"] == "faces"]
    assert timeouts == [120.0, pytest.approx(40.0)]


def test_face_planning_trouble_after_detection_never_loses_the_short(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], None)
    runner = good_runner()
    _faces_everywhere(runner)

    def broken(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("a bad face box")

    monkeypatch.setattr(cr.fz, "place_callouts", broken)
    with caplog.at_level(logging.WARNING):
        _run(conn, media, brand, runner)
    assert _status(conn, clip_id) == "pending_review"
    assert runner.props["zooms"] == []
    assert [c["slot"] for c in runner.props["callouts"]] == ["middle"]
    (warning,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "face zooms dropped" in warning.getMessage()


class _Killed(Exception):
    """What SIGTERM raises in this test when nothing turned it into SystemExit."""


def test_sigterm_during_face_detection_stops_the_render_and_cleans_up(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    """docker stop during detection: SIGTERM becomes SystemExit (so `run_process` kills
    the child's process group), the child's temp dir is removed, nothing is published."""

    def killed(signum: int, frame: object) -> None:
        raise _Killed

    previous = signal.signal(signal.SIGTERM, killed)
    try:
        clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
        _peaks(conn, clip_id, [(9.0, -10.0)], None)
        runner = good_runner()

        def term(source: str, orientation: str, times: list[float]) -> list[list[list[float]]]:
            os.kill(os.getpid(), signal.SIGTERM)
            return [[] for _ in times]

        runner.faces = term
        with pytest.raises(SystemExit):
            _run(conn, media, brand, runner)
        assert signal.getsignal(signal.SIGTERM) is killed  # restored
    finally:
        signal.signal(signal.SIGTERM, previous)
    (call,) = [c for c in runner.calls if c["step"] == "faces"]
    assert not Path(call["env"]["TMPDIR"]).exists()
    assert "remotion" not in runner.steps()
    assert not (media / "clips" / "1" / "v1.mp4").exists()


def test_a_stage_budget_that_runs_out_at_face_detection_stops_the_stage(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget is spent by the time the detection child asks for its timeout: the run
    stops (StageTimeout, nothing published, no failure counted), as at the still."""
    now = [0.0]
    monkeypatch.setattr(cr, "Deadline", lambda: Deadline(clock=lambda: now[0]))

    def spend(timeout_s: float) -> Path:
        now[0] = STAGE_BUDGET_S  # the model check used up the stage budget
        return media

    monkeypatch.setattr(cr, "ensure_face_model", spend)
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], None)
    runner = good_runner()
    with pytest.raises(StageTimeout):
        _run(conn, media, brand, runner)
    assert "faces" not in runner.steps() and "remotion" not in runner.steps()
    assert _status(conn, clip_id) == "re_rendering"
    assert not (media / "clips" / "1" / FAILURES_MARKER).exists()
    assert not (media / "clips" / "1" / "v1.mp4").exists()


def test_zooms_the_props_cannot_hold_are_dropped_and_the_short_renders(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, [(9.0, -10.0)], None)
    runner = good_runner()
    _faces_everywhere(runner)
    real = cr.rp.plan_short

    def picky(*args: Any, **kw: Any) -> Any:
        if kw.get("zooms"):
            raise ValueError("a zoom must sit inside one clip segment")
        return real(*args, **kw)

    monkeypatch.setattr(cr.rp, "plan_short", picky)
    with caplog.at_level(logging.WARNING):
        _run(conn, media, brand, runner)
    assert _status(conn, clip_id) == "pending_review"
    assert runner.props["zooms"] == []
    assert any("face zooms dropped" in r.getMessage() for r in caplog.records)


def test_without_thumbnail_words_or_peaks_the_hook_and_first_clip_are_used(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _peaks(conn, clip_id, None, [(1.0, -3.0)])  # no peaks, and one outside its excerpt
    runner = _run(conn, media, brand)
    frame = next(c["argv"] for c in runner.calls if c["step"] == "frame")
    assert frame[frame.index("-ss") + 1] == "10.000"  # the middle of 3.0-17.0
    assert runner.thumb_props["text"] == "He walked"  # "He walked into the bank ..."
    assert runner.thumb_props["orientation"] == "vertical"


@pytest.mark.parametrize("trouble", ["fail", "hang"])
def test_a_failed_still_never_fails_retries_or_archives_the_short(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    trouble: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    runner = good_runner()
    setattr(runner, trouble, "still")
    with caplog.at_level(logging.INFO):
        _run(conn, media, brand, runner)
    assert _status(conn, clip_id) == "pending_review"
    assert not (media / "clips" / "1" / FAILURES_MARKER).exists()
    assert (media / "clips" / "1" / "v1.jpg").read_bytes() == b"thumb"  # the frame grab
    sidecar = json.loads((media / "clips" / "1" / "v1.json").read_text())
    assert sidecar["thumbnail"]["made_by"] == "frame_grab"
    loud = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.levelno for r in loud] == [logging.WARNING], [r.getMessage() for r in loud]
    assert "keeping the frame grab" in loud[0].getMessage()


def test_a_stage_budget_that_runs_out_at_the_still_stops_the_stage_and_publishes_nothing(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real Deadline whose budget is spent by the time the still asks for its timeout:
    the run stops there (StageTimeout, nothing published, no failure counted), so the Short
    renders whole on the next run instead of failing at the gates with a frame grab. With
    no Short rendered yet in this run the stage raises StageTimeout; after one it defers."""
    now = [0.0]
    monkeypatch.setattr(cr, "Deadline", lambda: Deadline(clock=lambda: now[0]))

    class SpendAtFrame(Script):
        def __call__(self, argv: list[str], **kw: Any) -> Any:
            if self.step(argv) == "frame":
                now[0] = STAGE_BUDGET_S  # the frame cut used up the stage budget
            return super().__call__(argv, **kw)

    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    runner = SpendAtFrame(**good_runner().answers)
    with pytest.raises(StageTimeout):
        _run(conn, media, brand, runner)
    assert "still" not in runner.steps()
    assert gates.calls == []
    assert _status(conn, clip_id) == "re_rendering"
    assert not (media / "clips" / "1" / FAILURES_MARKER).exists()
    for name in ("v1.mp4", "v1.jpg", "v1.json", ".v1.work"):
        assert not (media / "clips" / "1" / name).exists(), name


def test_a_thumbnail_that_cannot_be_planned_keeps_the_frame_grab(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise KeyError("palette")

    monkeypatch.setattr(cr.thumb, "plan_thumb", broken)
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    runner = _run(conn, media, brand)
    assert "still" not in runner.steps()
    assert _status(conn, clip_id) == "pending_review"


def test_a_story_with_no_words_for_a_thumbnail_keeps_the_frame_grab(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    conn.execute("UPDATE commentary_stories SET hook = '' WHERE clip_id = ?", (clip_id,))
    runner = _run(conn, media, brand)
    assert "still" not in runner.steps()
    assert _status(conn, clip_id) == "pending_review"


def test_each_short_of_the_day_takes_the_least_recently_used_palette(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    insert_job(conn, 2, "2026-11-28", status="clips_ready")
    seed_story(
        conn, media.parent / "old", job_id=2, rank=1, sources=clips, status="posted",
        story_format={"hook_type": "bold_claim", "palette": "yellow"},
    )  # fmt: skip
    first = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    second = seed_story(conn, media, job_id=1, rank=2, sources=clips)
    _run(conn, media, brand)
    assert _format(conn, first)["palette"] == "cyan"
    assert _format(conn, second)["palette"] == "purple"
    assert _format(conn, first)["hook_type"] == "bold_claim"  # the rest of format is kept


def test_a_rerun_renders_only_what_is_left(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _run(conn, media, brand)
    runner = _run(conn, media, brand)
    assert runner.calls == []


# --- stories left out ----------------------------------------------------------------------------


def _used(conn: sqlite3.Connection, clip_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM story_candidates WHERE used_by_clip_id = ?", (clip_id,)
        ).fetchone()[0]
    )


def test_a_story_without_its_voice_is_archived_and_frees_its_clips(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    kept = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    unvoiced = seed_story(conn, media, job_id=1, rank=2, sources=clips, voiced=False)
    _run(conn, media, brand)
    assert _status(conn, kept) == "pending_review"
    assert _status(conn, unvoiced) == "archived"
    assert _used(conn, unvoiced) == 0 and _used(conn, kept) == 2
    note = conn.execute("SELECT note FROM clip_versions WHERE clip_id = ?", (unvoiced,))
    assert "voice" in note.fetchone()[0]


def test_a_voice_that_does_not_fit_the_short_is_left_out(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    seed_story(conn, media, job_id=1, rank=1, sources=clips)
    bad = seed_story(conn, media, job_id=1, rank=2, sources=clips)
    voice = media / "clips" / "2" / "voice" / "v1" / "voice.json"
    data = json.loads(voice.read_text())
    voice.write_text(json.dumps({**data, "duration_s": 31.0}))
    _run(conn, media, brand)
    assert _status(conn, bad) == "archived"


def test_props_remotion_rejects_leave_the_story_out(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    runner = good_runner()
    runner.fail = "remotion"
    runner.fail_stderr = "CommentaryValidationError: invalid commentary props: /x: bad"
    with pytest.raises(PermanentError, match="no commentary Short could be rendered"):
        _run(conn, media, brand, runner)
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0


def test_a_failing_render_is_retried_then_left_out(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    good = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    flaky = seed_story(conn, media, job_id=1, rank=2, sources=clips)
    marker = media / "clips" / "2" / FAILURES_MARKER

    class FailSecond(Script):
        def __call__(self, argv: list[str], **kw: Any) -> Any:
            if self.step(argv) == "remotion" and "/clips/2/" in " ".join(argv):
                self.fail = "remotion"
            else:
                self.fail = None
            return super().__call__(argv, **kw)

    def runner() -> Script:
        r = FailSecond(**good_runner().answers)
        return r

    with pytest.raises(Deferred):
        _run(conn, media, brand, runner())
    assert _status(conn, good) == "pending_review"
    assert _status(conn, flaky) == "re_rendering"
    assert json.loads(marker.read_text())["failures"] == 1
    for _ in range(MAX_RENDER_FAILURES - 1):
        with contextlib.suppress(Deferred):
            _run(conn, media, brand, runner())
    assert _status(conn, flaky) == "archived"
    assert _used(conn, flaky) == 0


def test_no_short_rendered_fails_the_job_and_frees_the_clips(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips, voiced=False)
    with pytest.raises(PermanentError, match="no commentary Short could be rendered: clip 1"):
        _run(conn, media, brand)
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0


def test_a_retried_day_whose_stories_were_all_archived_fails_again(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    """A retried job must not move on to clips_ready with no Short."""
    seed_story(conn, media, job_id=1, rank=1, sources=clips, voiced=False)
    with pytest.raises(PermanentError):
        _run(conn, media, brand)
    with pytest.raises(PermanentError, match="no Short of this day rendered"):
        _run(conn, media, brand)


def test_a_day_without_stories_fails(conn: sqlite3.Connection, media: Path, brand: Path) -> None:
    with pytest.raises(PermanentError, match="no story to render"):
        _run(conn, media, brand)


def test_a_missing_icon_fails_before_any_render(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    (brand / ACCOUNT / "icon.png").unlink()
    runner = good_runner()
    with pytest.raises(PermanentError, match="icon"):
        _run(conn, media, brand, runner)
    assert runner.calls == []
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0


def test_a_job_without_its_channel_fails(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    with pytest.raises(PermanentError, match="no commentary channel"):
        _run(conn, media, brand, channel=_channel(account="other_channel"))
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0


# --- terminal failures free the day's candidates ------------------------------------------------


def _last(job_id: int = 1) -> Job:
    return Job(
        id=job_id, ref=DAY, creator=ACCOUNT, source_url="", status=JobStatus.RENDERING,
        is_stream=False, attempts=MAX_ATTEMPTS,
    )  # fmt: skip


def _note(conn: sqlite3.Connection, clip_id: int) -> str:
    row = conn.execute("SELECT note FROM clip_versions WHERE clip_id = ?", (clip_id,))
    return str(row.fetchone()[0])


def _uncountable(media: Path, rank: int) -> None:
    """A directory in the failure marker's place: the failure cannot be counted, so the
    stage makes no progress and raises the render error for the worker to retry."""
    (media / "clips" / str(rank) / FAILURES_MARKER).mkdir(parents=True)


def test_a_render_error_before_the_last_attempt_keeps_the_story_for_the_retry(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _uncountable(media, 1)
    runner = good_runner()
    runner.fail = "remotion"
    with pytest.raises(cr.RenderError):
        _run(conn, media, brand, runner)
    assert _status(conn, clip_id) == "re_rendering"
    assert _used(conn, clip_id) == 2


def test_a_render_error_on_the_last_attempt_archives_and_frees_the_clips(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _uncountable(media, 1)
    runner = good_runner()
    runner.fail = "remotion"
    with pytest.raises(cr.RenderError):
        _run(conn, media, brand, runner, job=_last())
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0
    assert "the day's render failed" in _note(conn, clip_id)


def test_a_stage_timeout_on_the_last_attempt_archives_and_frees_the_clips(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    monkeypatch.setattr(cr, "COMMENTARY_WORST_CASE_S", 10**9)
    with pytest.raises(cr.StageTimeout):
        _run(conn, media, brand, job=_last())
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0


def test_the_48h_failing_episode_cap_archives_the_failing_story(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    good = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    flaky = seed_story(conn, media, job_id=1, rank=2, sources=clips)
    start, last = T0 - timedelta(hours=49), T0 - timedelta(hours=1)
    (media / cr.FAILING_MARKER).write_text(f"{start.isoformat()}\n{last.isoformat()}")

    class FailSecond(Script):
        def __call__(self, argv: list[str], **kw: Any) -> Any:
            second = self.step(argv) == "remotion" and "/clips/2/" in " ".join(argv)
            self.fail = "remotion" if second else None
            return super().__call__(argv, **kw)

    with pytest.raises(PermanentError, match="failing-render episode"):
        _run(conn, media, brand, FailSecond(**good_runner().answers))
    assert _status(conn, good) == "pending_review"
    assert _status(conn, flaky) == "archived"
    assert _used(conn, flaky) == 0 and _used(conn, good) == 2
    assert not (media / cr.FAILING_MARKER).exists()
    assert not (media / "clips" / "2" / FAILURES_MARKER).exists()


def test_a_publish_error_on_the_last_attempt_archives_and_removes_the_files(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    real = cr.attach_render

    def attach(conn: sqlite3.Connection, **kw: Any) -> Any:
        def publish() -> None:
            kw["publish"]()  # the files land, then the publish fails
            raise cr.RenderError("cannot publish v1.json: disk full")

        return real(conn, **{**kw, "publish": publish})

    monkeypatch.setattr(cr, "attach_render", attach)
    with pytest.raises(cr.RenderError, match="cannot publish"):
        _run(conn, media, brand, job=_last())
    assert _status(conn, clip_id) == "archived"
    assert _used(conn, clip_id) == 0
    for ext in ("mp4", "jpg", "json"):
        assert not (media / "clips" / "1" / f"v1.{ext}").exists()


def test_a_day_the_worker_gave_up_at_claim_is_archived_and_freed(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    """Killed on its last attempt, the job is failed at the next claim and the stage never
    runs: the stage's give-up hook frees the day."""
    done = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    waiting = seed_story(conn, media, job_id=1, rank=2, sources=clips)
    _run(conn, media, brand)  # both render; then put story 2 back to waiting
    conn.execute("UPDATE clips SET status = 're_rendering' WHERE id = ?", (waiting,))
    (media / "clips" / "2" / FAILURES_MARKER).write_text('{"failures": 1, "error": "x"}')
    assert cr.STAGE.on_give_up is not None
    cr.STAGE.on_give_up(conn, media, 1)
    assert _status(conn, done) == "pending_review" and _used(conn, done) == 2
    assert _status(conn, waiting) == "archived" and _used(conn, waiting) == 0
    assert "gave the job up" in _note(conn, waiting)
    assert not (media / "clips" / "2" / "v1.mp4").exists()
    assert not (media / "clips" / "2" / FAILURES_MARKER).exists()
    assert (media / "clips" / "1" / "v1.mp4").exists()


def test_a_terminal_failure_after_a_lost_lease_writes_nothing(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    (brand / ACCOUNT / "icon.png").unlink()
    later = to_iso(T0 + timedelta(hours=1))
    conn.execute("UPDATE jobs SET worker_id = 'other', lease_until = ?", (later,))
    with pytest.raises(PermanentError, match="icon"):
        _run(conn, media, brand, worker_id="me")
    assert _status(conn, clip_id) == "re_rendering"
    assert _used(conn, clip_id) == 2


# --- leases and slots ----------------------------------------------------------------------------


def test_a_lost_lease_publishes_nothing(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    clip_id = seed_story(conn, media, job_id=1, rank=1, sources=clips)
    later = to_iso(T0 + timedelta(hours=1))
    conn.execute("UPDATE jobs SET worker_id = 'other', lease_until = ?", (later,))
    with pytest.raises(JobConflict):
        _run(conn, media, brand, worker_id="me")
    assert _status(conn, clip_id) == "re_rendering"
    assert not (media / "clips" / "1" / "v1.mp4").exists()


def test_busy_render_slots_defer(
    conn: sqlite3.Connection, media: Path, brand: Path, clips: list[Any], gates: Gates
) -> None:
    seed_story(conn, media, job_id=1, rank=1, sources=clips)
    slots = media.parent / ".render_slots"
    slots.mkdir()
    with open(slots / "0", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(Deferred, match="render slot"):
            _run(conn, media, brand)


# --- brand files in the image ---------------------------------------------------------------------

REPO = Path(__file__).resolve().parents[1]


def test_the_worst_case_counts_a_pre_cut_per_clip_the_thumbnail_the_still_and_face_zooms() -> None:
    """The video render, the finalize budget, a pre-cut per clip, the frame grab, the
    still's frame cut, the still (a second Chrome launch), the face model fetch, one shared
    face detection budget per Short (CLP-148b) and the gates."""
    from clipper.commentary.face_detect import DETECT_TIMEOUT_S
    from clipper.commentary.script import MAX_STORY_CLIPS
    from clipper.pipeline.common import STAGE_BUDGET_S
    from clipper.pipeline.quality import GATES_TIMEOUT_S
    from clipper.pipeline.reframe import MODEL_TIMEOUT_S
    from clipper.render import (
        DEFAULT_FFMPEG_TIMEOUT_S,
        DEFAULT_FINALIZE_BUDGET_S,
        DEFAULT_RENDER_TIMEOUT_S,
        DEFAULT_STILL_TIMEOUT_S,
        THUMB_FRAME_TIMEOUT_S,
    )

    assert (THUMB_FRAME_TIMEOUT_S, DEFAULT_STILL_TIMEOUT_S) == (30.0, 120.0)
    assert cr.COMMENTARY_WORST_CASE_S == (
        DEFAULT_RENDER_TIMEOUT_S
        + DEFAULT_FINALIZE_BUDGET_S
        + (MAX_STORY_CLIPS + 1) * DEFAULT_FFMPEG_TIMEOUT_S
        + THUMB_FRAME_TIMEOUT_S
        + DEFAULT_STILL_TIMEOUT_S
        + MODEL_TIMEOUT_S
        + cr.FACE_DETECT_BUDGET_S
        + GATES_TIMEOUT_S
    )
    assert (MODEL_TIMEOUT_S, DETECT_TIMEOUT_S, cr.FACE_DETECT_BUDGET_S) == (30.0, 120.0, 240.0)
    assert cr.COMMENTARY_WORST_CASE_S == 4800.0
    assert MAX_STORY_CLIPS * DETECT_TIMEOUT_S > cr.FACE_DETECT_BUDGET_S  # shared, not per clip
    assert cr.COMMENTARY_WORST_CASE_S < STAGE_BUDGET_S


def test_the_stage_hands_its_deadline_to_the_render(
    conn: sqlite3.Connection,
    media: Path,
    brand: Path,
    clips: list[Any],
    gates: Gates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    real = cr.stage_commentary

    def spy(*args: Any, **kw: Any) -> Any:
        seen.update(kw)
        return real(*args, **kw)

    monkeypatch.setattr(cr, "stage_commentary", spy)
    seed_story(conn, media, job_id=1, rank=1, sources=clips)
    _run(conn, media, brand)
    step_timeout = seen["step_timeout"]
    assert getattr(step_timeout, "__self__", None).__class__.__name__ == "Deadline"
    assert step_timeout(10.0) == 10.0


def test_brand_dir_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(BRAND_ENV, raising=False)
    assert cr.default_brand_dir() == REPO / "assets" / "brand"
    monkeypatch.setenv(BRAND_ENV, str(tmp_path))
    assert cr.default_brand_dir() == tmp_path


def test_the_worker_image_ships_the_brand_files() -> None:
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY assets/brand ./assets/brand" in dockerfile
    assert "CLIPPER_BRAND_DIR=/app/assets/brand" in dockerfile
    ignored = (REPO / ".dockerignore").read_text(encoding="utf-8").split()
    assert not any(line.strip("/*") in ("assets", "assets/brand") for line in ignored)
