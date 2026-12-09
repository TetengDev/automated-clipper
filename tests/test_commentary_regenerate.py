"""Regenerate with note (CLP-149b), the review-app side: the note field and button, and
the request the server records. At most 3 regenerates per Short, only while it is
`pending_review`, only on the version the page showed, with a note of at most 500
characters."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from clipper.commentary import regenerate
from commentary_review_support import commentary_short
from review_support import Env, login, make_env

NOTE = "Make the hook about the cops showing up"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


def requests_of(env: Env, clip_id: int) -> list[Any]:
    return env.conn.execute(
        "SELECT * FROM commentary_regenerations WHERE clip_id = ? ORDER BY id", (clip_id,)
    ).fetchall()


def past_requests(env: Env, clip_id: int, count: int, status: str = "failed") -> None:
    for _ in range(count):
        env.conn.execute(
            "INSERT INTO commentary_regenerations (clip_id, job_id, from_version, note, status,"
            " created_at, updated_at) VALUES (?, 1, 1, 'x', ?, '2026-11-29T10:00:00Z',"
            " '2026-11-29T10:00:00Z')",
            (clip_id, status),
        )


def post(env: Env, clip_id: int, *, htmx: bool = False, **data: str) -> Any:
    client: Any = env.client()
    token = login(client)
    fields = {"csrf_token": token, "version": "1", "note": NOTE, **data}
    headers = {"HX-Request": "true"} if htmx else {}
    return client.post(f"/clip/{clip_id}/regenerate", data=fields, headers=headers)


def page(env: Env, clip_id: int) -> str:
    client: Any = env.client()
    login(client)
    return str(client.get(f"/clip/{clip_id}").text)


def test_the_page_shows_the_note_field_and_button_with_the_regenerates_left(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)
    past_requests(env, clip_id, 1)

    html = page(env, clip_id)

    assert 'id="regenerate-btn"' in html
    assert 'name="note"' in html and 'maxlength="500"' in html
    assert "2 of 3 regenerates left" in html


def test_regenerating_queues_the_work_and_moves_the_short_to_re_rendering(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)

    response = post(env, clip_id)

    assert response.status_code == 303
    assert response.headers["location"] == f"/clip/{clip_id}"
    assert env.status(clip_id) == "re_rendering"
    [request] = requests_of(env, clip_id)
    assert (request["status"], request["note"], request["from_version"]) == ("queued", NOTE, 1)
    [audit] = [r for r in env.reviews(clip_id) if r["action"] == "regenerate"]
    assert audit["version"] == 1


def test_an_htmx_regenerate_redirects_to_the_clip_page(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    response = post(env, clip_id, htmx=True)

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/clip/{clip_id}"


def test_the_page_says_a_regenerate_is_running(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    post(env, clip_id)

    html = page(env, clip_id)

    assert 'id="regenerate-running"' in html
    assert 'id="regenerate-btn"' not in html
    assert NOTE in html


def test_an_empty_note_is_allowed(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    response = post(env, clip_id, note="")

    assert response.status_code == 303
    assert requests_of(env, clip_id)[0]["note"] == ""


def test_the_fourth_regenerate_is_refused_and_the_button_is_gone(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    past_requests(env, clip_id, regenerate.MAX_REGENERATES)

    response = post(env, clip_id)

    assert response.status_code == 409
    assert "regenerated 3 times" in response.text
    assert env.status(clip_id) == "pending_review"
    assert len(requests_of(env, clip_id)) == 3
    html = page(env, clip_id)
    assert 'id="regenerate-btn"' not in html
    assert 'id="reject-btn"' in html  # reject still works


def test_reject_still_works_after_the_cap(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    past_requests(env, clip_id, regenerate.MAX_REGENERATES)
    client: Any = env.client()
    token = login(client)

    response = client.post(
        f"/clip/{clip_id}/reject",
        data={"csrf_token": token, "version": "1", "reason_tag": "boring"},
    )

    assert response.status_code == 303
    assert env.status(clip_id) == "rejected"


@pytest.mark.parametrize("status", ["needs_attention", "approved", "rejected", "re_rendering"])
def test_a_short_that_is_not_pending_review_cannot_be_regenerated(
    env: Env, tmp_path: Path, status: str
) -> None:
    clip_id = commentary_short(env, tmp_path, status=status)

    response = post(env, clip_id)

    assert response.status_code == 409
    assert env.status(clip_id) == status
    assert requests_of(env, clip_id) == []
    assert 'id="regenerate-btn"' not in page(env, clip_id)


def test_a_stale_page_cannot_regenerate(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    response = post(env, clip_id, version="2")

    assert response.status_code == 409
    assert "version 1" in response.text
    assert env.status(clip_id) == "pending_review"
    assert requests_of(env, clip_id) == []


def test_a_note_over_500_characters_is_refused(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    response = post(env, clip_id, note="x" * (regenerate.MAX_NOTE_CHARS + 1))

    assert response.status_code == 422
    assert "500 characters" in response.text
    assert env.status(clip_id) == "pending_review"
    assert requests_of(env, clip_id) == []


def test_a_note_of_500_characters_is_accepted(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    response = post(env, clip_id, note="x" * regenerate.MAX_NOTE_CHARS)

    assert response.status_code == 303


def test_a_note_with_windows_line_breaks_counts_each_break_as_one_character(
    env: Env, tmp_path: Path
) -> None:
    """A browser sends a textarea's line breaks as CRLF but its maxlength counts each as
    one character: 489 letters and 6 breaks are 495 characters, not 501."""
    clip_id = commentary_short(env, tmp_path)
    note = "\r\n".join(["x" * 81] * 6 + ["y" * 3])
    assert len(note) == 501 and len(note.replace("\r\n", "\n")) == 495

    response = post(env, clip_id, note=note)

    assert response.status_code == 303
    stored = requests_of(env, clip_id)[0]["note"]
    assert "\r" not in stored and stored.count("\n") == 6 and len(stored) == 495


def test_a_regenerate_without_the_page_version_is_refused(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    client: Any = env.client()
    token = login(client)

    response = client.post(f"/clip/{clip_id}/regenerate", data={"csrf_token": token, "note": NOTE})

    assert response.status_code == 422
    assert env.status(clip_id) == "pending_review"
    assert requests_of(env, clip_id) == []


def test_the_version_is_required_to_record_a_request(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    with pytest.raises(TypeError):
        regenerate.request_regenerate(env.conn, clip_id, NOTE, NOW)  # type: ignore[call-arg]


def test_a_short_whose_day_is_still_being_made_cannot_be_regenerated(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)
    env.conn.execute("UPDATE jobs SET status = 'rendering' WHERE id = 1")

    response = post(env, clip_id)

    assert response.status_code == 409
    assert "still being made" in response.text
    assert requests_of(env, clip_id) == []
    html = page(env, clip_id)
    assert 'id="regenerate-btn"' not in html
    assert "still being made" in html


def test_an_ordinary_clip_cannot_be_regenerated(env: Env) -> None:
    clip_id = env.clip()

    response = post(env, clip_id)

    assert response.status_code == 404
    assert env.status(clip_id) == "pending_review"


def test_regenerating_an_unknown_clip_is_404(env: Env) -> None:
    assert post(env, 999).status_code == 404


def test_the_page_shows_why_the_last_regenerate_failed(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    env.conn.execute(
        "INSERT INTO commentary_regenerations (clip_id, job_id, from_version, note, status,"
        " error, created_at, updated_at) VALUES (?, 1, 1, 'x', 'failed',"
        " 'no story passed the checks', '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z')",
        (clip_id,),
    )

    html = page(env, clip_id)

    assert 'id="regenerate-failed"' in html
    assert "no story passed the checks" in html


# --- while a regenerate runs ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("approve", {}),
        ("reject", {"reason_tag": "boring"}),
        ("variants", {"fingerprint": "x", "youtube_title": "New title"}),
    ],
)
def test_a_short_being_regenerated_cannot_be_approved_rejected_or_edited(
    env: Env, tmp_path: Path, action: str, fields: dict[str, str]
) -> None:
    clip_id = commentary_short(env, tmp_path)
    regenerate.request_regenerate(env.conn, clip_id, NOTE, NOW, expected_version=1)
    client: Any = env.client()
    token = login(client)

    response = client.post(
        f"/clip/{clip_id}/{action}", data={"csrf_token": token, "version": "1", **fields}
    )

    assert response.status_code == 409
    assert "re_rendering" in response.text
    assert env.status(clip_id) == "re_rendering"
    reviews = env.conn.execute(
        "SELECT action FROM clip_reviews WHERE clip_id = ? ORDER BY id", (clip_id,)
    ).fetchall()
    assert [r[0] for r in reviews] == ["regenerate"]


# --- races between two connections ----------------------------------------------------------


def test_two_reviewers_regenerating_at_once_open_exactly_one_request(
    env: Env, tmp_path: Path
) -> None:
    import threading

    from clipper.db import connect

    clip_id = commentary_short(env, tmp_path)
    start = threading.Barrier(2)
    outcomes: list[str] = []

    def submit(note: str) -> None:
        conn = connect(env.db_path)
        try:
            start.wait()
            regenerate.request_regenerate(conn, clip_id, note, NOW, expected_version=1)
            outcomes.append("opened")
        except regenerate.RegenerateRefused as exc:
            outcomes.append(f"refused {exc.status_code}")
        finally:
            conn.close()

    threads = [threading.Thread(target=submit, args=(n,)) for n in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert sorted(outcomes) == ["opened", "refused 409"]
    assert len(requests_of(env, clip_id)) == 1


def test_the_database_never_holds_two_open_requests_for_one_short(env: Env, tmp_path: Path) -> None:
    import sqlite3

    clip_id = commentary_short(env, tmp_path)
    past_requests(env, clip_id, 1, status="queued")

    with pytest.raises(sqlite3.IntegrityError):
        past_requests(env, clip_id, 1, status="running")
    past_requests(env, clip_id, 1, status="failed")  # closed requests are not limited
