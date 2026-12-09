"""Commentary `rendering` stage (CLP-148a): turn each voiced story into a Short for review.

Input, per story the scripting stage stored (a `re_rendering` clip with version 1 and its
`commentary_stories` row, CLP-146): the voice track `clips/<rank>/voice/v<version>/`
(`narration.wav` + `voice.json`, the CLP-147 contract), and each used candidate's source
file and transcript (CLP-145). `clipper.commentary.render_plan` plans the Short: the clips
in the scripted order (a vertical Twitch clip full-frame, any other over a blurred fill),
the script cards, our captions in yellow and the streamer's in white, callouts, ducking,
SFX, the channel's watermark (when on) and the end card, in the least recently used brand
palette of the channel's latest Shorts. `clipper.render.stage_commentary` pre-cuts the
clips, renders the `CommentaryShort` composition and masters it to -13 LUFS, true peak at
most -1 dBTP. Before that, face zooms (CLP-148b part 2, `clipper.commentary.face_zoom`):
the loudest `loudness_peaks` moments punch in on the streamer's face, found by one hardened
detection child per used clip with a zoom moment or a callout
(`clipper.commentary.face_detect`; all of a Short's children share FACE_DETECT_BUDGET_S),
and callouts over a face move up; a zoom whose face a callout covers wherever it goes is
dropped. Any detection failure (a child failing or timing out, the face model missing)
means no zooms in that clip and one warning per Short (one per stage run for a missing
model); zooms never fail, retry or archive a Short. The thumbnail (CLP-148b) is the
`CommentaryThumb` still (`clipper.commentary.thumb`): the frame 0.2 s before the loudest
`loudness_peaks` moment inside a used clip, the script's `thumb_text` (else 2-4 whole words
from the start of the hook) in the Short's palette, and the channel icon. It renders after
the video, in the same render slot; if it fails, times out or is 2 MB or more, the mid-hook
frame grab stays the thumbnail, with one warning, and the Short goes on. A stage budget
spent at the still is not a thumbnail problem: it stops the render like any other step
(StageTimeout). The quality gates run with the commentary targets (-13 LUFS, speech within
0.3 s). Then one transaction, fenced on the job's lease (CLP-66), attaches the render to
version 1 (`clips_repo.attach_render`: `pending_review`, or `needs_attention` when a gate
failed; the palette joins the story's `format`) and publishes
`clips/<rank>/v<version>.{mp4,jpg,json}`.

Failures reuse the clip render stage's machinery (`clipper.pipeline.render_clips`): one
render slot of `max_concurrent_renders` shared with clip renders (busy: `Deferred`), a
failure count per story in `clips/<rank>/render_failures.json` (MAX_RENDER_FAILURES, then
the story is left out), stories never failed first, a stage budget per story
(COMMENTARY_WORST_CASE_S), deferral after progress and the 48 h failing-episode cap.

A story that cannot render (no voice track, a voice that does not fit, unreadable story,
props the composition rejects, too many failures) is left out: once the stage is over it
is archived and its candidates are freed for a later day
(`clips_repo.archive_unrendered`). If no Short of the day rendered, the job then fails
(the worker alerts); a retried day whose stories were all archived fails again rather
than reaching `clips_ready` with no Short.

Every other way the job ends here frees the day too (`_abandon`): a `PermanentError`
(no channel, a missing icon, the 48 h cap) and, on the job's last attempt
(`attempts == MAX_ATTEMPTS`), any error the worker would otherwise retry (a render error
or stage timeout with no progress, a failed publish); and a job the queue fails at claim
because its workers died mid-stage (`release_given_up`, the stage's `on_give_up` hook).
Each story still `re_rendering` is archived (fenced on the lease, except at claim) and its
candidates freed, its failure marker and any published file removed. A `Deferred` is
not an end (it never uses up an attempt), and a lost lease writes nothing.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from clipper.clips_repo import (
    WAITING_FOR_RENDER,
    AttachConflict,
    archive_unrendered,
    attach_render,
)
from clipper.commentary import discovery, sfx, thumb
from clipper.commentary import face_detect as fd
from clipper.commentary import face_zoom as fz
from clipper.commentary import render_plan as rp
from clipper.commentary.config import (
    Channel,
    CommentaryConfig,
    default_brand_dir,
)
from clipper.commentary.script import MAX_STORY_CLIPS
from clipper.edl import FPS
from clipper.jobs.models import Job
from clipper.jobs.queue import MAX_ATTEMPTS, JobConflict, backoff
from clipper.jobs.stages import Deferred, PermanentError, StageContext, StageDef
from clipper.pipeline.common import (
    SLOT_RETRY,
    STAGE_BUDGET_S,
    Deadline,
    StageTimeout,
    render_slot,
    strip_control,
)
from clipper.pipeline.quality import GATES_TIMEOUT_S, check_clip
from clipper.pipeline.reframe import MODEL_TIMEOUT_S as FACE_MODEL_TIMEOUT_S
from clipper.pipeline.reframe import ensure_model as ensure_face_model
from clipper.pipeline.render_clips import (
    FAILING_MARKER,
    MAX_REASON_CHARS,
    MAX_RENDER_FAILURES,
    _defer,
    _failures,
    _fence,
    _left_out,
    _marker,
    _record_failure,
    _try_order,
)
from clipper.pipeline.transcribe import ChunkTranscript
from clipper.redact import redact
from clipper.render import (
    COMMENTARY_TARGET_LUFS,
    DEFAULT_FFMPEG_TIMEOUT_S,
    DEFAULT_FINALIZE_BUDGET_S,
    DEFAULT_RENDER_TIMEOUT_S,
    DEFAULT_STILL_TIMEOUT_S,
    THUMB_FRAME_TIMEOUT_S,
    InvalidClipError,
    RenderError,
    Runner,
    StagedClip,
    ThumbStill,
    child_env,
    run_process,
    sigterm_as_exit,
    stage_commentary,
)

logger = logging.getLogger(__name__)

SPEECH_START_MAX_S = 0.3
"""Commentary Shorts open on our first line within this (spec, "Quality gates")."""
LANGUAGE = "en"
VOICE_DIR = "voice"
NARRATION = "narration.wav"
VOICE_JSON = "voice.json"
ICON_PUBLIC = "brand/icon.png"
RECENT_PALETTES = 5
"""How many of the channel's latest Shorts the palette rotation looks at."""
FACE_DETECT_BUDGET_S = 240.0
"""All of one Short's face detection children together (CLP-148b part 2): each gets
`min(DETECT_TIMEOUT_S, what is left)`; a child that would start with none left fails like
any other (no zooms in its clip)."""
COMMENTARY_WORST_CASE_S = (
    DEFAULT_RENDER_TIMEOUT_S + DEFAULT_FINALIZE_BUDGET_S
    + (MAX_STORY_CLIPS + 1) * DEFAULT_FFMPEG_TIMEOUT_S
    + THUMB_FRAME_TIMEOUT_S + DEFAULT_STILL_TIMEOUT_S
    + FACE_MODEL_TIMEOUT_S + FACE_DETECT_BUDGET_S
    + GATES_TIMEOUT_S
)  # fmt: skip
"""Remotion (900 s), the finalize budget (600 s), a pre-cut per clip and the frame grab
(300 s each), the still's frame cut (30 s), the thumbnail still (120 s, a second Chrome
launch, CLP-148b), the face model fetch (30 s), the Short's face detection (240 s shared
by its children, CLP-148b part 2) and the gates (180 s): 4800 s. A Short starts only with
this much of the stage budget left; each step's timeout is cut to what is left
(`stage_commentary(step_timeout=...)`)."""
assert COMMENTARY_WORST_CASE_S < STAGE_BUDGET_S, "a stage run must fit at least one Short"


