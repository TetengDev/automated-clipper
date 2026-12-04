"""CommentaryShort props (CLP-148a): what the Remotion `CommentaryShort` composition renders.

This pydantic model is the source of truth for the composition's props, like `clipper.edl`
is for `Clip`. `export_json_schema()` produces the JSON Schema committed at
`render/schema/commentary.schema.json`, which `render/src/commentary/validate.ts` checks
with ajv (plus the cross-field rules below). A test asserts the file never drifts.

Regenerate after changing the model:

    uv run python -m clipper.commentary.render_plan > render/schema/commentary.schema.json

`plan_short` turns a scripted story, its voice track and the streamer transcripts into
props. Every time is in seconds on the Short's own timeline; the renderer rounds each to
whole frames the way `clipper.edl.frames` does, so the segments add up to the runtime.

- **Timeline**: cards with `after_clip = -1`, then each clip followed by its cards, as the
  script stage planned them (`commentary_stories.excerpts[].at_s`). A vertical Twitch clip
  plays full-frame; any other clip plays over a blurred copy of itself.
- **Captions** sit at 55-70 % of the frame height, one line of at most
  MAX_CAPTION_WORDS words at a time: our spoken lines in yellow, timed by the voice
  track's words (CLP-147 contract), and the streamer's words in white, from the candidate's
  transcript shifted onto the Short. While one of our lines is on screen it has the band:
  streamer words under it are not shown.
- **Callouts** (our `callout` lines) are yellow stamps at 30-44 % of the height, so a
  callout and a white streamer caption can share a frame. One over a zoomed face moves to
  the upper slot (about 15-26 %) when that clears it (`callout_slots`, CLP-148b).
- **Face zooms** (`zooms`, CLP-148b part 2): at the loudest reactions the clip punches in
  on the streamer's face (`clipper.commentary.face_zoom` plans them from the faces the
  rendering stage finds); each gets a whoosh. Props stored before them have none.
- **Audio**: each clip's own audio, ducked by DUCK_DB under our spoken lines and under the
  end card; the narration track; synthesized SFX (`clipper.commentary.sfx`) at 5-7 per
  10 s (owner, 2026-11-20 and 2026-11-29), a whoosh on each cut, a pop on each callout
  and card, a ding when the end card lands, clicks on caption lines to fill the rest, each
  quieter under our voice.
- **Overlays**: the hook card over the first HOOK_S seconds, a credit chip ("Clip:
  twitch.tv/<login>") while each clip plays, the progress bar, the channel's moving
  watermark when the channel turns it on, and the end card over the last END_CARD_S
  seconds of the Short (it adds no time).

`summary_edl` is the render sidecar's `edl` (spec, "Render sidecar"): the Short's own
video as the source, the hook, every caption word, and the narration. A generic TTS
engine (GENERIC_TTS_ENGINES) is `generic_tts`, which needs no platform AI label; any
other engine counts as a cloned voice, which always does.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from clipper.edl import EDL, FPS, HookStyle, frames, parse_edl

SCHEMA_VERSION = 1
MIN_DURATION_S, MAX_DURATION_S = 1.0, 60.0
HOOK_S = 2.0
END_CARD_S = 1.5
DUCK_DB = -12.0
"""Clip audio under our spoken lines and the end card (owner, 2026-11-29)."""
MAX_CAPTION_WORDS = 3
CAPTION_GAP_S = 0.6
"""A silence longer than this starts a new caption line."""
CAPTION_LINGER_S = 0.3
CALLOUT_DEFAULT_S = 1.5
CALLOUT_MIN_S, CALLOUT_MAX_S = 0.5, 2.0
WATERMARK_INTERVAL_S = 8.0
WATERMARK_OPACITY = 0.6
CUT_LEAD_S = 0.1
SNAP_MAX_S = 0.02
"""At most this much rounding is absorbed by the last segment (well under a frame)."""
"""A cut's whoosh starts this long before the cut."""
SFX_MIN_SPACING_S = 0.3
SFX_TAIL_S = 0.5
"""No SFX starts in the last SFX_TAIL_S seconds (its tail would be cut)."""
SFX_PER_10S = (5, 6, 7)
"""(min, target, max) SFX per 10 s window (owner override of the playbook cap)."""
SFX_WINDOW_S = 10.0
WHOOSH, POP, CLICK, DING = "sfx/whoosh.wav", "sfx/pop.wav", "sfx/click.wav", "sfx/ding.wav"
SFX_GAIN = {WHOOSH: 0.40, POP: 0.45, CLICK: 0.35, DING: 0.40}
SFX_UNDER_VOICE = 10 ** (-3 / 20)
"""An SFX that starts under our voice (or the end card) is 3 dB quieter."""
KOKORO_ENGINE = "kokoro-onnx"
KOKORO_VOICES_SHA256 = "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"
"""The pinned `voices-v1.0.bin` (CLP-147, `tts.VOICES`)."""
KOKORO_STOCK_VOICES = frozenset(
    {
        "af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica", "af_kore", "af_nicole",
        "af_nova", "af_river", "af_sarah", "af_sky", "am_adam", "am_echo", "am_eric",
        "am_fenrir", "am_liam", "am_michael", "am_onyx", "am_puck", "am_santa", "bf_alice",
        "bf_emma", "bf_isabella", "bf_lily", "bm_daniel", "bm_fable", "bm_george", "bm_lewis",
        "ef_dora", "em_alex", "em_santa", "ff_siwis", "hf_alpha", "hf_beta", "hm_omega",
        "hm_psi", "if_sara", "im_nicola", "jf_alpha", "jf_gongitsune", "jf_nezumi",
        "jf_tebukuro", "jm_kumo", "pf_dora", "pm_alex", "pm_santa", "zf_xiaobei", "zf_xiaoni",
        "zf_xiaoxiao", "zf_xiaoyi", "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
    }
)  # fmt: skip
"""The stock voices in that file: synthetic voices that imitate no real person, so no
platform AI label (spec). Any other engine, voices file or voice name is treated as a
cloned voice and keeps the label (owner: never suppress a required label)."""
_EPS = 1e-6
_HEX = r"^#[0-9A-Fa-f]{6}$"
PUBLIC_PATH_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}$"
"""A file in the render's public dir. '..' segments are rejected by the validators."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


def _public(path: str) -> str:
    if ".." in path.split("/"):
        raise ValueError("a public path must not contain '..' segments")
    return path


PublicPath = Annotated[str, Field(pattern=PUBLIC_PATH_PATTERN)]
Seconds = Annotated[float, Field(ge=0, le=MAX_DURATION_S)]


# --- the props --------------------------------------------------------------------------------


PaletteName = Literal["yellow", "cyan", "purple"]


class Palette(_Strict):
    name: PaletteName
    accent: str = Field(pattern=_HEX)
    accent2: str = Field(pattern=_HEX)
    ink: str = Field(pattern=_HEX)


PALETTES: dict[str, Palette] = {
    "yellow": Palette(name="yellow", accent="#FFD400", accent2="#00E5FF", ink="#0B0716"),
    "cyan": Palette(name="cyan", accent="#00E5FF", accent2="#8B3DFF", ink="#0B0716"),
    "purple": Palette(name="purple", accent="#8B3DFF", accent2="#FFD400", ink="#FFFFFF"),
}
"""The channel's three brand palettes (studio v5 look), in the order a new channel uses."""


