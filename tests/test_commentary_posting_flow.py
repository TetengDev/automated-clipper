"""An approved commentary Short from scheduling to YouTube (CLP-149): scheduled on its own
commentary account, checked against its channel, uploaded with the Studio details, its
custom thumbnail set. Every Google call is mocked with respx; none leaves the test."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr

from clipper.posting import repo
from clipper.posting.models import PostStatus
from clipper.posting.scheduler import publish_problem, schedule_for_clip
from clipper.posting.stage import PostingStage
from clipper.posting.youtube import (
    API_URL,
    THUMBNAIL_URL,
    TOKEN_URL,
    UPLOAD_URL,
    OAuthClient,
    YouTubePublisher,
)
from posting_support import FakeAccount, write_rendered
from review_support import Env, make_env

FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "youtube_publish.json").read_text(encoding="utf-8")
)
NOW = datetime(2027, 1, 15, 17, 0, tzinfo=UTC)  # 12:00 in New York
SESSION = f"{UPLOAD_URL}?uploadType=resumable&part=snippet%2Cstatus&upload_id=S1"
CHANNEL = FIXTURES["channels_mine"]["items"][0]["id"]
ACCOUNT = FakeAccount(
    id="rg_yt",
    platform="youtube",
    creators=[],
    timezone="America/New_York",
    windows=["12:00-13:00", "15:00-16:00", "19:00-20:00"],
    content="commentary",
)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


@pytest.fixture
def google() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=FIXTURES["token"]))
        router.get(f"{API_URL}/channels").mock(
            return_value=httpx.Response(200, json=FIXTURES["channels_mine"])
        )
        router.post(UPLOAD_URL).mock(
            return_value=httpx.Response(200, headers={"Location": SESSION})
        )
        router.put(SESSION).mock(return_value=httpx.Response(201, json=FIXTURES["video_inserted"]))
        router.post(THUMBNAIL_URL).mock(return_value=httpx.Response(200, json={}))
        yield router


def approved_short(env: Env, title: str = "Kai Cenat finally plays GTA VI") -> int:
    job = env.job("rg_yt", platform="commentary", item_id="rg_yt:2027-01-15")
    rel = f"commentary_{job}/clip_1_v1.mp4"
    write_rendered(env.media_root / rel, content=b"\x00\x00\x00\x18ftypmp42" + b"v" * 100)
    (env.media_root / f"commentary_{job}/clip_1_v1.jpg").write_bytes(b"\xff\xd8\xff\xe0 jpg")
    return env.clip(
        job,
        status="approved",
        video_path=rel,
        thumb_path=f"commentary_{job}/clip_1_v1.jpg",
        start_s=0.0,
        end_s=33.0,
        title=title,
        caption="He did not see the cop.\n\nClip: twitch.tv/kaicenat https://clips.twitch.tv/A1",
        hashtags=["#gta6", "#kaicenat", "#gaming"],
    )


def run_stage(env: Env, channel: str, alerts: list[str]) -> None:
    publisher = YouTubePublisher(
        account_ids=["rg_yt"],
        commentary_ids=["rg_yt"],
        channel_ids={"rg_yt": channel},
        client=OAuthClient(
            client_id="123.apps.googleusercontent.com", client_secret=SecretStr("s")
        ),
        refresh_token=lambda _: SecretStr("1//refresh"),
        http=httpx.Client(),
        clock=lambda: NOW,
        sleep=lambda _: None,
    )
    PostingStage(
        conn=env.conn,
        publishers={"youtube": publisher},
        worker_id="w1",
        media_root=env.media_root,
        clock=lambda: NOW,
        guard=lambda p: publish_problem(
            env.conn, p, {"rg_yt": ACCOUNT}, {}, NOW, media_root=env.media_root
        ),
        alert=alerts.append,
        accounts={"rg_yt": ACCOUNT},
    ).run_once()


def test_an_approved_commentary_short_uploads_itself_to_its_own_channel(
    env: Env, google: respx.MockRouter
) -> None:
    clip_id = approved_short(env)
    (post,) = schedule_for_clip(env.conn, clip_id, [ACCOUNT], NOW, media_root=env.media_root)
    assert post.slot == NOW  # the lunch window has just opened
    alerts: list[str] = []

    run_stage(env, CHANNEL, alerts)

    done = repo.get_post(env.conn, post.id)
    assert done is not None
    assert done.status == PostStatus.POSTED
    assert done.url == "https://www.youtube.com/shorts/Ks-_Mh1QhMc"
    assert (done.thumbnail, done.thumbnail_error) == ("set", None)
    assert alerts == []
    body = json.loads(google.routes[2].calls.last.request.content)
    assert body["snippet"]["categoryId"] == "20"
    assert body["snippet"]["title"] == "Kai Cenat finally plays GTA VI"
    assert "Clip: twitch.tv/kaicenat https://clips.twitch.tv/A1" in body["snippet"]["description"]
    assert body["status"]["license"] == "youtube"
    thumb = google.routes[4].calls.last.request
    assert thumb.url.params["videoId"] == "Ks-_Mh1QhMc"


def test_a_commentary_short_on_the_wrong_channel_is_deferred_with_one_alert(
    env: Env, google: respx.MockRouter
) -> None:
    clip_id = approved_short(env)
    (post,) = schedule_for_clip(env.conn, clip_id, [ACCOUNT], NOW, media_root=env.media_root)
    alerts: list[str] = []

    run_stage(env, "UCcMYw3Ae2crqXE2yzFBSUig", alerts)

    done = repo.get_post(env.conn, post.id)
    assert done is not None
    assert (done.status, done.attempts) == (PostStatus.SCHEDULED, 0)
    assert done.scheduled_at == NOW + timedelta(hours=1)
    assert len(alerts) == 1 and "UCcMYw3Ae2crqXE2yzFBSUig" in alerts[0]
    assert not google.routes[2].called  # no upload session


def test_a_commentary_short_over_a_youtube_limit_fails_with_one_alert(
    env: Env, google: respx.MockRouter
) -> None:
    clip_id = approved_short(env)
    (post,) = schedule_for_clip(env.conn, clip_id, [ACCOUNT], NOW, media_root=env.media_root)
    # Stored metadata over the limit (as edited past the checks): refused, never cut.
    env.conn.execute(
        "UPDATE posts SET metadata = json_set(metadata, '$.caption', ?) WHERE id = ?",
        ("é" * 2600, post.id),
    )
    alerts: list[str] = []

    run_stage(env, CHANNEL, alerts)

    done = repo.get_post(env.conn, post.id)
    assert done is not None
    assert done.status == PostStatus.POST_FAILED
    # The caption plus the hashtag line the publisher adds back: 5200 + 25 bytes.
    assert done.error is not None and "description is 5225 bytes, at most 5000" in done.error
    assert len(alerts) == 1
    assert not google.routes[2].called


# --- CLP-149 review: a paused commentary account never holds up a clip account ------------

KEY = "0123456789abcdef0123456789abcdef"
"""The idempotency key whose tag the fixture's `videos_list` carries."""


