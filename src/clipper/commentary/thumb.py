"""The custom 9:16 thumbnail of a commentary Short (CLP-148b): the `CommentaryThumb` props.

The render stage makes the thumbnail with a Remotion still (`CommentaryThumb`,
render/src/commentary/CommentaryThumb.tsx) right after the Short's video, in the same
render slot. The still shows:

- **The background**: one frame of a used clip, laid out as the Short shows it (a vertical
  clip full-frame; a landscape one in the studio v5 window over a blurred copy of itself).
  The frame is THUMB_PEAK_LEAD_S before the loudest `loudness_peaks` entry (the reaction)
  inside a used excerpt, never before that excerpt starts; the peaks are in clip time, so
  a peak outside every excerpt is dropped. With no usable peak it is the middle of the
  first excerpt. ffmpeg cuts it from the candidate's source file
  into the render's public dir (FRAME_PUBLIC).
- **The words**: the script's `thumb_text` (2-4 words, at most 24 characters), else 2-4
  whole words from the start of the hook (`thumb_words`), big, in the Short's palette,
  inside the centre 1080x1350 of the frame. With neither (no such run of whole words),
  there is no still and the frame grab stays the thumbnail.
- **The channel icon**, small, in one corner. No publisher art or logos.

This pydantic model is the source of truth for the composition's props, like
`render_plan.CommentaryProps` is for `CommentaryShort`. `dump_json_schema()` produces the
JSON Schema committed at `render/schema/commentary_thumb.schema.json`, which
`render/src/commentary/thumbValidate.ts` checks with ajv. A test asserts the file never
drifts. Regenerate after changing the model:

    uv run python -m clipper.commentary.thumb > render/schema/commentary_thumb.schema.json
"""

from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ConfigDict, Field, model_validator

from clipper.commentary.render_plan import (
    PALETTES,
    Palette,
    PublicPath,
    StoryInput,
    _public,
    _Strict,
)
from clipper.commentary.script import (
    MAX_THUMB_CHARS,
    MAX_THUMB_WORDS,
    MIN_THUMB_WORDS,
    clean_thumb_text,
)

SCHEMA_VERSION = 1
FRAME_PUBLIC = "thumb/frame.jpg"
"""Where the background frame is cut to, in the render's public dir."""
THUMB_PEAK_LEAD_S = 0.2
"""A loudness peak's time is the end of its 400 ms momentary window (ebur128): the frame
is taken this much earlier, nearer the middle of the loud moment."""
_PUNCT = ".,;:!?…\"'“”‘’()[]-–—"
_FILLER = frozenset(
    ["a", "an", "and", "at", "but", "by", "for", "from", "in", "into", "of", "on", "or",
     "so", "the", "to", "with"]
)  # fmt: skip
"""Words a hook-made thumbnail never ends on (while it has more than MIN_THUMB_WORDS)."""


THUMB_TEXT_PATTERN = r"^\S+(?: \S+){1,3}$"
"""2-4 words, one space apart (the same regex in pydantic and in the JSON Schema)."""


class ThumbProps(_Strict):
    """Props of the Remotion `CommentaryThumb` still (1080x1920, JPEG)."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, allow_inf_nan=False, title="CommentaryThumbProps"
    )

    schema_version: Literal[1]
    frame: PublicPath
    """The background frame, a still image in the public dir."""
    orientation: Literal["vertical", "landscape"]
    """vertical: full-frame; landscape: in the window over a blurred copy (as the Short)."""
    text: str = Field(min_length=1, max_length=MAX_THUMB_CHARS, pattern=THUMB_TEXT_PATTERN)
    """2-4 words, one space apart."""
    palette: Palette
    icon: PublicPath | None = None
    """The channel icon in the public dir, shown small in a corner."""

    @model_validator(mode="after")
    def _check(self) -> ThumbProps:
        """Mirrored by `semanticErrors` in render/src/commentary/thumbValidate.ts."""
        for path in (self.frame, self.icon):
            if path is not None:
                _public(path)
        return self


@dataclass(frozen=True)
class ThumbPlan:
    props: ThumbProps
    src_index: int
    """The excerpt whose source file the frame is cut from."""
    at_s: float
    """Where, in seconds of that source clip."""


def thumb_words(stored: Any, hook: str) -> str:
    """The thumbnail's words: the script's `thumb_text` when it keeps the rules, else 2-4
    whole words from the start of the hook within MAX_THUMB_CHARS. Each hook word loses
    its leading and trailing punctuation and quotes, trailing filler words go while more
    than MIN_THUMB_WORDS are left, and no word is ever cut. "" when there is no such run
    (the frame grab then stays the thumbnail)."""
    words = clean_thumb_text(stored)
    if words:
        return words
    picked = [w for w in (w.strip(_PUNCT) for w in hook.split()) if w][:MAX_THUMB_WORDS]
    while len(picked) > MIN_THUMB_WORDS and len(" ".join(picked)) > MAX_THUMB_CHARS:
        picked.pop()
    while len(picked) > MIN_THUMB_WORDS and picked[-1].casefold() in _FILLER:
        picked.pop()
    text = " ".join(picked)
    if len(picked) < MIN_THUMB_WORDS or len(text) > MAX_THUMB_CHARS:
        return ""
    return text


def frame_moment(story: StoryInput) -> tuple[int, float]:
    """(excerpt index, seconds of its source clip) of the background frame: THUMB_PEAK_LEAD_S
    before the loudest peak inside a used excerpt (the first one on a tie), but not before
    the excerpt starts; else the middle of the first excerpt. A peak at an excerpt's end is
    outside it."""
    best: tuple[float, int, float] | None = None
    for index, excerpt in enumerate(story.excerpts):
        for t_s, lufs in excerpt.peaks:
            if not (math.isfinite(t_s) and math.isfinite(lufs)):
                continue
            if excerpt.start_s <= t_s < excerpt.end_s and (best is None or lufs > best[0]):
                best = (lufs, index, t_s)
    if best is not None:
        _, index, t_s = best
        return index, round(max(story.excerpts[index].start_s, t_s - THUMB_PEAK_LEAD_S), 3)
    first = story.excerpts[0]
    return 0, (first.start_s + first.end_s) / 2


def plan_thumb(
    story: StoryInput, stored_text: Any, palette: str, icon: str | None
) -> ThumbPlan | None:
    """The still's props and the frame's source moment; None when the story has no words
    for it (no usable `thumb_text` and no 2-4 whole hook words within MAX_THUMB_CHARS):
    the frame grab stays the thumbnail."""
    text = thumb_words(stored_text, story.hook)
    if not text or not story.excerpts:
        return None
    index, at_s = frame_moment(story)
    kind = story.excerpts[index].source_kind
    props = ThumbProps(
        schema_version=SCHEMA_VERSION,
        frame=FRAME_PUBLIC,
        orientation="vertical" if kind == "vertical" else "landscape",
        text=text,
        palette=PALETTES[palette],
        icon=icon,
    )
    return ThumbPlan(props, index, round(at_s, 3))


def parse_props(data: str | bytes) -> ThumbProps:
    """Validate props JSON with strict JSON types, as ajv does."""
    return ThumbProps.model_validate_json(data, strict=True)


def export_json_schema() -> dict[str, Any]:
    schema = ThumbProps.model_json_schema(mode="validation")
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://clipper.local/schema/commentary_thumb.schema.json"
    return schema


def dump_json_schema() -> str:
    return json.dumps(export_json_schema(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":  # pragma: no cover - thin CLI shim
    sys.stdout.write(dump_json_schema())
