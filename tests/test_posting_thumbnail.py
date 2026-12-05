"""Custom thumbnails after an upload (CLP-149): the posting stage hands a publisher that
can set one the approved version's thumbnail once the post is recorded, and stores the
outcome on the post (migration 0016). A thumbnail problem never fails, retries or defers
the post; a failure sends one alert."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from clipper.posting import repo
from clipper.posting.models import Post, PostStatus, PublishResult, ThumbnailResult
from clipper.posting.stage import STALE_UPLOAD, PostingStage, allow_all
from posting_support import LookupPublisher, write_rendered
from review_support import Env, make_env

T0 = datetime(2027, 1, 15, 1, 0, tzinfo=UTC)
STUDIO = "https://studio.youtube.com/video/ext-1/edit"


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


@dataclass
class ThumbPublisher(LookupPublisher):
    """Publishes like `FakePublisher` and records `set_thumbnail` calls; answers with
    `outcome` (a `problem` from the stage makes it `failed`), or raises `boom`."""

    outcome: ThumbnailResult | None = field(default_factory=lambda: ThumbnailResult("set"))
    boom: Exception | None = None
    thumbs: list[tuple[int, str, Path | None, str | None]] = field(default_factory=list)
    thumbnail_accounts: frozenset[str] = frozenset({"rg_yt"})

    def set_thumbnail(
        self, post: Post, external_id: str, image: Path | None, problem: str | None = None
    ) -> ThumbnailResult | None:
        self.thumbs.append((post.id, external_id, image, problem))
        if self.boom is not None:
            raise self.boom
        if problem is not None:
            return ThumbnailResult("failed", problem, f"by hand: {problem}")
        if image is None and self.outcome is not None and self.outcome.status == "set":
            return ThumbnailResult("none")
        return self.outcome

    def thumbnail_edit_url(self, external_id: str) -> str:
        return f"https://studio.youtube.com/video/{external_id}/edit"


def make_post(env: Env, *, thumb: str | None = "thumb", write_thumb: bool = True) -> Post:
    job = env.job("rg_yt", platform="commentary", item_id="rg_yt:2027-01-15")
    rel = f"commentary_{job}/clip_1_v1.mp4"
    write_rendered(env.media_root / rel)
    thumb_rel = None
    if thumb == "thumb":
        thumb_rel = f"commentary_{job}/clip_1_v1.jpg"
        if write_thumb:
            (env.media_root / thumb_rel).write_bytes(b"\xff\xd8\xff\xe0 jpeg")
    elif thumb is not None:
        thumb_rel = thumb
    clip_id = env.clip(
        job, status="approved", video_path=rel, thumb_path=thumb_rel, title="Kai hits GTA VI"
    )
    return repo.insert_post(
        env.conn,
        clip_id=clip_id,
        clip_version=1,
        account_id="rg_yt",
        platform="youtube",
        scheduled_at=T0,
        video_path=rel,
        now=T0 - timedelta(hours=1),
    )


def run(env: Env, publisher: object, alerts: list[str]) -> None:
    PostingStage(
        conn=env.conn,
        publishers={"youtube": publisher},  # type: ignore[dict-item]
        worker_id="w1",
        media_root=env.media_root,
        clock=lambda: T0,
        guard=allow_all,
        alert=alerts.append,
    ).run_once()


def stored(env: Env, post: Post) -> Post:
    found = repo.get_post(env.conn, post.id)
    assert found is not None
    return found


def test_posts_have_thumbnail_columns_that_take_only_known_outcomes(env: Env) -> None:
    columns = {r["name"] for r in env.conn.execute("PRAGMA table_info(posts)")}
    assert {"thumbnail", "thumbnail_error"} <= columns
    post = make_post(env)

    with pytest.raises(sqlite3.IntegrityError):
        env.conn.execute("UPDATE posts SET thumbnail = 'maybe' WHERE id = ?", (post.id,))


def test_a_posted_short_gets_its_approved_versions_thumbnail(env: Env) -> None:
    post = make_post(env)
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)

    done = stored(env, post)
    assert done.status == PostStatus.POSTED
    assert (done.thumbnail, done.thumbnail_error) == ("set", None)
    expected = (env.media_root / Path(post.video_path).with_suffix(".jpg")).resolve()
    assert publisher.thumbs == [(post.id, f"ext-{post.id}", expected, None)]
    assert alerts == []
    actions = [r["action"] for r in env.reviews(post.clip_id)]
    assert actions[-1] == "post_thumbnail_set"


def test_a_thumbnail_failure_never_fails_retries_or_defers_the_post(env: Env) -> None:
    post = make_post(env)
    alert = f"set it by hand: {STUDIO}"
    publisher = ThumbPublisher(outcome=ThumbnailResult("failed", "HTTP 403 forbidden", alert))
    alerts: list[str] = []

    run(env, publisher, alerts)

    done = stored(env, post)
    assert (done.status, done.attempts) == (PostStatus.POSTED, 0)
    assert (done.thumbnail, done.thumbnail_error) == ("failed", "HTTP 403 forbidden")
    assert alerts == [alert]


def test_a_version_without_a_thumbnail_records_none_without_an_alert(env: Env) -> None:
    post = make_post(env, thumb=None)
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)

    assert publisher.thumbs == [(post.id, f"ext-{post.id}", None, None)]
    assert stored(env, post).thumbnail == "none"
    assert alerts == []


MISSING = "the thumbnail file is missing or outside the media root"


def test_a_missing_thumbnail_file_is_a_failure_with_one_alert(env: Env) -> None:
    post = make_post(env, write_thumb=False)
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)

    assert publisher.thumbs == [(post.id, f"ext-{post.id}", None, MISSING)]
    done = stored(env, post)
    assert (done.status, done.thumbnail, done.thumbnail_error) == (
        PostStatus.POSTED,
        "failed",
        MISSING,
    )
    assert alerts == [f"by hand: {MISSING}"]


def test_a_thumbnail_outside_the_media_root_is_never_sent(env: Env, tmp_path: Path) -> None:
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"\xff\xd8\xff not ours")
    post = make_post(env, thumb="../secret.jpg")
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)

    assert publisher.thumbs == [(post.id, f"ext-{post.id}", None, MISSING)]
    assert stored(env, post).thumbnail == "failed"


def test_a_thumbnail_linked_to_a_file_outside_the_media_root_is_never_sent(
    env: Env, tmp_path: Path
) -> None:
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"\xff\xd8\xff not ours")
    post = make_post(env, write_thumb=False)
    (env.media_root / Path(post.video_path).with_suffix(".jpg")).symlink_to(outside)
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)

    assert publisher.thumbs == [(post.id, f"ext-{post.id}", None, MISSING)]
    assert stored(env, post).thumbnail == "failed"
    assert len(alerts) == 1


def test_a_thumbnail_step_that_raises_is_recorded_as_failed_with_one_alert(env: Env) -> None:
    post = make_post(env)
    publisher = ThumbPublisher(boom=RuntimeError("thumbnail exploded"))
    alerts: list[str] = []

    run(env, publisher, alerts)

    done = stored(env, post)
    assert done.status == PostStatus.POSTED
    assert (done.thumbnail, done.thumbnail_error) == ("failed", "RuntimeError")
    (alert,) = alerts
    assert f"post {post.id}" in alert and "thumbnail" in alert
    assert f"https://studio.youtube.com/video/ext-{post.id}/edit" in alert
    assert "exploded" not in alert


def test_an_account_that_takes_no_custom_thumbnail_records_nothing(env: Env) -> None:
    post = make_post(env)
    publisher, alerts = ThumbPublisher(outcome=None), []

    run(env, publisher, alerts)

    done = stored(env, post)
    assert done.status == PostStatus.POSTED
    assert (done.thumbnail, done.thumbnail_error) == (None, None)


def test_a_publisher_without_thumbnails_is_unaffected(env: Env) -> None:
    post = make_post(env)
    alerts: list[str] = []

    run(env, LookupPublisher(), alerts)

    done = stored(env, post)
    assert done.status == PostStatus.POSTED and done.thumbnail is None


def test_an_upload_found_after_a_crash_still_gets_its_thumbnail(env: Env) -> None:
    post = make_post(env)
    since = T0 - STALE_UPLOAD - timedelta(minutes=1)
    env.conn.execute(
        "UPDATE posts SET status = 'uploading', worker_id = 'dead', claimed_at = ? WHERE id = ?",
        (since.strftime("%Y-%m-%dT%H:%M:%SZ"), post.id),
    )
    found = PublishResult(external_id="ext-9", url=None)
    publisher = ThumbPublisher(found={post.idempotency_key: found})

    run(env, publisher, [])

    assert publisher.calls == []
    assert [t[:2] for t in publisher.thumbs] == [(post.id, "ext-9")]
    assert stored(env, post).thumbnail == "set"


def test_an_outcome_that_cannot_be_recorded_still_alerts(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(repo, "record_thumbnail", broken)
    post = make_post(env)
    publisher = ThumbPublisher(outcome=ThumbnailResult("failed", "HTTP 500 -", "by hand"))
    alerts: list[str] = []

    run(env, publisher, alerts)

    assert stored(env, post).status == PostStatus.POSTED
    assert alerts == ["by hand"]
    assert "thumbnail outcome not recorded" in caplog.text


# --- a crash between recording the post and its thumbnail ---------------------------------


def posted_without_thumbnail(env: Env, ago: timedelta, account: str = "rg_yt") -> Post:
    post = make_post(env)
    env.conn.execute(
        "UPDATE posts SET status = 'posted', external_id = 'ext-1', posted_at = ?,"
        " account_id = ? WHERE id = ?",
        ((T0 - ago).strftime("%Y-%m-%dT%H:%M:%SZ"), account, post.id),
    )
    return stored(env, post)


def test_a_post_left_without_its_thumbnail_by_a_crash_gets_it_on_a_later_pass(env: Env) -> None:
    post = posted_without_thumbnail(env, timedelta(hours=1))
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)
    run(env, publisher, alerts)  # once per post: the outcome is recorded

    assert [t[:2] for t in publisher.thumbs] == [(post.id, "ext-1")]
    done = stored(env, post)
    assert (done.status, done.thumbnail, done.attempts) == (PostStatus.POSTED, "set", 0)
    assert done.posted_at == post.posted_at


def test_a_failed_retry_is_recorded_and_not_tried_again(env: Env) -> None:
    post = posted_without_thumbnail(env, timedelta(hours=1))
    publisher = ThumbPublisher(outcome=ThumbnailResult("failed", "HTTP 500 -", "by hand"))
    alerts: list[str] = []

    run(env, publisher, alerts)
    run(env, publisher, alerts)

    assert len(publisher.thumbs) == 1
    assert stored(env, post).thumbnail == "failed"
    assert alerts == ["by hand"]


@pytest.mark.parametrize(
    "ago", [timedelta(minutes=5), timedelta(hours=25)], ids=["in-flight", "too-old"]
)
def test_a_thumbnail_is_retried_only_between_ten_minutes_and_a_day_after_posting(
    env: Env, ago: timedelta
) -> None:
    post = posted_without_thumbnail(env, ago)
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)

    assert publisher.thumbs == []
    assert stored(env, post).thumbnail is None


def test_a_post_on_an_account_without_custom_thumbnails_is_never_retried(env: Env) -> None:
    posted_without_thumbnail(env, timedelta(hours=1), account="yt_main")
    publisher, alerts = ThumbPublisher(), []

    run(env, publisher, alerts)

    assert publisher.thumbs == []