class ClipSegment(_Strict):
    kind: Literal["clip"]
    src: PublicPath
    """The pre-cut excerpt (starts at 0), served from the public dir."""
    at_s: Seconds
    duration_s: float = Field(gt=0, le=MAX_DURATION_S)
    orientation: Literal["vertical", "landscape"]
    credit: str = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def _check(self) -> ClipSegment:
        _public(self.src)
        return self


class CardSegment(_Strict):
    kind: Literal["card"]
    at_s: Seconds
    duration_s: float = Field(gt=0, le=4.0)
    text: str = Field(max_length=120)


class Hook(_Strict):
    text: str = Field(min_length=1, max_length=120, pattern=r"\S")
    style: HookStyle
    duration_s: float = Field(ge=1.0, le=3.0)


class CaptionWord(_Strict):
    text: str = Field(min_length=1, max_length=64, pattern=r"\S")
    start_s: Seconds
    end_s: Seconds


class CaptionLine(_Strict):
    speaker: Literal["ours", "streamer"]
    """`ours` shows in yellow, `streamer` in white."""
    start_s: Seconds
    end_s: Seconds
    words: tuple[CaptionWord, ...] = Field(min_length=1, max_length=MAX_CAPTION_WORDS)


class Callout(_Strict):
    text: str = Field(min_length=1, max_length=60, pattern=r"\S")
    start_s: Seconds
    duration_s: float = Field(gt=0, le=CALLOUT_MAX_S)
    slot: Literal["middle", "upper"] = "middle"
    """`middle`: centred at 33 % of the height; `upper`: at 20 %, clear of a zoomed face
    (CLP-148b, `clipper.commentary.face_zoom.callout_slots`)."""


