"""CommentaryShort props (CLP-148a): `clipper.commentary.render_plan`.

Everything here is pure: the story, its voice track (the CLP-147 artifact contract, a
committed fixture) and the streamer transcripts go in, the composition props, the summary
EDL and the SFX plan come out. No ffmpeg, no Remotion.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from clipper.commentary import render_plan as rp
from clipper.edl import FPS, frames, parse_edl, requires_ai_label
from clipper.pipeline.quality import edl_reasons

REPO = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "commentary"
SCHEMA_FILE = REPO / "render" / "schema" / "commentary.schema.json"


def _story_json() -> dict[str, Any]:
    return json.loads((FIXTURE / "story.json").read_text())


def _voice() -> rp.VoiceTrack:
    raw = (FIXTURE / "voice" / "v1" / "voice.json").read_bytes()
    return rp.parse_voice(raw, runtime_s=28.0)


def _streamer_words(start: float, text: str, step: float = 0.35) -> tuple[rp.SourceWord, ...]:
    return tuple(
        rp.SourceWord(w, round(start + i * step, 3), round(start + i * step + 0.3, 3))
        for i, w in enumerate(text.split())
    )


def _story(**over: Any) -> rp.StoryInput:
    raw = _story_json()
    excerpts = [
        rp.ExcerptInput(
            clip_id=c["clip_id"],
            start_s=c["start_s"],
            end_s=c["end_s"],
            at_s=c["at_s"],
            login=c["login"],
            source_kind=c["source_kind"],
            words=_streamer_words(c["start_s"] + 0.2, "did you see that bro no way " * 6),
        )
        for c in raw["clips"]
    ]
    fields: dict[str, Any] = {
        "hook": raw["hook"],
        "hook_type": raw["format"]["hook_type"],
        "runtime_s": raw["runtime_s"],
        "cards": tuple(rp.CardInput(**c) for c in raw["script"]["cards"]),
        "excerpts": tuple(excerpts),
    }
    fields.update(over)
    return rp.StoryInput(**fields)


BRAND = rp.Brand(
    watermark=True, text="@RandomGaming-f3w", icon="brand/icon.png", channel="Random Gaming"
)


def _plan(**over: Any) -> rp.ShortPlan:
    return rp.plan_short(
        over.pop("story", _story()),
        over.pop("voice", _voice()),
        over.pop("palette", "yellow"),
        over.pop("brand", BRAND),
        narration_src="narration.wav",
        **over,
    )


# --- the schema -------------------------------------------------------------------------------


def test_committed_schema_matches_model() -> None:
    """Regenerate with:
    uv run python -m clipper.commentary.render_plan > render/schema/commentary.schema.json
    """
    assert SCHEMA_FILE.read_text() == rp.dump_json_schema()


def _fixture_plan() -> rp.ShortPlan:
    """The plan the vitest fixture holds: the fixture story with one face zoom (in clip 1)
    and its callout in the upper slot, so ajv and `zoomErrors` check real Python output."""
    zoom = rp.Zoom(
        start_frame=540, duration_frames=42, ease_in_frames=8, ease_out_frames=7,
        scale=1.6, tx_px=-209.26, ty_px=-17.05,
        face=rp.FaceBox(x=0.3078, y=0.1723, w=0.2516, h=0.1415),
    )  # fmt: skip
    return _plan(zooms=(zoom,), callout_slots={0: "upper"})


def test_the_vitest_fixture_is_this_plan() -> None:
    """render/test/fixtures/commentary/plan.json is what the TypeScript side validates.
    Regenerate it with the snippet in render/test/commentary.test.ts."""
    committed = json.loads((REPO / "render/test/fixtures/commentary/plan.json").read_text())
    assert committed == _fixture_plan().props.model_dump(mode="json")
    assert committed["zooms"] and committed["callouts"][0]["slot"] == "upper"


def test_props_round_trip_through_json() -> None:
    props = _plan().props
    again = rp.parse_props(json.dumps(props.model_dump(mode="json")))
    assert again == props


def test_props_reject_a_gap_in_the_timeline() -> None:
    data = _plan().props.model_dump(mode="json")
    data["segments"][1]["at_s"] += 0.5
    with pytest.raises(ValidationError, match="segments must follow each other"):
        rp.parse_props(json.dumps(data))


def test_props_reject_segments_that_do_not_fill_the_short() -> None:
    data = _plan().props.model_dump(mode="json")
    data["duration_s"] = 30.0
    with pytest.raises(ValidationError, match="fill the Short"):
        rp.parse_props(json.dumps(data))


def test_props_reject_an_end_card_that_is_not_at_the_end() -> None:
    data = _plan().props.model_dump(mode="json")
    data["end_card"]["start_s"] = 10.0
    with pytest.raises(ValidationError, match="end card"):
        rp.parse_props(json.dumps(data))


def test_props_reject_a_public_path_that_escapes() -> None:
    data = _plan().props.model_dump(mode="json")
    data["narration"] = "../../etc/passwd"
    with pytest.raises(ValidationError):
        rp.parse_props(json.dumps(data))


@pytest.mark.parametrize(
    "where",
    [
        ("segments", 0, "src"),
        ("sfx", 0, "src"),
        ("watermark", "icon"),
        ("end_card", "icon"),
    ],
    ids=["clip", "sfx", "watermark", "end-card"],
)
def test_every_public_path_rejects_dot_dot_like_validate_ts(where: tuple[Any, ...]) -> None:
    """validate.ts checks the narration, clip, SFX, watermark and end card paths: so does
    the model."""
    data = _plan().props.model_dump(mode="json")
    node: Any = data
    for key in where[:-1]:
        node = node[key]
    node[where[-1]] = "a/../../b.png"
    with pytest.raises(ValidationError, match="'..' segments"):
        rp.parse_props(json.dumps(data))


# --- the voice track (CLP-147 contract) ---------------------------------------------------------


def test_the_contract_fixture_parses() -> None:
    voice = _voice()
    assert voice.engine == "kokoro-onnx" and voice.voice == "am_fenrir"
    spoken = [line for line in voice.lines if line.kind == "spoken"]
    assert len(spoken) == 8 and all(line.words for line in spoken)
    callouts = [line for line in voice.lines if line.kind == "callout"]
    assert [c.text for c in callouts] == ["NO MASK?!"] and callouts[0].words == ()


def test_a_voice_track_of_another_length_is_rejected() -> None:
    raw = (FIXTURE / "voice" / "v1" / "voice.json").read_bytes()
    with pytest.raises(rp.InvalidVoice, match="28.0 s"):
        rp.parse_voice(raw, runtime_s=31.0)


@pytest.mark.parametrize(
    "change",
    [
        {"schema": 2},
        {"lines": "nope"},
        {"duration_s": "28"},
    ],
)
def test_a_malformed_voice_track_is_rejected(change: dict[str, Any]) -> None:
    raw = json.loads((FIXTURE / "voice" / "v1" / "voice.json").read_text())
    raw.update(change)
    with pytest.raises(rp.InvalidVoice):
        rp.parse_voice(json.dumps(raw), runtime_s=28.0)


def test_unknown_contract_fields_are_ignored() -> None:
    raw = json.loads((FIXTURE / "voice" / "v1" / "voice.json").read_text())
    raw["new_field_from_clp_147"] = {"x": 1}
    assert rp.parse_voice(json.dumps(raw), runtime_s=28.0).voice == "am_fenrir"


# --- palette and hook ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("recent", "chosen"),
    [
        ([], "yellow"),  # nothing used yet: the first in order
        (["yellow"], "cyan"),
        (["cyan", "yellow"], "purple"),  # newest first; purple never used
        (["purple", "cyan", "yellow"], "yellow"),  # all used: least recently
        (["yellow", "purple", "cyan", "yellow"], "cyan"),
        ([None, "bogus", "cyan"], "yellow"),  # stories without a palette do not count
    ],
)
def test_palette_is_the_least_recently_used(recent: list[str | None], chosen: str) -> None:
    assert rp.choose_palette(recent) == chosen


def test_the_three_brand_palettes() -> None:
    assert set(rp.PALETTES) == {"yellow", "cyan", "purple"}
    assert rp.PALETTES["yellow"].accent == "#FFD400"


@pytest.mark.parametrize(
    ("hook_type", "style"),
    [
        ("question", "question"),
        ("quote", "quote"),
        ("stakes", "stakes"),
        ("bold_claim", "stakes"),
        ("numbers", "stakes"),
        ("something_new", "stakes"),
    ],
)
def test_hook_type_maps_onto_a_hook_card_style(hook_type: str, style: str) -> None:
    assert rp.hook_style(hook_type) == style


# --- the timeline -------------------------------------------------------------------------------


def test_clips_and_cards_fill_the_short_in_plan_order() -> None:
    segs = _plan().props.segments
    assert [s.kind for s in segs] == ["clip", "card", "clip"]
    assert [(s.at_s, s.duration_s) for s in segs] == [(0.0, 14.0), (14.0, 2.0), (16.0, 12.0)]
    clip = segs[0]
    assert clip.kind == "clip" and clip.src == "clips/0.mp4"
    assert clip.orientation == "vertical"
    assert clip.credit == "Clip: twitch.tv/caseoh_"
    assert segs[1].kind == "card" and segs[1].text == "MEANWHILE..."


def test_a_landscape_clip_is_marked_for_the_blurred_fill() -> None:
    story = _story()
    first = story.excerpts[0]
    landscape = rp.ExcerptInput(**{**first.__dict__, "source_kind": "landscape"})
    plan = _plan(
        story=rp.StoryInput(**{**story.__dict__, "excerpts": (landscape, *story.excerpts[1:])})
    )
    assert plan.props.segments[0].orientation == "landscape"


def test_an_unknown_source_kind_plays_over_the_blurred_fill() -> None:
    story = _story()
    first = story.excerpts[0]
    unknown = rp.ExcerptInput(**{**first.__dict__, "source_kind": None})
    plan = _plan(
        story=rp.StoryInput(**{**story.__dict__, "excerpts": (unknown, *story.excerpts[1:])})
    )
    assert plan.props.segments[0].orientation == "landscape"


def test_segment_frames_add_up_to_the_runtime() -> None:
    props = _plan().props
    total = sum(frames(s.at_s + s.duration_s) - frames(s.at_s) for s in props.segments)
    assert total == frames(props.duration_s) == 28 * FPS


def test_precuts_cover_each_clip_segment() -> None:
    plan = _plan()
    assert [(p.src_index, p.name, p.in_s, p.duration_s) for p in plan.precuts] == [
        (0, "clips/0.mp4", 3.0, 14.0),
        (1, "clips/1.mp4", 2.0, 12.0),
    ]


# --- captions -----------------------------------------------------------------------------------


def test_our_lines_are_yellow_and_timed_by_the_voice() -> None:
    lines = [c for c in _plan().props.captions if c.speaker == "ours"]
    first = lines[0]
    assert first.words[0].text == "Caseoh" and first.words[0].start_s == pytest.approx(0.15)
    assert all(1 <= len(c.words) <= rp.MAX_CAPTION_WORDS for c in lines)
    spoken = sum(len(line.words) for line in _voice().lines)
    assert sum(len(c.words) for c in lines) == spoken


def test_streamer_words_are_shifted_onto_the_short_and_kept_inside_their_clip() -> None:
    plan = _plan()
    streamer = [w for c in plan.props.captions if c.speaker == "streamer" for w in c.words]
    assert streamer, "the streamer is captioned between our lines"
    # The second clip starts at 16.0 on the Short, its excerpt at 2.0 s: a word at 2.2 s
    # of the clip shows at 16.2 s.
    assert any(w.start_s == pytest.approx(16.2) for w in streamer)
    clip_spans = [(s.at_s, s.at_s + s.duration_s) for s in plan.props.segments if s.kind == "clip"]
    for w in streamer:
        assert any(a - 1e-6 <= w.start_s and w.end_s <= b + 1e-6 for a, b in clip_spans)


def test_our_lines_take_the_caption_band_while_shown() -> None:
    captions = _plan().props.captions
    ours = [(c.start_s, c.end_s) for c in captions if c.speaker == "ours"]
    for c in captions:
        if c.speaker == "streamer":
            assert not any(c.start_s < b and c.end_s > a for a, b in ours)


def test_caption_lines_are_sorted_and_never_overlap() -> None:
    captions = _plan().props.captions
    for a, b in zip(captions, captions[1:], strict=False):
        assert a.end_s <= b.start_s + 1e-9


def test_callouts_come_from_the_voice_track() -> None:
    [callout] = _plan().props.callouts
    assert callout.text == "NO MASK?!" and callout.start_s == pytest.approx(12.9)
    assert 0.5 <= callout.duration_s <= rp.CALLOUT_MAX_S


# --- audio --------------------------------------------------------------------------------------


def test_clip_audio_ducks_under_our_spoken_lines_and_the_end_card() -> None:
    props = _plan().props
    assert props.duck.gain == pytest.approx(10 ** (-12 / 20), abs=1e-3)
    spans = [(s.start_s, s.end_s) for s in props.duck.spans]
    assert spans[0] == pytest.approx((0.15, 2.7623))
    assert len(spans) == 9  # 8 spoken lines + the end card
    assert spans[-1] == pytest.approx((26.5, 28.0))


def test_sfx_density_is_five_to_seven_per_ten_seconds() -> None:
    events = _plan().props.sfx
    times = [e.at_s for e in events]
    assert times == sorted(times)
    for start in (0.0, 10.0):
        count = sum(1 for t in times if start <= t < start + 10.0)
        assert 5 <= count <= 7, (start, count)
    tail = sum(1 for t in times if t >= 20.0)  # an 8 s window: same rate
    assert 4 <= tail <= 6
    assert len(times) / 28.0 * 10 == pytest.approx(6, abs=1)


def test_sfx_mark_each_cut_and_callout() -> None:
    props = _plan().props
    events = props.sfx
    for seg in props.segments[1:]:
        assert any(
            e.src == "sfx/whoosh.wav" and abs(e.at_s - (seg.at_s - 0.1)) < 1e-6 for e in events
        )
    assert any(e.src == "sfx/pop.wav" and abs(e.at_s - 12.9) < 1e-6 for e in events)


def test_sfx_sit_under_the_narration() -> None:
    props = _plan().props
    spans = [(s.start_s, s.end_s) for s in props.duck.spans]
    for e in props.sfx:
        under = any(a <= e.at_s < b for a, b in spans)
        assert e.volume <= rp.SFX_GAIN[e.src] * (rp.SFX_UNDER_VOICE if under else 1) + 1e-9


def test_sfx_are_spaced_and_end_before_the_short_does() -> None:
    times = [e.at_s for e in _plan().props.sfx]
    assert all(b - a >= rp.SFX_MIN_SPACING_S - 1e-9 for a, b in zip(times, times[1:], strict=False))
    assert all(0 <= t <= 28.0 - 0.5 for t in times)


def _zoom(start_frame: int = 300, **over: Any) -> rp.Zoom:
    fields: dict[str, Any] = {
        "start_frame": start_frame,
        "duration_frames": 42,
        "ease_in_frames": 8,
        "ease_out_frames": 7,
        "scale": 1.6,
        "tx_px": -209.26,
        "ty_px": -17.05,
        "face": rp.FaceBox(x=0.3078, y=0.1723, w=0.2516, h=0.1415),
    }
    return rp.Zoom(**{**fields, **over})


def test_each_zoom_punches_in_with_a_whoosh() -> None:
    events = _plan(zooms=(_zoom(150), _zoom(600))).props.sfx
    for start in (5.0, 20.0):
        assert any(e.src == rp.WHOOSH and abs(e.at_s - start) < 1e-6 for e in events), start


def test_zoom_whooshes_keep_five_to_seven_sfx_per_ten_seconds() -> None:
    zooms = (_zoom(100), _zoom(200), _zoom(290), _zoom(500), _zoom(600), _zoom(700))
    times = [e.at_s for e in _plan(zooms=zooms).props.sfx]
    for start in (0.0, 10.0):
        count = sum(1 for t in times if start <= t < start + 10.0)
        assert 5 <= count <= 7, (start, count)


def test_a_zoom_whoosh_outranks_the_filler_clicks() -> None:
    plain = _plan().props.sfx
    clicks = [e.at_s for e in plain if e.src == rp.CLICK and 20.0 <= e.at_s < 26.0]
    assert clicks  # the window is filled with clicks today
    t = clicks[0]
    events = _plan(zooms=(_zoom(round(t * FPS)),)).props.sfx
    assert any(e.src == rp.WHOOSH and abs(e.at_s - round(t * FPS) / FPS) < 1e-6 for e in events)


def test_a_zoom_whoosh_wins_over_a_callout_pop_next_to_it() -> None:
    """Within SFX_MIN_SPACING_S of each other a cut's whoosh beats a zoom's, and a zoom's
    beats a callout's pop."""
    events = rp.plan_sfx(
        runtime_s=30.0, cuts=[10.0], callouts=[14.9], cards=[], end_card_s=None, fills=[],
        under=[], zooms=[10.0, 15.0],
    )  # fmt: skip
    at = {round(e.at_s, 3): e.src for e in events}
    assert at[9.9] == rp.WHOOSH and 10.0 not in at  # the cut's whoosh
    assert at[15.0] == rp.WHOOSH and 14.9 not in at  # the zoom's, not the pop
    for start in (0.0, 10.0, 20.0):
        count = sum(1 for e in events if start <= e.at_s < start + 10.0)
        assert 5 <= count <= 7, (start, count)