class _LeftOut(Exception):
    """This story cannot render as it is (retrying it unchanged fails the same way)."""


class _NoAsr:
    """Commentary Shorts have no jump-cut joins, so the join gate never transcribes."""

    def ensure_model(self, timeout_s: float) -> Path | None:
        return None

    def transcribe(self, audio: Path, *, language: str | None, timeout_s: float) -> ChunkTranscript:
        raise RuntimeError("a commentary Short has no joins to transcribe")


@dataclass(frozen=True)
class Story:
    clip_id: int
    rank: int
    version: int
    runtime_s: float
    hook: str
    script: Any
    excerpts: Any
    story_format: dict[str, Any]


def _stories(conn: sqlite3.Connection, job_id: int) -> tuple[int, list[Story]]:
    """(all clips of the job, the stories still waiting for their render)."""
    total = int(
        conn.execute("SELECT COUNT(*) FROM clips WHERE job_id = ?", (job_id,)).fetchone()[0]
    )
    rows = conn.execute(
        "SELECT c.id, c.rank, c.current_version, v.end_s, s.hook, s.script, s.excerpts,"
        " s.format FROM clips c"
        " JOIN clip_versions v ON v.clip_id = c.id AND v.version = c.current_version"
        " LEFT JOIN commentary_stories s ON s.clip_id = c.id AND s.version = c.current_version"
        " WHERE c.job_id = ? AND c.status = ? ORDER BY c.rank",
        (job_id, WAITING_FOR_RENDER),
    ).fetchall()
    stories = []
    for row in rows:
        stories.append(
            Story(
                clip_id=int(row[0]),
                rank=int(row[1]),
                version=int(row[2]),
                runtime_s=float(row[3]),
                hook=row[4] or "",
                script=_loads(row[5]),
                excerpts=_loads(row[6]),
                story_format=fmt if isinstance(fmt := _loads(row[7]), dict) else {},
            )
        )
    return total, stories