class FaceBox(_Strict):
    """A face, in fractions of what the zoom transforms (the frame, or the landscape
    window)."""

    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    w: float = Field(ge=0, le=1)
    h: float = Field(ge=0, le=1)


class Zoom(_Strict):
    """A face zoom (CLP-148b, `clipper.commentary.face_zoom`): over `duration_frames` from
    `start_frame` (frames of the Short), the clip (a vertical clip's full frame, or the
    landscape window) eases to `translate(tx_px, ty_px) scale(scale)` with transform-origin
    0 0 over `ease_in_frames`, holds, and eases back over `ease_out_frames`."""

    start_frame: int = Field(ge=0, le=round(MAX_DURATION_S * FPS))
    duration_frames: int = Field(gt=0, le=90)
    ease_in_frames: int = Field(ge=1, le=30)
    ease_out_frames: int = Field(ge=1, le=30)
    scale: float = Field(ge=1, le=5)
    tx_px: float = Field(ge=-10000, le=10000)
    ty_px: float = Field(ge=-10000, le=10000)
    face: FaceBox
    """The face at rest (for checks and the review peek)."""


class Span(_Strict):
    start_s: Seconds
    end_s: Seconds


class Duck(_Strict):
    gain: float = Field(gt=0, le=1)
    """Linear gain of the clips' audio inside `spans`."""
    spans: tuple[Span, ...] = Field(default=(), max_length=100)


class Sfx(_Strict):
    src: PublicPath
    at_s: Seconds
    volume: float = Field(gt=0, le=1)


class Watermark(_Strict):
    icon: PublicPath
    text: str = Field(min_length=1, max_length=40)
    interval_s: float = Field(ge=2, le=30)
    opacity: float = Field(gt=0, le=1)


class EndCard(_Strict):
    start_s: Seconds
    duration_s: float = Field(gt=0, le=3.0)
    channel: str = Field(min_length=1, max_length=60)
    icon: PublicPath


