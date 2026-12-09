"""The commentary clip page (CLP-149b): the script with each line marked ours or the
streamer's, the used clips, the clips-first figures, the day's trending streamers, the
thumbnail and the checklist. Ordinary clip pages do not change."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from commentary_review_support import commentary_short
from review_support import Env, login, make_env


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.conn.close()


def page_of(env: Env, clip_id: int) -> str:
    client: Any = env.client()
    login(client)
    page = client.get(f"/clip/{clip_id}")
    assert page.status_code == 200
    return str(page.text)


def test_the_commentary_page_shows_the_hook_our_lines_the_streamers_speech_and_the_cards(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)

    html = page_of(env, clip_id)

    assert 'id="commentary-script"' in html
    assert "He walked into the bank with no plan" in html  # the hook
    assert "Step one: drive straight into the bank." in html
    assert 'class="line ours spoken"' in html
    assert 'class="line ours callout"' in html
    assert 'class="line streamer"' in html
    assert "no way bro" in html  # the streamer's own words, from the clip transcript
    assert "MEANWHILE..." in html  # the card


def test_the_commentary_page_lists_each_used_clip_with_its_twitch_link_score_rank_and_range(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)

    html = page_of(env, clip_id)

    assert 'id="commentary-clips"' in html
    assert 'href="https://clips.twitch.tv/CaseohCookedFixture-AbC123-1-1"' in html
    assert 'href="https://clips.twitch.tv/SpeedLostSaveFixture-DeF456-1-1"' in html
    assert "CaseOh" in html and "IShowSpeed" in html
    assert "3.0–17.0 s" in html and "2.0–14.0 s" in html  # the excerpt ranges
    assert "score 5.0" in html
    assert "rank 1" in html and "rank 2" in html


def test_the_twitch_link_is_built_from_the_clip_id_never_the_stored_url(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)
    env.conn.execute("UPDATE story_candidates SET url = 'https://evil.example/x'")

    html = page_of(env, clip_id)

    assert "evil.example" not in html


def test_the_commentary_page_shows_the_clips_first_figures(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    html = page_of(env, clip_id)

    assert 'id="commentary-figures"' in html
    assert "93%" in html  # the share of runtime that is clip
    assert "3.6 s" in html  # the longest gap between our lines


def test_the_commentary_page_shows_the_days_trending_streamers(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)

    html = page_of(env, clip_id)

    assert 'id="commentary-ranking"' in html
    ranking = html[html.index('id="commentary-ranking"') :]
    assert ranking.index("Kai Cenat") < ranking.index("CaseOh") < ranking.index("IShowSpeed")
    assert "pinned" in ranking


def test_the_commentary_page_shows_the_thumbnail_and_the_checklist(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)

    html = page_of(env, clip_id)

    assert f'src="/media/clip/{clip_id}/1/thumb"' in html
    assert 'id="commentary-checklist"' in html
    for item in ("Facts match the clips", "Nothing sensitive", "Credit lines are right"):
        assert item in html


def test_the_checklist_is_not_required_to_approve(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    client: Any = env.client()
    token = login(client)

    response = client.post(f"/clip/{clip_id}/approve", data={"csrf_token": token, "version": "1"})

    assert response.status_code == 303
    assert env.status(clip_id) == "approved"


def test_untrusted_clip_text_is_escaped(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    env.conn.execute("UPDATE story_candidates SET title = '<script>alert(1)</script>'")
    env.conn.execute("UPDATE streamer_rankings SET broadcaster_name = '<b>bold</b>'")

    html = page_of(env, clip_id)

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<b>bold</b>" not in html


def test_the_hook_our_lines_the_cards_and_the_streamers_words_are_escaped(
    env: Env, tmp_path: Path
) -> None:
    import json

    clip_id = commentary_short(env, tmp_path)
    script = json.loads(
        env.conn.execute(
            "SELECT script FROM commentary_stories WHERE clip_id = ?", (clip_id,)
        ).fetchone()[0]
    )
    script["lines"][1]["text"] = "<s>line</s>"
    script["cards"][0]["text"] = "<u>card</u>"
    env.conn.execute(
        "UPDATE commentary_stories SET hook = '<i>hook</i>', script = ? WHERE clip_id = ?",
        (json.dumps(script), clip_id),
    )
    for path in env.media_root.rglob("transcript.json"):
        transcript = json.loads(path.read_text())
        for segment in transcript["segments"]:
            segment["text"] = segment["text"].replace("bro", "<img src=x>")
        path.write_text(json.dumps(transcript))

    html = page_of(env, clip_id)

    for raw, escaped in [
        ("<i>hook</i>", "&lt;i&gt;hook&lt;/i&gt;"),
        ("<s>line</s>", "&lt;s&gt;line&lt;/s&gt;"),
        ("<u>card</u>", "&lt;u&gt;card&lt;/u&gt;"),
        ("<img src=x>", "&lt;img src=x&gt;"),
    ]:
        assert raw not in html
        assert escaped in html


def test_the_reviewers_note_and_a_failed_requests_error_are_escaped(
    env: Env, tmp_path: Path
) -> None:
    clip_id = commentary_short(env, tmp_path)
    env.conn.execute(
        "INSERT INTO commentary_regenerations (clip_id, job_id, from_version, note, status,"
        " error, created_at, updated_at) VALUES (?, 1, 1, 'x', 'failed', '<q>err</q>', 't', 't')",
        (clip_id,),
    )

    failed = page_of(env, clip_id)
    env.conn.execute(
        "INSERT INTO commentary_regenerations (clip_id, job_id, from_version, note, status,"
        " created_at, updated_at) VALUES (?, 1, 1, '<em>note</em>', 'queued', 't2', 't2')",
        (clip_id,),
    )
    env.conn.execute("UPDATE clips SET status = 're_rendering' WHERE id = ?", (clip_id,))
    running = page_of(env, clip_id)

    assert 'id="regenerate-failed"' in failed
    assert "<q>err</q>" not in failed and "&lt;q&gt;err&lt;/q&gt;" in failed
    assert 'id="regenerate-running"' in running
    assert "<em>note</em>" not in running and "&lt;em&gt;note&lt;/em&gt;" in running


def test_an_unreadable_story_still_loads_the_page(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    env.conn.execute(
        "UPDATE commentary_stories SET script = 'not json', excerpts = '{', guardrails = '[1]'"
    )

    html = page_of(env, clip_id)

    assert 'id="commentary-script"' in html
    assert "He walked into the bank with no plan" in html


def test_queue_cards_mark_a_commentary_short(env: Env, tmp_path: Path) -> None:
    clip_id = commentary_short(env, tmp_path)
    ordinary = env.clip()
    client: Any = env.client()
    login(client)

    html = str(client.get("/queue").text)

    card = html[html.index(f'data-clip-id="{clip_id}"') :].split("</a>")[0]
    other = html[html.index(f'data-clip-id="{ordinary}"') :].split("</a>")[0]
    assert 'class="badge commentary"' in card
    assert "commentary" not in other


def test_an_ordinary_clip_page_has_no_commentary_sections(env: Env) -> None:
    clip_id = env.clip()

    html = page_of(env, clip_id)

    for marker in (
        "commentary-script",
        "commentary-clips",
        "commentary-figures",
        "commentary-ranking",
        "commentary-checklist",
        "regenerate",
    ):
        assert marker not in html
    assert 'id="source-link"' in html  # the source link stays
