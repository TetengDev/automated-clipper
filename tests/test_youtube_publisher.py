"""YouTube Shorts publisher (CLP-93): resumable `videos.insert`, private + `publishAt`,
OAuth refresh, invalid-grant pause, quota/upload-limit deferral and `lookup`.

Every HTTP exchange is mocked with respx using recorded response shapes from
`tests/fixtures/youtube_publish.json`; respx refuses any request that is not mocked, so
no test reaches Google.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from clipper.accounts import Account, AccountsConfig
from clipper.config import Secrets
from clipper.edl import parse_edl
from clipper.metadata import Variant, build_post_metadata
from clipper.posting.models import (
    Post,
    PostMetadata,
    PostStatus,
    PublishDeferred,
    Publisher,
    PublishRejected,
)
from clipper.posting.publishers import build_publishers
from clipper.posting.youtube import (
    API_URL,
    CATEGORY_ENTERTAINMENT,
    LEAD_TIME,
    THUMBNAIL_URL,
    TOKEN_URL,
    UPLOAD_URL,
    OAuthClient,
    YouTubePublisher,
    idempotency_tag,
    next_quota_reset,
    video_resource,
    youtube_limit_problems,
)

FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "youtube_publish.json").read_text(encoding="utf-8")
)
T0 = datetime(2027, 1, 15, 1, 0, tzinfo=UTC)
KEY = "0123456789abcdef0123456789abcdef"
REFRESH = "1//recorded-refresh-token-value"
CLIENT_SECRET = "GOCSPX-recorded-client-secret"
ACCESS = FIXTURES["token"]["access_token"]
SESSION = f"{UPLOAD_URL}?uploadType=resumable&part=snippet%2Cstatus&upload_id=ABCsession123"
CHUNK = 256 * 1024


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def make_post(
    *, account: str = "yt_main", at: datetime = T0 + timedelta(hours=2), key: str = KEY
) -> Post:
    return Post(
        id=7,
        clip_id=3,
        clip_version=1,
        account_id=account,
        platform="youtube",
        status=PostStatus.UPLOADING,
        scheduled_at=at,
        attempts=0,
        idempotency_key=key,
        video_path="youtube_1/clip_3_v1.mp4",
    )


META = PostMetadata(
    title="Chair falls",
    caption="He did not see it coming",
    hashtags=["#funny", "#fail", "#mrbeast"],
)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 1000)
    return path


@pytest.fixture
def google() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router


class Tokens:
    """Refresh tokens by account id, changeable mid-test (a re-authorised account)."""

    def __init__(self, **tokens: str | None) -> None:
        self.tokens = {"yt_main": REFRESH, **tokens}

    def __call__(self, account_id: str) -> SecretStr | None:
        value = self.tokens.get(account_id)
        return SecretStr(value) if value else None


def publisher(
    clock: Clock,
    *,
    accounts: tuple[str, ...] = ("yt_main",),
    tokens: Tokens | None = None,
    client: OAuthClient | None = None,
    sleeps: list[float] | None = None,
    chunk_size: int = CHUNK,
    **extra: Any,
) -> YouTubePublisher:
    slept = sleeps if sleeps is not None else []
    return YouTubePublisher(
        **extra,
        account_ids=accounts,
        client=client
        or OAuthClient(
            client_id="123-recorded.apps.googleusercontent.com",
            client_secret=SecretStr(CLIENT_SECRET),
        ),
        refresh_token=tokens or Tokens(),
        http=httpx.Client(),
        clock=clock,
        sleep=slept.append,
        chunk_size=chunk_size,
    )


def ok_token(router: respx.MockRouter, *, body: dict[str, Any] | None = None) -> respx.Route:
    return router.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json=body or FIXTURES["token"])
    )


def ok_session(router: respx.MockRouter) -> respx.Route:
    return router.post(UPLOAD_URL).mock(
        return_value=httpx.Response(200, headers={"Location": SESSION})
    )


def ok_upload(router: respx.MockRouter) -> respx.Route:
    return router.put(SESSION).mock(
        return_value=httpx.Response(201, json=FIXTURES["video_inserted"])
    )


# --- the upload --------------------------------------------------------------------------


def test_approved_clip_is_uploaded_private_with_publish_at(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    token = ok_token(google)
    session = ok_session(google)
    upload = ok_upload(google)
    post = make_post()

    result = publisher(clock).publish(post, video, META)

    assert result.external_id == "Ks-_Mh1QhMc"
    assert result.url == "https://www.youtube.com/shorts/Ks-_Mh1QhMc"
    # Refresh-token grant, with the client credentials.
    form = dict(httpx.QueryParams(token.calls.last.request.content.decode()))
    assert form == {
        "grant_type": "refresh_token",
        "refresh_token": REFRESH,
        "client_id": "123-recorded.apps.googleusercontent.com",
        "client_secret": CLIENT_SECRET,
    }
    # Resumable session: metadata body, upload headers, bearer token.
    started = session.calls.last.request
    assert started.url.params["uploadType"] == "resumable"
    assert started.url.params["part"] == "snippet,status"
    assert started.headers["Authorization"] == f"Bearer {ACCESS}"
    assert started.headers["X-Upload-Content-Length"] == str(video.stat().st_size)
    assert started.headers["X-Upload-Content-Type"] == "video/mp4"
    body = json.loads(started.content)
    assert body["status"] == {
        "privacyStatus": "private",
        "publishAt": "2027-01-15T03:00:00Z",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": False,
    }
    assert body["snippet"]["categoryId"] == CATEGORY_ENTERTAINMENT == "24"
    assert body["snippet"]["title"] == "Chair falls"
    assert body["snippet"]["description"] == "He did not see it coming\n\n#funny #fail #mrbeast"
    assert body["snippet"]["tags"] == [idempotency_tag(KEY)]
    # The bytes go to the session URI.
    sent = upload.calls.last.request
    assert sent.content == video.read_bytes()
    assert sent.headers["Authorization"] == f"Bearer {ACCESS}"


def test_a_slot_in_the_past_is_uploaded_public_without_publish_at(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    """A retry or a post with no future slot is uploaded after its slot: it is published
    at once, with no `publishAt` (CLP-115)."""
    ok_token(google)
    session = ok_session(google)
    ok_upload(google)

    publisher(clock).publish(make_post(at=T0 - timedelta(minutes=10)), video, META)

    body = json.loads(session.calls.last.request.content)
    assert body["status"]["privacyStatus"] == "public"
    assert "publishAt" not in body["status"]


def test_publish_at_is_the_stored_slot_not_the_retry_time() -> None:
    """A post deferred to before its slot keeps the slot (CLP-115): `publishAt` is the
    stored `publish_at`, whatever `scheduled_at` says."""
    post = replace(make_post(at=T0 + timedelta(minutes=5)), publish_at=T0 + timedelta(hours=3))

    status = video_resource(post, META, now=T0)["status"]

    assert status["privacyStatus"] == "private"
    assert status["publishAt"] == "2027-01-15T04:00:00Z"


def test_a_slot_more_than_a_minute_ahead_is_scheduled() -> None:
    status = video_resource(make_post(at=T0 + timedelta(seconds=61)), META, now=T0)["status"]

    assert status["privacyStatus"] == "private"
    assert status["publishAt"] == "2027-01-15T01:01:01Z"


@pytest.mark.parametrize(
    "ahead", [timedelta(seconds=1), timedelta(seconds=60)], ids=["1s-defers", "60s-defers"]
)
def test_a_slot_less_than_a_minute_ahead_waits_for_the_slot(ahead: timedelta) -> None:
    # Review round 2: uploading public now would go live up to a minute early.
    post = make_post(at=T0 + ahead)

    with pytest.raises(PublishDeferred) as deferred:
        video_resource(post, META, now=T0)

    assert deferred.value.until == post.scheduled_at


def test_no_upload_happens_before_a_slot_too_close_to_schedule(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    token = ok_token(google)
    session = ok_session(google)
    upload = ok_upload(google)
    post = make_post(at=T0 + timedelta(seconds=30))

    with pytest.raises(PublishDeferred) as deferred:
        publisher(clock).publish(post, video, META)

    assert deferred.value.until == post.scheduled_at
    assert not token.called and not session.called and not upload.called


def test_a_slot_that_is_now_is_published_at_once() -> None:
    status = video_resource(make_post(at=T0), META, now=T0)["status"]

    assert status["privacyStatus"] == "public" and "publishAt" not in status


def test_the_publisher_uploads_thirty_minutes_ahead_of_the_slot(clock: Clock) -> None:
    """CLP-115: the posting stage claims a first attempt `lead_time` before its slot, so
    the upload is done in time for YouTube's own scheduler."""
    assert publisher(clock).lead_time == LEAD_TIME == timedelta(minutes=30)
    assert isinstance(publisher(clock), Publisher)