def test_the_zooms_are_in_the_props_in_time_order() -> None:
    props = _plan(zooms=(_zoom(600), _zoom(150))).props
    assert [z.start_frame for z in props.zooms] == [150, 600]


def test_a_callout_can_move_to_the_upper_slot() -> None:
    props = _plan(callout_slots={0: "upper"}).props
    assert [c.slot for c in props.callouts] == ["upper"]
    assert [c.slot for c in _plan().props.callouts] == ["middle"]


def test_props_stored_before_face_zooms_still_validate() -> None:
    data = _plan().props.model_dump(mode="json")
    del data["zooms"]
    for c in data["callouts"]:
        del c["slot"]
    props = rp.parse_props(json.dumps(data))
    assert props.zooms == () and [c.slot for c in props.callouts] == ["middle"]


@pytest.mark.parametrize(
    ("zooms", "message"),
    [
        ((_zoom(400),), "inside one clip segment"),  # 400-442 runs from clip 0 into the card
        ((_zoom(460),), "inside one clip segment"),  # in the card
        ((_zoom(300), _zoom(320)), "must not overlap"),
        ((_zoom(600), _zoom(300)), "must not overlap"),
        ((_zoom(300, ease_in_frames=30, ease_out_frames=20),), "eases"),
        ((_zoom(50),), "under the hook card"),  # the hook card covers frames 0-60
        ((_zoom(760),), "end card"),  # 760-802 runs into the end card (795)
    ],
)
def test_props_reject_a_zoom_off_its_clip(zooms: tuple[rp.Zoom, ...], message: str) -> None:
    data = _plan().props.model_dump(mode="json")
    data["zooms"] = [z.model_dump(mode="json") for z in zooms]
    with pytest.raises(ValidationError, match=message):
        rp.parse_props(json.dumps(data))


