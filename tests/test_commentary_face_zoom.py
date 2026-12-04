"""Face zooms for commentary Shorts (CLP-148b part 2): `clipper.commentary.face_zoom`.

Everything here is pure: the planned Short (the fixture story of
`tests/fixtures/commentary`) and its candidates' loudness peaks go in; the zoom moments,
the frames to look for a face in, the zoom geometry and the callout slots come out. The
face detector itself is `clipper.commentary.face_detect` (tests/test_commentary_face_detect.py).

The fixture Short (28 s): clip 0 plays 0-14 s (its excerpt is 3.0-17.0 s of the clip),
a 2 s card, then clip 1 plays 16-28 s (excerpt 2.0-14.0 s). The hook card covers 0-2 s and
the end card 26.5-28 s.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from pathlib import Path

import pytest

from clipper.commentary import face_detect as fd
from clipper.commentary import face_zoom as fz
from clipper.commentary import render_plan as rp
from clipper.edl import FPS, frames
from test_commentary_render_plan import _plan, _story

REPO = Path(__file__).resolve().parents[1]


def _with_peaks(*peaks: tuple[tuple[float, float], ...]) -> rp.StoryInput:
    story = _story()
    excerpts = tuple(
        dataclasses.replace(e, peaks=p) for e, p in zip(story.excerpts, peaks, strict=True)
    )
    return dataclasses.replace(story, excerpts=excerpts)


def _moments(*peaks: tuple[tuple[float, float], ...]) -> list[fz.Moment]:
    story = _with_peaks(*peaks)
    return fz.zoom_moments(story, _plan(story=story))


# --- moments --------------------------------------------------------------------------------


def test_a_peak_inside_an_excerpt_lands_on_the_shorts_timeline() -> None:
    # Clip 0 plays its 3.0-17.0 s from 0 s: a peak at 9.0 s of the clip is at 6.0 s.
    (m,) = _moments(((9.0, -10.0),), ())
    assert m.src_index == 0
    assert m.peak_s == pytest.approx(6.0)
    assert m.orientation == "vertical"


def test_a_zoom_starts_a_quarter_second_before_its_peak_and_lasts_1_4_s() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    assert m.start_frame == frames(6.0 - 0.25)
    assert m.duration_frames == 42


def test_peaks_outside_the_excerpt_are_ignored() -> None:
    # The excerpt is [3.0, 17.0): 2.9 is before it and 17.0 is its end.
    assert _moments(((2.9, -1.0), (17.0, -1.0)), ()) == []


def test_a_peak_in_the_second_clip_is_shifted_by_that_clips_start() -> None:
    # Clip 1 plays its 2.0-14.0 s from 16.0 s: 6.0 s of the clip is 20.0 s.
    (m,) = _moments((), ((6.0, -9.0),))
    assert (m.src_index, m.peak_s) == (1, pytest.approx(20.0))


def test_loudest_peaks_win_and_stay_at_least_3_s_apart() -> None:
    # 6.0 s (loudest), 7.5 s (too close to it), 10.0 s (kept).
    moments = _moments(((9.0, -5.0), (10.5, -6.0), (13.0, -7.0)), ())
    assert [m.peak_s for m in moments] == [pytest.approx(6.0), pytest.approx(10.0)]


def test_no_10_s_window_gets_more_than_3_zooms() -> None:
    # Peaks at 3.0, 6.0, 9.0 and 12.0 s on the Short, louder later: the quietest (3.0 s)
    # would be the fourth inside 3.0-13.0 s.
    clip0 = ((6.0, -9.0), (9.0, -8.0), (12.0, -7.0), (15.0, -6.0))
    moments = _moments(clip0, ())
    assert [round(m.peak_s, 2) for m in moments] == [6.0, 9.0, 12.0]
    starts = [m.peak_s for m in moments]
    assert all(sum(1 for t in starts if a <= t < a + 10) <= 3 for a in starts)


def test_a_zoom_never_falls_in_the_hook_card() -> None:
    # 2.1 s on the Short: the zoom would start at 1.85 s, under the 2 s hook card.
    assert _moments(((5.1, -1.0),), ()) == []
    (m,) = _moments(((5.25, -1.0),), ())  # starts at 2.0 s: just after it
    assert m.start_frame == 60


def test_a_zoom_never_runs_into_the_end_card() -> None:
    # The end card starts at 26.5 s: a peak at 25.5 s would zoom to 26.65 s.
    assert _moments((), ((11.5, -1.0),)) == []
    (m,) = _moments((), ((11.3, -1.0),))  # 25.3 s: ends at 26.45 s
    assert m.start_frame + m.duration_frames <= round(26.5 * FPS)


def test_a_zoom_must_sit_inside_one_clip_segment() -> None:
    # 13.5 s on the Short: the zoom would run past clip 0's end at 14.0 s into the card.
    assert _moments(((16.5, -1.0),), ()) == []
    # 16.1 s: the zoom would start at 15.85 s, still in the card.
    assert _moments((), ((2.1, -1.0),)) == []


def test_five_frames_over_the_zooms_first_second_are_sampled_in_clip_time() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    start = m.start_frame / FPS  # 5.75 s on the Short = 8.75 s of the clip
    expected = [3.0 + start + (i + 0.5) / 5 for i in range(5)]
    assert list(m.sample_times) == pytest.approx(expected, abs=1e-3)  # whole ms


def test_every_frame_looked_at_is_inside_its_excerpt() -> None:
    """The detection child fails on a frame it cannot decode, so it is only ever asked
    for times inside the excerpt: the zooms' samples and the callouts' probes."""
    story = _story()
    for t in [x / 4 for x in range(0, 80)]:
        peaks = ((3.0 + t, -1.0),), ((2.0 + t, -1.0),)
        story = _with_peaks(*peaks)
        plan = _plan(story=story)
        times = [(m.src_index, s) for m in fz.zoom_moments(story, plan) for s in m.sample_times] + [
            (p.src_index, p.time_s) for p in fz.callout_probes(plan)
        ]
        for src_index, s in times:
            e = story.excerpts[src_index]
            assert e.start_s <= s < e.end_s, (t, src_index, s)


def test_a_frame_looked_at_is_never_in_the_last_tenth_of_a_second_of_its_clip() -> None:
    """ffmpeg's input seek gives no frame at a clip's very last frame (the time, sent to
    3 decimals, rounds past it), and the child fails on a missing frame: a time at the
    clip's end is pulled back END_MARGIN_S."""
    plan = _plan()
    clip = fz._clips(plan)[0]  # 0-14 s on the Short, from 3.0 s of its source
    assert fz.source_time(clip, 5.0) == pytest.approx(8.0)
    assert fz.source_time(clip, 14.0) == pytest.approx(17.0 - fz.END_MARGIN_S)
    assert fz.END_MARGIN_S >= 2 / FPS


