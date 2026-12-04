"""Posts table and `schedule_for_clip` (CLP-92): one post per eligible account, never a
sensitive clip, never the same file to two accounts on one platform."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from clipper.jobs.models import from_iso
from clipper.posting import repo
from clipper.posting.models import (
    POST_TRANSITIONS,
    InvalidPostTransition,
    PostMetadata,
    PostStatus,
)
from clipper.posting.scheduler import publish_problem, recheck_held, schedule_for_clip
from posting_support import FakeAccount
from review_support import Env, make_env

NOW = datetime(2027, 1, 15, 0, 30, tzinfo=UTC)  # 08:30 in Manila
MANILA = ZoneInfo("Asia/Manila")


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


def approved_clip(env: Env, creator: str = "MrBeast", **kwargs: object) -> int:
    job = env.job(creator)
    kwargs.setdefault("video_path", f"youtube_x/clip_{job}_v1.mp4")
    return env.clip(job, status="approved", **kwargs)  # type: ignore[arg-type]


def post_rows(env: Env) -> list[sqlite3.Row]:
    return env.conn.execute("SELECT * FROM posts ORDER BY id").fetchall()


# --- migration ---------------------------------------------------------------------------


def test_posts_table_has_the_story_columns(env: Env) -> None:
    columns = {r["name"] for r in env.conn.execute("PRAGMA table_info(posts)")}

    assert {
        "id",
        "clip_id",
        "clip_version",
        "account_id",
        "platform",
        "status",
        "scheduled_at",
        "posted_at",
        "external_id",
        "url",
        "error",
        "attempts",
        "created_at",
        "idempotency_key",
        "video_path",
    } <= columns


def test_posts_indexes(env: Env) -> None:
    indexes = {r["name"]: r for r in env.conn.execute("PRAGMA index_list(posts)")}
    by_columns = {
        tuple(c["name"] for c in env.conn.execute(f"PRAGMA index_info('{name}')")): row
        for name, row in indexes.items()
    }

    assert by_columns[("clip_id", "account_id")]["unique"] == 1
    assert by_columns[("idempotency_key",)]["unique"] == 1
    assert ("status", "scheduled_at") in by_columns
    file_index = by_columns[("platform", "video_path")]
    assert file_index["unique"] == 1 and file_index["partial"] == 1


def _insert(env: Env, clip_id: int, account: str, platform: str, path: str) -> int:
    post = repo.insert_post(
        env.conn,
        clip_id=clip_id,
        clip_version=1,
        account_id=account,
        platform=platform,
        scheduled_at=NOW,
        video_path=path,
        now=NOW,
    )
    return post.id


def test_db_refuses_one_file_to_two_accounts_on_one_platform(env: Env) -> None:
    clip_id = approved_clip(env)
    _insert(env, clip_id, "tt_a", "tiktok", "a.mp4")

    with pytest.raises(sqlite3.IntegrityError):
        _insert(env, clip_id, "tt_b", "tiktok", "a.mp4")


def test_db_allows_the_file_again_once_the_first_post_is_cancelled(env: Env) -> None:
    clip_id = approved_clip(env)
    first = _insert(env, clip_id, "tt_a", "tiktok", "a.mp4")
    repo.cancel(env.conn, first, NOW)

    _insert(env, clip_id, "tt_b", "tiktok", "a.mp4")  # no error
    _insert(env, clip_id, "yt_a", "youtube", "a.mp4")  # other platform: fine


def test_insert_generates_a_unique_idempotency_key(env: Env) -> None:
    clip_id = approved_clip(env)
    _insert(env, clip_id, "tt_a", "tiktok", "a.mp4")
    _insert(env, clip_id, "yt_a", "youtube", "a.mp4")

    keys = [r["idempotency_key"] for r in post_rows(env)]
    assert len(set(keys)) == 2 and all(len(k) >= 32 for k in keys)


# --- statuses ----------------------------------------------------------------------------


def test_post_statuses_and_transitions() -> None:
    assert [s.value for s in PostStatus] == [
        "scheduled",
        "uploading",
        "posted",
        "post_failed",
        "cancelled",
        "held",
    ]
    assert POST_TRANSITIONS[PostStatus.POSTED] == frozenset()
    assert POST_TRANSITIONS[PostStatus.CANCELLED] == frozenset()
    assert PostStatus.UPLOADING in POST_TRANSITIONS[PostStatus.SCHEDULED]
    assert PostStatus.SCHEDULED in POST_TRANSITIONS[PostStatus.POST_FAILED]


def test_cancel_a_posted_post_is_refused(env: Env) -> None:
    clip_id = approved_clip(env)
    post_id = _insert(env, clip_id, "tt_a", "tiktok", "a.mp4")
    env.conn.execute("UPDATE posts SET status = 'posted' WHERE id = ?", (post_id,))

    with pytest.raises(InvalidPostTransition) as info:
        repo.cancel(env.conn, post_id, NOW)
    assert info.value.current == "posted"


def test_unknown_post_is_a_lookup_error(env: Env) -> None:
    with pytest.raises(LookupError):
        repo.cancel(env.conn, 999, NOW)


# --- schedule_for_clip -------------------------------------------------------------------


def test_one_post_per_eligible_account_inside_its_window(env: Env) -> None:
    clip_id = approved_clip(env)
    accounts = [
        FakeAccount(id="tt_main", platform="tiktok"),
        FakeAccount(id="yt_main", platform="youtube", windows=["12:00-14:00"]),
        FakeAccount(id="ig_kai", platform="instagram", creators=["Kai Cenat"]),
        FakeAccount(id="fb_off", platform="facebook", enabled=False),
    ]

    created = schedule_for_clip(env.conn, clip_id, accounts, NOW)

    assert sorted(p.account_id for p in created) == ["tt_main", "yt_main"]
    by_account = {p.account_id: p for p in created}
    assert by_account["tt_main"].scheduled_at == datetime(2027, 1, 15, 1, 0, tzinfo=UTC)
    assert by_account["yt_main"].scheduled_at == datetime(2027, 1, 15, 4, 0, tzinfo=UTC)
    rows = post_rows(env)
    assert [r["status"] for r in rows] == ["scheduled", "scheduled"]
    assert {r["clip_version"] for r in rows} == {1}
    stored = env.conn.execute(
        "SELECT video_path FROM clip_versions WHERE clip_id = ?", (clip_id,)
    ).fetchone()[0]
    assert {r["video_path"] for r in rows} == {stored}


def test_posts_keep_the_accounts_gap_and_warmup(env: Env) -> None:
    account = FakeAccount(posts_per_day=3, warmup_start=date(2027, 1, 15), warmup_days=14)
    first = schedule_for_clip(env.conn, approved_clip(env), [account], NOW)
    second = schedule_for_clip(env.conn, approved_clip(env), [account], NOW)

    assert first[0].scheduled_at.astimezone(MANILA) == datetime(2027, 1, 15, 9, tzinfo=MANILA)
    # Warm-up day 0 allows one post, so the next goes to tomorrow's first window.
    assert second[0].scheduled_at.astimezone(MANILA) == datetime(2027, 1, 16, 9, tzinfo=MANILA)


def test_a_day_never_exceeds_posts_per_day_or_the_platform_cap(env: Env) -> None:
    busy = FakeAccount(posts_per_day=40, min_gap_minutes=1, windows=["00:00-23:59"])
    small = FakeAccount(id="yt_small", platform="youtube", posts_per_day=2, min_gap_minutes=1)
    for _ in range(20):
        schedule_for_clip(env.conn, approved_clip(env), [busy, small], NOW)

    per_day = Counter(
        (r["account_id"], from_iso(r["scheduled_at"]).astimezone(MANILA).date())
        for r in post_rows(env)
    )
    assert max(n for (acc, _), n in per_day.items() if acc == "tt_main") == 15
    assert max(n for (acc, _), n in per_day.items() if acc == "yt_small") == 2


def test_a_sensitive_clip_is_never_scheduled(env: Env) -> None:
    flagged = approved_clip(env, sensitive=True)
    by_rule = approved_clip(env)

    assert schedule_for_clip(env.conn, flagged, [FakeAccount()], NOW) == []
    assert schedule_for_clip(env.conn, by_rule, [FakeAccount()], NOW, sensitive=True) == []
    assert post_rows(env) == []


def test_same_file_is_never_scheduled_to_two_accounts_on_one_platform(env: Env) -> None:
    clip_id = approved_clip(env)
    accounts = [
        FakeAccount(id="tt_a"),
        FakeAccount(id="tt_b"),
        FakeAccount(id="yt_a", platform="youtube"),
    ]

    created = schedule_for_clip(env.conn, clip_id, accounts, NOW)

    assert sorted(p.account_id for p in created) == ["tt_a", "yt_a"]
    platforms = [r["platform"] for r in post_rows(env)]
    assert platforms.count("tiktok") == 1


def test_scheduling_twice_is_idempotent(env: Env) -> None:
    clip_id = approved_clip(env)
    schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)

    again = schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)

    assert again == []
    assert len(post_rows(env)) == 1


def test_unapproved_or_unrendered_clips_are_not_scheduled(env: Env) -> None:
    pending = env.clip(env.job(), video_path="a.mp4")
    no_video = env.clip(env.job(), status="approved", video_path=None)

    assert schedule_for_clip(env.conn, pending, [FakeAccount()], NOW) == []
    assert schedule_for_clip(env.conn, no_video, [FakeAccount()], NOW) == []
    assert schedule_for_clip(env.conn, 999, [FakeAccount()], NOW) == []


def test_exported_clips_are_scheduled_too(env: Env) -> None:
    clip_id = env.clip(env.job(), status="exported", video_path="b.mp4")

    assert len(schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)) == 1


def test_no_slot_is_logged_and_skipped(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    account = FakeAccount(warmup_start=date(2027, 3, 1))

    created = schedule_for_clip(env.conn, approved_clip(env), [account], NOW)

    assert created == []
    assert "no slot" in caplog.text


def test_an_account_with_a_bad_timezone_is_skipped(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    bad = FakeAccount(id="tt_bad", timezone="Mars/Olympus")
    good = FakeAccount(id="yt_ok", platform="youtube")

    created = schedule_for_clip(env.conn, approved_clip(env), [bad, good], NOW)

    assert [p.account_id for p in created] == ["yt_ok"]
    assert "tt_bad" in caplog.text


def test_a_clip_over_90_s_is_held_for_facebook(env: Env) -> None:
    """The plain pre-flight holds it (CLP-111), so the reviewer sees why and `recheck`
    can release it."""
    fb = FakeAccount(id="fb_main", platform="facebook")
    ig = FakeAccount(id="ig_main", platform="instagram")
    clip_id = approved_clip(env, start_s=0.0, end_s=95.0, duration_s=91.0)

    created = {p.account_id: p for p in schedule_for_clip(env.conn, clip_id, [fb, ig], NOW)}

    assert created["ig_main"].status == PostStatus.SCHEDULED
    assert created["fb_main"].status == PostStatus.HELD
    assert created["fb_main"].error == "facebook: clip length 91 s is outside 3-90 s"


def test_a_90_s_clip_is_scheduled_to_facebook(env: Env) -> None:
    fb = FakeAccount(id="fb_main", platform="facebook")
    clip_id = approved_clip(env, start_s=0.0, end_s=95.0, duration_s=90.0)

    assert [p.account_id for p in schedule_for_clip(env.conn, clip_id, [fb], NOW)] == ["fb_main"]


def test_a_clip_under_3_s_is_held_for_instagram(env: Env) -> None:
    ig = FakeAccount(id="ig_main", platform="instagram")
    clip_id = approved_clip(env, start_s=0.0, end_s=2.5)

    (post,) = schedule_for_clip(env.conn, clip_id, [ig], NOW)

    assert post.status == PostStatus.HELD
    assert post.error == "instagram: clip length 2.5 s is outside 3-180 s"


def test_scheduling_writes_an_audit_row(env: Env) -> None:
    clip_id = approved_clip(env)

    [post] = schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)

    rows = env.reviews(clip_id)
    assert [r["action"] for r in rows] == ["post_scheduled"]
    payload = json.loads(rows[0]["payload"])
    assert payload["post_id"] == post.id
    assert payload["account_id"] == "tt_main"
    assert payload["platform"] == "tiktok"


def test_cancelled_posts_free_their_slot(env: Env) -> None:
    account = FakeAccount(posts_per_day=1)
    [first] = schedule_for_clip(env.conn, approved_clip(env), [account], NOW)
    repo.cancel(env.conn, first.id, NOW)

    [second] = schedule_for_clip(env.conn, approved_clip(env), [account], NOW)

    assert second.scheduled_at == first.scheduled_at


def test_reschedule_and_retry(env: Env) -> None:
    [post] = schedule_for_clip(env.conn, approved_clip(env), [FakeAccount()], NOW)
    later = NOW + timedelta(days=2)

    moved = repo.reschedule(env.conn, post.id, later, NOW)
    assert moved.scheduled_at == later and moved.status == PostStatus.SCHEDULED

    env.conn.execute(
        "UPDATE posts SET status = 'post_failed', attempts = 3, error = 'x' WHERE id = ?",
        (post.id,),
    )
    retried = repo.retry(env.conn, post.id, NOW)
    assert retried.status == PostStatus.SCHEDULED
    assert retried.attempts == 0 and retried.error is None
    assert retried.scheduled_at == NOW
    actions = [r["action"] for r in env.reviews(post.clip_id)]
    assert actions[-2:] == ["post_rescheduled", "post_scheduled"]


def test_retry_only_requeues_failed_posts(env: Env) -> None:
    [post] = schedule_for_clip(env.conn, approved_clip(env), [FakeAccount()], NOW)

    with pytest.raises(InvalidPostTransition):
        repo.retry(env.conn, post.id, NOW)


# --- plain posts: hashtags and the pre-flight (CLP-111) ----------------------------------


def test_a_plain_post_never_carries_generic_disclosure_or_lookalike_tags(env: Env) -> None:
    clip_id = approved_clip(env, hashtags=["#fyp", "#ad", "#fyр", "#kai", "#funny", "#money"])

    (post,) = schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)

    published = repo.metadata_for(env.conn, post)  # what the posting stage sends
    assert post.status == PostStatus.SCHEDULED
    assert published.hashtags == ["#kai", "#funny", "#money"]
    assert published.caption == "Watch this\n\n#kai #funny #money"


def test_a_plain_post_never_carries_rejected_inline_tags(env: Env) -> None:
    clip_id = approved_clip(env, title="Big #fyр moment", caption="Watch this #ad #viral now")

    (post,) = schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)

    published = repo.metadata_for(env.conn, post)
    assert post.status == PostStatus.SCHEDULED
    assert published.title == "Big moment"
    assert published.caption == "Watch this now\n\n#funny"


def test_a_plain_post_outside_the_platforms_length_is_held(env: Env) -> None:
    clip_id = approved_clip(env, duration_s=200.0)  # Instagram takes 3-180 s

    (post,) = schedule_for_clip(
        env.conn, clip_id, [FakeAccount(id="ig_main", platform="instagram")], NOW
    )

    assert post.status == PostStatus.HELD
    assert post.error == "instagram: clip length 200 s is outside 3-180 s"


def test_recheck_releases_a_held_plain_post_only_once_it_passes(env: Env) -> None:
    account = FakeAccount(id="ig_main", platform="instagram")
    clip_id = approved_clip(env, duration_s=200.0)
    (held,) = schedule_for_clip(env.conn, clip_id, [account], NOW)

    def recheck():
        return recheck_held(env.conn, [account], {}, NOW, is_sensitive=lambda _: False)

    assert [p.id for p in recheck().still_held] == [held.id]
    env.conn.execute("UPDATE clip_versions SET duration_s = 60 WHERE clip_id = ?", (clip_id,))
    (released,) = recheck().released
    assert released.id == held.id
    assert released.status == PostStatus.SCHEDULED and released.error is None


def test_a_plain_post_is_not_held_for_links_mentions_or_few_hashtags(env: Env) -> None:
    """Those holds are campaign rules; a plain post goes out with them."""
    clip_id = approved_clip(env, caption="Full video on mrbeast.com, thanks @kai", hashtags=["kai"])

    (post,) = schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)

    assert post.status == PostStatus.SCHEDULED
    assert post.error is None


# --- plain posts at publish time (CLP-111 fix round 1) ---------------------------------------


def _plain_post(env: Env, clip_id: int, platform: str, metadata: PostMetadata | None):
    """A post scheduled before the plain pre-flight existed (or before CLP-97: no metadata)."""
    return repo.insert_post(
        env.conn,
        clip_id=clip_id,
        clip_version=1,
        account_id=f"{platform}_main",
        platform=platform,
        scheduled_at=NOW,
        video_path=f"clip_{clip_id}.mp4",
        now=NOW,
        metadata=metadata,
    )


def test_publish_holds_a_plain_post_whose_stored_metadata_fails_the_preflight(env: Env) -> None:
    clip_id = approved_clip(env)
    stored = PostMetadata(title="T", caption="Watch #fyp\n\n#kai", hashtags=["#kai"])
    post = _plain_post(env, clip_id, "tiktok", stored)
    accounts = {"tiktok_main": FakeAccount(id="tiktok_main")}

    reason = publish_problem(env.conn, post, accounts, {}, NOW)

    assert reason == "tiktok: generic, malformed or mixed-script tags in the text: #fyp"


def test_publish_holds_a_plain_post_outside_the_platforms_length(env: Env) -> None:
    clip_id = approved_clip(env, duration_s=200.0)
    post = _plain_post(env, clip_id, "instagram", None)
    accounts = {"instagram_main": FakeAccount(id="instagram_main", platform="instagram")}

    reason = publish_problem(env.conn, post, accounts, {}, NOW)

    assert reason == "instagram: clip length 200 s is outside 3-180 s"


def test_publish_lets_a_clean_plain_post_go(env: Env) -> None:
    clip_id = approved_clip(env)
    (post,) = schedule_for_clip(env.conn, clip_id, [FakeAccount()], NOW)

    assert publish_problem(env.conn, post, {"tt_main": FakeAccount()}, {}, NOW) is None


def test_a_post_without_stored_metadata_is_published_with_cleaned_text(env: Env) -> None:
    """Posts scheduled before CLP-97 fall back to the version's platform variant (CLP-96),
    built on the single copy, which was stored unchecked: the text comes out cleaned and
    capped, with the hashtag line the variant adds to the caption."""
    stored = ["#fyp", "#ad", "#fyр", *[f"#t{i}" for i in range(8)]]
    clip_id = approved_clip(env, title="Big #fyp", caption="Watch #ad this", hashtags=stored)
    post = _plain_post(env, clip_id, "instagram", None)

    metadata = repo.metadata_for(env.conn, post)

    assert (metadata.title, metadata.caption) == ("Big", "Watch this\n\n#t0 #t1 #t2 #t3 #t4")
    assert metadata.hashtags == [f"#t{i}" for i in range(5)]  # Instagram takes 5


# --- CLP-143: never a clip to a commentary account ----------------------------------------


def test_a_commentary_account_never_gets_a_clip(env: Env) -> None:
    clip_id = approved_clip(env)
    accounts = [
        FakeAccount(id="tt_main"),
        # Even one that (wrongly) lists the clip's creator.
        FakeAccount(id="rg_yt", platform="youtube", content="commentary", windows=["00:00-23:59"]),
    ]

    created = schedule_for_clip(env.conn, clip_id, accounts, NOW)

    assert [p.account_id for p in created] == ["tt_main"]


def test_recheck_keeps_holding_a_post_whose_account_turned_commentary(env: Env) -> None:
    account = FakeAccount(id="ig_main", platform="instagram")
    clip_id = approved_clip(env, duration_s=200.0)
    (held,) = schedule_for_clip(env.conn, clip_id, [account], NOW)
    env.conn.execute("UPDATE clip_versions SET duration_s = 60 WHERE clip_id = ?", (clip_id,))
    account.content = "commentary"

    result = recheck_held(env.conn, [account], {}, NOW, is_sensitive=lambda _: False)

    assert result.released == []
    (still,) = result.still_held
    assert still.id == held.id
    assert still.error == "account ig_main posts commentary Shorts, not clips"


def test_publish_guard_holds_a_clip_for_an_account_that_turned_commentary(env: Env) -> None:
    (post,) = schedule_for_clip(env.conn, approved_clip(env), [FakeAccount()], NOW)
    accounts = {"tt_main": FakeAccount(content="commentary")}

    problem = publish_problem(env.conn, post, accounts, {}, NOW)

    assert problem == "account tt_main posts commentary Shorts, not clips"


# --- CLP-149: a commentary Short goes to its own commentary account only ------------------


def commentary_short(env: Env, account_id: str = "rg_yt", **kwargs: object) -> int:
    """An approved commentary Short of `account_id`'s daily job (`platform = 'commentary'`,
    `creator = <account_id>`)."""
    job = env.job(account_id, platform="commentary", item_id=f"{account_id}:2027-01-15")
    kwargs.setdefault("video_path", f"commentary_{job}/clip_1_v1.mp4")
    return env.clip(job, status="approved", **kwargs)  # type: ignore[arg-type]


def commentary_account(account_id: str = "rg_yt", **kwargs: object) -> FakeAccount:
    kwargs.setdefault("windows", ["00:00-23:59"])
    return FakeAccount(
        id=account_id,
        platform="youtube",
        creators=[],
        timezone="America/New_York",
        content="commentary",
        **kwargs,  # type: ignore[arg-type]
    )


def test_a_commentary_short_is_scheduled_only_on_its_own_commentary_account(env: Env) -> None:
    clip_id = commentary_short(env, "rg_yt")
    accounts = [
        commentary_account("rg_yt"),
        commentary_account("other_yt"),
        # Clip accounts, even ones that (wrongly) name the commentary account as a creator.
        FakeAccount(id="tt_main", creators=["MrBeast", "rg_yt"]),
        FakeAccount(id="yt_clips", platform="youtube", creators=["rg_yt"]),
        FakeAccount(id="ig_vyro", platform="instagram", creators=["rg_yt"], campaign="vyro"),
    ]

    created = schedule_for_clip(env.conn, clip_id, accounts, NOW)

    assert [(p.account_id, p.platform, p.status) for p in created] == [
        ("rg_yt", "youtube", PostStatus.SCHEDULED)
    ]
    assert created[0].campaign_id is None


def test_a_commentary_short_is_never_scheduled_on_a_campaign_or_clip_account(env: Env) -> None:
    clip_id = commentary_short(env, "rg_yt")
    accounts = [
        FakeAccount(id="yt_clips", platform="youtube", creators=["rg_yt"]),
        FakeAccount(id="tt_vyro", creators=["rg_yt"], campaign="vyro"),
    ]

    assert schedule_for_clip(env.conn, clip_id, accounts, NOW) == []


def test_a_disabled_commentary_account_gets_no_post(env: Env) -> None:
    clip_id = commentary_short(env, "rg_yt")

    created = schedule_for_clip(env.conn, clip_id, [commentary_account(enabled=False)], NOW)

    assert created == []


def test_a_creators_clip_never_goes_to_a_commentary_account_named_like_the_creator(
    env: Env,
) -> None:
    clip_id = approved_clip(env, creator="rg_yt")

    assert schedule_for_clip(env.conn, clip_id, [commentary_account("rg_yt")], NOW) == []


def test_a_commentary_post_takes_the_accounts_next_slot_in_new_york(env: Env) -> None:
    clip_id = commentary_short(env)
    account = commentary_account(windows=["12:00-13:00", "15:00-16:00", "19:00-20:00"])

    (post,) = schedule_for_clip(env.conn, clip_id, [account], NOW)

    # NOW is 19:30 New York time on 2027-01-14: inside the evening window.
    assert post.slot == datetime(2027, 1, 15, 0, 30, tzinfo=UTC)


def test_the_publish_guard_lets_a_commentary_post_through_to_its_own_account(env: Env) -> None:
    (post,) = schedule_for_clip(env.conn, commentary_short(env), [commentary_account()], NOW)

    assert publish_problem(env.conn, post, {"rg_yt": commentary_account()}, {}, NOW) is None


def test_the_publish_guard_holds_a_commentary_post_whose_account_turned_clips(env: Env) -> None:
    (post,) = schedule_for_clip(env.conn, commentary_short(env), [commentary_account()], NOW)
    accounts = {"rg_yt": FakeAccount(id="rg_yt", platform="youtube", creators=["rg_yt"])}

    problem = publish_problem(env.conn, post, accounts, {}, NOW)

    assert problem == "account rg_yt posts clips, not commentary Shorts"


def test_recheck_releases_a_held_commentary_post_once_it_passes(env: Env) -> None:
    """The commentary account id is no creator in creators.yaml, so the creator rule (an
    unknown creator is sensitive) does not apply to it; only the stored flag does."""
    clip_id = commentary_short(env, duration_s=200.0)
    (held,) = schedule_for_clip(env.conn, clip_id, [commentary_account()], NOW)
    assert held.status == PostStatus.HELD
    env.conn.execute("UPDATE clip_versions SET duration_s = 40 WHERE clip_id = ?", (clip_id,))

    result = recheck_held(env.conn, [commentary_account()], {}, NOW, is_sensitive=lambda _: True)

    assert [p.id for p in result.released] == [held.id]


def test_recheck_keeps_holding_a_commentary_post_flagged_sensitive(env: Env) -> None:
    clip_id = commentary_short(env, duration_s=200.0)
    (held,) = schedule_for_clip(env.conn, clip_id, [commentary_account()], NOW)
    env.conn.execute(
        "UPDATE clip_versions SET duration_s = 40, sensitive = 1 WHERE clip_id = ?", (clip_id,)
    )

    result = recheck_held(env.conn, [commentary_account()], {}, NOW, is_sensitive=lambda _: False)

    assert result.released == []
    assert result.still_held[0].error == f"clip {clip_id} is sensitive and is never auto-posted"


def test_recheck_keeps_holding_a_commentary_post_whose_account_turned_clips(env: Env) -> None:
    clip_id = commentary_short(env, duration_s=200.0)
    schedule_for_clip(env.conn, clip_id, [commentary_account()], NOW)
    env.conn.execute("UPDATE clip_versions SET duration_s = 40 WHERE clip_id = ?", (clip_id,))
    turned = FakeAccount(id="rg_yt", platform="youtube", creators=["rg_yt"])

    result = recheck_held(env.conn, [turned], {}, NOW, is_sensitive=lambda _: False)

    assert result.still_held[0].error == "account rg_yt posts clips, not commentary Shorts"


def test_a_commentary_title_with_angle_brackets_is_fitted_on_load_as_the_reviewer_saw_it(
    env: Env,
) -> None:
    """Pins today's behaviour (see the CLP-149a report): stored text is fitted to each
    platform when the version is loaded (`coerce_variants`), so the YouTube text the review
    page shows, and the approval covers, has no `<` or `>`; the publisher's strict check
    then has nothing to refuse."""
    clip_id = commentary_short(env, title="Kai <3 GTA VI")

    (post,) = schedule_for_clip(env.conn, clip_id, [commentary_account()], NOW)

    assert repo.metadata_for(env.conn, post).title == "Kai 3 GTA VI"
