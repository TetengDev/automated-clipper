"""Persist rendered clips: `clips` + `clip_versions` rows (schema: migrations/0001_initial.sql).

A freshly rendered clip is version 1 with status `pending_review`, or `needs_attention`
when a quality gate failed (CLP-74, `clipper.pipeline.quality`); a re-render (reviewer
edit / EDL adjustment) adds version n+1 and puts the clip back into `pending_review`.

Each version must point at its own files: render with a per-version basename, e.g.
``render_clip(edl, media_root, clip_dir, basename=f"v{version}")``, so rendering v2 never
overwrites the video/thumbnail an earlier clip_versions row (and its reviews) refer to.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum

from clipper.db import transaction
from clipper.edl import EDL
from clipper.render import RenderResult


class ClipStatus(StrEnum):
    PENDING_REVIEW = "pending_review"
    NEEDS_ATTENTION = "needs_attention"


GATE_ERROR = "gate_error"
"""A quality gate that could not run: logged and shown, but the clip still goes to review."""


@dataclass(frozen=True)
class ClipVersionRef:
    clip_id: int
    version: int


@dataclass(frozen=True)
class ClipMeta:
    """Copy/selection metadata stored alongside a rendered version."""

    title: str | None = None
    caption: str | None = None
    hashtags: Sequence[str] = ()
    score: float | None = None
    reason: str | None = None
    prompt_version: str | None = None
    playbook_version: str | None = None
    sensitive: bool = False
    note: str | None = None
    gate_reasons: Sequence[str] | None = None
    """Failed quality gates; () passed every gate, None was not gated."""
    variants: Mapping[str, Mapping[str, object]] | None = None
    """Per-platform title, caption and hashtags (CLP-96, `clipper.metadata`); None on a new
    version keeps the previous version's."""


def _status(meta: ClipMeta) -> ClipStatus:
    """`needs_attention` when a quality gate failed (`gate_error` alone does not count)."""
    failed = any(r != GATE_ERROR for r in meta.gate_reasons or ())
    return ClipStatus.NEEDS_ATTENTION if failed else ClipStatus.PENDING_REVIEW


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert_version(
    conn: sqlite3.Connection,
    *,
    clip_id: int,
    version: int,
    edl: EDL,
    result: RenderResult,
    meta: ClipMeta,
    now: str,
    start_s: float | None = None,
    end_s: float | None = None,
) -> None:
    conn.execute(
        "INSERT INTO clip_versions (clip_id, version, start_s, end_s, title, caption, hashtags,"
        " score, reason, captions_enabled, note, video_path, thumb_path, prompt_version,"
        " playbook_version, sensitive, created_at, duration_s, gate_reasons, variants)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            clip_id,
            version,
            edl.source.in_s if start_s is None else start_s,
            edl.source.out_s if end_s is None else end_s,
            meta.title,
            meta.caption,
            json.dumps(list(meta.hashtags)),
            meta.score,
            meta.reason,
            int(edl.captions_enabled),
            meta.note,
            str(result.video_path),
            str(result.thumbnail_path),
            meta.prompt_version,
            meta.playbook_version,
            int(meta.sensitive),
            now,
            result.duration_s,
            None if meta.gate_reasons is None else json.dumps(list(meta.gate_reasons)),
            None if meta.variants is None else json.dumps(meta.variants, ensure_ascii=False),
        ),
    )


def _carried_variants(
    conn: sqlite3.Connection, clip_id: int, version: int, meta: ClipMeta
) -> Mapping[str, Mapping[str, object]] | None:
    """The previous version's per-platform text (CLP-96), kept by a re-render that does not
    change the single title, caption or hashtags; None (derive from the new text) when it
    does, or when the stored JSON is missing or unreadable."""
    row = conn.execute(
        "SELECT variants, title, caption, hashtags FROM clip_versions"
        " WHERE clip_id = ? AND version = ?",
        (clip_id, version),
    ).fetchone()
    if row is None or row["variants"] is None:
        return None
    same_text = (meta.title is None or meta.title == row["title"]) and (
        meta.caption is None or meta.caption == row["caption"]
    )
    try:
        same_tags = not meta.hashtags or list(meta.hashtags) == json.loads(row["hashtags"] or "[]")
        variants = json.loads(row["variants"])
    except json.JSONDecodeError:
        return None
    return variants if same_text and same_tags and isinstance(variants, dict) else None


def insert_pending_clip(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    rank: int,
    edl: EDL,
    result: RenderResult,
    meta: ClipMeta | None = None,
    now: str | None = None,
    start_s: float | None = None,
    end_s: float | None = None,
    fence: Callable[[sqlite3.Connection], None] | None = None,
    publish: Callable[[], None] | None = None,
) -> ClipVersionRef:
    """Insert a new clip (version 1, `pending_review`, or `needs_attention` when
    `meta.gate_reasons` has a failed gate besides `gate_error`). Raises sqlite3.IntegrityError if
    (job_id, rank) already exists or job_id is unknown.

    `start_s`/`end_s` (default: the EDL's source range) are stored as the clip's position
    in the original video, for when the EDL cuts a pre-fetched section of it.

    In the same transaction (CLP-66): `fence` runs first and raises to refuse the insert
    (the job's lease is lost), `publish` runs last and puts the clip's files in place; if
    it raises, the rows are rolled back."""
    stamp = now or _now()
    meta = meta or ClipMeta()
    status = _status(meta)
    with transaction(conn):
        if fence is not None:
            fence(conn)
        cursor = conn.execute(
            "INSERT INTO clips (job_id, rank, status, current_version, created_at, updated_at)"
            " VALUES (?, ?, ?, 1, ?, ?)",
            (job_id, rank, status.value, stamp, stamp),
        )
        clip_id = cursor.lastrowid
        assert clip_id is not None
        _insert_version(
            conn,
            clip_id=clip_id,
            version=1,
            edl=edl,
            result=result,
            meta=meta,
            now=stamp,
            start_s=start_s,
            end_s=end_s,
        )
        if publish is not None:
            publish()
    return ClipVersionRef(clip_id=clip_id, version=1)