def test_ai_elements_set_contains_synthetic_media(clock: Clock) -> None:
    # The flag name `build_post_metadata` stores for YouTube posts (CLP-96/97).
    meta = PostMetadata(title="t", caption="c", flags={"contains_synthetic_media": True})
    assert video_resource(make_post(), meta, now=T0)["status"]["containsSyntheticMedia"] is True


def test_flags_stored_at_scheduling_reach_the_upload() -> None:
    """Round trip: the flags `build_post_metadata` stores for a YouTube post (CLP-96/97),
    converted as the scheduler does, are the ones the publisher reads."""
    source = {"source": {"path": "a.mp4", "in_s": 10, "out_s": 45}}
    ai_edl = parse_edl({**source, "hook": {"text": "Narrated", "ai_generated": True}})
    variants = {"youtube": Variant(title="Title", caption="Caption", hashtags=["#a", "#b", "#c"])}

    def stored(*, edl: Any = None, paid: bool = False) -> PostMetadata:
        built = build_post_metadata(variants, "youtube", edl=edl, paid_partnership=paid)
        return PostMetadata(**asdict(built))

    status = video_resource(make_post(), stored(edl=ai_edl), now=T0)["status"]
    assert status["containsSyntheticMedia"] is True
    assert (
        video_resource(make_post(), stored(), now=T0)["status"]["containsSyntheticMedia"] is False
    )
    with pytest.raises(PublishRejected, match="paid partnership"):
        video_resource(make_post(), stored(paid=True), now=T0)