class CommentaryProps(_Strict):
    """Props of the Remotion `CommentaryShort` composition (1080x1920 @ 30 fps)."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, allow_inf_nan=False, title="CommentaryProps"
    )

    schema_version: Literal[1]
    duration_s: float = Field(ge=MIN_DURATION_S, le=MAX_DURATION_S)
    palette: Palette
    segments: tuple[ClipSegment | CardSegment, ...] = Field(min_length=1, max_length=24)
    hook: Hook | None
    captions: tuple[CaptionLine, ...] = Field(max_length=600)
    callouts: tuple[Callout, ...] = Field(max_length=24)
    narration: PublicPath | None
    duck: Duck
    sfx: tuple[Sfx, ...] = Field(max_length=120)
    watermark: Watermark | None
    end_card: EndCard | None
    progress_bar: bool
    zooms: tuple[Zoom, ...] = Field(default=(), max_length=24)

    @model_validator(mode="after")
    def _check(self) -> CommentaryProps:
        """Mirrored by `semanticErrors` in render/src/commentary/validate.ts."""
        paths = [
            self.narration,
            *(s.src for s in self.segments if isinstance(s, ClipSegment)),
            *(s.src for s in self.sfx),
            self.watermark.icon if self.watermark is not None else None,
            self.end_card.icon if self.end_card is not None else None,
        ]
        for path in paths:
            if path is not None:
                _public(path)
        t = 0.0
        for seg in self.segments:
            if abs(seg.at_s - t) > 1e-3:
                raise ValueError(f"segments must follow each other (one starts at {seg.at_s:g} s)")
            t = seg.at_s + seg.duration_s
        if abs(t - self.duration_s) > 1e-3:
            raise ValueError("the segments must fill the Short exactly")
        for name, items in (
            ("captions", [(c.start_s, c.end_s) for c in self.captions]),
            ("duck spans", [(s.start_s, s.end_s) for s in self.duck.spans]),
        ):
            for start, end in items:
                if end < start or end > self.duration_s + _EPS:
                    raise ValueError(f"{name} must end after they start, within the Short")
        for prev, line in zip(self.captions, self.captions[1:], strict=False):
            if line.start_s < prev.end_s - _EPS:
                raise ValueError("caption lines must be sorted and must not overlap")
        for line in self.captions:
            if any(w.end_s < w.start_s for w in line.words):
                raise ValueError("a caption word must end after it starts")
        starts = [c.start_s for c in self.callouts] + [s.at_s for s in self.sfx]
        if any(t > self.duration_s for t in starts):
            raise ValueError("callouts and SFX must start within the Short")
        card = self.end_card
        if card is not None and abs(card.start_s + card.duration_s - self.duration_s) > 1e-3:
            raise ValueError("the end card must cover the end of the Short")
        if self.hook is not None and self.hook.duration_s > self.duration_s:
            raise ValueError("the hook must not outlast the Short")
        self._check_zooms()
        return self

    def _check_zooms(self) -> None:
        """Zooms in time order, apart, each inside one clip segment (on whole frames),
        after the hook card and before the end card, its eases inside it; no callout in
        the upper slot under the hook card (CLP-148b; mirrored in validate.ts)."""
        clips = [
            (frames(s.at_s), frames(s.at_s + s.duration_s))
            for s in self.segments
            if isinstance(s, ClipSegment)
        ]
        hook_end = self.hook.duration_s if self.hook is not None else 0.0
        end_card = frames(self.end_card.start_s) if self.end_card is not None else None
        end = -1
        for z in self.zooms:
            last = z.start_frame + z.duration_frames
            if z.start_frame < end:
                raise ValueError("zooms must be sorted and must not overlap")
            end = last
            if z.ease_in_frames + z.ease_out_frames > z.duration_frames:
                raise ValueError("a zoom's eases must fit inside it")
            if not any(a <= z.start_frame and last <= b for a, b in clips):
                raise ValueError("a zoom must sit inside one clip segment")
            if z.start_frame < frames(hook_end):
                raise ValueError("a zoom must not start under the hook card")
            if end_card is not None and last > end_card:
                raise ValueError("a zoom must end before the end card")
        if any(c.slot == "upper" and c.start_s < hook_end - _EPS for c in self.callouts):
            raise ValueError("an upper callout must not show under the hook card")


def parse_props(data: str | bytes) -> CommentaryProps:
    """Validate props JSON with strict JSON types, as ajv does."""
    return CommentaryProps.model_validate_json(data, strict=True)


def export_json_schema() -> dict[str, Any]:
    schema = CommentaryProps.model_json_schema(mode="validation")
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://clipper.local/schema/commentary.schema.json"
    return schema


def dump_json_schema() -> str:
    return json.dumps(export_json_schema(), indent=2, sort_keys=True) + "\n"


# --- the voice track (CLP-147 contract) ---------------------------------------------------------


class InvalidVoice(ValueError):
    """The voice track does not follow the CLP-147 contract or does not fit the Short."""


class _Lenient(BaseModel):
    """Contract objects: the fields we read are checked strictly; new fields are ignored."""

    model_config = ConfigDict(extra="ignore", frozen=True, allow_inf_nan=False)


class VoiceWord(_Lenient):
    text: str
    start_s: float = Field(ge=0)
    end_s: float = Field(ge=0)


class VoiceLine(_Lenient):
    index: int = Field(ge=0)
    text: str
    kind: Literal["spoken", "callout"]
    start_s: float = Field(ge=0)
    end_s: float = Field(ge=0)
    words: tuple[VoiceWord, ...] = ()


class VoiceTrack(_Lenient):
    """`clips/<rank>/voice/v<version>/voice.json`: our lines placed on the Short's timeline."""

    schema_: Literal[1] = Field(alias="schema")
    engine: str = Field(min_length=1, max_length=64)
    voice: str = Field(min_length=1, max_length=64)
    speed: float = Field(gt=0)
    sample_rate: int = Field(gt=0)
    duration_s: float = Field(gt=0)
    script_sha256: str
    voices_sha256: str | None = None
    """The voices file the engine read (CLP-147); missing means unknown (labelled)."""
    lines: tuple[VoiceLine, ...]