def _loads(raw: Any) -> Any:
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def recent_palettes(
    conn: sqlite3.Connection, account: str, clip_id: int, limit: int = RECENT_PALETTES
) -> list[str | None]:
    """Palettes of the channel's latest rendered Shorts, newest first (later day, then
    higher rank): earlier Shorts of the same day count too."""
    rows = conn.execute(
        "SELECT json_extract(s.format, '$.palette') FROM commentary_stories s"
        " JOIN clips c ON c.id = s.clip_id AND c.current_version = s.version"
        " JOIN jobs j ON j.id = c.job_id"
        " WHERE j.platform = 'commentary' AND j.creator = ? AND c.id != ?"
        " AND json_valid(s.format) AND json_extract(s.format, '$.palette') IS NOT NULL"
        " ORDER BY j.item_id DESC, c.rank DESC LIMIT ?",
        (account, clip_id, limit),
    ).fetchall()
    return [r[0] if isinstance(r[0], str) else None for r in rows]


def _inside(media_dir: Path, rel: Any) -> Path:
    if not isinstance(rel, str) or not rel:
        raise _LeftOut("a candidate has no file")
    path = (media_dir / rel).resolve()
    if not path.is_relative_to(media_dir.resolve()):
        raise _LeftOut(f"candidate file outside the media dir: {rel!r}")
    return path