def test_a_landscape_clip_gives_a_landscape_moment() -> None:
    story = _with_peaks((), ((6.0, -9.0),))
    excerpts = (story.excerpts[0], dataclasses.replace(story.excerpts[1], source_kind=None))
    story = dataclasses.replace(story, excerpts=excerpts)
    (m,) = fz.zoom_moments(story, _plan(story=story))
    assert m.orientation == "landscape"


def test_a_short_without_peaks_has_no_moments() -> None:
    assert _moments((), ()) == []


# --- geometry ------------------------------------------------------------------------------------


def _box(x: float, y: float, w: float, h: float) -> dict[str, float]:
    return {"x": x, "y": y, "w": w, "h": h}


@pytest.mark.parametrize(
    ("orientation", "box", "scale", "tx", "ty"),
    [
        # The studio's approved Shorts (remotion/src/props_<stem>.json): their face boxes and
        # scales give back their translations.
        ("landscape", _box(0.0814, 0.4909, 0.0343, 0.061), 4.5, 58.79, -1112.99),  # b1203-speed
        ("landscape", _box(0.0746, 0.5003, 0.0417, 0.0741), 4.5, 73.29, -1154.97),
        ("vertical", _box(0.3078, 0.1723, 0.2516, 0.1415), 1.6, -209.26, -17.05),  # b1203-kai
        ("vertical", _box(0.1219, 0.1811, 0.4229, 0.2379), 1.5, -0.03, -134.54),  # b1202-kaicops
        ("vertical", _box(0.1125, 0.1828, 0.4156, 0.2338), 1.6, -13.48, -191.08),
    ],
)
def test_the_geometry_reproduces_the_studios_approved_zooms(
    orientation: fd.Orientation, box: dict[str, float], scale: float, tx: float, ty: float
) -> None:
    g = fz.face_zoom_geometry(box, orientation, scale)
    assert (g.scale, g.tx, g.ty) == (
        scale,
        pytest.approx(tx, abs=0.01),
        pytest.approx(ty, abs=0.01),
    )
    assert g.in_frame