def test_props_reject_an_upper_callout_under_the_hook_card() -> None:
    data = _plan().props.model_dump(mode="json")
    data["callouts"][0].update(start_s=1.0, slot="upper")
    with pytest.raises(ValidationError, match="upper callout"):
        rp.parse_props(json.dumps(data))
    data["callouts"][0]["slot"] = "middle"
    rp.parse_props(json.dumps(data))


def test_the_plan_is_deterministic() -> None:
    assert _plan().props == _plan().props


# --- overlays -----------------------------------------------------------------------------------


def test_end_card_overlays_the_last_one_and_a_half_seconds() -> None:
    card = _plan().props.end_card
    assert card is not None
    assert card.start_s == pytest.approx(26.5) and card.duration_s == pytest.approx(1.5)
    assert card.channel == "Random Gaming" and card.icon == "brand/icon.png"


def test_watermark_moves_every_eight_seconds_when_enabled() -> None:
    mark = _plan().props.watermark
    assert mark is not None and mark.interval_s == 8.0 and mark.text == "@RandomGaming-f3w"


def test_no_watermark_when_the_channel_turns_it_off() -> None:
    brand = rp.Brand(watermark=False, text="@x", icon="brand/icon.png", channel="X")
    assert _plan(brand=brand).props.watermark is None


