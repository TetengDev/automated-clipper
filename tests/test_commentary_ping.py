"""The daily Discord ping (CLP-149b): once a commentary channel's day reaches `clips_ready`
with at least one Short in `pending_review`, one "N commentary Shorts ready for review"
message goes to the pings webhook, once per channel per day. No network: the notifier is
a list."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from clipper.commentary import ping
from clipper.db import bundled_migrations, connect, migrate
from clipper.notify import NotifyError
from commentary_support import insert_job

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
ACCOUNT = "random_gaming_yt"
URL = "https://review.example.com"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = connect(tmp_path / "state.db")
    migrate(c)
    yield c
    c.close()


def short(conn: sqlite3.Connection, job_id: int, rank: int, status: str) -> None:
    clip_id = conn.execute(
        "INSERT INTO clips (job_id, rank, status, current_version, created_at, updated_at)"
        " VALUES (?, ?, ?, 1, '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z')",
        (job_id, rank, status),
    ).lastrowid
    conn.execute(
        "INSERT INTO clip_versions (clip_id, version, start_s, end_s, created_at)"
        " VALUES (?, 1, 0, 30, '2026-11-29T10:00:00Z')",
        (clip_id,),
    )


def day(
    conn: sqlite3.Connection,
    job_id: int = 1,
    statuses: tuple[str, ...] = ("pending_review", "pending_review"),
    *,
    status: str = "clips_ready",
    date: str = "2026-11-29",
    account: str = ACCOUNT,
) -> None:
    insert_job(conn, job_id, date, account=account, status=status)
    for rank, clip_status in enumerate(statuses, start=1):
        short(conn, job_id, rank, clip_status)


def pinger(conn: sqlite3.Connection, sent: list[str], url: str | None = URL) -> ping.ReadyPing:
    return ping.ReadyPing(conn, sent.append, review_url=url, clock=lambda: T0)


def outcome(conn: sqlite3.Connection, job_id: int = 1) -> tuple[str, int] | None:
    row = conn.execute(
        "SELECT outcome, pending FROM commentary_pings WHERE job_id = ?", (job_id,)
    ).fetchone()
    return (row[0], row[1]) if row else None


def attention(conn: sqlite3.Connection, job_id: int = 1) -> int:
    row = conn.execute("SELECT attention FROM commentary_pings WHERE job_id = ?", (job_id,))
    return int(row.fetchone()[0])


def test_a_ready_day_with_pending_shorts_sends_one_message_with_the_review_link(conn) -> None:
    day(conn)
    sent: list[str] = []

    handled = pinger(conn, sent).run_once()

    assert handled == 1
    assert sent == [
        "2 commentary Shorts ready for review (random_gaming_yt, 2026-11-29):"
        " https://review.example.com/queue?status=pending_review&creator=random_gaming_yt"
    ]
    assert outcome(conn) == ("sent", 2)


def test_one_short_is_named_in_the_singular(conn) -> None:
    day(conn, statuses=("pending_review", "approved"))
    sent: list[str] = []

    pinger(conn, sent).run_once()

    assert sent[0].startswith("1 commentary Short ready for review")


def test_the_ping_is_sent_once_per_day_even_after_a_restart_or_a_regenerate(conn) -> None:
    day(conn)
    sent: list[str] = []
    pinger(conn, sent).run_once()
    conn.execute("UPDATE clips SET status = 're_rendering' WHERE rank = 1")
    pinger(conn, sent).run_once()
    conn.execute("UPDATE clips SET status = 'pending_review' WHERE rank = 1")

    assert pinger(conn, sent).run_once() == 0  # a new pinger: as after a restart

    assert len(sent) == 1


def test_a_day_with_nothing_to_review_sends_nothing_and_never_later(conn) -> None:
    day(conn, statuses=("approved", "rejected"))
    sent: list[str] = []

    pinger(conn, sent).run_once()
    short(conn, 1, 3, "pending_review")
    pinger(conn, sent).run_once()

    assert sent == []
    assert outcome(conn) == ("nothing_pending", 0)


def test_a_day_still_being_made_waits_for_clips_ready(conn) -> None:
    day(conn, status="rendering")
    sent: list[str] = []

    pinger(conn, sent).run_once()
    assert sent == [] and outcome(conn) is None

    conn.execute("UPDATE jobs SET status = 'clips_ready' WHERE id = 1")
    pinger(conn, sent).run_once()
    assert len(sent) == 1


def test_a_failed_send_is_recorded_and_never_retried(conn, caplog) -> None:
    day(conn)
    calls: list[str] = []

    def broken(text: str) -> None:
        calls.append(text)
        raise NotifyError("discord webhook returned 500", status=500)

    ping.ReadyPing(conn, broken, review_url=URL, clock=lambda: T0).run_once()
    ping.ReadyPing(conn, broken, review_url=URL, clock=lambda: T0).run_once()

    assert len(calls) == 1
    assert outcome(conn) == ("failed", 2)
    assert "ready ping not sent" in caplog.text


# --- needs_attention counts too (owner, 2026-12-05) -----------------------------------------


def test_the_message_counts_the_shorts_that_need_attention_too(conn) -> None:
    day(conn, statuses=("pending_review", "pending_review", "needs_attention"))
    sent: list[str] = []

    assert pinger(conn, sent).run_once() == 1

    assert sent == [
        "2 commentary Shorts ready for review, 1 needs attention (random_gaming_yt, 2026-11-29):"
        " https://review.example.com/queue?status=pending_review&creator=random_gaming_yt"
    ]
    assert outcome(conn) == ("sent", 2)
    assert attention(conn) == 1


def test_a_day_whose_shorts_all_need_attention_still_pings(conn) -> None:
    day(conn, statuses=("needs_attention", "needs_attention"))
    sent: list[str] = []

    assert pinger(conn, sent).run_once() == 1

    assert sent == [
        "2 commentary Shorts need attention (random_gaming_yt, 2026-11-29):"
        " https://review.example.com/queue?status=needs_attention&creator=random_gaming_yt"
    ]
    assert outcome(conn) == ("sent", 0)
    assert attention(conn) == 2


def test_one_short_that_needs_attention_is_named_in_the_singular(conn) -> None:
    day(conn, statuses=("needs_attention", "approved"))
    sent: list[str] = []

    pinger(conn, sent, url=None).run_once()

    assert sent == ["1 commentary Short needs attention (random_gaming_yt, 2026-11-29)."]


def test_two_shorts_ready_and_two_needing_attention_read_naturally(conn) -> None:
    day(conn, statuses=("pending_review", "needs_attention", "needs_attention"))
    sent: list[str] = []

    pinger(conn, sent, url=None).run_once()

    assert sent == [
        "1 commentary Short ready for review, 2 need attention (random_gaming_yt, 2026-11-29)."
    ]


# --- delivery ---------------------------------------------------------------------------------


def test_a_ping_that_only_went_to_the_log_is_recorded_as_logged(conn, caplog) -> None:
    from clipper.notify import log_notify

    caplog.set_level(logging.WARNING)
    day(conn)

    assert ping.ReadyPing(conn, log_notify, review_url=URL, clock=lambda: T0).run_once() == 1

    assert outcome(conn) == ("logged", 2)
    assert "NOTIFY: 2 commentary Shorts ready for review" in caplog.text


def test_a_ping_left_sending_by_a_stopped_worker_is_never_sent_again(conn) -> None:
    day(conn)
    conn.execute(
        "INSERT INTO commentary_pings (job_id, account_id, day, pending, outcome, created_at,"
        " updated_at) VALUES (1, ?, '2026-11-29', 2, 'sending', 't', 't')",
        (ACCOUNT,),
    )
    sent: list[str] = []

    assert pinger(conn, sent).run_once() == 0

    assert sent == []
    assert outcome(conn) == ("sending", 2)


def test_two_workers_racing_for_the_same_day_send_one_message(tmp_path: Path, conn) -> None:
    day(conn)
    sent: list[str] = []
    with closing(connect(tmp_path / "state.db")) as other:
        late = pinger(other, sent)  # a second worker that saw the day before the first wrote
        pinger(conn, sent).run_once()

        assert late._ping(1, ACCOUNT, "2026-11-29") == 0

    assert len(sent) == 1


def test_a_second_job_for_the_same_channel_and_day_sends_no_second_message(conn) -> None:
    day(conn)
    conn.execute(
        "INSERT INTO jobs (id, platform, item_id, creator, source_url, status, created_at,"
        " updated_at) VALUES (2, 'commentary', ?, ?, '', 'clips_ready', 't', 't')",
        (f"{ACCOUNT}:again:2026-11-29", ACCOUNT),
    )
    short(conn, 2, 1, "pending_review")
    sent: list[str] = []

    pinger(conn, sent).run_once()

    assert len(sent) == 1
    assert outcome(conn, 2) is None  # UNIQUE(account_id, day): the first job's row stands


def test_without_a_review_url_the_message_has_no_link(conn) -> None:
    day(conn)
    sent: list[str] = []

    pinger(conn, sent, url=None).run_once()

    assert sent == ["2 commentary Shorts ready for review (random_gaming_yt, 2026-11-29)."]


def test_each_channel_and_day_gets_its_own_ping_and_clip_jobs_get_none(conn) -> None:
    day(conn, 1)
    day(conn, 2, date="2026-11-28")
    day(conn, 3, account="other_channel")
    conn.execute(
        "INSERT INTO jobs (id, platform, item_id, creator, source_url, status, created_at,"
        " updated_at) VALUES (4, 'youtube', 'vid00000001', 'MrBeast', 'u', 'clips_ready',"
        " '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z')"
    )
    short(conn, 4, 1, "pending_review")
    sent: list[str] = []

    assert pinger(conn, sent).run_once() == 3

    assert len(sent) == 3
    assert outcome(conn, 4) is None


def test_days_ready_before_the_migration_are_never_pinged(tmp_path: Path) -> None:
    c = connect(tmp_path / "old.db")
    migrations = bundled_migrations()
    migrate(c, [m for m in migrations if m.version < 17])
    day(c)
    migrate(c, migrations)
    sent: list[str] = []

    pinger(c, sent).run_once()

    assert sent == []
    assert outcome(c) == ("before_ping", 0)
    c.close()


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("https://review.example.com/", "https://review.example.com"),
        ("http://clipper.tail1234.ts.net:8000", "http://clipper.tail1234.ts.net:8000"),
    ],
)
def test_a_review_url_is_checked_and_trimmed(given: str, expected: str) -> None:
    assert ping.review_url(given) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "review.example.com",
        "ftp://x.example",
        "https://",
        "https://a b.example",
        "https://x?q=1",
        "https://user:secret@review.example.com",
        "https://user@review.example.com",
    ],
)
def test_a_malformed_review_url_is_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="CLIPPER_REVIEW_URL"):
        ping.review_url(bad)


# --- run-worker wiring ----------------------------------------------------------------------


def _worker_once(tmp_path: Path, config_file: Path, *extra: str) -> Any:
    from typer.testing import CliRunner

    from clipper.cli import app

    db = tmp_path / "state.db"
    with closing(connect(db)) as c:
        migrate(c)
        day(c)
    opts = ["--db", str(db), "--config", str(config_file)]
    media = tmp_path / "media"
    return CliRunner().invoke(
        app, [*opts, "run-worker", "--once", "--media-dir", str(media), *extra]
    )


def test_run_worker_sends_the_ready_ping_to_the_pings_notifier(
    tmp_path: Path, config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    result = _worker_once(tmp_path, config_file, "--review-url", "https://review.example.com/")

    assert result.exit_code == 0, result.output
    assert (
        "NOTIFY: 2 commentary Shorts ready for review (random_gaming_yt, 2026-11-29):"
        " https://review.example.com/queue?status=pending_review&creator=random_gaming_yt"
    ) in caplog.text


def test_run_worker_refuses_a_malformed_review_url(tmp_path: Path, config_file: Path) -> None:
    result = _worker_once(tmp_path, config_file, "--review-url", "review.example.com")

    assert result.exit_code == 1
    assert "CLIPPER_REVIEW_URL" in result.output


def test_a_review_url_with_credentials_is_refused_without_echoing_them() -> None:
    with pytest.raises(ValueError) as caught:
        ping.review_url("https://user:hunter2@review.example.com")

    assert "hunter2" not in str(caught.value)
    assert "user name or password" in str(caught.value)


def test_a_review_url_of_only_spaces_counts_as_unset(
    tmp_path: Path, config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    result = _worker_once(tmp_path, config_file, "--review-url", "   ")

    assert result.exit_code == 0, result.output
    assert "NOTIFY: 2 commentary Shorts ready for review (random_gaming_yt, 2026-11-29)." in (
        caplog.text
    )