def clip_post(env: Env, *, attempts: int = 0, stale: bool = False, key: str | None = None):
    job = env.job("MrBeast")
    rel = f"youtube_{job}/clip_1_v1.mp4"
    write_rendered(env.media_root / rel, content=b"\x00\x00\x00\x18ftypmp42" + b"v" * 100)
    clip_id = env.clip(job, status="approved", video_path=rel, title="Chair falls")
    post = repo.insert_post(
        env.conn,
        clip_id=clip_id,
        clip_version=1,
        account_id="yt_main",
        platform="youtube",
        scheduled_at=NOW - timedelta(minutes=1),
        video_path=rel,
        now=NOW - timedelta(hours=1),
    )
    env.conn.execute("UPDATE posts SET attempts = ? WHERE id = ?", (attempts, post.id))
    if key is not None:
        env.conn.execute("UPDATE posts SET idempotency_key = ? WHERE id = ?", (key, post.id))
    if stale:
        env.conn.execute(
            "UPDATE posts SET status = 'uploading', worker_id = 'dead', claimed_at = ?"
            " WHERE id = ?",
            ((NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), post.id),
        )
    return post


def both_accounts(env: Env, *, rg_token: str | None, alerts: list[str]) -> PostingStage:
    tokens = {"yt_main": "1//yt-main-refresh", "rg_yt": rg_token}
    publisher = YouTubePublisher(
        account_ids=["yt_main", "rg_yt"],
        commentary_ids=["rg_yt"],
        channel_ids={"rg_yt": "UCcMYw3Ae2crqXE2yzFBSUig"},  # not the fixture's channel
        client=OAuthClient(
            client_id="123.apps.googleusercontent.com", client_secret=SecretStr("s")
        ),
        refresh_token=lambda a: SecretStr(t) if (t := tokens.get(a)) else None,
        http=httpx.Client(),
        clock=lambda: NOW,
        sleep=lambda _: None,
    )
    return PostingStage(
        conn=env.conn,
        publishers={"youtube": publisher},
        worker_id="w1",
        media_root=env.media_root,
        clock=lambda: NOW,
        guard=lambda _: None,
        alert=alerts.append,
    )