def test_hook_card_opens_the_short() -> None:
    hook = _plan().props.hook
    assert hook is not None
    assert hook.text == "He walked into the bank with no plan"
    assert hook.style == "stakes" and hook.duration_s == pytest.approx(2.0)


def test_palette_is_carried_in_the_props() -> None:
    assert _plan(palette="purple").props.palette.name == "purple"


# --- the summary EDL (render sidecar) ----------------------------------------------------------


def test_summary_edl_is_a_valid_edl_over_the_shorts_own_video() -> None:
    plan = _plan()
    edl = rp.summary_edl(plan, video="clips/1/v1.mp4", voice=_voice())
    again = parse_edl(edl.to_props())
    assert again.source.path == "clips/1/v1.mp4"
    assert (again.source.in_s, again.source.out_s) == (0.0, 28.0)
    assert again.hook is not None and again.hook.ai_generated is False
    starts = [w.start_s for w in again.words]
    assert starts == sorted(starts) and len(starts) > 60
    assert again.narration is not None and again.narration.kind == "generic_tts"
    assert requires_ai_label(again) is False


def test_an_unknown_tts_engine_counts_as_a_cloned_voice() -> None:
    """Never default a narration to 'no label': only allowlisted generic engines skip it."""
    voice = _voice().model_copy(update={"engine": "voice-cloner"})
    edl = rp.summary_edl(_plan(), video="clips/1/v1.mp4", voice=voice)
    assert edl.narration is not None and edl.narration.kind == "cloned_voice"
    assert requires_ai_label(edl) is True


