"""The daily "commentary Shorts ready" Discord ping (CLP-149b).

When a commentary channel's day (its job) reaches `clips_ready` with at least one Short to
review, one message goes to the pings webhook (`DISCORD_WEBHOOK_URL`, else the log):
"2 commentary Shorts ready for review, 1 needs attention (<account>, <day>): <review
link>". It counts the Shorts in `pending_review` and in `needs_attention` (a quality gate
failed; still reviewable), each part left out when its count is zero, so a day whose
Shorts all failed a gate still pings (owner, 2026-12-05). The link is the review queue
filtered to that channel's pending Shorts (its needs-attention Shorts when none is
pending), on `CLIPPER_REVIEW_URL`; without it the message has no link.

Once per channel per day: `commentary_pings` (migration 0017) holds one row per day, and
the row is written before the message is sent. A restart, a regenerate that sends a Short
back to review, or a second worker never sends it again; a worker that stops between the
row and the send loses that day's ping (`sending`), which is the safe side. A day that
reaches `clips_ready` with nothing to review is recorded too (`nothing_pending`) and never
pinged later. A message that only reached the log (no pings webhook) is `logged`, not
`sent`. A send that fails is logged and recorded (`failed`), never retried, and never
touches the job. Days that were ready before the migration are recorded as `before_ping`
by it.

Run by the worker on its job thread before each claim (`Worker.review`).
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from clipper.clips import ClipStatus
from clipper.db import transaction
from clipper.jobs.models import Clock, JobStatus, to_iso, utcnow
from clipper.notify import Notify, log_notify
from clipper.redact import redact
from clipper.urls import COMMENTARY

logger = logging.getLogger(__name__)


def review_url(text: str) -> str:
    """`CLIPPER_REVIEW_URL` checked: an http(s) base URL with a host and no query or
    fragment, without its trailing slash. Raises ValueError otherwise."""
    value = text.strip()
    parts = urlsplit(value)
    if parts.username is not None or parts.password is not None:
        # The link goes into a chat message: never a login in it (and never echo it here).
        raise ValueError("CLIPPER_REVIEW_URL must not contain a user name or password")
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.query
        or parts.fragment
        or any(c.isspace() or not c.isprintable() for c in value)
    ):
        raise ValueError("CLIPPER_REVIEW_URL must be an http(s) URL such as https://host")
    return value.rstrip("/")


def _shorts(count: int) -> str:
    return f"{count} commentary {'Short' if count == 1 else 'Shorts'}"


def message(account: str, day: str, pending: int, attention: int, base: str | None) -> str:
    """ "2 commentary Shorts ready for review, 1 needs attention (account, day): link", with
    either part left out when its count is zero. The link opens the pending tab, or the
    needs-attention tab when nothing is pending."""
    need = "needs" if attention == 1 else "need"
    if pending and attention:
        text = f"{_shorts(pending)} ready for review, {attention} {need} attention"
    elif pending:
        text = f"{_shorts(pending)} ready for review"
    else:
        text = f"{_shorts(attention)} {need} attention"
    text = f"{text} ({account}, {day})"
    if base is None:
        return f"{text}."
    tab = ClipStatus.PENDING_REVIEW if pending else ClipStatus.NEEDS_ATTENTION
    query = urlencode({"status": tab.value, "creator": account})
    return f"{text}: {base}/queue?{query}"


@dataclass
class ReadyPing:
    conn: sqlite3.Connection
    notify: Notify
    review_url: str | None = None
    clock: Clock = utcnow

    def run_once(self) -> int:
        """Ping each ready day that has no ping row yet; returns how many were sent."""
        rows = self.conn.execute(
            "SELECT j.id, j.creator, j.item_id FROM jobs j"
            " WHERE j.platform = ? AND j.status = ?"
            " AND NOT EXISTS (SELECT 1 FROM commentary_pings p WHERE p.job_id = j.id)"
            " ORDER BY j.id",
            (COMMENTARY, JobStatus.CLIPS_READY.value),
        ).fetchall()
        sent = 0
        for job_id, account, item_id in rows:
            sent += self._ping(int(job_id), str(account), str(item_id)[-10:])
        return sent

    def _ping(self, job_id: int, account: str, day: str) -> int:
        stamp = to_iso(self.clock())
        with transaction(self.conn):
            pending, attention = (
                int(self.conn.execute(
                    "SELECT COUNT(*) FROM clips WHERE job_id = ? AND status = ?",
                    (job_id, status.value),
                ).fetchone()[0])
                for status in (ClipStatus.PENDING_REVIEW, ClipStatus.NEEDS_ATTENTION)
            )  # fmt: skip
            due = pending or attention
            written = self.conn.execute(
                "INSERT INTO commentary_pings (job_id, account_id, day, pending, attention,"
                " outcome, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT DO NOTHING",
                (job_id, account, day, pending, attention,
                 "sending" if due else "nothing_pending", stamp, stamp),
            ).rowcount  # fmt: skip
        if not written or not due:  # another worker wrote it first, or nothing to review
            return 0
        try:
            self.notify(message(account, day, pending, attention, self.review_url))
        except Exception as exc:
            outcome = "failed"
            logger.warning(
                "commentary ready ping not sent (%s %s): %s", account, day, redact(str(exc))
            )
        else:
            # No pings webhook: the message only reached the log, which nobody watches.
            outcome = "logged" if self.notify is log_notify else "sent"
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE commentary_pings SET outcome = ?, updated_at = ? WHERE job_id = ?",
                (outcome, to_iso(self.clock()), job_id),
            )
        return 0 if outcome == "failed" else 1
