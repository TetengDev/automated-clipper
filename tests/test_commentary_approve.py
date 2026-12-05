"""Approving a commentary Short in the review app (CLP-149): one tap schedules it on its
own commentary account, and its post gets the insights tags like any YouTube post."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from clipper.insights import repo as insights_repo
from clipper.insights.tags import TAG_KEYS
from clipper.posting import repo as posting_repo
from clipper.posting.models import PostStatus
from posting_support import FakeAccount, write_rendered
from review_support import Env, login, make_env

ACCOUNTS = (
    FakeAccount(id="tt_main", windows=["00:00-23:59"]),
    FakeAccount(id="yt_main", platform="youtube", windows=["00:00-23:59"]),
    FakeAccount(
        id="rg_yt",
        platform="youtube",
        creators=[],
        timezone="America/New_York",
        windows=["00:00-23:59"],
        content="commentary",
    ),
)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


def logged_in(env: Env) -> TestClient:
    client = env.client(accounts=ACCOUNTS)
    client.csrf = login(client)  # type: ignore[attr-defined]
    return client


def approve(client: TestClient, clip_id: int, **extra: str):
    headers = {"X-CSRF-Token": client.csrf, "HX-Request": "true"}  # type: ignore[attr-defined]
    data = {"version": "1", **extra}
    return client.post(f"/clip/{clip_id}/approve", data=data, headers=headers)


def commentary_short(env: Env, *, sensitive: bool = False) -> int:
    job = env.job("rg_yt", platform="commentary", item_id="rg_yt:2027-01-15")
    rel = f"commentary_{job}/clip_1_v1.mp4"
    write_rendered(env.media_root / rel)
    clip_id = env.clip(
        job,
        video_path=rel,
        start_s=0.0,
        end_s=33.0,
        title="Kai Cenat finally plays GTA VI",
        sensitive=sensitive,
    )
    env.conn.execute(
        "INSERT INTO commentary_stories (clip_id, version, hook, script, excerpts, guardrails,"
        " created_at, format) VALUES (?, 1, 'Hook', 'Script', ?, '{}', '2027-01-15T00:00:00Z',"
        " ?)",
        (
            clip_id,
            json.dumps([{"clip_id": "ClipA", "start_s": 0, "end_s": 20, "after_sentence": 0}]),
            json.dumps({"hook_type": "Question", "structure": "setup-payoff", "topic": "GTA"}),
        ),
    )
    return clip_id


def test_one_tap_schedules_a_commentary_short_on_its_own_account_only(env: Env) -> None:
    """The account id is no creator in creators.yaml, which would otherwise count as
    sensitive (CLP-87): a commentary Short needs no faces confirmation (spec, "Review")."""
    client = logged_in(env)
    clip_id = commentary_short(env)

    assert approve(client, clip_id).status_code == 200

    posts = posting_repo.list_posts(env.conn, clip_id=clip_id)
    assert [(p.account_id, p.status) for p in posts] == [("rg_yt", PostStatus.SCHEDULED)]


def test_a_commentary_short_flagged_sensitive_still_needs_the_check_and_is_not_posted(
    env: Env,
) -> None:
    client = logged_in(env)
    clip_id = commentary_short(env, sensitive=True)

    assert approve(client, clip_id).status_code == 422
    assert approve(client, clip_id, confirm_sensitive="1").status_code == 200

    assert posting_repo.list_posts(env.conn, clip_id=clip_id) == []


def test_approving_a_commentary_short_tags_its_post_like_any_youtube_post(env: Env) -> None:
    client = logged_in(env)
    clip_id = commentary_short(env)

    assert approve(client, clip_id).status_code == 200

    (post,) = posting_repo.list_posts(env.conn, clip_id=clip_id)
    found = insights_repo.tags_for_post(env.conn, post.id)
    assert set(found) == set(TAG_KEYS)
    assert (found["hook_type"], found["structure"], found["topic"]) == (
        "question",
        "setup-payoff",
        "gta",
    )
    assert found["length_bucket"] == "20-40s"
    assert found["clip_share"] == "60-70%"


def queue_badges(client: TestClient) -> int:
    return client.get("/queue").text.count('class="badge sensitive"')


def test_a_commentary_card_in_the_queue_is_not_marked_sensitive(env: Env) -> None:
    client = logged_in(env)
    commentary_short(env)

    assert queue_badges(client) == 0


def test_a_commentary_card_flagged_sensitive_is_marked_in_the_queue(env: Env) -> None:
    client = logged_in(env)
    commentary_short(env, sensitive=True)

    assert queue_badges(client) == 1


def test_a_card_of_a_creator_missing_from_the_config_is_still_marked_sensitive(
    env: Env,
) -> None:
    client = logged_in(env)
    env.clip(env.job("Unknown Creator"))

    assert queue_badges(client) == 1