PINNED = "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"


@pytest.mark.parametrize(
    ("update", "kind"),
    [
        ({}, "generic_tts"),
        ({"voice": "af_heart"}, "generic_tts"),
        ({"engine": "voice-cloner"}, "cloned_voice"),
        ({"voices_sha256": "0" * 64}, "cloned_voice"),
        ({"voices_sha256": None}, "cloned_voice"),
        ({"voice": "owner_clone"}, "cloned_voice"),
        ({"engine": "voice-cloner", "voices_sha256": "f" * 64}, "cloned_voice"),
    ],
)
def test_only_a_stock_voice_of_the_pinned_kokoro_file_is_generic(
    update: dict[str, Any], kind: str
) -> None:
    voice = _voice()
    assert voice.voices_sha256 == PINNED
    assert rp.narration_kind(voice.model_copy(update=update)) == kind


def test_a_short_without_any_caption_word_plans_with_no_captions() -> None:
    voice = _voice()
    silent = voice.model_copy(
        update={"lines": tuple(line.model_copy(update={"words": ()}) for line in voice.lines)}
    )
    story = _story()
    mute = story.excerpts
    story = _story(excerpts=tuple(e.__class__(**{**e.__dict__, "words": ()}) for e in mute))
    plan = _plan(story=story, voice=silent)
    assert plan.props.captions == ()