def _words(path: Path | None) -> tuple[rp.SourceWord, ...]:
    """The candidate transcript's words (clip time); none if it cannot be read."""
    if path is None:
        return ()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return tuple(
            rp.SourceWord(str(w["word"]).strip(), float(w["start"]), float(w["end"]))
            for w in data.get("words") or ()
            if str(w["word"]).strip()
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("cannot read transcript %s: %s", path.name, type(exc).__name__)
        return ()


def _thumb(
    story: Story, story_input: rp.StoryInput, palette: str, sources: Sequence[Path]
) -> ThumbStill | None:
    """The custom thumbnail's still, or None (the frame grab stays the thumbnail)."""
    try:
        plan = thumb.plan_thumb(story_input, story.script.get("thumb_text"), palette, ICON_PUBLIC)
    except (ValidationError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Short %s: no custom thumbnail (%s)", story.rank, type(exc).__name__)
        return None
    if plan is None:
        return None
    return ThumbStill(
        source=sources[plan.src_index],
        at_s=plan.at_s,
        frame=plan.props.frame,
        props=plan.props.model_dump(mode="json"),
    )


class _FaceFinder:
    """The faces at given times of one clip (`clipper.commentary.face_detect.find_faces`)
    through the stage's runner. The face model is checked (fetched once if missing) on
    first use; a missing model is told once per stage run, not once per Short."""

    def __init__(self, runner: Runner, deadline: Deadline) -> None:
        self.runner, self.deadline = runner, deadline
        self._model: Path | None = None
        self._checked = self.told_missing = False

    def model(self) -> Path | None:
        if not self._checked:
            self._model = ensure_face_model(timeout_s=self.deadline.timeout(FACE_MODEL_TIMEOUT_S))
            self._checked = True
        return self._model

    def __call__(
        self, source: Path, orientation: fd.Orientation, times: Sequence[float], timeout_s: float
    ) -> list[list[fd.Face]]:
        model = self.model()
        if model is None:
            raise fd.FaceDetectionError("the face model is missing")
        with tempfile.TemporaryDirectory(prefix="clipper-faces-") as tmp:
            return fd.find_faces(
                model, source, orientation, times,
                runner=self.runner, env=child_env(Path(tmp)), timeout_s=timeout_s,
            )  # fmt: skip


def _found_faces(
    story: Story,
    wanted: dict[int, tuple[fd.Orientation, set[float]]],
    sources: Sequence[Path],
    find: _FaceFinder,
) -> dict[int, dict[float, list[fd.Face]]]:
    """The faces at the wanted times of each clip: one child per clip, all of them within
    FACE_DETECT_BUDGET_S, under `sigterm_as_exit` (docker stop kills the child's process
    group and removes its temp dir). A failed clip is left out; one warning lists them. A
    spent stage budget (StageTimeout) stops the render like any other step."""
    clock = find.deadline.clock
    ends = clock() + FACE_DETECT_BUDGET_S
    found: dict[int, dict[float, list[fd.Face]]] = {}
    failed: list[str] = []
    with sigterm_as_exit():
        for src_index, (orientation, times) in sorted(wanted.items()):
            asked = sorted(times)
            try:
                left = ends - clock()
                if left <= 1.0:
                    raise fd.FaceDetectionError("the Short's face detection budget is spent")
                timeout_s = find.deadline.timeout(min(fd.DETECT_TIMEOUT_S, left))
                faces = find(sources[src_index], orientation, asked, timeout_s)
            except StageTimeout:
                raise
            except Exception as exc:  # never BaseException: SIGTERM (SystemExit) still stops us
                lines = str(exc).splitlines()
                reason = redact(strip_control(lines[0] if lines else type(exc).__name__))
                failed.append(f"clip {src_index + 1}: {reason}")
                continue
            found[src_index] = dict(zip(asked, faces, strict=True))
    if failed:
        logger.warning(
            "Short %s: no face zooms in %s", story.rank, "; ".join(failed)[:MAX_REASON_CHARS]
        )
    return found


def _face_zooms(
    story: Story,
    story_input: rp.StoryInput,
    plan: rp.ShortPlan,
    sources: Sequence[Path],
    find: _FaceFinder,
) -> tuple[list[rp.Zoom], dict[int, Any]]:
    """The Short's face zooms and the callouts to move off faces. One detection child per
    clip with a zoom moment or a callout (`_found_faces`); a failed child means no zooms
    in that clip and no faces under its callouts."""
    moments = fz.zoom_moments(story_input, plan)
    probes = fz.callout_probes(plan)
    wanted: dict[int, tuple[fd.Orientation, set[float]]] = {}
    for src_index, orientation, times in [
        *((m.src_index, m.orientation, m.sample_times) for m in moments),
        *((p.src_index, p.orientation, (p.time_s,)) for p in probes),
    ]:
        wanted.setdefault(src_index, (orientation, set()))[1].update(times)
    if not wanted:
        return [], {}
    if find.model() is None:
        if not find.told_missing:
            logger.warning("no face zooms in this run: the face model is missing")
            find.told_missing = True
        return [], {}
    found = _found_faces(story, wanted, sources, find)
    hook = plan.props.hook
    slots, zooms = fz.place_callouts(
        plan.props.callouts,
        hook.duration_s if hook is not None else 0.0,
        fz.resolve_zooms(moments, found),
        fz.callout_sightings(plan, found),
    )
    for zoom, g in zooms:
        logger.info(
            "Short %s: face zoom at %.2f s, %.2fx, face %.0f%% high at (%.2f, %.2f)",
            story.rank, zoom.start_frame / FPS, g.scale, g.face_h * 100, *g.face_centre,
        )  # fmt: skip
    return [z for z, _ in zooms], dict(slots)


def _story_input(
    conn: sqlite3.Connection, media_dir: Path, story: Story
) -> tuple[rp.StoryInput, list[Path]]:
    """The planner's input and each excerpt's source file, in excerpt order."""
    try:
        cards = tuple(
            rp.CardInput(str(c["text"]), int(c["after_clip"]), float(c["duration_s"]))
            for c in story.script.get("cards") or ()
        )
        excerpts: list[rp.ExcerptInput] = []
        sources: list[Path] = []
        for e in story.excerpts:
            row = conn.execute(
                "SELECT source_path, transcript_path, source_kind, loudness_peaks"
                " FROM story_candidates WHERE id = ?",
                (int(e["candidate_id"]),),
            ).fetchone()
            if row is None:
                raise _LeftOut(f"candidate {e['candidate_id']} is gone")
            sources.append(_inside(media_dir, row[0]))
            transcript = _inside(media_dir, row[1]) if row[1] else None
            excerpts.append(
                rp.ExcerptInput(
                    clip_id=str(e["clip_id"]),
                    start_s=float(e["start_s"]),
                    end_s=float(e["end_s"]),
                    at_s=float(e["at_s"]),
                    login=str(e["login"]),
                    source_kind=row[2] or e.get("source_kind"),
                    words=_words(transcript),
                    peaks=rp.parse_peaks(row[3]),
                )
            )
        hook_type = str(story.story_format.get("hook_type", ""))
    except (AttributeError, TypeError, KeyError, ValueError) as exc:
        raise _LeftOut(f"the stored story is unreadable ({type(exc).__name__})") from None
    if not excerpts:
        raise _LeftOut("the stored story has no clip")
    return (
        rp.StoryInput(
            hook=story.hook,
            hook_type=hook_type,
            runtime_s=story.runtime_s,
            cards=cards,
            excerpts=tuple(excerpts),
        ),
        sources,
    )


def _channel(job: Job, config: CommentaryConfig) -> Channel:
    channel = next((c for c in config.channels if c.account == job.creator), None)
    if channel is None:
        raise PermanentError(f"no commentary channel for account {job.creator}")
    return channel


def _icon(channel: Channel, brand_dir: Path) -> Path:
    assert channel.icon is not None  # set by the Channel model
    path = brand_dir / channel.icon
    if not path.is_file():
        raise PermanentError(f"the channel icon {channel.icon} is missing from {brand_dir}")
    return path


def _brand(channel: Channel) -> rp.Brand:
    return rp.Brand(
        watermark=channel.watermark,
        text=channel.watermark_text or channel.brand_name,
        icon=ICON_PUBLIC,
        channel=channel.brand_name,
    )


@dataclass(frozen=True)
class Rendered:
    """One Short rendered and checked, its files staged (not published yet)."""

    staged: StagedClip
    palette: str
    gate_reasons: list[str]


def render_story(
    job: Job,
    ctx: StageContext,
    channel: Channel,
    story: Story,
    *,
    brand_dir: Path,
    runner: Runner,
    render_dir: Path | None = None,
) -> Rendered:
    """Render one story outside the stage, as the stage renders each story: for "regenerate
    with note" (CLP-149b), whose caller holds the render slot and owns every failure. Any
    error is raised; nothing is archived, freed or counted here."""
    deadline = Deadline()  # a fresh stage budget fits one Short (COMMENTARY_WORST_CASE_S)
    icon = _icon(channel, brand_dir)
    find = _FaceFinder(runner, deadline)
    staged, plan, reasons = _render_one(
        job, ctx, story, _brand(channel), icon, deadline, runner, render_dir, find
    )
    return Rendered(staged, plan.props.palette.name, reasons)


def render_stories(
    job: Job,
    ctx: StageContext,
    *,
    load: Callable[[StageContext], CommentaryConfig] | None = None,
    brand_dir: Path | None = None,
    runner: Runner | None = None,
    render_dir: Path | None = None,
) -> None:
    """The stage. `load` (commentary.yaml), `brand_dir`, `runner` and `render_dir` are
    seams."""
    slots = ctx.config.settings.max_concurrent_renders
    with render_slot(ctx.media_dir.parent, slots) as held:
        if not held:
            raise Deferred(ctx.clock() + SLOT_RETRY, f"all {slots} render slot(s) are busy")
        try:
            _render_stories(
                job,
                ctx,
                load or discovery.load_commentary_config,
                brand_dir or default_brand_dir(),
                runner or run_process,
                render_dir,
            )
        except (Deferred, JobConflict):
            raise  # not an end: a deferral keeps its attempt; a lost lease writes nothing
        except PermanentError as exc:
            _abandon(job, ctx, str(exc))
            raise
        except Exception as exc:
            if job.attempts >= MAX_ATTEMPTS:  # the worker gives the job up after this one
                _abandon(job, ctx, f"out of attempts: {exc}")
            raise


def _render_stories(
    job: Job,
    ctx: StageContext,
    load: Callable[[StageContext], CommentaryConfig],
    brand_dir: Path,
    runner: Runner,
    render_dir: Path | None,
) -> None:
    deadline = Deadline()
    total, stories = _stories(ctx.conn, job.id)
    if total == 0:
        raise PermanentError("no story to render (the scripting stage stored none)")
    if not stories:  # a rerun after every story was attached or archived
        if not _rendered(ctx.conn, job.id):
            raise PermanentError("no Short of this day rendered; every story was archived")
        return
    channel = _channel(job, load(ctx))
    icon = _icon(channel, brand_dir)
    brand = _brand(channel)
    left_out: list[tuple[Story, str, Path]] = []
    retry: RenderError | None = None
    rendered = counted = worst = 0
    find = _FaceFinder(runner, deadline)
    order = sorted(
        stories,
        key=lambda s: _try_order(_failures(_marker(ctx.media_dir, s.rank))[0]),
    )
    for story in order:
        rank = story.rank
        marker = _marker(ctx.media_dir, rank)
        failures, error = _failures(marker)
        if failures >= MAX_RENDER_FAILURES:
            left_out.append((story, _left_out(rank, failures, error), marker))
            continue
        try:
            if deadline.remaining() < COMMENTARY_WORST_CASE_S:
                raise StageTimeout(f"stage budget left too small for Short {rank}; resuming later")
            staged, plan, reasons = _render_one(
                job, ctx, story, brand, icon, deadline, runner, render_dir, find
            )
        except _LeftOut as exc:
            reason = redact(strip_control(str(exc)))
            left_out.append((story, f"clip {rank}: {reason}"[:MAX_REASON_CHARS], marker))
            continue
        except InvalidClipError as exc:
            reason = redact(strip_control(str(exc).splitlines()[0]))
            left_out.append((story, f"clip {rank}: {reason}"[:MAX_REASON_CHARS], marker))
            continue
        except RenderError as exc:
            reason = redact(strip_control(str(exc).splitlines()[0]))[:MAX_REASON_CHARS]
            failures += 1
            saved = _record_failure(marker, failures, reason)
            if saved:
                counted += 1
                worst = max(worst, failures)
            if saved and failures >= MAX_RENDER_FAILURES:
                logger.warning(
                    "job %s: Short %s failed %d times, leaving it out: %s",
                    job.id, rank, failures, reason,
                )  # fmt: skip
                left_out.append((story, _left_out(rank, failures, reason), marker))
                continue
            logger.warning("job %s: Short %s failed, will retry: %s", job.id, rank, reason)
            retry = retry or exc
            continue
        except StageTimeout as exc:
            if not (rendered or counted):
                raise
            note = f"{rendered} Short(s) rendered, {counted} failure(s) counted"
            failing = retry is not None or counted > 0
            raise _defer(ctx, ctx.clock(), f"{exc} ({note})", failing=failing) from None
        if reasons:
            logger.info("job %s: Short %s quality gates: %s", job.id, rank, ", ".join(reasons))
        try:
            attach_render(
                ctx.conn,
                clip_id=story.clip_id,
                version=story.version,
                result=staged.result,
                gate_reasons=tuple(reasons),
                story_format={**story.story_format, "palette": plan.props.palette.name},
                fence=_fence(job, ctx),
                publish=staged.publish,
            )
        except JobConflict:
            raise  # lease lost: the work dir may be the new owner's by now, so leave it
        except AttachConflict as exc:
            staged.discard()
            logger.warning("job %s: %s; render dropped", job.id, exc)
            continue
        except BaseException:
            staged.discard()
            raise
        staged.discard()
        rendered += 1
        with contextlib.suppress(OSError):
            marker.unlink(missing_ok=True)
    if retry is not None:
        if not (rendered or counted):
            raise retry
        reason = redact(strip_control(str(retry).splitlines()[0]))[:MAX_REASON_CHARS]
        note = f"{rendered} Short(s) rendered, {counted} failure(s) counted"
        raise _defer(ctx, ctx.clock() + backoff(max(worst, 1)), f"{reason} ({note})", failing=True)
    with contextlib.suppress(OSError):
        (ctx.media_dir / FAILING_MARKER).unlink(missing_ok=True)
    _settle(job, ctx, left_out)


def _rendered(conn: sqlite3.Connection, job_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM clips WHERE job_id = ? AND status NOT IN (?, 'archived')",
            (job_id, WAITING_FOR_RENDER),
        ).fetchone()[0]
    )


def _settle(job: Job, ctx: StageContext, left_out: Sequence[tuple[Story, str, Path]]) -> None:
    """The stage is over: archive what was left out (its clips go back to the pool), then
    fail the job if no Short of the day rendered."""
    reasons = [reason for _, reason, _ in left_out]
    for story, reason, _marker_path in left_out:
        if archive_unrendered(
            ctx.conn, clip_id=story.clip_id, reason=reason, fence=_fence(job, ctx)
        ):
            _forget(ctx.media_dir, story)
    if reasons:
        logger.warning(
            "job %s: %d Short(s) left out and archived: %s",
            job.id,
            len(reasons),
            "; ".join(reasons),
        )
    if not _rendered(ctx.conn, job.id):
        raise PermanentError("no commentary Short could be rendered: " + "; ".join(reasons))


def _published(media_dir: Path, story: Story) -> list[Path]:
    clip_dir = media_dir / "clips" / str(story.rank)
    return [clip_dir / f"v{story.version}.{ext}" for ext in ("mp4", "jpg", "json")]


def _forget(media_dir: Path, story: Story) -> None:
    """An archived story's failure marker and any file a failed publish left behind."""
    for path in (_marker(media_dir, story.rank), *_published(media_dir, story)):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _free_day(
    conn: sqlite3.Connection,
    media_dir: Path,
    job_id: int,
    note: str,
    fence: Callable[[sqlite3.Connection], None] | None,
) -> None:
    """Archive every story of the job still waiting for its render, free its candidates
    and drop its files (`note` follows "clip <rank>: " in each version's note)."""
    archived: list[int] = []
    _, stories = _stories(conn, job_id)
    for story in stories:
        reason = f"clip {story.rank}: {note}"[:MAX_REASON_CHARS]
        if archive_unrendered(conn, clip_id=story.clip_id, reason=reason, fence=fence):
            archived.append(story.rank)
            _forget(media_dir, story)
    with contextlib.suppress(OSError):
        (media_dir / FAILING_MARKER).unlink(missing_ok=True)
    if archived:
        logger.warning(
            "job %s: %s; archived and freed Short(s) %s",
            job_id,
            note,
            ", ".join(map(str, archived)),
        )


def _abandon(job: Job, ctx: StageContext, error: str) -> None:
    """The job ends with this failure: free the day (`_free_day`), fenced on the lease. A
    lost lease (or a database error) stops it; the job's own failure is still raised."""
    lines = str(error).splitlines()
    reason = redact(strip_control(lines[0] if lines else ""))
    try:
        _free_day(
            ctx.conn, ctx.media_dir, job.id, f"the day's render failed: {reason}", _fence(job, ctx)
        )
    except (JobConflict, sqlite3.Error) as exc:
        logger.warning("job %s: cannot archive the day's stories (%s)", job.id, type(exc).__name__)


def release_given_up(conn: sqlite3.Connection, media_dir: Path, job_id: int) -> None:
    """`StageDef.on_give_up`: the queue failed the job at claim (its workers died
    mid-stage, e.g. killed on the last attempt), so the stage never runs again. Not
    fenced: the claim that failed the row found no live lease on it."""
    _free_day(conn, media_dir, job_id, "the worker gave the job up (it died mid-stage)", None)


def _render_one(
    job: Job,
    ctx: StageContext,
    story: Story,
    brand: rp.Brand,
    icon: Path,
    deadline: Deadline,
    runner: Runner,
    render_dir: Path | None,
    find: _FaceFinder,
) -> tuple[StagedClip, rp.ShortPlan, list[str]]:
    rank, version = story.rank, story.version
    voice_dir = ctx.media_dir / "clips" / str(rank) / VOICE_DIR / f"v{version}"
    narration, voice_json = voice_dir / NARRATION, voice_dir / VOICE_JSON
    if not (narration.is_file() and voice_json.is_file()):
        raise _LeftOut(f"no voice track in {VOICE_DIR}/v{version} (voicing left it out)")
    try:
        voice = rp.parse_voice(voice_json.read_bytes(), runtime_s=story.runtime_s)
    except rp.InvalidVoice as exc:
        raise _LeftOut(str(exc)) from None
    story_input, sources = _story_input(ctx.conn, ctx.media_dir, story)
    palette = rp.choose_palette(recent_palettes(ctx.conn, job.creator, story.clip_id))
    basename = f"v{version}"
    try:
        plan = rp.plan_short(story_input, voice, palette, brand, narration_src=NARRATION)
        summary = rp.summary_edl(plan, video=f"clips/{rank}/{basename}.mp4", voice=voice)
    except (ValidationError, ValueError) as exc:
        first = str(exc).splitlines()
        raise _LeftOut(f"the Short cannot be planned: {first[0] if first else exc!r}") from None
    try:
        zooms, slots = _face_zooms(story, story_input, plan, sources, find)
        if zooms or slots:
            plan = rp.plan_short(
                story_input, voice, palette, brand, narration_src=NARRATION,
                zooms=zooms, callout_slots=slots,
            )  # fmt: skip
    except StageTimeout:
        raise
    except Exception as exc:  # the Short goes on without zooms; never BaseException (SIGTERM)
        lines = str(exc).splitlines()
        reason = redact(strip_control(lines[0] if lines else type(exc).__name__))
        logger.warning("Short %s: face zooms dropped: %s", rank, reason[:MAX_REASON_CHARS])
    props = plan.props.model_dump(mode="json")
    staged = stage_commentary(
        props,
        ctx.media_dir / "clips" / str(rank),
        precuts=[(sources[p.src_index], p.name, p.in_s, p.duration_s) for p in plan.precuts],
        wide_precuts=fz.wide_precuts(plan),
        copies={NARRATION: narration, ICON_PUBLIC: icon},
        write_public=sfx.write_sfx,
        edl=summary,
        sidecar_extra={"commentary": props},
        thumbnail_at_s=rp.HOOK_S / 2,
        thumb=_thumb(story, story_input, palette, sources),
        runner=runner,
        render_dir=render_dir,
        basename=basename,
        timeout_s=DEFAULT_RENDER_TIMEOUT_S,
        ffmpeg_timeout_s=DEFAULT_FFMPEG_TIMEOUT_S,
        step_timeout=deadline.timeout,
    )
    try:
        reasons = check_clip(
            summary,
            staged.video,
            language=LANGUAGE,
            asr=_NoAsr(),
            deadline=deadline,
            target_lufs=COMMENTARY_TARGET_LUFS,
            speech_start_max_s=SPEECH_START_MAX_S,
        )
    except BaseException:
        staged.discard()
        raise
    return staged, plan, reasons


STAGE = StageDef(render_stories, on_give_up=release_given_up)
