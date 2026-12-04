"""Face zooms for commentary Shorts (CLP-148b part 2), ported from the studio v5 sample
(`face_zoom_v5.py`, `props_v5.py`): at the loudest reactions the Short punches in on the
streamer's face, and callouts move off faces.

Everything here is pure. The rendering stage (`clipper.pipeline.commentary_render`) runs
the face detector (`clipper.commentary.face_detect`, a hardened child) between the two
halves:

- **Moments** (`zoom_moments`): each used excerpt's `loudness_peaks` mapped onto the
  Short's timeline, loudest first, at least MIN_GAP_S apart and at most MAX_PER_WINDOW in
  any WINDOW_S. A zoom starts REACTION_LEAD_S before its peak and lasts ZOOM_S; it sits
  inside one clip segment, after the hook card and before the end card. Its face is looked
  for in SAMPLES frames over its first SAMPLE_SPAN_S.
- **Geometry** (`face_zoom_geometry`): the peak transform that puts the median face box
  at FACE_CENTRE, FACE_TARGET_H of the frame high, within FACE_SCALE_RANGE. A zoom whose
  face would leave the frame (or sink into the bottom Shorts UI) is dropped.
- **Callouts** (`place_callouts`): a callout over a known face (a zoom's face at its
  peak, or a face seen at the callout's own time) moves to the upper slot when that clears
  it. When no slot keeps a callout off a zoomed face, the zoom goes and the callout stays:
  the callout is our commentary (owner, 2026-12-04).

No face, no zoom: a moment whose face is not seen in at least MIN_HITS of its sampled
frames is dropped, and so is one whose face is too big to zoom by the least scale.
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from clipper.commentary import render_plan as rp
from clipper.commentary.face_detect import Face, Orientation, iou
from clipper.edl import FPS, frames

logger = logging.getLogger(__name__)

Box = tuple[float, float, float, float]
"""A face box (x, y, w, h) in display fractions: of the full frame for a vertical clip, of
the 16:9 window for a landscape one (`clipper.commentary.face_detect` decodes frames that
way; its `Face` adds the score)."""
Found = Mapping[int, Mapping[float, Sequence[Face]]]
"""Per excerpt index, the faces found at each source-clip time, best (largest area x
score) first. An excerpt whose detection failed is missing."""

ZOOM_S = 1.4
"""A zoom's length (studio FACE_ZOOM_S): ease in, hold, ease out."""
REACTION_LEAD_S = 0.25
"""A zoom starts this long before its loudness peak, so it covers the reaction."""
MIN_GAP_S = 3.0
"""Zoom peaks are at least this far apart."""
MAX_PER_WINDOW = 3
WINDOW_S = 10.0
"""At most MAX_PER_WINDOW zooms in any WINDOW_S of the Short."""
TRACK_IOU = 0.3
"""A face in the next sampled frame overlapping this much is the same face."""
SAMPLES = 5
SAMPLE_SPAN_S = 1.0
"""The face is looked for in SAMPLES frames spread over the zoom's first SAMPLE_SPAN_S."""
MIN_HITS = 3
"""The zoomed face must be seen in at least this many of the SAMPLES frames."""
END_MARGIN_S = 0.1
"""No frame is looked for in a clip's last END_MARGIN_S: ffmpeg's input seek gives none at
the very last frame, and the detection child fails on a missing frame."""
ZOOM_EASE_IN_F, ZOOM_EASE_OUT_F = 8, 7
"""Frames of the ease in (~0.27 s) and out (~0.23 s); the zoom holds in between."""

# Frame geometry: render/src/types.ts and render/src/commentary/layout.ts (a test checks).
WIDTH, HEIGHT = 1080, 1920
WINDOW_W, WINDOW_TOP = 1040, 470
WINDOW_H = round(WINDOW_W * 9 / 16)
"""The 16:9 window a landscape clip plays in (studio v5), over its blurred copy."""
SIDE_PX = 90
CALLOUT_CENTER_Y_PX = round(HEIGHT * 0.33)
CALLOUT_UPPER_CENTER_Y_PX = round(HEIGHT * 0.2)
CALLOUT_MAX_FONT_PX, CALLOUT_STROKE_PX, CALLOUT_SHADOW_PX, CALLOUT_TILT_DEG = 130, 12, 10, 4
WATERMARK_TOP_Y_PX, WATERMARK_ROW_PX = round(HEIGHT * 0.09), 64
FACE_TARGET_H = {"vertical": 0.22, "landscape": 0.16}
"""The zoomed face box's height, as a share of the frame height."""
FACE_SCALE_RANGE = {"vertical": (1.15, 1.6), "landscape": (1.5, 5.0)}
"""Owner caps: a full-frame clip zooms at most 1.6x (the studio allowed 2.6x); a landscape
window grows up to 5x over the blurred fill, so a corner facecam fills the frame."""
FACE_CENTRE = (0.5, 0.38)
"""Where the zoomed face's centre lands (frame shares): above the captions."""
FACE_FIT_W, FACE_FIT_H = 0.9, 0.5
"""The zoomed face box never exceeds these shares of the frame."""
VISIBLE_BOTTOM = 0.80
"""The bottom 20 % is Shorts UI: at the peak the face must stay above it."""


