"""The custom thumbnail's plan (CLP-148b): `clipper.commentary.thumb`.

Pure: the stored story (its `thumb_text`, hook and excerpts with their loudness peaks)
goes in; the `CommentaryThumb` props and the source moment of the background frame come
out. No ffmpeg, no Remotion. The JSON fixtures under render/test/fixtures/thumb are
validated here and by vitest (render/test/thumb.test.ts), so both sides agree.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from clipper.commentary import render_plan as rp
from clipper.commentary import thumb

REPO = Path(__file__).resolve().parents[1]
SCHEMA_FILE = REPO / "render" / "schema" / "commentary_thumb.schema.json"
FIXTURES = REPO / "render" / "test" / "fixtures" / "thumb"


def _excerpt(start: float, end: float, peaks: tuple[tuple[float, float], ...] = (), **kw: Any):
    fields: dict[str, Any] = {
        "clip_id": "c",
        "start_s": start,
        "end_s": end,
        "at_s": 0.0,
        "login": "caseoh_",
        "source_kind": "vertical",
        "peaks": peaks,
    }
    return rp.ExcerptInput(**{**fields, **kw})


def _story(*excerpts: rp.ExcerptInput, hook: str = "He walked into the bank with no plan"):
    return rp.StoryInput(
        hook=hook, hook_type="bold_claim", runtime_s=28.0, cards=(), excerpts=tuple(excerpts)
    )


# --- the words --------------------------------------------------------------------------------


def test_the_scripts_thumbnail_words_are_used_when_present() -> None:
    assert thumb.thumb_words("Five Cops Behind", "He walked into the bank") == "Five Cops Behind"


@pytest.mark.parametrize(
    ("hook", "words"),
    [
        ("Can Kai Cenat really outrun five cop cars?", "Can Kai Cenat really"),
        ("Wait, what?", "Wait what"),
        ("He walked into the bank with no plan", "He walked"),
        ("Zero flight hours!", "Zero flight hours"),
        ('"I am so cooked," he said', "I am so cooked"),
        ("He said — no way", "He said no way"),
        ("Unbelievable extraordinary escapeartistry tonight", ""),
        ("Supercalifragilisticexpialidocious run", ""),
        ("Unbelievable!", ""),
        ("   ", ""),
    ],
)
def test_without_thumbnail_words_the_first_words_of_the_hook_are_used(
    hook: str, words: str
) -> None:
    """2-4 whole words from the start of the hook, at most 24 characters: each word loses
    its leading and trailing punctuation and quotes, trailing filler words ("the", "into")
    go while more than 2 words are left, and no word is ever cut. With no such run there
    are no words (the frame grab stays the thumbnail)."""
    assert thumb.thumb_words("", hook) == words


def test_stored_thumbnail_words_off_the_rules_fall_back_to_the_hook() -> None:
    assert thumb.thumb_words("way too many words for one thumbnail", "Wait, what?") == "Wait what"
    assert thumb.thumb_words(None, "Wait, what?") == "Wait what"


# --- the background frame ----------------------------------------------------------------------


def test_a_peak_outside_the_used_excerpt_is_dropped() -> None:
    story = _story(_excerpt(3.0, 17.0, ((1.0, -5.0), (10.0, -12.0), (18.0, -3.0))))
    assert thumb.frame_moment(story) == (0, 9.8)


def test_the_loudest_peak_inside_any_used_excerpt_wins() -> None:
    story = _story(
        _excerpt(3.0, 17.0, ((10.0, -12.0),)),
        _excerpt(2.0, 14.0, ((5.0, -8.0), (13.0, -9.0))),
    )
    assert thumb.frame_moment(story) == (1, 4.8)


def test_a_peak_at_the_excerpts_end_is_outside_it() -> None:
    story = _story(_excerpt(3.0, 17.0, ((17.0, -1.0), (4.0, -20.0))))
    assert thumb.frame_moment(story) == (0, 3.8)


def test_the_frame_is_taken_just_before_the_peak_inside_the_excerpt() -> None:
    """A loudness peak's time is the end of its 400 ms momentary window: the frame is
    THUMB_PEAK_LEAD_S earlier, but never before the excerpt starts."""
    assert thumb.THUMB_PEAK_LEAD_S == 0.2
    assert thumb.frame_moment(_story(_excerpt(3.0, 17.0, ((3.1, -9.0),)))) == (0, 3.0)
    assert thumb.frame_moment(_story(_excerpt(3.0, 17.0, ((12.0, -9.0),)))) == (0, 11.8)


def test_without_a_usable_peak_the_middle_of_the_first_excerpt_is_used() -> None:
    nan = float("nan")
    story = _story(_excerpt(3.0, 17.0, ((1.0, -5.0), (5.0, nan))), _excerpt(2.0, 14.0))
    assert thumb.frame_moment(story) == (0, 10.0)


# --- the props --------------------------------------------------------------------------------


def _plan(**over: Any) -> thumb.ThumbPlan | None:
    fields: dict[str, Any] = {
        "story": _story(
            _excerpt(3.0, 17.0, ((9.5, -14.0),)),
            _excerpt(2.0, 14.0, ((6.0, -9.0),), source_kind="landscape"),
        ),
        "stored_text": "Five Cops Behind",
        "palette": "cyan",
        "icon": "brand/icon.png",
    }
    return thumb.plan_thumb(**{**fields, **over})


def test_the_plan_frames_the_loudest_moment_in_the_shorts_palette() -> None:
    plan = _plan()
    assert plan is not None
    assert (plan.src_index, plan.at_s) == (1, 5.8)
    assert plan.props.model_dump(mode="json") == {
        "schema_version": 1,
        "frame": thumb.FRAME_PUBLIC,
        "orientation": "landscape",
        "text": "Five Cops Behind",
        "palette": rp.PALETTES["cyan"].model_dump(mode="json"),
        "icon": "brand/icon.png",
    }


def test_a_story_with_no_words_at_all_has_no_thumbnail_plan() -> None:
    assert _plan(stored_text="", story=_story(_excerpt(3.0, 17.0), hook="   ")) is None


def test_committed_schema_matches_model() -> None:
    """Regenerate with:
    uv run python -m clipper.commentary.thumb > render/schema/commentary_thumb.schema.json
    """
    assert SCHEMA_FILE.read_text() == thumb.dump_json_schema()


def _fixtures(kind: str) -> list[Path]:
    return sorted((FIXTURES / kind).glob("*.json"))


def test_the_vitest_fixture_is_this_plan() -> None:
    """render/test/fixtures/thumb/valid/plan.json is what the TypeScript side renders."""
    plan = _plan()
    assert plan is not None
    committed = json.loads((FIXTURES / "valid" / "plan.json").read_text())
    assert committed == plan.props.model_dump(mode="json")


def test_there_are_fixtures_on_both_sides() -> None:
    assert _fixtures("valid") and _fixtures("invalid")


@pytest.mark.parametrize("path", _fixtures("valid"), ids=lambda p: p.stem)
def test_valid_fixtures_parse(path: Path) -> None:
    thumb.parse_props(path.read_bytes())


@pytest.mark.parametrize("path", _fixtures("invalid"), ids=lambda p: p.stem)
def test_invalid_fixtures_are_rejected(path: Path) -> None:
    with pytest.raises(ValidationError):
        thumb.parse_props(path.read_bytes())


def test_unreadable_peaks_are_no_peaks() -> None:
    assert rp.parse_peaks("{not json") == ()
    assert rp.parse_peaks('[{"t_s": 1}]') == ()
    assert rp.parse_peaks('{"t_s": 1}') == ()
    assert rp.parse_peaks(None) == ()
    assert rp.parse_peaks('[{"t_s": 1, "lufs": -9}]') == ((1.0, -9.0),)