@pytest.fixture
def lookups(google: respx.MockRouter) -> respx.MockRouter:
    google.get(f"{API_URL}/playlistItems").mock(
        return_value=httpx.Response(200, json=FIXTURES["playlist_items"])
    )
    google.get(f"{API_URL}/videos").mock(
        return_value=httpx.Response(200, json=FIXTURES["videos_list"])
    )
    return google


def test_a_commentary_account_without_a_token_never_holds_up_a_clip_retry(
    env: Env, lookups: respx.MockRouter
) -> None:
    post = clip_post(env, attempts=1)
    alerts: list[str] = []

    both_accounts(env, rg_token=None, alerts=alerts).run_once()

    done = repo.get_post(env.conn, post.id)
    assert done is not None and done.status == PostStatus.POSTED
    assert done.error is None
    assert alerts == []


def test_a_commentary_account_without_a_token_never_holds_up_a_clip_crash_recovery(
    env: Env, lookups: respx.MockRouter
) -> None:
    post = clip_post(env, stale=True, key=KEY)
    alerts: list[str] = []

    both_accounts(env, rg_token=None, alerts=alerts).run_once()

    done = repo.get_post(env.conn, post.id)
    assert done is not None
    assert (done.status, done.external_id) == (PostStatus.POSTED, "Ks-_Mh1QhMc")
    assert alerts == []


def test_a_clip_crash_recovery_that_finds_nothing_never_mentions_the_commentary_account(
    env: Env, lookups: respx.MockRouter
) -> None:
    """Not found on its own account is the clip post's own outcome (a human checks it),
    not a deferral caused by the paused commentary account."""
    post = clip_post(env, stale=True)
    alerts: list[str] = []

    both_accounts(env, rg_token=None, alerts=alerts).run_once()

    done = repo.get_post(env.conn, post.id)
    assert done is not None and done.status == PostStatus.POST_FAILED
    assert done.error is not None and done.error.endswith("not found on the platform")
    (alert,) = alerts
    assert "rg_yt" not in alert


def test_a_commentary_account_on_the_wrong_channel_never_holds_up_a_clip_retry(
    env: Env, lookups: respx.MockRouter
) -> None:
    alerts: list[str] = []
    stage = both_accounts(env, rg_token="1//rg-wrong-channel", alerts=alerts)
    clip_id = approved_short(env)
    schedule_for_clip(env.conn, clip_id, [ACCOUNT], NOW, media_root=env.media_root)
    stage.run_once()  # rg_yt's Short: the channel check pauses rg_yt
    assert len(alerts) == 1 and "rg_yt is paused" in alerts[0]
    alerts.clear()
    post = clip_post(env, attempts=1)

    stage.run_once()

    done = repo.get_post(env.conn, post.id)
    assert done is not None and done.status == PostStatus.POSTED
    assert done.scheduled_at == NOW - timedelta(minutes=1)  # never deferred
    assert alerts == []


def test_a_commentary_account_on_the_wrong_channel_never_holds_up_a_clip_crash_recovery(
    env: Env, lookups: respx.MockRouter
) -> None:
    """Found or not on its own account, the clip post's recovery never waits on, or names,
    the commentary account its channel check paused."""
    alerts: list[str] = []
    stage = both_accounts(env, rg_token="1//rg-wrong-channel", alerts=alerts)
    clip_id = approved_short(env)
    schedule_for_clip(env.conn, clip_id, [ACCOUNT], NOW, media_root=env.media_root)
    stage.run_once()  # rg_yt's Short: the channel check pauses rg_yt
    assert len(alerts) == 1 and "rg_yt is paused" in alerts[0]
    alerts.clear()
    found = clip_post(env, stale=True, key=KEY)
    lost = clip_post(env, stale=True)

    stage.run_once()

    done = repo.get_post(env.conn, found.id)
    assert done is not None
    assert (done.status, done.external_id) == (PostStatus.POSTED, "Ks-_Mh1QhMc")
    gone = repo.get_post(env.conn, lost.id)
    assert gone is not None and gone.status == PostStatus.POST_FAILED
    assert gone.error is not None and gone.error.endswith("not found on the platform")
    (alert,) = alerts
    assert "rg_yt" not in alert
