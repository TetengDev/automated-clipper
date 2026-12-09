"""Shared helpers for the commentary review tests (CLP-149b): a rendered commentary Short
of a finished day, as CLP-148 leaves it, with its trending-streamer ranking."""

from __future__ import annotations

import json
from pathlib import Path

from commentary_support import NOW, insert_job, seed_story
from review_support import Env

ACCOUNT = "random_gaming_yt"
DAY = "2026-11-29"
KEY = f"commentary_{ACCOUNT}_{DAY}"


def commentary_short(env: Env, tmp_path: Path, *, status: str = "pending_review") -> int:
    """A rendered commentary Short of the day's job (clips_ready), as CLP-148 leaves it."""
    insert_job(env.conn, 1, DAY, status="clips_ready")
    media = env.media_root / KEY
    media.mkdir(exist_ok=True)
    sources = []
    for name in ("caseoh.mp4", "speed.mp4"):
        path = tmp_path / name
        path.write_bytes(b"mp4")
        sources.append((path, "vertical"))
    clip_id = seed_story(env.conn, media, job_id=1, rank=1, sources=sources, status=status)
    figures = {"clip_share": 0.929, "max_gap_s": 3.6, "runtime_s": 28.0, "card_share": 0.071}
    env.conn.execute(
        "UPDATE commentary_stories SET guardrails = ? WHERE clip_id = ?",
        (json.dumps(figures), clip_id),
    )
    thumb = media / "clips" / "1" / "v1.jpg"
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(b"\xff\xd8\xff\xe0jpg")
    env.conn.execute(
        "UPDATE clip_versions SET thumb_path = ? WHERE clip_id = ?",
        (f"{KEY}/clips/1/v1.jpg", clip_id),
    )
    for rank, (login_name, name, pinned) in enumerate(
        [("kaicenat", "Kai Cenat", 1), ("caseoh_", "CaseOh", 0), ("ishowspeed", "IShowSpeed", 0)],
        start=1,
    ):
        env.conn.execute(
            "INSERT INTO streamer_rankings (job_id, rank, broadcaster_id, broadcaster_login,"
            " broadcaster_name, clip_count, view_count, views_per_hour, pinned, created_at)"
            " VALUES (1, ?, ?, ?, ?, 3, 90000, ?, ?, ?)",
            (rank, str(rank), login_name, name, 5000.0 / rank, pinned, NOW),
        )
    return clip_id
