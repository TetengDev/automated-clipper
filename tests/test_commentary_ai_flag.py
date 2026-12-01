"""The AI flags of a commentary Short's render sidecar (CLP-148, spec "AI disclosure flag").

The summary EDL may name its `narration`. Two questions are kept apart:

- `requires_ai_label`: whether the platforms' AI disclosure flag must be set. Generic TTS
  narration (Kokoro, a stock voice) does not need it; a cloned real voice, an AI hook voice
  or generated footage does.
- `has_ai_elements`: whether the clip has any AI element at all, which campaign AI bans read.
  Any narration counts, so a commentary Short never passes an AI ban.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from clipper.edl import has_ai_elements, parse_edl, requires_ai_label
from clipper.metadata import PLATFORMS, build_post_metadata, derive_variants

BASE = {"source": {"path": "clips/1/v1.mp4", "in_s": 0, "out_s": 30}}
GENERIC = {"kind": "generic_tts", "engine": "kokoro-onnx", "voice": "am_fenrir"}
CLONED = {"kind": "cloned_voice", "engine": "some-cloner", "voice": "owner"}
DISCLOSURE = {
    "tiktok": "is_aigc",
    "instagram": "is_ai_generated",
    "facebook": "is_ai_generated",
    "youtube": "contains_synthetic_media",
}


def _variants():
    return derive_variants("CaseOh gets cooked in GTA 6", "What a run", ["#gta6", "#caseoh", "#a"])


def test_narration_is_optional_and_left_out_of_the_props_when_unset() -> None:
    edl = parse_edl(BASE)
    assert edl.narration is None
    assert "narration" not in edl.to_props()  # clip props stay as they were


def test_generic_tts_narration_round_trips() -> None:
    edl = parse_edl({**BASE, "narration": GENERIC})
    assert edl.to_props()["narration"] == GENERIC
    assert parse_edl(edl.to_props()) == edl


def test_generic_tts_counts_as_an_ai_element_but_needs_no_label() -> None:
    edl = parse_edl({**BASE, "narration": GENERIC})
    assert has_ai_elements(edl) is True
    assert requires_ai_label(edl) is False


def test_a_cloned_voice_needs_the_label() -> None:
    edl = parse_edl({**BASE, "narration": CLONED})
    assert has_ai_elements(edl) is True
    assert requires_ai_label(edl) is True


def test_an_ai_hook_voice_still_needs_the_label_next_to_generic_narration() -> None:
    edl = parse_edl({**BASE, "narration": GENERIC, "hook": {"text": "Watch", "ai_generated": True}})
    assert requires_ai_label(edl) is True


def test_generated_footage_still_needs_the_label() -> None:
    edl = parse_edl(
        {
            "source": {"path": "a.mp4", "in_s": 0, "out_s": 30},
            "narration": GENERIC,
            "segments": [{"in_s": 0, "out_s": 10}, {"in_s": 20, "out_s": 30, "ai_generated": True}],
        }
    )
    assert requires_ai_label(edl) is True


def test_no_narration_no_label() -> None:
    assert requires_ai_label(parse_edl(BASE)) is False
    assert has_ai_elements(parse_edl(BASE)) is False


@pytest.mark.parametrize(
    "narration",
    [
        {"kind": "something_else", "engine": "kokoro-onnx", "voice": "am_fenrir"},
        {"kind": "generic_tts", "engine": "kokoro-onnx"},
        {**GENERIC, "label": False},  # no field may switch a label off
        {**GENERIC, "engine": ""},
    ],
)
def test_an_unknown_narration_shape_is_rejected(narration: dict) -> None:
    with pytest.raises(ValidationError):
        parse_edl({**BASE, "narration": narration})


@pytest.mark.parametrize("platform", PLATFORMS)
def test_generic_tts_sends_no_disclosure_flag(platform: str) -> None:
    edl = parse_edl({**BASE, "narration": GENERIC})
    meta = build_post_metadata(_variants(), platform, edl=edl)
    assert meta.flags[DISCLOSURE[platform]] is False


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_cloned_voice_sends_the_disclosure_flag(platform: str) -> None:
    edl = parse_edl({**BASE, "narration": CLONED})
    meta = build_post_metadata(_variants(), platform, edl=edl)
    assert meta.flags[DISCLOSURE[platform]] is True
