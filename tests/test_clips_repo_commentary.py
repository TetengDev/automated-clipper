"""`clips_repo` for commentary Shorts (CLP-148a): the scripting stage inserts each story as a
`re_rendering` clip with an empty version 1; the rendering stage attaches the render to that
version (`attach_render`) or archives a story it left out (`archive_unrendered`), each in one
transaction fenced on the job's lease."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from clipper.clips_repo import AttachConflict, archive_unrendered, attach_render
from clipper.db import connect, migrate
from clipper.render import RenderResult

NOW = "2026-11-29T10:00:00Z"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = connect(tmp_path / "state.db")
    migrate(c)
    c.execute(
        "INSERT INTO jobs (id, platform, item_id, creator, source_url, status, created_at,"
        " updated_at) VALUES (1, 'commentary', 'random_gaming_yt:2026-11-29', 'random_gaming_yt',"
        " '', 'rendering', 't', 't')"
    )
    return c


def _story(conn: sqlite3.Connection, rank: int, *, status: str = "re_rendering") -> int:
    clip_id = conn.execute(
        "INSERT INTO clips (job_id, rank, status, current_version, created_at, updated_at)"
        " VALUES (1, ?, ?, 1, 't', 't')",
        (rank, status),
    ).lastrowid
    conn.execute(
        "INSERT INTO clip_versions (clip_id, version, start_s, end_s, title, caption, hashtags,"
        " created_at) VALUES (?, 1, 0, 28, 'He walked in', 'cap', '[]', 't')",
        (clip_id,),
    )
    conn.execute(
        "INSERT INTO commentary_stories (clip_id, version, hook, script, excerpts, guardrails,"
        " created_at, format) VALUES (?, 1, 'hook', '{\"lines\": []}', '[]', '{}', 't', ?)",
        (clip_id, json.dumps({"hook_type": "bold_claim", "structure": "story_arc"})),
    )
    conn.execute(
        "INSERT INTO story_candidates (job_id, account_id, twitch_clip_id, broadcaster_id,"
        " broadcaster_login, url, view_count, duration_s, clip_created_at, score,"
        " used_by_clip_id, created_at, updated_at) VALUES (1, 'a', ?, '1', 'x', 'u', 1, 20,"
        " 't', 1, ?, 't', 't')",
        (f"Clip{rank}", clip_id),
    )
    assert clip_id is not None
    return int(clip_id)


def _result(tmp_path: Path) -> RenderResult:
    return RenderResult(
        video_path=tmp_path / "v1.mp4",
        thumbnail_path=tmp_path / "v1.jpg",
        sidecar_path=tmp_path / "v1.json",
        duration_s=28.0,
        render_seconds=40.0,
    )


def _clip(conn: sqlite3.Connection, clip_id: int) -> sqlite3.Row:
    return conn.execute(
        "SELECT c.status, v.video_path, v.thumb_path, v.duration_s, v.gate_reasons, v.note,"
        " v.captions_enabled, s.format FROM clips c"
        " JOIN clip_versions v ON v.clip_id = c.id AND v.version = c.current_version"
        " JOIN commentary_stories s ON s.clip_id = c.id AND s.version = c.current_version"
        " WHERE c.id = ?",
        (clip_id,),
    ).fetchone()


@pytest.mark.parametrize(
    ("reasons", "status"),
    [
        ((), "pending_review"),
        (("gate_error",), "pending_review"),
        (("loudness",), "needs_attention"),
    ],
)
def test_attach_render_fills_version_1_and_sends_it_to_review(
    conn: sqlite3.Connection, tmp_path: Path, reasons: tuple[str, ...], status: str
) -> None:
    clip_id = _story(conn, 1)
    published: list[str] = []
    attach_render(
        conn, clip_id=clip_id, version=1, result=_result(tmp_path), gate_reasons=reasons,
        story_format={"hook_type": "bold_claim", "palette": "cyan"},
        publish=lambda: published.append("files"), now=NOW,
    )  # fmt: skip
    row = _clip(conn, clip_id)
    assert row["status"] == status
    assert row["video_path"] == str(tmp_path / "v1.mp4")
    assert row["thumb_path"] == str(tmp_path / "v1.jpg")
    assert row["duration_s"] == 28.0
    assert json.loads(row["gate_reasons"]) == list(reasons)
    assert row["captions_enabled"] == 1
    assert json.loads(row["format"])["palette"] == "cyan"
    assert published == ["files"]


def test_attach_render_runs_the_fence_first_and_rolls_back(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    clip_id = _story(conn, 1)

    def lost(_: sqlite3.Connection) -> None:
        raise RuntimeError("lease lost")

    published: list[str] = []
    with pytest.raises(RuntimeError, match="lease lost"):
        attach_render(
            conn, clip_id=clip_id, version=1, result=_result(tmp_path), gate_reasons=(),
            fence=lost, publish=lambda: published.append("files"),
        )  # fmt: skip
    assert _clip(conn, clip_id)["status"] == "re_rendering"
    assert published == []


def test_a_failing_publish_rolls_the_rows_back(conn: sqlite3.Connection, tmp_path: Path) -> None:
    clip_id = _story(conn, 1)

    def broken() -> None:
        raise OSError("disk gone")

    with pytest.raises(OSError, match="disk gone"):
        attach_render(
            conn, clip_id=clip_id, version=1, result=_result(tmp_path), gate_reasons=(),
            story_format={"palette": "cyan"}, publish=broken,
        )  # fmt: skip
    row = _clip(conn, clip_id)
    assert (row["status"], row["video_path"]) == ("re_rendering", None)
    assert "palette" not in json.loads(row["format"])


@pytest.mark.parametrize("status", ["pending_review", "rejected", "archived"])
def test_attach_render_only_touches_a_clip_waiting_for_its_render(
    conn: sqlite3.Connection, tmp_path: Path, status: str
) -> None:
    clip_id = _story(conn, 1, status=status)
    with pytest.raises(AttachConflict):
        attach_render(conn, clip_id=clip_id, version=1, result=_result(tmp_path), gate_reasons=())
    assert _clip(conn, clip_id)["status"] == status


def test_attach_render_refuses_a_stale_version(conn: sqlite3.Connection, tmp_path: Path) -> None:
    clip_id = _story(conn, 1)
    with pytest.raises(AttachConflict):
        attach_render(conn, clip_id=clip_id, version=2, result=_result(tmp_path), gate_reasons=())


def test_archive_unrendered_frees_the_candidates(conn: sqlite3.Connection) -> None:
    kept, dropped = _story(conn, 1), _story(conn, 2)
    fenced: list[int] = []
    assert archive_unrendered(
        conn, clip_id=dropped, reason="clip 2: render failed 3 times: boom",
        fence=lambda c: fenced.append(1), now=NOW,
    )  # fmt: skip
    assert fenced == [1]
    assert _clip(conn, dropped)["status"] == "archived"
    assert _clip(conn, dropped)["note"] == "clip 2: render failed 3 times: boom"
    used = dict(conn.execute("SELECT twitch_clip_id, used_by_clip_id FROM story_candidates"))
    assert used == {"Clip1": kept, "Clip2": None}


def test_archive_unrendered_leaves_a_reviewed_clip_alone(conn: sqlite3.Connection) -> None:
    clip_id = _story(conn, 1, status="pending_review")
    assert not archive_unrendered(conn, clip_id=clip_id, reason="x")
    assert _clip(conn, clip_id)["status"] == "pending_review"
    assert conn.execute("SELECT used_by_clip_id FROM story_candidates").fetchone()[0] == clip_id
