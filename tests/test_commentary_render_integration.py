"""A real commentary render (CLP-148a): the rendering stage end to end through Remotion and
ffmpeg on a 28 s fixture Short (a synthetic portrait clip, a synthetic landscape clip, the
committed Kokoro narration), with its custom thumbnail, the `CommentaryThumb` still
(CLP-148b). Skips unless node, ffmpeg and render/node_modules are there."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from clipper.commentary.config import Channel, CommentaryConfig, Game
from clipper.config import AppConfig
from clipper.db import connect, migrate
from clipper.jobs.models import Job, JobStatus
from clipper.jobs.stages import StageContext
from clipper.pipeline import commentary_render as cr
from clipper.render import MAX_THUMB_BYTES, REMOTION_CLI
from clipper.urls import SourceRef
from commentary_support import insert_job, seed_story

REPO = Path(__file__).resolve().parents[1]
RENDER_DIR = REPO / "render"
ACCOUNT = "random_gaming_yt"
DAY = SourceRef("commentary", f"{ACCOUNT}:2026-11-29")

pytestmark = [
    pytest.mark.render,
    pytest.mark.skipif(
        not (shutil.which("node") and shutil.which("ffmpeg") and shutil.which("ffprobe")),
        reason="needs node, ffmpeg and ffprobe",
    ),
    pytest.mark.skipif(
        not (RENDER_DIR / REMOTION_CLI).exists(), reason="run `npm ci` in render/ first"
    ),
]


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=True, timeout=300)  # noqa: S603


def _clip(path: Path, size: str, seconds: float, freq: int) -> Path:
    """A testsrc2 clip with a tone at about -20 dBFS: a stand-in for a Twitch clip."""
    _run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=60:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}",
            "-af", "volume=-20dB", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-shortest", str(path),
        ]
    )  # fmt: skip
    return path


def _loudness(path: Path) -> tuple[float, float]:
    proc = _run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=peak=true",
         "-f", "null", "-"]
    )  # fmt: skip
    summary = proc.stderr.rsplit("Summary:", 1)[1]
    i = re.search(r"I:\s+(-?[\d.]+) LUFS", summary)
    peak = re.search(r"Peak:\s+(-?[\d.]+) dBFS", summary)
    assert i is not None and peak is not None
    return float(i.group(1)), float(peak.group(1))


def test_a_fixture_short_renders_to_spec(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    conn = connect(tmp_path / "state.db")
    migrate(conn)
    insert_job(conn, 1, "2026-11-29")
    media = tmp_path / "media" / DAY.key
    media.mkdir(parents=True)
    portrait = _clip(tmp_path / "portrait.mp4", "720x1280", 18.0, 330)
    landscape = _clip(tmp_path / "landscape.mp4", "1280x720", 15.0, 520)
    clip_id = seed_story(
        conn, media, job_id=1, rank=1, sources=[(portrait, "vertical"), (landscape, "landscape")]
    )
    # The landscape clip's reaction (clip time 6.0 s, inside its 2.0-14.0 excerpt) is the
    # loudest moment: the thumbnail frames it in the landscape window.
    conn.execute(
        "UPDATE story_candidates SET loudness_peaks = ? WHERE source_kind = 'landscape'",
        (json.dumps([{"t_s": 6.0, "lufs": -9.0}]),),
    )
    conn.execute(
        "UPDATE commentary_stories SET script = json_set(script, '$.thumb_text', ?)",
        ("No Plan At All",),
    )
    channel = Channel(
        account=ACCOUNT, source="twitch_clips", prompt="commentary_gaming_v1",
        games=[Game(name="Grand Theft Auto VI", game_id="1867279146")],
        display_name="Random Gaming", watermark=True,
    )  # fmt: skip
    job = Job(
        id=1, ref=DAY, creator=ACCOUNT, source_url="", status=JobStatus.RENDERING,
        is_stream=False, attempts=1,
    )  # fmt: skip
    ctx = StageContext(media, conn, AppConfig(), lambda: datetime(2026, 11, 29, tzinfo=UTC))

    with caplog.at_level(logging.WARNING):
        cr.render_stories(
            job, ctx, load=lambda c: CommentaryConfig(channels=[channel]),
            brand_dir=REPO / "assets" / "brand", render_dir=RENDER_DIR,
        )  # fmt: skip

    row = conn.execute(
        "SELECT c.status, v.gate_reasons FROM clips c JOIN clip_versions v ON v.clip_id = c.id"
        " WHERE c.id = ?",
        (clip_id,),
    ).fetchone()
    assert (row[0], json.loads(row[1])) == ("pending_review", [])
    video = media / "clips" / "1" / "v1.mp4"
    probe = json.loads(
        _run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,width,height,r_frame_rate:format=duration", "-of", "json",
             str(video)]
        ).stdout
    )  # fmt: skip
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"], v["r_frame_rate"]) == (1080, 1920, "30/1")
    assert any(s["codec_type"] == "audio" for s in probe["streams"])
    assert float(probe["format"]["duration"]) == pytest.approx(28.0, abs=0.1)
    integrated, peak = _loudness(video)
    assert integrated == pytest.approx(-13.0, abs=1.0)
    assert peak <= -1.0
    sidecar = json.loads((media / "clips" / "1" / "v1.json").read_text())
    assert sidecar["composition"] == "CommentaryShort"
    assert sidecar["edl"]["narration"]["kind"] == "generic_tts"

    # The thumbnail is the still, not the frame grab it falls back to.
    assert sidecar["thumbnail"]["made_by"] == "still"
    assert sidecar["thumbnail"]["props"]["orientation"] == "landscape"
    assert sidecar["thumbnail"]["props"]["text"] == "No Plan At All"
    assert not [r for r in caplog.records if "custom thumbnail" in r.getMessage()]
    thumb = media / "clips" / "1" / "v1.jpg"
    assert thumb.read_bytes()[:3] == b"\xff\xd8\xff"  # a JPEG
    assert 0 < thumb.stat().st_size < MAX_THUMB_BYTES
    probe = json.loads(
        _run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height",
             "-of", "json", str(thumb)]
        ).stdout
    )  # fmt: skip
    (image,) = probe["streams"]
    assert (image["codec_name"], image["width"], image["height"]) == ("mjpeg", 1080, 1920)