@dataclass(frozen=True)
class Moment:
    """One planned zoom, before its face is known."""

    src_index: int
    """The excerpt (`StoryInput.excerpts`) it zooms into."""
    orientation: Orientation
    peak_s: float
    """The loudness peak, on the Short's timeline."""
    start_frame: int
    duration_frames: int
    sample_times: tuple[float, ...]
    """Times to look for the face, in seconds of the excerpt's source clip."""


@dataclass(frozen=True)
class _Clip:
    src_index: int
    orientation: Orientation
    at_s: float
    in_s: float
    first_frame: int
    end_frame: int


def _clips(plan: rp.ShortPlan) -> list[_Clip]:
    """Each clip segment with the excerpt it plays (`plan.precuts` are in segment order)."""
    segments = [s for s in plan.props.segments if isinstance(s, rp.ClipSegment)]
    return [
        _Clip(
            src_index=cut.src_index,
            orientation=seg.orientation,
            at_s=seg.at_s,
            in_s=cut.in_s,
            first_frame=frames(seg.at_s),
            end_frame=frames(seg.at_s + seg.duration_s),
        )
        for seg, cut in zip(segments, plan.precuts, strict=True)
    ]


def source_time(clip: _Clip, t_s: float) -> float:
    """Second `t_s` of the Short, as a time of the clip's source (ms), never in the clip's
    last END_MARGIN_S."""
    end = clip.in_s + (clip.end_frame - clip.first_frame) / FPS - END_MARGIN_S
    return round(min(clip.in_s + t_s - clip.at_s, end), 3)


def wide_precuts(plan: rp.ShortPlan) -> set[str]:
    """The pre-cuts (public paths) of landscape clips that hold a zoom: cut at full width
    (`clipper.render.ZOOM_SEGMENT_MAX_WIDTH`), as the studio cut them, so a 5x zoom into a
    corner facecam is not upscaled from 1080 px."""
    segments = [s for s in plan.props.segments if isinstance(s, rp.ClipSegment)]
    return {
        cut.name
        for seg, cut in zip(segments, plan.precuts, strict=True)
        if seg.orientation == "landscape"
        and any(
            frames(seg.at_s) <= z.start_frame < frames(seg.at_s + seg.duration_s)
            for z in plan.props.zooms
        )
    }


def _crowded(chosen: Sequence[float], t: float) -> bool:
    """Whether `t` is closer than MIN_GAP_S to a chosen peak, or would make some WINDOW_S
    window hold more than MAX_PER_WINDOW (a fullest window starts at one of the peaks)."""
    if any(abs(t - c) < MIN_GAP_S for c in chosen):
        return True
    times = [*chosen, t]
    return any(sum(1 for x in times if a <= x < a + WINDOW_S) > MAX_PER_WINDOW for a in times)


def zoom_moments(story: rp.StoryInput, plan: rp.ShortPlan) -> list[Moment]:
    """The Short's zoom moments, in time order (see the module docstring)."""
    props = plan.props
    first_ok = frames(props.hook.duration_s) if props.hook is not None else 0
    end_card = props.end_card
    last_ok = frames(end_card.start_s) if end_card is not None else frames(props.duration_s)
    length = frames(ZOOM_S)
    candidates: list[tuple[float, float, _Clip, int]] = []
    for clip in _clips(plan):
        excerpt = story.excerpts[clip.src_index]
        for t_src, lufs in excerpt.peaks:
            if not excerpt.start_s <= t_src < excerpt.end_s:
                continue
            peak = clip.at_s + (t_src - excerpt.start_s)
            start = frames(peak - REACTION_LEAD_S)
            if start < max(first_ok, clip.first_frame) or start + length > min(
                last_ok, clip.end_frame
            ):
                continue
            candidates.append((lufs, peak, clip, start))
    chosen: list[Moment] = []
    for _, peak, clip, start in sorted(candidates, key=lambda c: (-c[0], c[1])):
        if _crowded([m.peak_s for m in chosen], peak):
            continue
        t0 = start / FPS
        span = min(SAMPLE_SPAN_S, ZOOM_S)
        samples = tuple(source_time(clip, t0 + span * (i + 0.5) / SAMPLES) for i in range(SAMPLES))
        chosen.append(
            Moment(clip.src_index, clip.orientation, round(peak, 3), start, length, samples)
        )
    return sorted(chosen, key=lambda m: m.start_frame)