def test_a_portrait_zoom_is_capped_at_1_6() -> None:
    g = fz.face_zoom_geometry(_box(0.45, 0.3, 0.1, 0.06), "vertical")
    assert g.scale == 1.6


def test_a_big_portrait_face_still_gets_the_least_zoom() -> None:
    g = fz.face_zoom_geometry(_box(0.2, 0.2, 0.6, 0.35), "vertical")
    assert g.scale == 1.15


def test_a_small_landscape_facecam_fills_the_frame_up_to_5x() -> None:
    g = fz.face_zoom_geometry(_box(0.05, 0.05, 0.03, 0.05), "landscape")
    assert g.scale == 5.0
    assert g.face_centre == (pytest.approx(0.5, abs=1e-3), pytest.approx(0.38, abs=1e-3))


def test_the_zoomed_face_is_centred_at_38_percent_and_about_22_percent_high() -> None:
    g = fz.face_zoom_geometry(_box(0.4, 0.3, 0.2, 0.1467), "vertical")  # scale 0.22 / 0.1467
    assert g.face_centre == (pytest.approx(0.5, abs=1e-3), pytest.approx(0.38, abs=1e-3))
    assert g.face_h == pytest.approx(0.22, abs=2e-3)


def test_a_portrait_zoom_never_reveals_past_the_videos_edges() -> None:
    # A face at the top-left corner: centring it would pull the video's corner into view.
    g = fz.face_zoom_geometry(_box(0.0, 0.0, 0.15, 0.08), "vertical")
    assert g.tx == 0.0 and g.ty == 0.0
    g = fz.face_zoom_geometry(_box(0.85, 0.7, 0.15, 0.08), "vertical")
    assert g.tx == pytest.approx(1080 * (1 - g.scale))
    assert g.ty == pytest.approx(1920 * (1 - g.scale))


def test_a_face_the_zoom_would_push_into_the_shorts_ui_is_out_of_frame() -> None:
    # Low in a portrait clip: the clamp keeps it low, under the bottom 20 % at the peak.
    g = fz.face_zoom_geometry(_box(0.45, 0.85, 0.1, 0.1), "vertical")
    assert not g.in_frame


def test_a_huge_face_is_scaled_only_as_far_as_it_fits() -> None:
    g = fz.face_zoom_geometry(_box(0.0, 0.1, 1.0, 0.9), "vertical")
    assert g.scale == 1.0  # 0.9 of the width already: no zoom past FACE_FIT_W


def test_a_fixed_scale_of_zero_is_a_fixed_scale_not_the_automatic_one() -> None:
    assert fz.face_zoom_geometry(_box(0.4, 0.3, 0.2, 0.1), "vertical", 0.0).scale == 1.0


def test_a_rounded_portrait_transform_never_reveals_past_the_videos_edges() -> None:
    """tx and ty are rounded to 0.01 px and the scale to 4 decimals; rounding must not
    open a sliver of background at an edge."""
    for i in range(400):
        x, y = (i * 37 % 100) / 100 * 0.85, (i * 53 % 100) / 100 * 0.6
        h = 0.05 + (i % 7) * 0.03
        g = fz.face_zoom_geometry(_box(x, y, 0.15, h), "vertical")
        assert fz.WIDTH * (1 - g.scale) <= g.tx <= 0.0, (x, y, h, g)
        assert fz.HEIGHT * (1 - g.scale) <= g.ty <= 0.0, (x, y, h, g)


# --- zooms from the faces found ---------------------------------------------------------------


KAI_FACE = (0.3078, 0.1723, 0.2516, 0.1415, 0.9)


def _found(moment: fz.Moment, *frames: list[fd.Face]) -> fz.Found:
    return {moment.src_index: dict(zip(moment.sample_times, frames, strict=True))}


