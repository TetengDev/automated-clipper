"""Regenerate with note (CLP-149b): the requests a reviewer makes on a commentary Short.

The review app records a request (`request_regenerate`) and moves the Short to
`re_rendering`; the worker (`clipper.pipeline.commentary_regenerate`) writes, voices and
renders the new version and closes the request. A Short gets at most MAX_REGENERATES
requests: every request counts, a failed one too; an interrupted one (a stop, a dead
worker, a deferral) is retried on the same row and uses no further attempt. Requests
live in `commentary_regenerations` (migration 0017).

A request is accepted only for a commentary Short in `pending_review`, on the version the
page showed, while its day's job is `clips_ready` (a day still being made has stages that
would pick the Short up again), with a note of at most MAX_NOTE_CHARS characters. The
checks and the writes run in one `BEGIN IMMEDIATE` transaction, so a double submit makes
one request.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from clipper.clips import ClipStatus, ReviewAction, record_review
from clipper.db import transaction
from clipper.jobs.models import JobStatus, to_iso
from clipper.pipeline.commentary_script import MAX_NOTE_CHARS
from clipper.urls import COMMENTARY

MAX_REGENERATES = 3
"""Regenerates per Short (owner, 2026-12-05); after that only approve or reject."""
QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
OPEN = (QUEUED, RUNNING)
DAY_NOT_READY = "The day's Shorts are still being made; regenerate once they are ready."


class RegenerateRefused(Exception):
    """The request was not recorded; `status_code` is the HTTP status for the review app."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Request:
    id: int
    clip_id: int
    job_id: int
    from_version: int
    note: str
    status: str
    worker_id: str | None
    new_version: int | None
    error: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row | tuple) -> Request:
        return cls(*tuple(row)[:10])


_COLUMNS = (
    "id, clip_id, job_id, from_version, note, status, worker_id, new_version, error, created_at"
)


@dataclass(frozen=True)
class RegenerateState:
    """What the clip page shows about regenerating this Short."""

    used: int
    left: int
    can_regenerate: bool
    blocked: str | None
    """Why the button is hidden although the Short is `pending_review` with regenerates
    left (its day is still being made); None otherwise."""
    active: Request | None
    last: Request | None


def used(conn: sqlite3.Connection, clip_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM commentary_regenerations WHERE clip_id = ?", (clip_id,)
    ).fetchone()
    return int(row[0])


def requests_for(conn: sqlite3.Connection, clip_id: int) -> list[Request]:
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM commentary_regenerations WHERE clip_id = ?"  # noqa: S608
        " ORDER BY id DESC",
        (clip_id,),
    ).fetchall()
    return [Request.from_row(r) for r in rows]


def get_request(conn: sqlite3.Connection, request_id: int) -> Request | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM commentary_regenerations WHERE id = ?",  # noqa: S608
        (request_id,),
    ).fetchone()
    return Request.from_row(row) if row else None


def _day_status(conn: sqlite3.Connection, clip_id: int) -> str | None:
    row = conn.execute(
        "SELECT j.status FROM clips c JOIN jobs j ON j.id = c.job_id WHERE c.id = ?", (clip_id,)
    ).fetchone()
    return str(row[0]) if row else None


def state(conn: sqlite3.Connection, clip_id: int, status: str) -> RegenerateState:
    requests = requests_for(conn, clip_id)
    count = len(requests)
    left = max(MAX_REGENERATES - count, 0)
    active = next((r for r in requests if r.status in OPEN), None)
    offered = status == ClipStatus.PENDING_REVIEW and left > 0 and active is None
    blocked = None
    if offered and _day_status(conn, clip_id) != JobStatus.CLIPS_READY:
        blocked = DAY_NOT_READY
    return RegenerateState(
        used=count,
        left=left,
        can_regenerate=offered and blocked is None,
        blocked=blocked,
        active=active,
        last=requests[0] if requests else None,
    )


def request_regenerate(
    conn: sqlite3.Connection,
    clip_id: int,
    note: str,
    now: datetime,
    *,
    expected_version: int,
) -> int:
    """Record a request and move the Short to `re_rendering`; returns the request id.
    Raises LookupError for an unknown clip or one that is not a commentary Short, and
    RegenerateRefused when the request breaks a rule. Line breaks are stored as `\n`
    and counted as one character, as the browser's maxlength counts them."""
    note = note.replace("\r\n", "\n").replace("\r", "\n")
    if len(note) > MAX_NOTE_CHARS:
        raise RegenerateRefused(f"The note is longer than {MAX_NOTE_CHARS} characters.", 422)
    stamp = to_iso(now)
    with transaction(conn):
        row = conn.execute(
            "SELECT c.status, c.current_version, c.job_id, j.platform, j.status"
            " FROM clips c JOIN jobs j ON j.id = c.job_id WHERE c.id = ?",
            (clip_id,),
        ).fetchone()
        if row is None or row[3] != COMMENTARY:
            raise LookupError(clip_id)
        status, version, job_id, _, day_status = row
        if expected_version != version:
            raise RegenerateRefused(
                f"Cannot regenerate: clip is {status} (version {version}).", 409
            )
        if status != ClipStatus.PENDING_REVIEW:
            raise RegenerateRefused(f"Cannot regenerate: clip is {status}.", 409)
        if used(conn, clip_id) >= MAX_REGENERATES:
            raise RegenerateRefused(
                f"Cannot regenerate: this Short was regenerated {MAX_REGENERATES} times;"
                " approve or reject it.",
                409,
            )
        if day_status != JobStatus.CLIPS_READY:
            raise RegenerateRefused(DAY_NOT_READY, 409)
        cur = conn.execute(
            "INSERT INTO commentary_regenerations (clip_id, job_id, from_version, note, status,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (clip_id, job_id, version, note, QUEUED, stamp, stamp),
        )
        request_id = int(cur.lastrowid or 0)
        conn.execute(
            "UPDATE clips SET status = ?, updated_at = ? WHERE id = ?",
            (str(ClipStatus.RE_RENDERING), stamp, clip_id),
        )
        record_review(
            conn,
            clip_id,
            version,
            ReviewAction.REGENERATE,
            now,
            payload={"request_id": request_id, "note": note},
        )
    return request_id