def parse_voice(raw: str | bytes, *, runtime_s: float) -> VoiceTrack:
    try:
        voice = VoiceTrack.model_validate_json(raw, strict=True)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "voice.json"
        raise InvalidVoice(f"voice.json is invalid: {where}: {first['msg']}") from None
    if abs(voice.duration_s - runtime_s) > 0.05:
        raise InvalidVoice(
            f"the voice track is {voice.duration_s:.1f} s, the Short {runtime_s:.1f} s"
        )
    for line in voice.lines:
        if line.end_s < line.start_s or any(w.end_s < w.start_s for w in line.words):
            raise InvalidVoice(f"voice line {line.index} ends before it starts")
    return voice


# --- inputs -----------------------------------------------------------------------------------


def parse_peaks(raw: Any) -> tuple[tuple[float, float], ...]:
    """A candidate's stored `loudness_peaks` JSON as (t_s, lufs) pairs in clip time; none
    when they cannot be read."""
    try:
        return tuple((float(p["t_s"]), float(p["lufs"])) for p in json.loads(raw or "[]"))
    except (ValueError, TypeError, KeyError):
        return ()


@dataclass(frozen=True)
class SourceWord:
    """A transcript word, in seconds from its clip's start."""

    text: str
    start_s: float
    end_s: float


@dataclass(frozen=True)
class ExcerptInput:
    clip_id: str
    start_s: float
    end_s: float
    at_s: float
    login: str
    source_kind: str | None
    words: tuple[SourceWord, ...] = ()
    peaks: tuple[tuple[float, float], ...] = ()
    """The candidate's loudness peaks, (t_s, lufs) in clip time (`loudness_peaks`); the
    thumbnail's background frame is the loudest one inside the excerpt (CLP-148b)."""


@dataclass(frozen=True)
class CardInput:
    text: str
    after_clip: int
    duration_s: float


@dataclass(frozen=True)
class StoryInput:
    hook: str
    hook_type: str
    runtime_s: float
    cards: tuple[CardInput, ...]
    excerpts: tuple[ExcerptInput, ...]


@dataclass(frozen=True)
class Brand:
    """A channel's on-screen identity: the watermark (when on) and the end card."""

    watermark: bool
    text: str
    """The watermark's text, e.g. the channel handle."""
    icon: str
    """The channel icon in the public dir."""
    channel: str
    """The end card's channel name."""


@dataclass(frozen=True)
class Precut:
    """One excerpt to cut into the public dir: `excerpts[src_index]`, from `in_s`."""

    src_index: int
    name: str
    in_s: float
    duration_s: float


@dataclass(frozen=True)
class ShortPlan:
    props: CommentaryProps
    precuts: tuple[Precut, ...]
    speech_start_s: float | None


# --- planning -----------------------------------------------------------------------------------


def choose_palette(recent: Sequence[str | None]) -> str:
    """The least recently used brand palette. `recent` is the palettes of the channel's
    latest Shorts, newest first; a palette never used there comes first, in PALETTES order."""
    last_use: dict[str, int] = {}
    for age, name in enumerate(recent):
        if name in PALETTES and name not in last_use:
            last_use[name] = age
    order = list(PALETTES)
    return max(order, key=lambda n: (last_use.get(n, math.inf), -order.index(n)))


def hook_style(hook_type: str) -> str:
    """The hook card style for the script's `hook_type`."""
    return hook_type if hook_type in ("question", "quote", "stakes") else "stakes"


def _timeline(story: StoryInput) -> list[tuple[str, int, float, float]]:
    """(kind, index, at_s, duration_s) of every clip and card, in play order."""
    items: list[tuple[str, int, float, float]] = []
    t = 0.0

    def cards_after(index: int) -> None:
        nonlocal t
        for i, card in enumerate(story.cards):
            if card.after_clip == index:
                items.append(("card", i, t, card.duration_s))
                t += card.duration_s

    cards_after(-1)
    for index, excerpt in enumerate(story.excerpts):
        duration = excerpt.end_s - excerpt.start_s
        items.append(("clip", index, t, duration))
        t += duration
        cards_after(index)
    return items