def test_a_zoom_uses_the_median_face_of_its_sampled_frames() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    a, b = (0.30, 0.17, 0.25, 0.14, 0.9), (0.32, 0.18, 0.26, 0.15, 0.8)
    ((zoom, geometry),) = fz.resolve_zooms([m], _found(m, [a], [], [b], [a], []))
    assert zoom.face.model_dump() == {"x": 0.30, "y": 0.17, "w": 0.25, "h": 0.14}
    assert (zoom.start_frame, zoom.duration_frames) == (m.start_frame, 42)
    assert (zoom.ease_in_frames, zoom.ease_out_frames) == (8, 7)
    assert (zoom.scale, zoom.tx_px, zoom.ty_px) == (geometry.scale, geometry.tx, geometry.ty)
    assert geometry.face_h == pytest.approx(0.22, abs=2e-3)


def test_no_face_means_no_zoom() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    assert fz.resolve_zooms([m], _found(m, [], [], [], [], [])) == []


def test_an_excerpt_whose_detection_failed_gets_no_zoom() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    assert fz.resolve_zooms([m], {}) == []


def test_a_zoom_whose_face_would_leave_the_frame_is_dropped() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    low = (0.45, 0.85, 0.1, 0.1, 0.9)
    assert fz.resolve_zooms([m], _found(m, *[[low]] * 5)) == []


@pytest.mark.parametrize("seen_in", [1, 2])
def test_a_face_seen_in_fewer_than_3_of_5_frames_gives_no_zoom(seen_in: int) -> None:
    # Gameplay that passes for a face in a frame or two is no face to zoom on.
    (m,) = _moments(((9.0, -10.0),), ())
    frames = [[KAI_FACE]] * seen_in + [[]] * (5 - seen_in)
    assert fz.resolve_zooms([m], _found(m, *frames)) == []
    assert fz.MIN_HITS == 3


def test_a_face_seen_in_3_of_5_frames_gets_its_zoom() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    assert len(fz.resolve_zooms([m], _found(m, [KAI_FACE], [], [KAI_FACE], [], [KAI_FACE]))) == 1


@pytest.mark.parametrize("h", [0.45, 0.5, 0.6])
def test_a_face_too_big_for_the_least_zoom_gives_no_zoom(
    h: float, caplog: pytest.LogCaptureFixture
) -> None:
    """A face filling half the frame fits only at under 1.15x (or none at all): a zoom
    that barely moves is a flat zoom, so there is none (no whoosh, no callout moved)."""
    (m,) = _moments(((9.0, -10.0),), ())
    big = (0.3, 0.2, 0.4, h, 0.9)
    with caplog.at_level(logging.INFO, logger=fz.__name__):
        assert fz.resolve_zooms([m], _found(m, *[[big]] * 5)) == []
    (record,) = caplog.records
    assert "too big" in record.getMessage()


def test_the_face_seen_in_most_sampled_frames_wins_over_a_bigger_passing_one() -> None:
    # A steady facecam face (smaller) against gameplay that looks like a face in two frames.
    (m,) = _moments(((9.0, -10.0),), ())
    cam = (0.08, 0.48, 0.04, 0.075, 0.8)
    window = (0.86, 0.33, 0.14, 0.25, 0.63)
    frames = [[window, cam], [window, cam], [cam], [cam], []]
    ((zoom, _),) = fz.resolve_zooms([m], _found(m, *frames))
    assert zoom.face.x == pytest.approx(0.08)


def test_between_faces_seen_as_often_the_larger_times_score_wins() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    small = (0.1, 0.1, 0.1, 0.06, 0.9)
    big = (0.5, 0.2, 0.2, 0.1, 0.8)
    ((zoom, _),) = fz.resolve_zooms([m], _found(m, *[[small, big]] * 5))
    assert zoom.face.x == pytest.approx(0.5)


# --- callouts off faces -----------------------------------------------------------------------


def _callout(start: float, duration: float = 1.0) -> rp.Callout:
    return rp.Callout(text="NO MASK?!", start_s=start, duration_s=duration)


def _seen(start: float, end: float, y0: float, y1: float) -> fz.Sighting:
    return fz.Sighting(start, end, (300.0, y0, 780.0, y1))