@dataclass(frozen=True)
class Geometry:
    """A face zoom's peak transform (`translate(tx, ty) scale(scale)`, transform-origin
    0 0, in px) and where the face ends up."""

    scale: float
    tx: float
    ty: float
    scale_capped: bool
    """FACE_FIT_W / FACE_FIT_H held the scale below the target."""
    face_peak_px: tuple[float, float, float, float]
    """The zoomed face box (x0, y0, x1, y1) in frame px at the peak."""
    face_centre: tuple[float, float]
    face_h: float
    """The zoomed face's centre and height as shares of the frame."""
    in_frame: bool
    """The face is inside the frame at rest and above VISIBLE_BOTTOM at the peak."""


def container(orientation: Orientation) -> tuple[float, float, float, float]:
    """(x, y, w, h) in frame px of what a zoom transforms: the whole frame for a vertical
    clip, the 16:9 window for a landscape one."""
    if orientation == "vertical":
        return 0.0, 0.0, float(WIDTH), float(HEIGHT)
    return (WIDTH - WINDOW_W) / 2, float(WINDOW_TOP), float(WINDOW_W), float(WINDOW_H)


def face_zoom_geometry(
    box: dict[str, float], orientation: Orientation, scale: float | None = None
) -> Geometry:
    """The peak transform of one face zoom (studio `props_v5.face_zoom_geometry`).

    `box` is the face in fractions of the container (the full frame for a vertical clip,
    the window for a landscape one). The transform applies to that container: a vertical
    clip is clamped so the video always covers the frame; a landscape window grows and
    slides over the blurred fill, so a corner facecam can still be centred. Translate and
    scale move linearly with one eased progress value (render/src/commentary/zoom.ts), so a
    face inside the frame at rest and at the peak is inside at every frame between, and a
    vertical video that covers the frame at both ends covers it throughout. `scale` fixes
    the scale (tests); else FACE_TARGET_H within FACE_SCALE_RANGE."""
    cx0, cy0, cw, ch = container(orientation)
    fx, fy = box["x"] * cw, box["y"] * ch
    fw, fh = box["w"] * cw, box["h"] * ch
    lo, hi = FACE_SCALE_RANGE[orientation]
    s = (
        float(scale)
        if scale is not None
        else min(hi, max(lo, FACE_TARGET_H[orientation] * HEIGHT / max(fh, 1e-6)))
    )
    s_fit = min(FACE_FIT_W * WIDTH / max(fw, 1e-6), FACE_FIT_H * HEIGHT / max(fh, 1e-6))
    capped = s > s_fit
    s = round(max(1.0, min(s, s_fit)), 4)  # the props' precision, before the clamp below
    tx = round(FACE_CENTRE[0] * WIDTH - cx0 - s * (fx + fw / 2), 2)
    ty = round(FACE_CENTRE[1] * HEIGHT - cy0 - s * (fy + fh / 2), 2)
    if orientation == "vertical":  # never reveal past the video's edges, once rounded
        tx = min(0.0, max(math.ceil(WIDTH * (1 - s) * 100) / 100, tx))
        ty = min(0.0, max(math.ceil(HEIGHT * (1 - s) * 100) / 100, ty))
    x0, y0 = cx0 + tx + s * fx, cy0 + ty + s * fy
    x1, y1 = x0 + s * fw, y0 + s * fh
    rest = (cx0 + fx, cy0 + fy, cx0 + fx + fw, cy0 + fy + fh)

    def inside(b: tuple[float, float, float, float], bottom: float) -> bool:
        return (
            b[0] >= -0.5 and b[1] >= -0.5 and b[2] <= WIDTH + 0.5 and b[3] <= bottom * HEIGHT + 0.5
        )

    return Geometry(
        scale=s,
        tx=tx,
        ty=ty,
        scale_capped=capped,
        face_peak_px=(round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1)),
        face_centre=(round((x0 + x1) / 2 / WIDTH, 3), round((y0 + y1) / 2 / HEIGHT, 3)),
        face_h=round((y1 - y0) / HEIGHT, 3),
        in_frame=inside((x0, y0, x1, y1), VISIBLE_BOTTOM) and inside(rest, 1.0),
    )