def _chunk(words: Sequence[CaptionWord]) -> list[list[CaptionWord]]:
    lines: list[list[CaptionWord]] = []
    for word in words:
        line = lines[-1] if lines else None
        if (
            line is None
            or len(line) >= MAX_CAPTION_WORDS
            or word.start_s - line[-1].end_s > CAPTION_GAP_S
            or line[-1].text[-1:] in ".!?"
        ):
            lines.append([word])
        else:
            line.append(word)
    return lines


def _word(text: str, start: float, end: float, limit: float) -> CaptionWord | None:
    text = " ".join(text.split())[:64]
    start = round(min(max(start, 0.0), limit), 3)
    end = round(min(max(end, start), limit), 3)
    return CaptionWord(text=text, start_s=start, end_s=end) if text else None


def _captions(
    story: StoryInput, voice: VoiceTrack, clips: Sequence[tuple[int, float, float]], runtime: float
) -> list[CaptionLine]:
    ours: list[CaptionLine] = []
    for line in voice.lines:
        if line.kind != "spoken":
            continue
        words = [w for v in line.words if (w := _word(v.text, v.start_s, v.end_s, runtime))]
        for chunk in _chunk(words):
            ours.append(_line("ours", chunk))
    bands = [(c.start_s, c.end_s) for c in ours]
    streamer_words: list[CaptionWord] = []
    for index, at_s, duration in clips:
        excerpt = story.excerpts[index]
        for w in excerpt.words:
            if w.end_s <= excerpt.start_s or w.start_s >= excerpt.end_s:
                continue
            start = at_s + max(0.0, w.start_s - excerpt.start_s)
            end = at_s + min(duration, w.end_s - excerpt.start_s)
            word = _word(w.text, start, end, min(runtime, at_s + duration))
            if word and not any(word.start_s < b and word.end_s > a for a, b in bands):
                streamer_words.append(word)
    streamer = [_line("streamer", chunk) for chunk in _chunk(streamer_words)]
    lines = sorted([*ours, *streamer], key=lambda c: (c.start_s, c.speaker != "ours"))
    if not lines:
        return []
    out: list[CaptionLine] = []
    for line, after in zip(lines, [*lines[1:], None], strict=True):
        end = min(line.end_s, runtime) if after is None else min(line.end_s, after.start_s)
        if out and line.start_s < out[-1].end_s:
            continue  # starts under a line already shown (same start): skip
        if end > line.start_s:
            out.append(line.model_copy(update={"end_s": round(end, 3)}))
    return out


def _line(speaker: Literal["ours", "streamer"], words: Sequence[CaptionWord]) -> CaptionLine:
    return CaptionLine(
        speaker=speaker,
        start_s=words[0].start_s,
        end_s=round(words[-1].end_s + CAPTION_LINGER_S, 3),
        words=tuple(words),
    )


def _callouts(voice: VoiceTrack, runtime: float) -> list[Callout]:
    spoken = sorted(line.start_s for line in voice.lines)
    out = []
    for line in voice.lines:
        text = " ".join(line.text.split())
        if line.kind != "callout" or not text or line.start_s >= runtime:
            continue
        shown = line.end_s - line.start_s
        duration = shown if shown >= CALLOUT_MIN_S else CALLOUT_DEFAULT_S
        later = [t for t in spoken if t > line.start_s + _EPS]
        room = min([runtime, *later]) - line.start_s
        duration = min(CALLOUT_MAX_S, duration, max(room, CALLOUT_MIN_S), runtime - line.start_s)
        out.append(Callout(text=text[:60], start_s=line.start_s, duration_s=round(duration, 3)))
    return out


@dataclass
class _Event:
    at_s: float
    src: str
    rank: int
    """Lower ranks are kept first."""