def test_a_callout_over_a_zoomed_face_moves_to_the_upper_slot() -> None:
    # A zoomed face sits around 38 % (730 px): it covers the middle slot (33 %).
    slots = fz.callout_slots([_callout(10.0)], 2.0, [_seen(9.5, 10.9, 520, 940)])
    assert slots == {0: "upper"}


def test_a_callout_clear_of_every_face_stays_in_the_middle() -> None:
    sightings = [_seen(9.5, 10.9, 1000, 1300), _seen(12.0, 13.0, 520, 940)]
    assert fz.callout_slots([_callout(10.0)], 2.0, sightings) == {}


def test_a_callout_no_slot_clears_stays_where_it_is_with_one_info_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=fz.__name__):
        slots = fz.callout_slots([_callout(10.0)], 2.0, [_seen(9.5, 10.9, 300, 940)])
    assert slots == {}
    (record,) = caplog.records
    assert record.levelno == logging.INFO and "NO MASK?!" in record.getMessage()


def test_a_callout_never_moves_up_under_the_hook_card(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=fz.__name__):
        assert fz.callout_slots([_callout(1.5)], 2.0, [_seen(1.0, 3.0, 520, 940)]) == {}
    assert len(caplog.records) == 1


HIGH_FACE = (0.3, 0.05, 0.4, 0.2, 0.9)
"""High in a portrait clip: zoomed (1.15x, held at the top edge), it spans about 6-29 %
of the height, under both callout slots."""


def _high_zoom(clip: int, t: float) -> list[tuple[rp.Zoom, fz.Geometry]]:
    """The zoom at a peak `t` s into clip `clip`'s source, on HIGH_FACE."""
    (m,) = _moments(((t, -10.0),), ()) if clip == 0 else _moments((), ((t, -10.0),))
    return fz.resolve_zooms([m], _found(m, *[[HIGH_FACE]] * 5))


