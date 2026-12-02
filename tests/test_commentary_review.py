"""Smoke test (CLP-148a): a commentary Short the rendering stage sent to review loads on the
review app like any clip: queue, clip page with its gate labels, and its video."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clipper.commentary.config import Channel, CommentaryConfig, Game
from clipper.config import AppConfig
from clipper.jobs.models import Job, JobStatus
from clipper.jobs.stages import StageContext
from clipper.pipeline import commentary_render as cr
from clipper.urls import SourceRef
from commentary_support import STILL_JPEG, fake_render_dir, good_runner, insert_job, seed_story
from review_support import Env, login, make_env

ACCOUNT = "random_gaming_yt"
DAY = SourceRef("commentary", f"{ACCOUNT}:2026-11-29")


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


def _render(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reasons: list[str]) -> int:
    insert_job(env.conn, 1, "2026-11-29")
    media = env.media_root / DAY.key
    media.mkdir()
    sources = []
    for name in ("caseoh.mp4", "speed.mp4"):
        path = tmp_path / name
        path.write_bytes(b"mp4")
        sources.append((path, "vertical"))
    clip_id = seed_story(env.conn, media, job_id=1, rank=1, sources=sources)
    brand = tmp_path / "brand" / ACCOUNT
    brand.mkdir(parents=True)
    (brand / "icon.png").write_bytes(b"png")
    monkeypatch.setattr(cr, "check_clip", lambda *a, **kw: list(reasons))
    channel = Channel(
        account=ACCOUNT, source="twitch_clips", prompt="commentary_gaming_v1",
        games=[Game(name="Grand Theft Auto VI", game_id="1867279146")], watermark=True,
    )  # fmt: skip
    job = Job(
        id=1, ref=DAY, creator=ACCOUNT, source_url="", status=JobStatus.RENDERING,
        is_stream=False, attempts=1,
    )  # fmt: skip
    ctx = StageContext(media, env.conn, AppConfig(), lambda: datetime(2026, 11, 29, tzinfo=UTC))
    cr.render_stories(
        job, ctx, load=lambda c: CommentaryConfig(channels=[channel]), brand_dir=brand.parent,
        runner=good_runner(), render_dir=fake_render_dir(tmp_path),
    )  # fmt: skip
    return clip_id


@pytest.mark.parametrize(
    ("reasons", "status"), [([], "pending_review"), (["loudness"], "needs_attention")]
)
def test_a_rendered_commentary_short_loads_on_the_review_page(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reasons: list[str], status: str
) -> None:
    clip_id = _render(env, tmp_path, monkeypatch, reasons)
    assert env.status(clip_id) == status
    client: Any = env.client()
    login(client)

    queue = client.get(f"/queue?status={status}")
    assert queue.status_code == 200
    assert "He drove into the bank with no plan" in queue.text

    page = client.get(f"/clip/{clip_id}")
    assert page.status_code == 200
    assert "He drove into the bank with no plan" in page.text
    if reasons:
        assert "-13 LUFS" in page.text  # the commentary target is named

    video = client.get(f"/media/clip/{clip_id}/1/video")
    assert video.status_code == 200

    # The custom thumbnail (CLP-148b) is served from the same thumb_path, as before.
    thumb = client.get(f"/media/clip/{clip_id}/1/thumb")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/jpeg"
    assert thumb.content == STILL_JPEG
    assert isinstance(client, TestClient)