def _median_box(boxes: Sequence[Face]) -> Box:
    x, y, w, h = (statistics.median(b[i] for b in boxes) for i in range(4))
    return round(x, 4), round(y, 4), round(w, 4), round(h, 4)


def face_track(frames: Sequence[Sequence[Face]]) -> Box | None:
    """The face to zoom on: the median box of the face seen in the most sampled frames,
    if that is at least MIN_HITS of them.

    Faces in consecutive frames that overlap (IoU over TRACK_IOU) are one face. The
    studio took each frame's largest area x score face, inside a facecam region picked by
    hand; with the whole frame searched, gameplay can pass for a bigger face for a frame
    or two (an airliner's windows did, on the studio's b1203 speed clip), so the steadiest
    face wins and the largest total area x score breaks a tie."""
    tracks: list[list[Face]] = []
    for faces in frames:
        taken: set[int] = set()
        for f in faces:
            near = [
                (iou(t[-1], f), i)
                for i, t in enumerate(tracks)
                if i not in taken and iou(t[-1], f) > TRACK_IOU
            ]
            if near:
                i = max(near)[1]
                tracks[i].append(f)
            else:
                tracks.append([f])
                i = len(tracks) - 1
            taken.add(i)
    if not tracks:
        return None
    steadiest = max(tracks, key=lambda t: (len(t), sum(f[2] * f[3] * f[4] for f in t)))
    return _median_box(steadiest) if len(steadiest) >= MIN_HITS else None


def resolve_zooms(moments: Sequence[Moment], found: Found) -> list[tuple[rp.Zoom, Geometry]]:
    """The zoom of each moment whose face was found, with its geometry (`face_track` over
    its sampled frames). No face, a failed detection, a face too big to zoom by the least
    scale (FACE_SCALE_RANGE: the zoom would barely move), or a face the zoom would push out
    of frame (`Geometry.in_frame`) means no zoom."""
    out: list[tuple[rp.Zoom, Geometry]] = []
    for m in moments:
        seen = found.get(m.src_index, {})
        box = face_track([seen.get(t, ()) for t in m.sample_times])
        if box is None:
            continue
        x, y, w, h = box
        geometry = face_zoom_geometry({"x": x, "y": y, "w": w, "h": h}, m.orientation)
        if geometry.scale < FACE_SCALE_RANGE[m.orientation][0]:
            logger.info(
                "face zoom at %.2f s dropped: the face is too big to zoom (%.2fx)",
                m.peak_s, geometry.scale,
            )  # fmt: skip
            continue
        if not geometry.in_frame:
            logger.info("face zoom at %.2f s dropped: the face would leave the frame", m.peak_s)
            continue
        try:
            zoom = rp.Zoom(
                start_frame=m.start_frame,
                duration_frames=m.duration_frames,
                ease_in_frames=ZOOM_EASE_IN_F,
                ease_out_frames=ZOOM_EASE_OUT_F,
                scale=geometry.scale,
                tx_px=geometry.tx,
                ty_px=geometry.ty,
                face=rp.FaceBox(x=x, y=y, w=w, h=h),
            )
        except ValidationError:
            logger.info("face zoom at %.2f s dropped: its props are out of range", m.peak_s)
            continue
        out.append((zoom, geometry))
    return out


# --- callouts off faces -------------------------------------------------------------------------


@dataclass(frozen=True)
class Sighting:
    """A face on screen from `start_s` to `end_s` (Short time) at `box_px` (x0, y0, x1, y1
    in frame px)."""

    start_s: float
    end_s: float
    box_px: tuple[float, float, float, float]


@dataclass(frozen=True)
class CalloutProbe:
    """Where to look for a face under callout `index`: excerpt `src_index` at `time_s`
    of its source clip (the middle of the callout)."""

    index: int
    src_index: int
    orientation: Orientation
    time_s: float


def display_box_px(box: Box | Face, orientation: Orientation) -> tuple[float, float, float, float]:
    """A display-fraction box at rest, in frame px (x0, y0, x1, y1)."""
    cx, cy, cw, ch = container(orientation)
    x, y, w, h = box[:4]
    return cx + x * cw, cy + y * ch, cx + (x + w) * cw, cy + (y + h) * ch


def zoom_sightings(zooms: Sequence[tuple[rp.Zoom, Geometry]]) -> list[Sighting]:
    """Each zoom's face at its peak, for the whole zoom (the conservative reading)."""
    return [
        Sighting(z.start_frame / FPS, (z.start_frame + z.duration_frames) / FPS, g.face_peak_px)
        for z, g in zooms
    ]