def test_a_zoom_under_a_callout_no_slot_clears_is_dropped_and_the_callout_stays(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Owner, 2026-12-04: our callout is commentary, the zoom is not; when no slot keeps
    the callout off the zoomed face, the zoom goes. Other zooms stay."""
    first = _high_zoom(0, 9.0)  # 6.0 s on the Short, under the callout
    later = _high_zoom(1, 8.0)  # 22.0 s on the Short, no callout
    ((_, g),) = first
    assert g.face_peak_px[1] < fz.callout_band("upper")[1]
    assert g.face_peak_px[3] > fz.callout_band("middle")[0]
    with caplog.at_level(logging.INFO, logger=fz.__name__):
        slots, kept = fz.place_callouts([_callout(6.0)], 2.0, [*first, *later], [])
    assert slots == {}
    assert kept == later
    (record,) = caplog.records
    assert record.levelno == logging.INFO
    assert "dropped" in record.getMessage() and "NO MASK?!" in record.getMessage()


def test_a_callout_the_upper_slot_clears_moves_up_and_keeps_the_zoom() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    zooms = fz.resolve_zooms([m], _found(m, *[[KAI_FACE]] * 5))  # zoomed to 27-49 %
    slots, kept = fz.place_callouts([_callout(6.0)], 2.0, zooms, [])
    assert (slots, kept) == ({0: "upper"}, zooms)


def test_a_dropped_zoom_leaves_the_callout_to_the_faces_left() -> None:
    # The face at the callout's own time, at rest, sits under the middle slot only: with
    # the zoom gone the callout moves up off it.
    zooms = _high_zoom(0, 9.0)
    rest = _seen(5.0, 8.0, 600, 700)
    slots, kept = fz.place_callouts([_callout(6.0)], 2.0, zooms, [rest])
    assert (slots, kept) == ({0: "upper"}, [])


def test_the_upper_slot_sits_between_the_watermark_row_and_a_zoomed_face() -> None:
    top, bottom = fz.callout_band("upper")
    assert top > fz.WATERMARK_TOP_Y_PX + fz.WATERMARK_ROW_PX
    zoomed = fz.face_zoom_geometry({"x": 0.4, "y": 0.3, "w": 0.2, "h": 0.1467}, "vertical")
    assert bottom < zoomed.face_peak_px[1]
    assert fz.callout_band("middle")[0] < zoomed.face_peak_px[3]


def test_a_zoom_is_a_sighting_of_its_face_at_the_peak_for_its_whole_length() -> None:
    (m,) = _moments(((9.0, -10.0),), ())
    ((zoom, geometry),) = fz.resolve_zooms([m], _found(m, *[[KAI_FACE]] * 5))
    (seen,) = fz.zoom_sightings([(zoom, geometry)])
    assert seen.start_s == pytest.approx(zoom.start_frame / FPS)
    assert seen.end_s == pytest.approx((zoom.start_frame + 42) / FPS)
    assert seen.box_px == geometry.face_peak_px


def test_a_face_at_a_callouts_own_time_is_a_sighting_in_frame_px() -> None:
    plan = _plan()
    probes = fz.callout_probes(plan)
    # The fixture's one callout (12.9 s) plays over clip 0 (vertical, excerpt from 3.0 s).
    (probe,) = probes
    assert (probe.index, probe.src_index) == (0, 0)
    callout = plan.props.callouts[0]
    middle = callout.start_s + callout.duration_s / 2
    assert probe.time_s == pytest.approx(3.0 + middle, abs=1e-3)
    faces = [(0.25, 0.25, 0.5, 0.25, 0.9), (0.0, 0.9, 0.1, 0.05, 0.6)]
    (seen,) = fz.callout_sightings(plan, {0: {probe.time_s: faces}})  # the best one
    assert seen.box_px == pytest.approx((270.0, 480.0, 810.0, 960.0))
    assert (seen.start_s, seen.end_s) == (callout.start_s, callout.start_s + callout.duration_s)


def test_a_landscape_sighting_is_placed_in_the_window() -> None:
    box = fz.display_box_px((0.0, 0.0, 1.0, 1.0), "landscape")
    assert box == (20.0, 470.0, 1060.0, 1055.0)


def test_the_python_layout_matches_the_remotion_layout() -> None:
    """The callout slots and the zoom container are worked out on the Python side from
    the same numbers render/src draws with."""
    layout = (REPO / "render/src/commentary/layout.ts").read_text()
    types = (REPO / "render/src/types.ts").read_text()
    short = (REPO / "render/src/commentary/CommentaryShort.tsx").read_text()

    def number(source: str, name: str) -> str:
        match = re.search(rf"export const {name} = ([^;]+);", source)
        assert match, name
        return match.group(1).strip()

    assert number(types, "WIDTH") == str(fz.WIDTH)
    assert number(types, "HEIGHT") == str(fz.HEIGHT)
    for name in ("WINDOW_W", "WINDOW_TOP", "SIDE_PX", "CALLOUT_MAX_FONT_PX"):
        assert number(layout, name) == str(getattr(fz, name)), name
    for name in ("CALLOUT_STROKE_PX", "CALLOUT_SHADOW_PX", "WATERMARK_ROW_PX"):
        assert number(layout, name) == str(getattr(fz, name)), name
    shares = {
        "CALLOUT_CENTER_Y_PX": 0.33,
        "CALLOUT_UPPER_CENTER_Y_PX": 0.2,
        "WATERMARK_TOP_Y_PX": 0.09,
    }
    for name, share in shares.items():
        assert number(layout, name) == f"Math.round(HEIGHT * {share})", name
        assert getattr(fz, name) == round(fz.HEIGHT * share), name
    tilt = fz.CALLOUT_TILT_DEG
    assert f"tilt={{i % 2 ? {tilt} : -{tilt}}}" in short


def test_only_landscape_clips_with_a_zoom_are_pre_cut_wide() -> None:
    story = _story()
    landscape = (story.excerpts[0], dataclasses.replace(story.excerpts[1], source_kind=None))
    story = dataclasses.replace(story, excerpts=landscape)
    zoom = rp.Zoom(
        start_frame=600, duration_frames=42, ease_in_frames=8, ease_out_frames=7, scale=5.0,
        tx_px=6.5, ty_px=-1269.15, face=rp.FaceBox(x=0.0766, y=0.4833, w=0.0443, h=0.0787),
    )  # fmt: skip
    plan = _plan(story=story, zooms=(zoom,))
    assert fz.wide_precuts(plan) == {plan.precuts[1].name}
    assert fz.wide_precuts(_plan(story=story)) == set()
    vertical_zoom = zoom.model_copy(update={"start_frame": 150, "scale": 1.6})
    assert fz.wide_precuts(_plan(zooms=(vertical_zoom,))) == set()