class AttachConflict(RuntimeError):
    """The clip no longer waits for this render (reviewed, archived or re-versioned)."""


WAITING_FOR_RENDER = "re_rendering"
ARCHIVED = "archived"


def attach_render(
    conn: sqlite3.Connection,
    *,
    clip_id: int,
    version: int,
    result: RenderResult,
    gate_reasons: Sequence[str],
    story_format: Mapping[str, object] | None = None,
    now: str | None = None,
    fence: Callable[[sqlite3.Connection], None] | None = None,
    publish: Callable[[], None] | None = None,
) -> None:
    """Attach a commentary Short's render (CLP-148a) to the version the scripting stage
    stored, and send the clip to review: `pending_review`, or `needs_attention` when a gate
    failed. Only a clip still `re_rendering` at `version` changes; otherwise AttachConflict.

    `story_format` replaces the story's `format` (the palette the render used joins it).
    One transaction (CLP-66): `fence` first, `publish` (the files) last; any raise rolls
    every row back."""
    stamp = now or _now()
    status = _status(ClipMeta(gate_reasons=gate_reasons))
    with transaction(conn):
        if fence is not None:
            fence(conn)
        moved = conn.execute(
            "UPDATE clips SET status = ?, updated_at = ?"
            " WHERE id = ? AND status = ? AND current_version = ?",
            (status.value, stamp, clip_id, WAITING_FOR_RENDER, version),
        ).rowcount
        if moved != 1:
            raise AttachConflict(f"clip {clip_id} v{version} no longer waits for its render")
        conn.execute(
            "UPDATE clip_versions SET video_path = ?, thumb_path = ?, duration_s = ?,"
            " gate_reasons = ?, captions_enabled = 1 WHERE clip_id = ? AND version = ?",
            (
                str(result.video_path),
                str(result.thumbnail_path),
                result.duration_s,
                json.dumps(list(gate_reasons)),
                clip_id,
                version,
            ),
        )
        if story_format is not None:
            conn.execute(
                "UPDATE commentary_stories SET format = ? WHERE clip_id = ? AND version = ?",
                (json.dumps(story_format, ensure_ascii=False), clip_id, version),
            )
        if publish is not None:
            publish()


def archive_unrendered(
    conn: sqlite3.Connection,
    *,
    clip_id: int,
    reason: str,
    now: str | None = None,
    fence: Callable[[sqlite3.Connection], None] | None = None,
) -> bool:
    """Archive a commentary story the rendering stage left out (CLP-148a) and free its
    candidates (`used_by_clip_id`) for a later day. Only a clip still `re_rendering` changes;
    returns whether it did. `reason` lands in the version's note. Fenced like
    `attach_render`."""
    stamp = now or _now()
    with transaction(conn):
        if fence is not None:
            fence(conn)
        row = conn.execute(
            "SELECT current_version FROM clips WHERE id = ? AND status = ?",
            (clip_id, WAITING_FOR_RENDER),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE clips SET status = ?, updated_at = ? WHERE id = ?", (ARCHIVED, stamp, clip_id)
        )
        conn.execute(
            "UPDATE clip_versions SET note = ? WHERE clip_id = ? AND version = ?",
            (reason, clip_id, row[0]),
        )
        conn.execute(
            "UPDATE story_candidates SET used_by_clip_id = NULL, updated_at = ?"
            " WHERE used_by_clip_id = ?",
            (stamp, clip_id),
        )
    return True


def add_clip_version(
    conn: sqlite3.Connection,
    *,
    clip_id: int,
    edl: EDL,
    result: RenderResult,
    meta: ClipMeta | None = None,
    now: str | None = None,
) -> ClipVersionRef:
    """Record a re-render as version n+1 and return the clip to `pending_review` (or
    `needs_attention` when `meta.gate_reasons` has a failed gate).

    `result` must come from a render with a version-specific basename (see module doc);
    earlier version rows keep their own video/thumbnail paths.
    """
    stamp = now or _now()
    with transaction(conn):
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM clip_versions WHERE clip_id = ?", (clip_id,)
        ).fetchone()
        exists = conn.execute("SELECT 1 FROM clips WHERE id = ?", (clip_id,)).fetchone()
        if exists is None:
            raise KeyError(f"clip {clip_id} not found")
        version = int(row[0]) + 1
        # A re-render or edit never clears the sensitive flag an earlier version carried.
        flagged = conn.execute(
            "SELECT COALESCE(MAX(sensitive), 0) FROM clip_versions WHERE clip_id = ?", (clip_id,)
        ).fetchone()[0]
        meta = meta or ClipMeta()
        if meta.variants is None:
            meta = replace(meta, variants=_carried_variants(conn, clip_id, version - 1, meta))
        _insert_version(
            conn,
            clip_id=clip_id,
            version=version,
            edl=edl,
            result=result,
            meta=replace(meta, sensitive=meta.sensitive or bool(flagged)),
            now=stamp,
        )
        conn.execute(
            "UPDATE clips SET current_version = ?, status = ?, updated_at = ? WHERE id = ?",
            (version, _status(meta).value, stamp, clip_id),
        )
    return ClipVersionRef(clip_id=clip_id, version=version)
