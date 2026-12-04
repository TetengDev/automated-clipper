"""Until go-live (CLP-150) the shipped config makes Random Gaming's Shorts every day but
posts none of them (owner, 2026-12-05): the account stays enabled, so the daily job still
runs to `pending_review`, and its warm-up has not started, so no post is scheduled or
uploaded."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from clipper.accounts import load_accounts
from clipper.commentary.config import load_commentary
from clipper.commentary.daily import daily_targets
from clipper.config import load_config
from clipper.posting.scheduler import daily_limit, pick_slot, schedule_for_clip
from posting_support import write_rendered
from review_support import Env, make_env

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2027, 1, 15, 17, 0, tzinfo=UTC)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


def shipped():
    creators = load_config(REPO / "config" / "creators.yaml")
    accounts = load_accounts(REPO / "config" / "accounts.yaml", creators)
    return accounts, load_commentary(REPO / "config" / "commentary.yaml", accounts)


def test_the_shipped_commentary_channel_still_gets_its_daily_job() -> None:
    accounts, commentary = shipped()

    assert [t.account_id for t in daily_targets(commentary, accounts)] == ["random_gaming_yt"]


def test_the_shipped_commentary_account_has_no_posting_day_before_go_live() -> None:
    accounts, _ = shipped()
    (rg,) = [a for a in accounts.accounts if a.id == "random_gaming_yt"]

    assert rg.enabled
    assert rg.warmup_start is not None and rg.warmup_start > date(2090, 1, 1)
    assert daily_limit(rg, date(2027, 1, 15)) == 0
    assert pick_slot(rg, [], NOW) is None


def test_the_shipped_config_schedules_nothing_to_random_gaming(env: Env) -> None:
    accounts, _ = shipped()
    job = env.job("random_gaming_yt", platform="commentary", item_id="random_gaming_yt:2027-01-15")
    rel = f"commentary_{job}/clip_1_v1.mp4"
    write_rendered(env.media_root / rel)
    clip_id = env.clip(job, status="approved", video_path=rel, start_s=0.0, end_s=33.0)

    for when in (NOW, NOW + timedelta(days=200)):
        created = schedule_for_clip(
            env.conn, clip_id, accounts.accounts, when, media_root=env.media_root
        )
        assert created == []