def test_lines_the_voicing_moved_to_overlap_by_a_tenth_still_plan() -> None:
    """CLP-147 may move an overrunning line earlier, up to 0.1 s over the previous one."""
    voice = _voice()
    spoken = [i for i, line in enumerate(voice.lines) if line.kind == "spoken"]
    first, second = spoken[1], spoken[2]
    lines = list(voice.lines)
    overlap = lines[first].end_s - 0.1 - lines[second].start_s

    def moved(line: Any) -> Any:
        words = tuple(
            w.model_copy(update={"start_s": w.start_s + overlap, "end_s": w.end_s + overlap})
            for w in line.words
        )
        return line.model_copy(
            update={
                "start_s": line.start_s + overlap,
                "end_s": line.end_s + overlap,
                "words": words,
            }
        )

    lines[second] = moved(lines[second])
    assert lines[second].start_s == pytest.approx(lines[first].end_s - 0.1)
    moved_voice = voice.model_copy(update={"lines": tuple(lines)})
    plan = _plan(voice=moved_voice)
    props = rp.parse_props(plan.props.model_dump_json())
    ours = [c for c in props.captions if c.speaker == "ours"]
    assert all(a.end_s <= b.start_s for a, b in zip(ours, ours[1:], strict=False))
    # The sidecar's EDL takes the overlapping words, and the EDL gates pass it.
    edl = rp.summary_edl(plan, video="clips/1/v1.mp4", voice=moved_voice)
    starts = [w.start_s for w in edl.words]
    assert starts == sorted(starts)
    assert edl_reasons(edl, starts_on_cut=False, speech_start_max_s=0.3) == []