def callout_probes(plan: rp.ShortPlan) -> list[CalloutProbe]:
    """One face probe per callout whose middle is over a clip."""
    out = []
    for index, c in enumerate(plan.props.callouts):
        middle = c.start_s + c.duration_s / 2
        for clip in _clips(plan):
            if clip.first_frame <= frames(middle) < clip.end_frame:
                time_s = source_time(clip, middle)
                out.append(CalloutProbe(index, clip.src_index, clip.orientation, time_s))
                break
    return out


def callout_sightings(plan: rp.ShortPlan, found: Found) -> list[Sighting]:
    """The best face found under each callout (`callout_probes`), on screen for the
    callout."""
    out = []
    for probe in callout_probes(plan):
        faces = found.get(probe.src_index, {}).get(probe.time_s) or ()
        if faces:
            box = faces[0]
            c = plan.props.callouts[probe.index]
            out.append(
                Sighting(
                    c.start_s, c.start_s + c.duration_s, display_box_px(box, probe.orientation)
                )
            )
    return out


def callout_band(slot: Literal["middle", "upper"]) -> tuple[float, float]:
    """[top, bottom] px of a callout in `slot` at its largest size and tilt (mirror of
    layout.ts `calloutExtent`)."""
    centre = CALLOUT_UPPER_CENTER_Y_PX if slot == "upper" else CALLOUT_CENTER_Y_PX
    rise = abs(math.sin(math.radians(CALLOUT_TILT_DEG))) * (WIDTH - 2 * SIDE_PX) / 2
    half = CALLOUT_MAX_FONT_PX / 2 + CALLOUT_STROKE_PX / 2 + rise
    return centre - half, centre + half + CALLOUT_SHADOW_PX


def _covers(slot: Literal["middle", "upper"], box: tuple[float, float, float, float]) -> bool:
    top, bottom = callout_band(slot)
    return box[0] < WIDTH - SIDE_PX and box[2] > SIDE_PX and box[1] < bottom and box[3] > top


def callout_slots(
    callouts: Sequence[rp.Callout], hook_end_s: float, sightings: Sequence[Sighting]
) -> dict[int, Literal["upper"]]:
    """Callouts (by index) to move to the upper slot: those over a face (in time and
    space) that the upper slot clears. A callout no slot clears, or one shown under the
    hook card, stays where it is, with one INFO line (the owner accepts a callout over a
    facecam)."""
    out: dict[int, Literal["upper"]] = {}
    for index, c in enumerate(callouts):
        end = c.start_s + c.duration_s
        faces = [s.box_px for s in sightings if s.start_s < end and c.start_s < s.end_s]
        if not any(_covers("middle", b) for b in faces):
            continue
        if c.start_s >= hook_end_s and not any(_covers("upper", b) for b in faces):
            out[index] = "upper"
            continue
        logger.info("callout %r at %.2f s stays over a face: no slot clears it", c.text, c.start_s)
    return out


def place_callouts(
    callouts: Sequence[rp.Callout],
    hook_end_s: float,
    zooms: Sequence[tuple[rp.Zoom, Geometry]],
    faces: Sequence[Sighting],
) -> tuple[dict[int, Literal["upper"]], list[tuple[rp.Zoom, Geometry]]]:
    """The callouts to move up (`callout_slots`) and the zooms to keep. A callout over a
    zoomed face that no slot keeps off it stays in the middle and that zoom is dropped,
    with one INFO line (owner, 2026-12-04: the callout is our commentary); other zooms
    stay. `faces` are the faces seen at the callouts' own times (`callout_sightings`)."""
    kept = list(zooms)
    for c in callouts:
        end = c.start_s + c.duration_s

        def under(sightings: Sequence[Sighting], end: float = end, c: rp.Callout = c) -> list[Box]:
            return [s.box_px for s in sightings if s.start_s < end and c.start_s < s.end_s]

        seen = under([*zoom_sightings(kept), *faces])
        if not any(_covers("middle", b) for b in seen):
            continue
        if c.start_s >= hook_end_s and not any(_covers("upper", b) for b in seen):
            continue  # it moves up
        for zoom in list(kept):
            if any(_covers("middle", b) for b in under(zoom_sightings([zoom]))):
                kept.remove(zoom)
                logger.info(
                    "face zoom at %.2f s dropped: callout %r at %.2f s covers its face and "
                    "no slot clears it", zoom[0].start_frame / FPS, c.text, c.start_s,
                )  # fmt: skip
    return callout_slots(callouts, hook_end_s, [*zoom_sightings(kept), *faces]), kept