def plan_sfx(
    *,
    runtime_s: float,
    cuts: Iterable[float],
    callouts: Iterable[float],
    cards: Iterable[float],
    end_card_s: float | None,
    fills: Sequence[Sequence[float]],
    under: Sequence[tuple[float, float]],
    zooms: Iterable[float] = (),
) -> list[Sfx]:
    """SFX at 5-7 per 10 s window (a shorter last window pro rata): a whoosh just before
    each cut and on each face-zoom punch-in (`zooms`, CLP-148b), a pop on each callout and
    card, a ding when the end card lands, then clicks
    on `fills` (lists of candidate times, best first) and, if those run out, on an even
    grid, until each window has its target. Never two within SFX_MIN_SPACING_S, none in
    the last SFX_TAIL_S. Quieter under `under` spans (our voice, the end card)."""
    last = runtime_s - SFX_TAIL_S
    events: list[_Event] = []

    def fits(t: float) -> bool:
        return 0.0 <= t <= last and all(abs(t - e.at_s) >= SFX_MIN_SPACING_S - _EPS for e in events)

    # Rank: what wins a clash (closer than SFX_MIN_SPACING_S) and a full window's cap.
    base = [(t - CUT_LEAD_S, WHOOSH, 0) for t in cuts]
    base += [(t, WHOOSH, 1) for t in zooms]
    base += [(t, POP, 2) for t in callouts]
    base += [(t + 0.2, POP, 2) for t in cards]
    if end_card_s is not None:
        base.append((end_card_s, DING, 2))
    for t, src, rank in sorted(base, key=lambda e: (e[2], e[0])):
        t = round(t, 3)
        if fits(t):
            events.append(_Event(t, src, rank))

    _, target, high = SFX_PER_10S  # the target (6) keeps each window above the minimum
    start = 0.0
    while start < runtime_s - _EPS:
        end = min(start + SFX_WINDOW_S, runtime_s)
        share = (end - start) / SFX_WINDOW_S
        cap, want = math.ceil(high * share - _EPS), round(target * share)
        inside = sorted(
            (e for e in events if start <= e.at_s < end), key=lambda e: (e.rank, e.at_s)
        )
        for extra in inside[cap:]:
            events.remove(extra)
        grid = [start + (i + 0.5) * (end - start) / 12 for i in range(12)]
        for rank, pool in enumerate([*fills, grid], start=3):
            while sum(1 for e in events if start <= e.at_s < end) < want:
                options = [round(t, 3) for t in pool if start <= t < end and fits(round(t, 3))]
                if not options:
                    break
                best = max(
                    options, key=lambda t: min(abs(t - e.at_s) for e in events) if events else 0
                )
                events.append(_Event(best, CLICK, rank))
        start = end
    out = []
    for e in sorted(events, key=lambda e: e.at_s):
        quiet = any(a <= e.at_s < b for a, b in under)
        volume = SFX_GAIN[e.src] * (SFX_UNDER_VOICE if quiet else 1.0)
        out.append(Sfx(src=e.src, at_s=e.at_s, volume=math.floor(volume * 1e4) / 1e4))
    return out