def test_a_paid_partnership_post_is_refused_before_any_upload(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    # The publisher does not set YouTube's paid-promotion disclosure, so a campaign post
    # that needs it is never published without it.
    meta = PostMetadata(title="t", caption="c", flags={"paid_partnership": True})
    with pytest.raises(PublishRejected, match="paid partnership"):
        publisher(clock).publish(make_post(), video, meta)
    assert not google.calls


def test_title_is_capped_at_100_characters_without_angle_brackets() -> None:
    meta = PostMetadata(title="<b>Wow</b> " + "x" * 200, caption="")
    title = video_resource(make_post(), meta, now=T0)["snippet"]["title"]
    assert len(title) <= 100
    assert "<" not in title and ">" not in title
    assert title.startswith("bWow/b x")
    assert title.endswith("…")


def test_blank_title_falls_back_to_the_caption() -> None:
    meta = PostMetadata(title="  ", caption="First line of caption\nsecond line")
    assert video_resource(make_post(), meta, now=T0)["snippet"]["title"] == "First line of caption"


def test_no_title_and_no_caption_is_refused() -> None:
    with pytest.raises(ValueError, match="title"):
        video_resource(make_post(), PostMetadata(title="", caption=""), now=T0)


def test_description_keeps_at_most_five_hashtags_and_fits_5000_bytes() -> None:
    tags = ["funny", "#fail", "#a", "#b", "#c", "#d", "#bad tag!"]
    meta = PostMetadata(title="t", caption="é" * 4000 + " <script>", hashtags=tags)
    description = video_resource(make_post(), meta, now=T0)["snippet"]["description"]
    assert len(description.encode("utf-8")) <= 5000
    assert description.endswith("\n\n#funny #fail #a #b #c")
    assert "<" not in description and ">" not in description


def test_description_does_not_repeat_hashtags_already_in_the_caption() -> None:
    # Metadata stored at scheduling (CLP-97) already ends the caption with its hashtags.
    meta = PostMetadata(title="t", caption="Wow\n\n#funny #Fail", hashtags=["#funny", "#fail"])
    description = video_resource(make_post(), meta, now=T0)["snippet"]["description"]
    assert description == "Wow\n\n#funny #Fail"


def test_upload_is_sent_in_chunks_and_resumed_after_a_server_error(
    clock: Clock, tmp_path: Path, google: respx.MockRouter
) -> None:
    video = tmp_path / "big.mp4"
    data = bytes(range(256)) * (CHUNK * 2 // 256) + b"tail"
    video.write_bytes(data)
    total = len(data)
    ok_token(google)
    ok_session(google)
    seen: list[str] = []

    def server(request: httpx.Request) -> httpx.Response:
        content_range = request.headers["Content-Range"]
        seen.append(content_range)
        if content_range == f"bytes 0-{CHUNK - 1}/{total}":
            return httpx.Response(308, headers={"Range": f"bytes=0-{CHUNK - 1}"})
        if content_range == f"bytes {CHUNK}-{2 * CHUNK - 1}/{total}" and len(seen) == 2:
            return httpx.Response(503)
        if content_range == f"bytes */{total}":
            return httpx.Response(308, headers={"Range": f"bytes=0-{CHUNK - 1}"})
        if content_range == f"bytes {CHUNK}-{2 * CHUNK - 1}/{total}":
            return httpx.Response(308, headers={"Range": f"bytes=0-{2 * CHUNK - 1}"})
        assert content_range == f"bytes {2 * CHUNK}-{total - 1}/{total}"
        assert request.content == b"tail"
        return httpx.Response(201, json=FIXTURES["video_inserted"])

    google.put(SESSION).mock(side_effect=server)
    sleeps: list[float] = []

    result = publisher(clock, sleeps=sleeps).publish(make_post(), video, META)

    assert result.external_id == "Ks-_Mh1QhMc"
    assert seen == [
        f"bytes 0-{CHUNK - 1}/{total}",
        f"bytes {CHUNK}-{2 * CHUNK - 1}/{total}",
        f"bytes */{total}",
        f"bytes {CHUNK}-{2 * CHUNK - 1}/{total}",
        f"bytes {2 * CHUNK}-{total - 1}/{total}",
    ]
    assert len(sleeps) == 1


def test_a_dropped_connection_mid_upload_is_resumed(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    total = video.stat().st_size
    responses = iter(
        [
            httpx.ConnectError("connection reset"),
            httpx.Response(308),  # status query: nothing received yet
            httpx.Response(201, json=FIXTURES["video_inserted"]),
        ]
    )

    def server(request: httpx.Request) -> httpx.Response:
        nxt = next(responses)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    route = google.put(SESSION).mock(side_effect=server)

    result = publisher(clock).publish(make_post(), video, META)

    assert result.external_id == "Ks-_Mh1QhMc"
    ranges = [c.request.headers["Content-Range"] for c in route.calls]
    assert ranges == [
        f"bytes 0-{total - 1}/{total}",
        f"bytes */{total}",
        f"bytes 0-{total - 1}/{total}",
    ]


def test_server_errors_that_never_clear_fail_the_attempt(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    google.put(SESSION).mock(return_value=httpx.Response(503))

    with pytest.raises(RuntimeError, match="503"):
        publisher(clock).publish(make_post(), video, META)


def test_an_expired_upload_session_fails_the_attempt(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    google.put(SESSION).mock(return_value=httpx.Response(404))

    with pytest.raises(RuntimeError, match="session expired"):
        publisher(clock).publish(make_post(), video, META)


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/upload?upload_id=1",
        "http://www.googleapis.com/upload/youtube/v3/videos?upload_id=1",
        "https://www.googleapis.com.evil.example/upload",
        "https://user@www.googleapis.com/upload/youtube/v3/videos",
        None,
    ],
)
def test_the_session_uri_must_be_a_google_upload_url(
    clock: Clock, video: Path, google: respx.MockRouter, location: str | None
) -> None:
    """The bearer token goes to the session URI: never to a host other than Google's."""
    ok_token(google)
    headers = {"Location": location} if location else {}
    google.post(UPLOAD_URL).mock(return_value=httpx.Response(200, headers=headers))

    with pytest.raises(RuntimeError, match="session URI"):
        publisher(clock).publish(make_post(), video, META)


def test_an_unexpected_video_id_is_refused(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    bad = {**FIXTURES["video_inserted"], "id": "../../x?y"}
    google.put(SESSION).mock(return_value=httpx.Response(201, json=bad))

    with pytest.raises(RuntimeError, match="video id"):
        publisher(clock).publish(make_post(), video, META)


def test_a_rejected_request_fails_the_attempt_with_the_reason(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    google.post(UPLOAD_URL).mock(
        return_value=httpx.Response(400, json=FIXTURES["error_invalid_title"])
    )

    with pytest.raises(RuntimeError, match="invalidTitle"):
        publisher(clock).publish(make_post(), video, META)


def test_rate_limit_is_an_ordinary_failed_attempt(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    google.post(UPLOAD_URL).mock(
        return_value=httpx.Response(403, json=FIXTURES["error_rate_limit_exceeded"])
    )

    with pytest.raises(RuntimeError, match="rateLimitExceeded"):
        publisher(clock).publish(make_post(), video, META)


def test_an_upload_past_its_deadline_gives_up(
    clock: Clock, tmp_path: Path, google: respx.MockRouter
) -> None:
    """`publish` must finish well within the stage's 30-minute stale-upload window."""
    video = tmp_path / "big.mp4"
    video.write_bytes(b"x" * (CHUNK * 3))
    ok_token(google)
    ok_session(google)

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += timedelta(minutes=15)
        end = int(request.headers["Content-Range"].split("-")[1].split("/")[0])
        return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})

    google.put(SESSION).mock(side_effect=slow)

    with pytest.raises(TimeoutError):
        publisher(clock).publish(make_post(), video, META)


# --- quota and upload limits defer -------------------------------------------------------


@pytest.mark.parametrize("fixture", ["error_quota_exceeded", "error_upload_limit_exceeded"])
def test_quota_and_upload_limit_errors_defer_to_the_next_quota_day(
    clock: Clock, video: Path, google: respx.MockRouter, fixture: str
) -> None:
    ok_token(google)
    code = FIXTURES[fixture]["error"]["code"]
    google.post(UPLOAD_URL).mock(return_value=httpx.Response(code, json=FIXTURES[fixture]))

    with pytest.raises(PublishDeferred) as caught:
        publisher(clock).publish(make_post(), video, META)

    reason = FIXTURES[fixture]["error"]["errors"][0]["reason"]
    assert reason in caught.value.reason
    assert caught.value.until == next_quota_reset(T0)
    assert caught.value.alert is None


def test_quota_errors_on_the_final_chunk_defer_too(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    google.put(SESSION).mock(
        return_value=httpx.Response(403, json=FIXTURES["error_quota_exceeded"])
    )

    with pytest.raises(PublishDeferred):
        publisher(clock).publish(make_post(), video, META)


def test_quota_day_resets_at_midnight_pacific_time() -> None:
    # 01:00 UTC on 15 Jan is 17:00 PST on 14 Jan: the next reset is 08:00 UTC on 15 Jan.
    assert next_quota_reset(T0) == datetime(2027, 1, 15, 8, 5, tzinfo=UTC)
    # Summer time: midnight PDT is 07:00 UTC.
    assert next_quota_reset(datetime(2027, 7, 1, 7, 30, tzinfo=UTC)) == datetime(
        2027, 7, 2, 7, 5, tzinfo=UTC
    )


# --- OAuth --------------------------------------------------------------------------------


def test_access_token_is_reused_until_it_expires(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    token = ok_token(google)
    ok_session(google)
    ok_upload(google)
    yt = publisher(clock)

    yt.publish(make_post(), video, META)
    clock.now += timedelta(minutes=30)
    yt.publish(make_post(), video, META)
    assert token.call_count == 1

    clock.now += timedelta(minutes=31)  # past expires_in (less the safety margin)
    yt.publish(make_post(), video, META)
    assert token.call_count == 2


def test_a_401_refreshes_the_token_once_and_retries(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    token = ok_token(google)
    session = google.post(UPLOAD_URL).mock(
        side_effect=[
            httpx.Response(401, json=FIXTURES["error_unauthorized"]),
            httpx.Response(200, headers={"Location": SESSION}),
        ]
    )
    ok_upload(google)

    publisher(clock).publish(make_post(), video, META)

    assert token.call_count == 2
    assert session.call_count == 2


def test_a_second_401_fails_the_attempt(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    google.post(UPLOAD_URL).mock(
        return_value=httpx.Response(401, json=FIXTURES["error_unauthorized"])
    )

    with pytest.raises(RuntimeError, match="401"):
        publisher(clock).publish(make_post(), video, META)


@pytest.mark.parametrize("fixture", ["token_invalid_grant", "token_invalid_client"])
def test_a_rejected_refresh_token_pauses_the_account_and_alerts_once(
    clock: Clock, video: Path, google: respx.MockRouter, fixture: str
) -> None:
    token = google.post(TOKEN_URL).mock(return_value=httpx.Response(400, json=FIXTURES[fixture]))
    session = ok_session(google)
    yt = publisher(clock)

    with pytest.raises(PublishDeferred) as first:
        yt.publish(make_post(), video, META)
    assert first.value.alert is not None
    assert "yt_main" in first.value.alert
    assert FIXTURES[fixture]["error"] in first.value.alert
    assert first.value.until > T0

    # Paused: later posts are deferred without asking Google again and without alerting.
    with pytest.raises(PublishDeferred) as second:
        yt.publish(make_post(), video, META)
    assert second.value.alert is None
    assert token.call_count == 1
    assert session.call_count == 0


def test_a_new_refresh_token_lifts_the_pause(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    tokens = Tokens()
    token = google.post(TOKEN_URL).mock(
        side_effect=[
            httpx.Response(400, json=FIXTURES["token_invalid_grant"]),
            httpx.Response(200, json=FIXTURES["token"]),
        ]
    )
    ok_session(google)
    ok_upload(google)
    yt = publisher(clock, tokens=tokens)
    with pytest.raises(PublishDeferred):
        yt.publish(make_post(), video, META)

    tokens.tokens["yt_main"] = "1//re-authorised-refresh-token"
    result = yt.publish(make_post(), video, META)

    assert result.external_id == "Ks-_Mh1QhMc"
    assert token.call_count == 2


def test_a_paused_account_does_not_pause_the_others(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    tokens = Tokens(yt_other="1//other-refresh-token")

    def grant(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        if form["refresh_token"] == REFRESH:
            return httpx.Response(400, json=FIXTURES["token_invalid_grant"])
        return httpx.Response(200, json=FIXTURES["token"])

    google.post(TOKEN_URL).mock(side_effect=grant)
    ok_session(google)
    ok_upload(google)
    yt = publisher(clock, accounts=("yt_main", "yt_other"), tokens=tokens)

    with pytest.raises(PublishDeferred):
        yt.publish(make_post(), video, META)
    assert yt.publish(make_post(account="yt_other"), video, META).external_id


def test_missing_refresh_token_pauses_with_an_alert(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    with pytest.raises(PublishDeferred) as caught:
        publisher(clock, tokens=Tokens(yt_main=None)).publish(make_post(), video, META)
    assert caught.value.alert is not None
    assert "CLIPPER_REFRESH_TOKEN_YT_MAIN" in caught.value.alert


@pytest.mark.parametrize(
    "client",
    [
        OAuthClient(client_id="", client_secret=None),
        OAuthClient(client_id="123.apps.googleusercontent.com", client_secret=SecretStr("")),
    ],
)
def test_missing_oauth_client_pauses_with_an_alert(
    clock: Clock, video: Path, google: respx.MockRouter, client: OAuthClient
) -> None:
    yt = publisher(clock, client=client)
    with pytest.raises(PublishDeferred) as caught:
        yt.publish(make_post(), video, META)
    assert caught.value.alert is not None
    assert "YOUTUBE_OAUTH_CLIENT_ID" in caught.value.alert


def test_a_token_endpoint_outage_is_an_ordinary_failed_attempt(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    google.post(TOKEN_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(RuntimeError, match="503"):
        publisher(clock).publish(make_post(), video, META)


def test_secrets_never_reach_logs_errors_or_repr(
    clock: Clock, video: Path, google: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    google.post(TOKEN_URL).mock(
        side_effect=[
            httpx.Response(200, json=FIXTURES["token"]),
            httpx.Response(400, json=FIXTURES["token_invalid_grant"]),
        ]
    )
    google.post(UPLOAD_URL).mock(
        return_value=httpx.Response(401, json=FIXTURES["error_unauthorized"])
    )
    yt = publisher(clock)
    messages: list[str] = [repr(yt)]
    with pytest.raises(PublishDeferred) as caught:
        yt.publish(make_post(), video, META)
    messages += [str(caught.value), caught.value.reason, caught.value.alert or ""]
    messages += [r.getMessage() for r in caplog.records]
    text = "\n".join(messages)
    for secret in (REFRESH, CLIENT_SECRET, ACCESS):
        assert secret not in text


# --- lookup ---------------------------------------------------------------------------------


def mock_lookup(router: respx.MockRouter) -> tuple[respx.Route, respx.Route, respx.Route]:
    channels = router.get(f"{API_URL}/channels").mock(
        return_value=httpx.Response(200, json=FIXTURES["channels_mine"])
    )
    items = router.get(f"{API_URL}/playlistItems").mock(
        return_value=httpx.Response(200, json=FIXTURES["playlist_items"])
    )
    videos = router.get(f"{API_URL}/videos").mock(
        return_value=httpx.Response(200, json=FIXTURES["videos_list"])
    )
    return channels, items, videos


def test_lookup_finds_an_earlier_upload_by_its_idempotency_tag(
    clock: Clock, google: respx.MockRouter
) -> None:
    ok_token(google)
    channels, items, videos = mock_lookup(google)

    found = publisher(clock).lookup(KEY)

    assert found is not None
    assert found.external_id == "Ks-_Mh1QhMc"
    assert found.url == "https://www.youtube.com/shorts/Ks-_Mh1QhMc"
    assert channels.calls.last.request.url.params["mine"] == "true"
    assert items.calls.last.request.url.params["playlistId"] == "UUrecordedChannel000000"
    assert videos.calls.last.request.url.params["id"] == "Ks-_Mh1QhMc,Older000001"
    assert videos.calls.last.request.headers["Authorization"] == f"Bearer {ACCESS}"


def test_lookup_returns_none_when_no_upload_has_the_tag(
    clock: Clock, google: respx.MockRouter
) -> None:
    ok_token(google)
    mock_lookup(google)
    assert publisher(clock).lookup("f" * 32) is None


def test_lookup_on_a_paused_account_never_says_not_found(
    clock: Clock, google: respx.MockRouter
) -> None:
    """The upload may exist on the paused channel: the stage must not treat the post as
    never uploaded, so lookup defers instead of returning None."""
    google.post(TOKEN_URL).mock(
        return_value=httpx.Response(400, json=FIXTURES["token_invalid_grant"])
    )
    channels, _, _ = mock_lookup(google)
    yt = publisher(clock)
    with pytest.raises(PublishDeferred) as first:
        yt.lookup(KEY)
    assert channels.call_count == 0
    # The pause alerts once, even when only retries (which look up first) hit it.
    assert first.value.alert is not None and "yt_main" in first.value.alert
    with pytest.raises(PublishDeferred) as second:
        yt.lookup(KEY)
    assert second.value.alert is None


def test_a_server_that_has_every_byte_but_never_finishes_is_bounded(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    size = video.stat().st_size
    route = google.put(SESSION).mock(
        return_value=httpx.Response(308, headers={"Range": f"bytes=0-{size - 1}"})
    )
    sleeps: list[float] = []
    with pytest.raises(RuntimeError, match="no final response"):
        publisher(clock, sleeps=sleeps).publish(make_post(), video, META)
    assert route.call_count <= 7
    assert len(sleeps) == 5


def test_lookup_finds_the_upload_on_a_healthy_account_even_if_another_is_paused(
    clock: Clock, google: respx.MockRouter
) -> None:
    def grant(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        if form["refresh_token"] == REFRESH:
            return httpx.Response(400, json=FIXTURES["token_invalid_grant"])
        return httpx.Response(200, json=FIXTURES["token"])

    google.post(TOKEN_URL).mock(side_effect=grant)
    mock_lookup(google)
    yt = publisher(
        clock, accounts=("yt_main", "yt_other"), tokens=Tokens(yt_other="1//other-token")
    )
    found = yt.lookup(KEY)
    assert found is not None and found.external_id == "Ks-_Mh1QhMc"


def test_lookup_retries_a_server_error(clock: Clock, google: respx.MockRouter) -> None:
    ok_token(google)
    channels, _, _ = mock_lookup(google)
    channels.side_effect = [
        httpx.Response(503),
        httpx.Response(200, json=FIXTURES["channels_mine"]),
    ]
    sleeps: list[float] = []
    found = publisher(clock, sleeps=sleeps).lookup(KEY)
    assert found is not None
    assert len(sleeps) == 1


def test_lookup_out_of_quota_defers(clock: Clock, google: respx.MockRouter) -> None:
    ok_token(google)
    google.get(f"{API_URL}/channels").mock(
        return_value=httpx.Response(403, json=FIXTURES["error_quota_exceeded"])
    )
    with pytest.raises(PublishDeferred) as caught:
        publisher(clock).lookup(KEY)
    assert caught.value.until == next_quota_reset(T0)


# --- review fixes -------------------------------------------------------------------------


def test_a_post_for_a_disabled_or_unknown_account_is_deferred_not_failed(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    yt = publisher(clock)
    with pytest.raises(PublishDeferred) as first:
        yt.publish(make_post(account="yt_off"), video, META)
    assert first.value.alert is not None and "yt_off" in first.value.alert
    with pytest.raises(PublishDeferred) as second:
        yt.publish(make_post(account="yt_off"), video, META)
    assert second.value.alert is None


def test_a_308_without_progress_counts_as_a_failure(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    route = google.put(SESSION).mock(return_value=httpx.Response(308))
    with pytest.raises(RuntimeError, match="no progress"):
        publisher(clock).publish(make_post(), video, META)
    assert route.call_count <= 2 * 6


def test_a_308_claiming_more_bytes_than_the_file_is_refused(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    google.put(SESSION).mock(return_value=httpx.Response(308, headers={"Range": "bytes=0-99999"}))
    with pytest.raises(RuntimeError, match="Range"):
        publisher(clock).publish(make_post(), video, META)


def test_all_bytes_received_without_a_final_response_asks_for_the_status(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    size = video.stat().st_size
    route = google.put(SESSION).mock(
        side_effect=[
            httpx.Response(308, headers={"Range": f"bytes=0-{size - 1}"}),
            httpx.Response(201, json=FIXTURES["video_inserted"]),
        ]
    )
    assert publisher(clock).publish(make_post(), video, META).external_id == "Ks-_Mh1QhMc"
    assert route.calls.last.request.headers["Content-Range"] == f"bytes */{size}"


def test_a_non_object_upload_response_is_refused(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_session(google)
    google.put(SESSION).mock(return_value=httpx.Response(201, json=["not", "a", "video"]))
    with pytest.raises(RuntimeError, match="unexpected"):
        publisher(clock).publish(make_post(), video, META)


@pytest.mark.parametrize("expires_in", [0, -5, 10**30])
def test_token_lifetime_from_google_is_bounded(
    clock: Clock, video: Path, google: respx.MockRouter, expires_in: int
) -> None:
    token = ok_token(google, body={**FIXTURES["token"], "expires_in": expires_in})
    ok_session(google)
    ok_upload(google)
    yt = publisher(clock)
    yt.publish(make_post(), video, META)
    clock.now += timedelta(minutes=1)
    yt.publish(make_post(), video, META)
    assert token.call_count == 1
    clock.now += timedelta(days=2)
    yt.publish(make_post(), video, META)
    assert token.call_count == 2


def test_credentials_are_not_reread_for_every_chunk(
    clock: Clock, tmp_path: Path, google: respx.MockRouter
) -> None:
    video = tmp_path / "big.mp4"
    video.write_bytes(b"x" * (CHUNK * 3))
    reads: list[str] = []

    def source(account_id: str) -> SecretStr | None:
        reads.append(account_id)
        return SecretStr(REFRESH)

    ok_token(google)
    ok_session(google)

    def server(request: httpx.Request) -> httpx.Response:
        end = int(request.headers["Content-Range"].split("-")[1].split("/")[0])
        if end + 1 == CHUNK * 3:
            return httpx.Response(201, json=FIXTURES["video_inserted"])
        return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})

    google.put(SESSION).mock(side_effect=server)
    yt = YouTubePublisher(
        account_ids=("yt_main",),
        client=OAuthClient(client_id="c.apps.googleusercontent.com", client_secret=SecretStr("s")),
        refresh_token=source,
        http=httpx.Client(),
        clock=clock,
        sleep=lambda _: None,
        chunk_size=CHUNK,
    )
    yt.publish(make_post(), video, META)
    assert len(reads) == 1


def test_close_closes_the_publishers_own_http_client() -> None:
    yt = YouTubePublisher(account_ids=("yt_main",), client=OAuthClient("c", SecretStr("s")))
    yt.close()
    assert yt.http.is_closed


def test_lookup_errors_propagate(clock: Clock, google: respx.MockRouter) -> None:
    """The posting stage then hands the post to a human instead of re-uploading it."""
    ok_token(google)
    google.get(f"{API_URL}/channels").mock(return_value=httpx.Response(500))
    with pytest.raises(RuntimeError, match="500"):
        publisher(clock).lookup(KEY)


# --- registration ---------------------------------------------------------------------------


def _accounts(*specs: tuple[str, str, bool]) -> AccountsConfig:
    return AccountsConfig.model_construct(
        accounts=[
            Account.model_construct(id=account_id, platform=platform, enabled=enabled)
            for account_id, platform, enabled in specs
        ]
    )


def test_youtube_publisher_is_registered_for_enabled_youtube_accounts() -> None:
    accounts = _accounts(
        ("yt_main", "youtube", True),
        ("yt_off", "youtube", False),
        ("tt_main", "tiktok", True),
    )
    secrets = Secrets(
        youtube_oauth_client_id=SecretStr("123-recorded.apps.googleusercontent.com"),
        youtube_oauth_client_secret=SecretStr(CLIENT_SECRET),
    )

    publishers = build_publishers(accounts, secrets)

    assert set(publishers) == {"youtube"}
    yt = publishers["youtube"]
    assert isinstance(yt, YouTubePublisher) and isinstance(yt, Publisher)
    assert yt.account_ids == ("yt_main",)
    assert CLIENT_SECRET not in repr(yt)


def test_no_youtube_accounts_means_no_youtube_publisher() -> None:
    assert build_publishers(_accounts(("tt_main", "tiktok", True)), Secrets()) == {}


def _commentary(account_id: str, *, enabled: bool = True) -> Account:
    return Account.model_construct(
        id=account_id,
        platform="youtube",
        content="commentary",
        enabled=enabled,
        channel_id="UCcMYw3Ae2crqXE2yzFBSUig",
    )


def test_enabled_commentary_accounts_are_registered_on_the_youtube_publisher() -> None:
    """CLP-149: an approved commentary Short is uploaded to its own channel, so its
    account is one the YouTube publisher posts to, marked as commentary, with its
    channel_id for the ownership check."""
    accounts = _accounts(("yt_main", "youtube", True))
    accounts.accounts.append(_commentary("random_gaming_yt"))
    accounts.accounts.append(_commentary("off_gaming_yt", enabled=False))

    yt = build_publishers(accounts, Secrets())["youtube"]

    assert isinstance(yt, YouTubePublisher)
    assert yt.account_ids == ("yt_main", "random_gaming_yt")
    assert yt.commentary_ids == frozenset({"random_gaming_yt"})
    assert yt.channel_ids == {"random_gaming_yt": "UCcMYw3Ae2crqXE2yzFBSUig"}


def test_only_commentary_youtube_accounts_still_get_a_youtube_publisher() -> None:
    accounts = _accounts(("yt_off", "youtube", False))
    accounts.accounts.append(_commentary("random_gaming_yt"))

    yt = build_publishers(accounts, Secrets())["youtube"]

    assert isinstance(yt, YouTubePublisher)
    assert yt.account_ids == ("random_gaming_yt",)


def test_a_clips_account_channel_id_is_checked_too() -> None:
    accounts = AccountsConfig.model_construct(
        accounts=[
            Account.model_construct(
                id="yt_main", platform="youtube", enabled=True, channel_id=RG_CHANNEL
            )
        ]
    )

    yt = build_publishers(accounts, Secrets())["youtube"]

    assert isinstance(yt, YouTubePublisher)
    assert yt.channel_ids == {"yt_main": RG_CHANNEL}
    assert yt.commentary_ids == frozenset()


def test_refresh_tokens_are_read_from_the_account_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLIPPER_REFRESH_TOKEN_YT_MAIN", REFRESH)
    yt = build_publishers(_accounts(("yt_main", "youtube", True)), Secrets())["youtube"]
    assert isinstance(yt, YouTubePublisher)
    token = yt.refresh_token("yt_main")
    assert token is not None and token.get_secret_value() == REFRESH


ACCOUNTS_YAML = """\
accounts:
  - id: yt_main
    platform: youtube
    handle: "@MrBeastClipsDaily"
    market: US
    timezone: America/New_York
    creators: [MrBeast]
    licence: "LIC-TEST-001"
"""


def _run_worker(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, accounts: str
) -> dict[str, Any]:
    from typer.testing import CliRunner

    from clipper import cli

    seen: dict[str, Any] = {}
    real = cli.PostingStage

    def capture(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(cli, "PostingStage", capture)
    (config_file.parent / "accounts.yaml").write_text(accounts)
    opts = ["--db", str(tmp_path / "s.db"), "--config", str(config_file)]
    result = CliRunner().invoke(
        cli.app, [*opts, "run-worker", "--once", "--media-dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    return seen


def test_run_worker_registers_the_youtube_publisher(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _run_worker(tmp_path, config_file, monkeypatch, ACCOUNTS_YAML)
    assert set(seen["publishers"]) == {"youtube"}
    assert seen["guard"] is not None  # publishing always runs the campaign pre-flight


def test_run_worker_stops_when_accounts_yaml_is_invalid(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The worker's campaign pre-flight (CLP-97) checks the accounts config at start, so an
    # invalid accounts.yaml stops the worker before any publisher is built.
    from typer.testing import CliRunner

    from clipper import cli

    built: list[Any] = []
    monkeypatch.setattr(cli, "PostingStage", lambda **kwargs: built.append(kwargs))
    (config_file.parent / "accounts.yaml").write_text("accounts: [{id: Bad}]\n")
    opts = ["--db", str(tmp_path / "s.db"), "--config", str(config_file)]
    result = CliRunner().invoke(
        cli.app, [*opts, "run-worker", "--once", "--media-dir", str(tmp_path)]
    )
    assert result.exit_code == 1
    assert "invalid accounts config" in result.output
    assert built == []


def test_publishers_are_off_when_accounts_yaml_is_invalid(
    config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from clipper import cli
    from clipper.config import load_config

    (config_file.parent / "accounts.yaml").write_text("accounts: [{id: Bad}]\n")
    with caplog.at_level(logging.ERROR):
        assert cli._publishers(config_file, load_config(config_file)) == {}
    assert "posting is off" in caplog.text


# --- CLP-149: commentary accounts -----------------------------------------------------------

RG = "rg_yt"
RG_CHANNEL = "UCrecordedChannel000000"
"""The channel `channels_mine` in the fixture answers with."""


def commentary_publisher(clock: Clock, **extra: Any) -> YouTubePublisher:
    extra.setdefault("channel_ids", {RG: RG_CHANNEL})
    extra.setdefault("tokens", Tokens(rg_yt="1//rg-refresh-token-value"))
    return publisher(clock, accounts=("yt_main", RG), commentary_ids=(RG,), **extra)


def test_a_commentary_upload_carries_the_studio_details() -> None:
    body = video_resource(make_post(account=RG), META, now=T0, commentary=True)

    assert body["snippet"]["categoryId"] == "20"  # Gaming
    assert body["snippet"]["defaultLanguage"] == "en"
    assert body["snippet"]["defaultAudioLanguage"] == "en"
    assert body["status"] == {
        "privacyStatus": "private",
        "publishAt": "2027-01-15T03:00:00Z",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": False,
        "license": "youtube",
        "embeddable": True,
        "publicStatsViewable": True,
    }


def test_a_clip_account_upload_body_is_unchanged_by_commentary() -> None:
    assert video_resource(make_post(), META, now=T0) == {
        "snippet": {
            "title": "Chair falls",
            "description": "He did not see it coming\n\n#funny #fail #mrbeast",
            "tags": [idempotency_tag(KEY)],
            "categoryId": CATEGORY_ENTERTAINMENT,
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": "2027-01-15T03:00:00Z",
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": False,
        },
    }


@pytest.mark.parametrize(
    ("meta", "problem"),
    [
        (PostMetadata(title="x" * 101, caption="c"), "title is 101 characters"),
        (PostMetadata(title="A <b> title", caption="c"), "title contains < or >"),
        (PostMetadata(title="t", caption="Grab it -> now"), "description contains < or >"),
        # Under 5000 characters but over 5000 bytes: YouTube counts bytes.
        (PostMetadata(title="t", caption="é" * 2600), "description is 5200 bytes"),
    ],
    ids=["long-title", "angle-title", "angle-description", "description-bytes"],
)
def test_a_commentary_post_over_a_youtube_limit_is_rejected_not_cut(
    meta: PostMetadata, problem: str
) -> None:
    with pytest.raises(PublishRejected, match=problem):
        video_resource(make_post(account=RG), meta, now=T0, commentary=True)


def test_a_commentary_title_of_exactly_100_characters_goes_up_whole() -> None:
    meta = PostMetadata(title="x" * 100, caption="é" * 2500)

    snippet = video_resource(make_post(account=RG), meta, now=T0, commentary=True)["snippet"]

    assert snippet["title"] == "x" * 100
    assert snippet["description"] == "é" * 2500


def test_youtube_limits_count_tags_as_youtube_does() -> None:
    """Tags at most 500 characters in all: commas between tags count, and a tag with a
    space counts its quotes too."""
    fits = ["a" * 249, "b" * 250]  # 249 + 1 comma + 250
    over = ["a b" * 83, "c" * 249]  # 249 + 2 quotes + 1 comma + 249

    assert youtube_limit_problems("t", "d", fits) == []
    assert youtube_limit_problems("t", "d", over) == ["tags are 501 characters, at most 500"]


def test_a_commentary_post_over_a_limit_uploads_nothing(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    meta = PostMetadata(title="x" * 150, caption="c")

    with pytest.raises(PublishRejected, match="title is 150 characters, at most 100"):
        commentary_publisher(clock).publish(make_post(account=RG), video, meta)

    assert not google.calls


def test_a_clip_account_title_is_still_cut_as_before(clock: Clock) -> None:
    """Clip accounts keep the pre-CLP-149 behaviour (see the CLP-149a report)."""
    meta = PostMetadata(title="y" * 150, caption="c")

    title = video_resource(make_post(), meta, now=T0)["snippet"]["title"]

    assert len(title) == 100 and title.endswith("…")


def ok_channels(router: respx.MockRouter, body: dict[str, Any] | None = None) -> respx.Route:
    return router.get(f"{API_URL}/channels").mock(
        return_value=httpx.Response(200, json=body or FIXTURES["channels_mine"])
    )


def test_an_upload_first_checks_the_token_belongs_to_the_accounts_channel(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    channels = ok_channels(google)
    session = ok_session(google)
    ok_upload(google)

    result = commentary_publisher(clock).publish(make_post(account=RG), video, META)

    assert result.external_id == "Ks-_Mh1QhMc"
    asked = channels.calls.last.request
    assert asked.url.params["mine"] == "true"
    assert asked.headers["Authorization"] == f"Bearer {ACCESS}"
    assert channels.call_count == 1
    assert session.call_count == 1


def test_a_token_for_another_channel_pauses_the_account_and_uploads_nothing(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    channels = ok_channels(google, {"items": [{"id": "UCX6OQ3DkcsbYNE6H8uQQuVA"}]})
    session = ok_session(google)
    yt = commentary_publisher(clock, channel_ids={RG: "UCcMYw3Ae2crqXE2yzFBSUig"})

    with pytest.raises(PublishDeferred) as first:
        yt.publish(make_post(account=RG), video, META)

    assert first.value.until == T0 + timedelta(hours=1)
    assert first.value.alert is not None
    assert "rg_yt is paused" in first.value.alert
    assert "UCX6OQ3DkcsbYNE6H8uQQuVA" in first.value.alert
    assert "UCcMYw3Ae2crqXE2yzFBSUig" in first.value.alert
    assert "rg_yt paused" in first.value.reason
    assert session.call_count == 0
    # Paused like a rejected token: no second alert, nothing asked of Google again.
    with pytest.raises(PublishDeferred) as second:
        yt.publish(make_post(account=RG), video, META)
    assert second.value.alert is None
    assert channels.call_count == 1
    assert session.call_count == 0


def test_a_token_with_no_channel_is_a_mismatch(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_channels(google, {"kind": "youtube#channelListResponse", "items": []})
    session = ok_session(google)

    with pytest.raises(PublishDeferred) as deferred:
        commentary_publisher(clock).publish(make_post(account=RG), video, META)

    assert deferred.value.alert is not None and "no YouTube channel" in deferred.value.alert
    assert session.call_count == 0


def test_a_new_refresh_token_lifts_a_channel_mismatch_pause(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    tokens = Tokens(rg_yt="1//wrong-channel-token")
    ok_token(google)
    google.get(f"{API_URL}/channels").mock(
        side_effect=[
            httpx.Response(200, json={"items": [{"id": "UCsomeOtherChannel00000"}]}),
            httpx.Response(200, json=FIXTURES["channels_mine"]),
        ]
    )
    ok_session(google)
    ok_upload(google)
    yt = commentary_publisher(clock, tokens=tokens)
    with pytest.raises(PublishDeferred):
        yt.publish(make_post(account=RG), video, META)

    tokens.tokens[RG] = "1//right-channel-token"

    assert yt.publish(make_post(account=RG), video, META).external_id == "Ks-_Mh1QhMc"


def test_the_channel_is_checked_once_per_access_token(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    token = ok_token(google)
    channels = ok_channels(google)
    ok_session(google)
    ok_upload(google)
    yt = commentary_publisher(clock)

    yt.publish(make_post(account=RG), video, META)
    yt.publish(make_post(account=RG), video, META)
    assert (token.call_count, channels.call_count) == (1, 1)

    clock.now += timedelta(hours=1)  # the access token has expired
    yt.publish(make_post(account=RG, at=clock.now + timedelta(hours=2)), video, META)
    assert (token.call_count, channels.call_count) == (2, 2)


def test_lookup_reuses_the_channel_list_of_the_ownership_check(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    channels, _, _ = mock_lookup(google)
    ok_session(google)
    ok_upload(google)
    yt = publisher(
        clock,
        accounts=(RG,),
        tokens=Tokens(rg_yt="1//rg-refresh-token-value"),
        commentary_ids=(RG,),
        channel_ids={RG: RG_CHANNEL},
    )
    yt.publish(make_post(account=RG), video, META)

    found = yt.lookup(KEY)

    assert found is not None
    assert channels.call_count == 1


def test_a_channel_check_that_fails_uploads_nothing(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    google.get(f"{API_URL}/channels").mock(
        return_value=httpx.Response(403, json=FIXTURES["error_unauthorized"])
    )
    session = ok_session(google)

    with pytest.raises(Exception, match="channels.list failed"):
        commentary_publisher(clock).publish(make_post(account=RG), video, META)

    assert session.call_count == 0


def test_a_channel_check_out_of_quota_defers(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    google.get(f"{API_URL}/channels").mock(
        return_value=httpx.Response(403, json=FIXTURES["error_quota_exceeded"])
    )
    session = ok_session(google)

    with pytest.raises(PublishDeferred, match="quotaExceeded"):
        commentary_publisher(clock).publish(make_post(account=RG), video, META)

    assert session.call_count == 0


def test_an_account_without_a_channel_id_is_not_checked(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    channels = ok_channels(google)
    ok_session(google)
    ok_upload(google)

    publisher(clock).publish(make_post(), video, META)

    assert channels.call_count == 0


# --- CLP-149: the custom thumbnail ----------------------------------------------------------

VIDEO_ID = "Ks-_Mh1QhMc"
STUDIO_LINK = f"https://studio.youtube.com/video/{VIDEO_ID}/edit"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 500


@pytest.fixture
def thumb(tmp_path: Path) -> Path:
    path = tmp_path / "clip.jpg"
    path.write_bytes(JPEG)
    return path


def test_a_commentary_shorts_thumbnail_is_sent_with_thumbnails_set(
    clock: Clock, thumb: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    route = google.post(THUMBNAIL_URL).mock(return_value=httpx.Response(200, json={"items": []}))

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, thumb)

    assert outcome is not None
    assert (outcome.status, outcome.reason, outcome.alert) == ("set", None, None)
    sent = route.calls.last.request
    assert THUMBNAIL_URL == "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
    assert sent.url.params["videoId"] == VIDEO_ID
    assert sent.headers["Content-Type"] == "image/jpeg"
    assert sent.headers["Authorization"] == f"Bearer {ACCESS}"
    assert sent.content == JPEG


def test_a_clip_account_takes_no_custom_thumbnail(
    clock: Clock, thumb: Path, google: respx.MockRouter
) -> None:
    assert commentary_publisher(clock).set_thumbnail(make_post(), VIDEO_ID, thumb) is None
    assert not google.calls


def test_no_thumbnail_file_is_none_and_sends_nothing(
    clock: Clock, google: respx.MockRouter
) -> None:
    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, None)

    assert outcome is not None and (outcome.status, outcome.alert) == ("none", None)
    assert not google.calls


def test_a_refused_thumbnail_fails_with_a_studio_link_to_set_it_by_hand(
    clock: Clock, thumb: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    body = {
        "error": {
            "code": 403,
            "message": "The authenticated user doesn't have permissions to set thumbnails.",
            "errors": [{"reason": "forbidden"}],
        }
    }
    google.post(THUMBNAIL_URL).mock(return_value=httpx.Response(403, json=body))

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, thumb)

    assert outcome is not None
    assert (outcome.status, outcome.reason) == ("failed", "HTTP 403 forbidden")
    assert outcome.alert is not None
    assert STUDIO_LINK in outcome.alert
    assert "rg_yt" in outcome.alert
    assert ACCESS not in outcome.alert and REFRESH not in outcome.alert


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"\xff\xd8\xff" + b"x" * (2 * 1024 * 1024), "the thumbnail is 2 MB or larger"),
        (b"\x89PNG\r\n\x1a\n" + b"x" * 100, "the thumbnail is not a JPEG"),
    ],
    ids=["too-big", "not-jpeg"],
)
def test_a_thumbnail_youtube_would_refuse_is_failed_without_a_call(
    clock: Clock, tmp_path: Path, google: respx.MockRouter, content: bytes, reason: str
) -> None:
    image = tmp_path / "clip.jpg"
    image.write_bytes(content)

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, image)

    assert outcome is not None and (outcome.status, outcome.reason) == ("failed", reason)
    assert outcome.alert is not None and STUDIO_LINK in outcome.alert
    assert not google.calls


def test_a_dropped_connection_while_setting_the_thumbnail_is_a_failure(
    clock: Clock, thumb: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    google.post(THUMBNAIL_URL).mock(side_effect=httpx.ConnectError("reset"))

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, thumb)

    assert outcome is not None and (outcome.status, outcome.reason) == ("failed", "ConnectError")


def test_a_paused_accounts_thumbnail_is_a_failure_not_a_deferral(
    clock: Clock, thumb: Path, google: respx.MockRouter
) -> None:
    google.post(TOKEN_URL).mock(
        return_value=httpx.Response(400, json=FIXTURES["token_invalid_grant"])
    )

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, thumb)

    assert outcome is not None and outcome.status == "failed"
    assert outcome.reason is not None and "paused" in outcome.reason


def test_an_unexpected_video_id_gets_no_thumbnail_call(
    clock: Clock, thumb: Path, google: respx.MockRouter
) -> None:
    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), "../x?y", thumb)

    assert outcome is not None and (outcome.status, outcome.reason) == (
        "failed",
        "unexpected video id",
    )
    assert outcome.alert is not None and "studio.youtube.com/video/" not in outcome.alert
    assert not google.calls


def test_a_commentary_title_with_nothing_visible_is_rejected() -> None:
    meta = PostMetadata(title="​​", caption="Caption")

    with pytest.raises(PublishRejected, match="the title is empty"):
        video_resource(make_post(account=RG), meta, now=T0, commentary=True)


def test_a_channel_id_google_returns_oddly_is_not_quoted_in_the_alert(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    ok_channels(google, {"items": [{"id": "UC<b>forged\nline"}]})

    with pytest.raises(PublishDeferred) as deferred:
        commentary_publisher(clock).publish(make_post(account=RG), video, META)

    assert deferred.value.alert is not None
    assert "another channel" in deferred.value.alert
    assert "forged" not in deferred.value.alert


def test_an_unreadable_thumbnail_is_a_failure(
    clock: Clock, tmp_path: Path, google: respx.MockRouter
) -> None:
    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, tmp_path)

    assert outcome is not None
    assert (outcome.status, outcome.reason) == ("failed", "the thumbnail is not a regular file")
    assert not google.calls


def test_a_channel_id_of_the_wrong_shape_is_not_quoted_in_the_alert(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    """Only `UC` plus exactly 22 characters is quoted, as accounts.yaml requires."""
    ok_token(google)
    ok_channels(google, {"items": [{"id": "UCtooShort"}, {"id": "UC" + "a" * 23}]})

    with pytest.raises(PublishDeferred) as deferred:
        commentary_publisher(clock).publish(make_post(account=RG), video, META)

    assert deferred.value.alert is not None
    assert "another channel" in deferred.value.alert
    assert "UCtooShort" not in deferred.value.alert


def test_a_thumbnail_swapped_for_a_link_is_not_followed(
    clock: Clock, tmp_path: Path, thumb: Path, google: respx.MockRouter
) -> None:
    link = tmp_path / "swapped.jpg"
    link.symlink_to(thumb)

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, link)

    assert outcome is not None and outcome.status == "failed"
    assert not google.calls


def test_a_fifo_thumbnail_is_refused_without_blocking(
    clock: Clock, tmp_path: Path, google: respx.MockRouter
) -> None:
    fifo = tmp_path / "pipe.jpg"
    os.mkfifo(fifo)

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, fifo)

    assert outcome is not None
    assert (outcome.status, outcome.reason) == ("failed", "the thumbnail is not a regular file")


@pytest.mark.parametrize(
    ("reasons", "expected"),
    [
        (["forbidden"], "HTTP 403 forbidden"),
        (["d", "c", "b", "a"], "HTTP 403 a,b,c"),
        (["bad reason <script>", "x" * 65], "HTTP 403 -"),
        (["ok.reason_1", "with\nnewline"], "HTTP 403 ok.reason_1"),
    ],
    ids=["one", "capped-at-3", "none-plain", "only-plain-kept"],
)
def test_only_plain_google_reasons_reach_the_record_and_the_alert(
    clock: Clock, thumb: Path, google: respx.MockRouter, reasons: list[str], expected: str
) -> None:
    ok_token(google)
    body = {"error": {"code": 403, "errors": [{"reason": r} for r in reasons]}}
    google.post(THUMBNAIL_URL).mock(return_value=httpx.Response(403, json=body))

    outcome = commentary_publisher(clock).set_thumbnail(make_post(account=RG), VIDEO_ID, thumb)

    assert outcome is not None and outcome.reason == expected
    assert outcome.alert is not None and "<script>" not in outcome.alert


@pytest.mark.parametrize(
    ("hashtags", "problem"),
    [
        ([f"#tag{i}" for i in range(6)], "6 hashtags, at most 5"),
        (["#gta6", "#not a tag"], "malformed hashtag '#not a tag'"),
        (["#gta6", "#"], "malformed hashtag '#'"),
    ],
    ids=["six", "space", "empty"],
)
def test_commentary_hashtags_over_five_or_malformed_are_rejected_not_dropped(
    hashtags: list[str], problem: str
) -> None:
    meta = PostMetadata(title="t", caption="c", hashtags=hashtags)

    with pytest.raises(PublishRejected, match=problem):
        video_resource(make_post(account=RG), meta, now=T0, commentary=True)


def test_a_commentary_hashtag_already_in_the_caption_is_not_added_twice() -> None:
    meta = PostMetadata(
        title="t", caption="Big day for #GTA6, and #Kai.", hashtags=["#gta6", "#kai", "#heist"]
    )

    snippet = video_resource(make_post(account=RG), meta, now=T0, commentary=True)["snippet"]

    assert snippet["description"] == "Big day for #GTA6, and #Kai.\n\n#heist"


def test_a_longer_tag_in_the_caption_does_not_count_as_the_shorter_one() -> None:
    meta = PostMetadata(title="t", caption="#gta6clips", hashtags=["#gta6"])

    snippet = video_resource(make_post(account=RG), meta, now=T0, commentary=True)["snippet"]

    assert snippet["description"] == "#gta6clips\n\n#gta6"


def test_a_401_mid_channel_check_refreshes_and_the_upload_uses_the_new_token(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    fresh = {**FIXTURES["token"], "access_token": "ya29.second-token"}
    token = google.post(TOKEN_URL).mock(
        side_effect=[httpx.Response(200, json=FIXTURES["token"]), httpx.Response(200, json=fresh)]
    )
    channels = google.get(f"{API_URL}/channels").mock(
        side_effect=[
            httpx.Response(401, json=FIXTURES["error_unauthorized"]),
            httpx.Response(200, json=FIXTURES["channels_mine"]),
        ]
    )
    session = ok_session(google)
    ok_upload(google)
    yt = commentary_publisher(clock)

    yt.publish(make_post(account=RG), video, META)
    yt.publish(make_post(account=RG), video, META)

    assert token.call_count == 2
    assert channels.call_count == 2  # the 401, then the retry; cached after that
    assert channels.calls.last.request.headers["Authorization"] == "Bearer ya29.second-token"
    assert session.calls.last.request.headers["Authorization"] == "Bearer ya29.second-token"


def test_a_named_but_missing_commentary_thumbnail_fails_with_a_studio_link(
    clock: Clock, google: respx.MockRouter
) -> None:
    problem = "the thumbnail file is missing or outside the media root"

    outcome = commentary_publisher(clock).set_thumbnail(
        make_post(account=RG), VIDEO_ID, None, problem
    )

    assert outcome is not None and (outcome.status, outcome.reason) == ("failed", problem)
    assert outcome.alert is not None and STUDIO_LINK in outcome.alert
    assert not google.calls


def test_a_clip_accounts_missing_thumbnail_is_still_not_tried(clock: Clock) -> None:
    yt = commentary_publisher(clock)

    assert yt.set_thumbnail(make_post(), VIDEO_ID, None, "missing") is None


def test_the_publisher_names_the_accounts_that_take_custom_thumbnails(clock: Clock) -> None:
    yt = commentary_publisher(clock)

    assert yt.thumbnail_accounts == frozenset({RG})
    assert yt.thumbnail_edit_url(VIDEO_ID) == STUDIO_LINK


# --- CLP-149 review: lookup searches only the post's own account ---------------------------


def test_lookup_for_a_post_searches_only_its_own_account(
    clock: Clock, google: respx.MockRouter
) -> None:
    """A commentary account with no refresh token sits next to the clip account; it is
    never asked about, so it can never defer the clip post's lookup."""
    token = ok_token(google)
    channels, _, _ = mock_lookup(google)
    yt = publisher(clock, accounts=(RG, "yt_main"), commentary_ids=(RG,))

    found = yt.lookup_post(make_post())

    assert found is not None and found.external_id == "Ks-_Mh1QhMc"
    sent = [dict(httpx.QueryParams(c.request.content.decode())) for c in token.calls]
    assert [form["refresh_token"] for form in sent] == [REFRESH]
    assert channels.call_count == 1


def test_lookup_for_a_post_is_not_deferred_by_another_accounts_channel_mismatch(
    clock: Clock, video: Path, google: respx.MockRouter
) -> None:
    ok_token(google)
    channels, _, _ = mock_lookup(google)
    yt = commentary_publisher(clock, channel_ids={RG: "UCcMYw3Ae2crqXE2yzFBSUig"})
    with pytest.raises(PublishDeferred):  # rg_yt is now paused: wrong channel
        yt.publish(make_post(account=RG), video, META)

    found = yt.lookup_post(make_post())

    assert found is not None and found.external_id == "Ks-_Mh1QhMc"


def test_lookup_for_a_post_on_its_own_paused_account_defers_naming_only_it(
    clock: Clock, google: respx.MockRouter
) -> None:
    google.post(TOKEN_URL).mock(
        return_value=httpx.Response(400, json=FIXTURES["token_invalid_grant"])
    )
    yt = commentary_publisher(clock)

    with pytest.raises(PublishDeferred) as deferred:
        yt.lookup_post(make_post(account=RG))

    assert deferred.value.alert is not None and "rg_yt" in deferred.value.alert
    assert "yt_main" not in deferred.value.alert and "yt_main" not in deferred.value.reason


def test_lookup_for_a_post_of_an_unregistered_account_finds_nothing(
    clock: Clock, google: respx.MockRouter
) -> None:
    assert publisher(clock).lookup_post(make_post(account="yt_gone")) is None
    assert not google.calls