@pytest.mark.parametrize("off", [0.5, -0.5, 0.03])
def test_a_runtime_that_does_not_match_its_clips_and_cards_is_rejected(off: float) -> None:
    """The snap only absorbs rounding: it never stretches or cuts the last clip."""
    with pytest.raises(ValueError, match="does not match its clips and cards"):
        _plan(story=_story(runtime_s=28.0 + off))


def test_unrounded_excerpt_times_still_fill_the_short_exactly() -> None:
    """Scripting stores the runtime from unrounded excerpt times; the props carry 3 dp.
    The last segment is snapped to the runtime, so every plan validates."""
    rng = random.Random(148)  # noqa: S311 - test data, not security
    raw = _story_json()
    voice = _voice()
    for _ in range(2000):
        excerpts = []
        for c in raw["clips"]:
            start = rng.uniform(0.0, 20.0)
            excerpts.append(
                rp.ExcerptInput(
                    clip_id=c["clip_id"], start_s=start, end_s=start + rng.uniform(3.0, 13.0),
                    at_s=0.0, login=c["login"], source_kind=c["source_kind"], words=(),
                )
            )  # fmt: skip
        cards = tuple(
            rp.CardInput("MEANWHILE...", rng.randint(-1, 1), rng.uniform(1.0, 2.5))
            for _ in range(rng.randint(0, 2))
        )
        story = _story(excerpts=tuple(excerpts), cards=cards, runtime_s=0.0)
        runtime = sum(d for *_, d in rp._timeline(story))
        story = _story(excerpts=tuple(excerpts), cards=cards, runtime_s=runtime)
        props = _plan(story=story, voice=voice).props
        t = 0.0
        for seg in props.segments:
            assert seg.at_s == pytest.approx(t, abs=1e-9)
            t = round(seg.at_s + seg.duration_s, 3)
        assert abs(t - props.duration_s) <= 1e-3
        rp.parse_props(props.model_dump_json())


def test_speech_start_is_our_first_word_or_the_streamers() -> None:
    assert _plan().speech_start_s == pytest.approx(0.15)