def plan_short(
    story: StoryInput,
    voice: VoiceTrack,
    palette: str,
    brand: Brand,
    *,
    narration_src: str,
    clip_name: Callable[[int], str] = lambda i: f"clips/{i}.mp4",
    zooms: Sequence[Zoom] = (),
    callout_slots: Mapping[int, Literal["middle", "upper"]] | None = None,
) -> ShortPlan:
    """The props of one Short, and the excerpts to pre-cut for it. Times are in ms (3 dp):
    the runtime scripting stored (from unrounded excerpt times) is rounded once, each
    segment starts where the one before ends, and the last one ends at the runtime.

    `zooms` are the Short's face zooms and `callout_slots` moves callouts (by index) off
    faces (CLP-148b, `clipper.commentary.face_zoom`); without them the Short has neither."""
    runtime = round(story.runtime_s, 3)
    items = _timeline(story)
    segments: list[ClipSegment | CardSegment] = []
    precuts: list[Precut] = []
    clips: list[tuple[int, float, float]] = []
    t = 0.0
    for n, (kind, index, _, length) in enumerate(items):
        at_s = round(t, 3)
        duration = round(length, 3)
        if n == len(items) - 1:  # snap the rounding left over, never a real mismatch
            snapped = round(runtime - at_s, 3)
            if abs(snapped - duration) > SNAP_MAX_S:
                raise ValueError(
                    f"the stored runtime {story.runtime_s:g} s does not match its clips and"
                    f" cards ({at_s + duration:g} s)"
                )
            duration = snapped
        t = at_s + duration
        if kind == "card":
            card = story.cards[index]
            segments.append(
                CardSegment(kind="card", at_s=at_s, duration_s=duration, text=card.text[:120])
            )
            continue
        excerpt = story.excerpts[index]
        name = clip_name(index)
        precuts.append(Precut(index, name, excerpt.start_s, duration))
        clips.append((index, at_s, duration))
        segments.append(
            ClipSegment(
                kind="clip",
                src=name,
                at_s=at_s,
                duration_s=duration,
                orientation="vertical" if excerpt.source_kind == "vertical" else "landscape",
                credit=f"Clip: twitch.tv/{excerpt.login}"[:80],
            )
        )
    captions = _captions(story, voice, clips, runtime)
    callouts = [
        c.model_copy(update={"slot": (callout_slots or {}).get(i, c.slot)})
        for i, c in enumerate(_callouts(voice, runtime))
    ]
    zooms = sorted(zooms, key=lambda z: z.start_frame)
    end_card_s = round(max(0.0, runtime - END_CARD_S), 3)
    spoken = [
        Span(start_s=round(line.start_s, 4), end_s=round(min(line.end_s, runtime), 4))
        for line in voice.lines
        if line.kind == "spoken" and line.start_s < runtime
    ]
    spans = [*spoken, Span(start_s=end_card_s, end_s=runtime)]
    cuts = [s.at_s for s in segments[1:]]
    fills = [
        [c.start_s for c in captions if c.speaker == "ours"],
        [c.start_s for c in captions if c.speaker == "streamer"],
    ]
    sfx = plan_sfx(
        runtime_s=runtime,
        cuts=cuts,
        callouts=[c.start_s for c in callouts],
        cards=[s.at_s for s in segments if s.kind == "card"],
        end_card_s=end_card_s,
        fills=fills,
        under=[(s.start_s, s.end_s) for s in spans],
        zooms=[round(z.start_frame / FPS, 3) for z in zooms],
    )
    hook_text = " ".join(story.hook.split())[:120]
    props = CommentaryProps(
        schema_version=SCHEMA_VERSION,
        duration_s=runtime,
        palette=PALETTES[palette],
        segments=tuple(segments),
        hook=Hook(text=hook_text, style=HookStyle(hook_style(story.hook_type)), duration_s=HOOK_S)
        if hook_text
        else None,
        captions=tuple(captions),
        callouts=tuple(callouts),
        narration=narration_src,
        duck=Duck(gain=round(10 ** (DUCK_DB / 20), 4), spans=tuple(spans)),
        sfx=tuple(sfx),
        watermark=Watermark(
            icon=brand.icon,
            text=brand.text,
            interval_s=WATERMARK_INTERVAL_S,
            opacity=WATERMARK_OPACITY,
        )
        if brand.watermark
        else None,
        end_card=EndCard(
            start_s=end_card_s,
            duration_s=round(runtime - end_card_s, 3),
            channel=brand.channel,
            icon=brand.icon,
        ),  # fmt: skip
        progress_bar=True,
        zooms=tuple(zooms),
    )
    starts = [w.start_s for c in captions for w in c.words]
    return ShortPlan(props, tuple(precuts), min(starts) if starts else None)


def narration_kind(voice: VoiceTrack) -> Literal["generic_tts", "cloned_voice"]:
    """Only a stock voice of the pinned Kokoro voices file skips the AI label: the engine,
    the voices file and the voice name must all match. Anything else needs the label."""
    generic = (
        voice.engine == KOKORO_ENGINE
        and voice.voices_sha256 == KOKORO_VOICES_SHA256
        and voice.voice in KOKORO_STOCK_VOICES
    )
    return "generic_tts" if generic else "cloned_voice"


def summary_edl(plan: ShortPlan, *, video: str, voice: VoiceTrack) -> EDL:
    """The render sidecar's `edl`: the Short's own video as the source, its hook, every
    caption word on the Short's timeline, and the narration (spec, "Render sidecar")."""
    props = plan.props
    words = sorted((w for c in props.captions for w in c.words), key=lambda w: (w.start_s, w.end_s))
    hook = props.hook
    return parse_edl(
        {
            "source": {"path": video, "in_s": 0.0, "out_s": props.duration_s},
            "hook": None
            if hook is None
            else {"text": hook.text, "style": hook.style.value, "duration_s": hook.duration_s},
            "words": [w.model_dump() for w in words],
            "narration": {
                "kind": narration_kind(voice),
                "engine": voice.engine,
                "voice": voice.voice,
            },
        }
    )


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    sys.stdout.write(dump_json_schema())
