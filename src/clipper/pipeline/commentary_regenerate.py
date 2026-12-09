"""Regenerate with note, the worker side (CLP-149b).

The review app records a request (`clipper.commentary.regenerate`) and moves the Short to
`re_rendering` on its current version. `RegeneratePass.run_once`, run by the worker on its
job thread before each claim, takes the oldest due request and:

1. claims it under the day's job lease: the day's job is `clips_ready`, so no stage claims
   it, and its lease row gives the work the job framework's fencing as is (`hold_lease`,
   `lease_heartbeat`, `--recover-id`). The claim does not count a job attempt. Requests
   of one day therefore run one at a time;
2. holds one of the shared render slots (`max_concurrent_renders`) for the whole attempt;
   when every slot is busy the request goes back to the queue for SLOT_RETRY, which uses
   no attempt and sends no alert;
3. writes one story with the reviewer's note (`commentary_script.draft_stories(wanted=1,
   note, regenerate=<clip id>)`: the note is fenced as untrusted, `<` and `>` replaced;
   the story may reuse the Short's own clips; rotation counts the day's other stories and
   the last 5 Shorts, not the version it replaces);
4. voices it into `clips/<rank>/voice/v<N>/` (N is the next version) and renders it to
   `clips/<rank>/v<N>.{mp4,jpg,json}` with the stages' own per-story code;
5. stores it in one transaction fenced on the lease: the `clip_versions` and
   `commentary_stories` rows of version N (text, credits and render files), the new
   clips' `used_by_clip_id`, the clip's `current_version` = N and status `pending_review`
   (or `needs_attention` when a quality gate failed), the request `done`; the files are
   published last.

Fails safe. Only a real failure counts and alerts: no story passes the checks, the reply
is invalid or refused, the script call fails or times out, voicing or rendering fails, the
store conflicts, the channel is missing. The Short then goes back to `pending_review` on the
version the reviewer saw, the request is `failed` with the reason, and one alert goes to
the alert webhook; the request counts toward the cap. A regenerate never archives the
Short and never frees its candidates (the earlier version's clips stay marked).

An interruption is not the Short's fault and uses no attempt and sends no alert: the
request goes back to the queue on the same row (owner, 2026-12-05). That covers a busy
render slot (SLOT_RETRY), a stop or SIGTERM mid-run and a worker that died (its lease ran
out; the next pass of any worker requeues it), backing off 1, 2, 4, 8, 16 minutes per
stop, and a deferral of the model call (the subscription's usage limit or credit, the
daily spend cap) until the time it names. Retries are bounded (MAX_STOPS, MAX_WAIT): past
the bound the request fails, alerts once and counts.

A lost lease writes nothing and deletes nothing: files are only removed inside a
transaction that confirmed this worker still holds the lease, and whoever holds the job
then settles the request.
"""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from clipper.clips import ClipStatus
from clipper.commentary import discovery
from clipper.commentary import regenerate as rq
from clipper.commentary import script as sc
from clipper.commentary.config import (
    Channel,
    CommentaryConfig,
    CommentarySettings,
    default_brand_dir,
)
from clipper.config import AppConfig
from clipper.db import transaction
from clipper.jobs.heartbeat import lease_heartbeat
from clipper.jobs.models import Clock, Job, JobStatus, from_iso, to_iso, utcnow
from clipper.jobs.queue import JobConflict, hold_lease
from clipper.jobs.stages import Deferred, StageContext
from clipper.notify import Notify
from clipper.pipeline import commentary_render as cr
from clipper.pipeline import commentary_script as cscript
from clipper.pipeline import commentary_voice as cv
from clipper.pipeline.common import SLOT_RETRY, render_slot, strip_control
from clipper.pipeline.select import CREDIT_MARKER
from clipper.pipeline.ytdlp import RunResult
from clipper.redact import redact
from clipper.render import Runner, run_process

logger = logging.getLogger(__name__)

LEASE = timedelta(minutes=5)
"""The claim on the day's job while a regenerate runs; the heartbeat renews it every
quarter (75 s). A worker that dies leaves its request `running` until this runs out; the
next pass of any worker then requeues it."""
MAX_STOPS = 5
"""Stops one request may take (a stop or SIGTERM mid-run, a worker that died); the next one
fails it. With the backoff (1, 2, 4, 8, 16 minutes) a request that kills its worker every
time gives up after about half an hour instead of crash-looping the worker."""
MAX_WAIT = timedelta(hours=48)
"""How long after the request a Short may wait in `re_rendering` on retries of any kind.
It covers a daily spend cap (until the next UTC midnight), the 5-hour usage window and
hourly credit retries, and is as long as the pipeline waits out a credit outage
(`select.CREDIT_MAX_WAIT`). It does not cover a weekly usage limit (a reset up to days
away): past the bound, or when a deferral would end past it, the request fails and
counts, so the reviewer gets the Short back on the version they saw (and can approve it)
rather than a Short held back for days."""
MAX_ERROR_CHARS = 300
STALE = "the worker stopped mid-regenerate"

Voice = Callable[[StageContext, Path, str, float, CommentarySettings], None]
"""Voice one script: (ctx, out dir, stored script JSON, runtime, the channel's settings)."""


class _Failed(Exception):
    """This attempt failed in a way the reviewer should hear about (the message is why)."""


class _ScriptDeferred(Exception):
    """The script call was deferred (usage limit, credit, the daily spend cap): an
    interruption, retried at `until`. Only the script call's deferrals count as one; a
    `Deferred` from any other step is a failure."""

    def __init__(self, deferred: Deferred) -> None:
        super().__init__(deferred.reason)
        self.until = deferred.until


def _voice(
    ctx: StageContext, out_dir: Path, script: str, runtime: float, settings: CommentarySettings
) -> None:
    """Kokoro, as the voicing stage voices a story (the caller clears its scratch dir)."""
    cv.voice_story(
        ctx.media_dir, out_dir, script, runtime, settings.voice, settings.voice_speed, []
    )


def _reason(exc: BaseException) -> str:
    if isinstance(exc, cscript.Refused):
        return "the model declined to write a script"
    lines = str(exc).splitlines()
    text = lines[0] if lines and lines[0] else type(exc).__name__
    return redact(strip_control(text))[:MAX_ERROR_CHARS]


def _backoff(stops: int) -> timedelta:
    """1, 2, 4, 8, 16 minutes for the 1st to 5th stop."""
    return SLOT_RETRY * 2 ** max(stops - 1, 0)


def _deadline(request: rq.Request) -> datetime:
    created = from_iso(request.created_at)
    assert created is not None
    return created + MAX_WAIT


def _hours(delta: timedelta) -> str:
    return f"{delta.total_seconds() / 3600:g} h"


@dataclass
class RegeneratePass:
    conn: sqlite3.Connection
    config: AppConfig
    worker_id: str
    media_root: Path
    alert: Notify | None = None
    """Told once per failed request (the alert webhook)."""
    clock: Clock = utcnow
    lease: timedelta = LEASE
    load: Callable[[StageContext], CommentaryConfig] | None = None
    """commentary.yaml (`discovery.load_commentary_config`); a seam."""
    runner: Callable[..., RunResult] | None = None
    """The `claude` CLI runner; a seam."""
    voice: Voice | None = None
    brand_dir: Path | None = None
    render_runner: Runner | None = None
    render_dir: Path | None = None

    def run_once(self) -> int:
        """Requeue requests a dead worker left running, fail the ones past the bound, then
        run one due request. Returns how many requests were finished (done or failed)."""
        finished = self._recover_stale() + self._expire_waiting()
        claimed = self._claim()
        if claimed is None:
            return finished
        request, job = claimed
        return finished + self._run(request, job)

    # --- claim ------------------------------------------------------------------------------

    def _claim(self) -> tuple[rq.Request, Job] | None:
        now = self.clock()
        stamp = to_iso(now)
        with transaction(self.conn):
            found = self.conn.execute(
                "SELECT r.id FROM commentary_regenerations r JOIN jobs j ON j.id = r.job_id"
                " WHERE r.status = ? AND (r.next_attempt_at IS NULL OR r.next_attempt_at <= ?)"
                " AND j.status = ?"
                " AND (j.worker_id IS NULL OR j.lease_until IS NULL OR j.lease_until <= ?)"
                " ORDER BY r.created_at, r.id LIMIT 1",
                (rq.QUEUED, stamp, JobStatus.CLIPS_READY.value, stamp),
            ).fetchone()
            if found is None:
                return None
            request = rq.get_request(self.conn, int(found[0]))
            assert request is not None
            self.conn.execute(
                "UPDATE jobs SET worker_id = ?, lease_until = ? WHERE id = ?",
                (self.worker_id, to_iso(now + self.lease), request.job_id),
            )
            self.conn.execute(
                "UPDATE commentary_regenerations SET status = ?, worker_id = ?, updated_at = ?"
                " WHERE id = ?",
                (rq.RUNNING, self.worker_id, stamp, request.id),
            )
            job = _job(self.conn, request.job_id)
        return request, job

    def _requeue_busy(self, request: rq.Request, job: Job) -> None:
        """The render slot was busy: back to the queue, no attempt used, no stop counted."""
        now = self.clock()
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE commentary_regenerations SET status = ?, worker_id = NULL,"
                " next_attempt_at = ?, updated_at = ? WHERE id = ? AND worker_id = ?",
                (rq.QUEUED, to_iso(now + SLOT_RETRY), to_iso(now), request.id, self.worker_id),
            )
            self._release(job.id, self.worker_id)

    def _release(self, job_id: int, worker_id: str) -> None:
        self.conn.execute(
            "UPDATE jobs SET worker_id = NULL, lease_until = NULL WHERE id = ? AND worker_id = ?",
            (job_id, worker_id),
        )

    def _while_held(self, job: Job, action: Callable[[], object]) -> bool:
        """Run `action` (a file removal) only while this worker holds the day's lease, in a
        write transaction so no other worker can take the job over meanwhile."""
        try:
            with transaction(self.conn):
                hold_lease(self.conn, job.id, self.worker_id, self.clock())
                action()
        except JobConflict:
            return False
        return True

    # --- the work ---------------------------------------------------------------------------

    def _run(self, request: rq.Request, job: Job) -> int:
        media_dir = self.media_root / job.ref.key
        slots = self.config.settings.max_concurrent_renders
        version: int | None = None
        try:
            ctx = StageContext(
                media_dir, self.conn, self.config, self.clock, worker_id=self.worker_id
            )
            version = self._next_version(request.clip_id)
            with render_slot(self.media_root, slots) as held:
                if not held:
                    logger.info("regenerate %d: all %d render slot(s) busy", request.id, slots)
                    self._requeue_busy(request, job)
                    return 0
                with lease_heartbeat(self.conn, job, self.worker_id, self.lease, self.clock):
                    self._regenerate(request, job, ctx, version)
        except JobConflict as exc:
            logger.warning("regenerate %d: lease lost, nothing written: %s", request.id, exc)
            return 0
        except _ScriptDeferred as exc:
            return self._interrupted(request, job, version, _reason(exc), until=exc.until)
        except Exception as exc:
            return int(self._fail(request, job, version, _reason(exc)))
        except BaseException as exc:  # a stop (SIGINT) or SIGTERM: requeue, then stop
            try:
                self._interrupted(request, job, version, f"{STALE} ({type(exc).__name__})")
            except Exception:
                logger.exception("regenerate %d: could not requeue after a stop", request.id)
            raise
        logger.info("regenerate %d: clip %d is on v%d", request.id, request.clip_id, version)
        return 1

    def _next_version(self, clip_id: int) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM clip_versions WHERE clip_id = ?", (clip_id,)
        ).fetchone()
        return int(row[0]) + 1

    def _channel(self, job: Job, ctx: StageContext) -> tuple[Channel, CommentarySettings]:
        config = (self.load or discovery.load_commentary_config)(ctx)
        channel = next((c for c in config.channels if c.account == job.creator), None)
        if channel is None:
            raise _Failed(f"no commentary channel for account {job.creator}")
        return channel, config.settings_for(channel)

    def _regenerate(self, request: rq.Request, job: Job, ctx: StageContext, version: int) -> None:
        clip = self.conn.execute(
            "SELECT rank, status, current_version FROM clips WHERE id = ?", (request.clip_id,)
        ).fetchone()
        if clip is None or (clip[1], clip[2]) != (ClipStatus.RE_RENDERING, request.from_version):
            raise _Failed("the Short changed since the request")
        rank = int(clip[0])
        channel, settings = self._channel(job, ctx)
        try:
            draft = cscript.draft_stories(
                job,
                ctx,
                channel,
                settings,
                wanted=1,
                note=request.note or None,
                regenerate=request.clip_id,
                runner=self.runner,
            )
        except Deferred as exc:
            raise _ScriptDeferred(exc) from exc
        if not draft.kept:
            first = f"; first: {draft.dropped[0].reason}" if draft.dropped else ""
            raise _Failed(f"no story passed the checks ({len(draft.dropped)} dropped{first})")
        checked = draft.kept[0]
        script = cscript.script_json(checked.story)
        story = cr.Story(
            clip_id=request.clip_id,
            rank=rank,
            version=version,
            runtime_s=round(checked.plan.runtime_s, 3),
            hook=checked.story.hook,
            script=script,
            excerpts=list(checked.plan.excerpts),
            story_format=checked.story.format.model_dump(),
        )
        scratch = ctx.media_dir / cv.TMP_DIR

        def clear_scratch() -> None:
            shutil.rmtree(scratch, ignore_errors=True)

        self._while_held(job, clear_scratch)
        try:
            (self.voice or _voice)(
                ctx,
                cv.voice_dir(ctx.media_dir, rank, version),
                json.dumps(script, ensure_ascii=False),
                story.runtime_s,
                settings,
            )
        finally:
            self._while_held(job, clear_scratch)
        rendered = cr.render_story(
            job,
            ctx,
            channel,
            story,
            brand_dir=self.brand_dir or default_brand_dir(),
            runner=self.render_runner or run_process,
            render_dir=self.render_dir,
        )
        # On any failure from here the staged work dir goes with the attempt's other files,
        # under the lease (`_forget`); a lost lease leaves it to the new holder.
        self._store(request, job, checked, channel.prompt, version, rendered)

    def _store(
        self,
        request: rq.Request,
        job: Job,
        checked: sc.Checked,
        prompt: str,
        version: int,
        rendered: cr.Rendered,
    ) -> None:
        now = self.clock()
        stamp = to_iso(now)
        result = rendered.staged.result
        status = ClipStatus.NEEDS_ATTENTION if rendered.gate_reasons else ClipStatus.PENDING_REVIEW
        story_format = {**checked.story.format.model_dump(), "palette": rendered.palette}
        with transaction(self.conn):
            hold_lease(self.conn, job.id, self.worker_id, now)
            flagged = self.conn.execute(
                "SELECT COALESCE(MAX(sensitive), 0) FROM clip_versions WHERE clip_id = ?",
                (request.clip_id,),
            ).fetchone()[0]
            cscript.insert_story(self.conn, request.clip_id, version, checked, prompt, stamp)
            self.conn.execute(
                "UPDATE clip_versions SET video_path = ?, thumb_path = ?, duration_s = ?,"
                " gate_reasons = ?, captions_enabled = 1, sensitive = ?"
                " WHERE clip_id = ? AND version = ?",
                (
                    str(result.video_path),
                    str(result.thumbnail_path),
                    result.duration_s,
                    json.dumps(list(rendered.gate_reasons)),
                    int(flagged),  # a regenerate never clears a sensitive flag
                    request.clip_id,
                    version,
                ),
            )
            self.conn.execute(
                "UPDATE commentary_stories SET format = ? WHERE clip_id = ? AND version = ?",
                (json.dumps(story_format, ensure_ascii=False), request.clip_id, version),
            )
            marked = 0
            for source in checked.sources:
                marked += self.conn.execute(
                    "UPDATE story_candidates SET used_by_clip_id = ?, updated_at = ?"
                    " WHERE id = ? AND job_id = ?"
                    " AND (used_by_clip_id IS NULL OR used_by_clip_id = ?)",
                    (request.clip_id, stamp, source.candidate_id, job.id, request.clip_id),
                ).rowcount
            if marked != len(checked.sources):
                raise _Failed("a clip of the new story was taken by another Short")
            moved = self.conn.execute(
                "UPDATE clips SET current_version = ?, status = ?, updated_at = ?"
                " WHERE id = ? AND status = ? AND current_version = ?",
                (
                    version,
                    str(status),
                    stamp,
                    request.clip_id,
                    str(ClipStatus.RE_RENDERING),
                    request.from_version,
                ),
            ).rowcount
            if moved != 1:
                raise _Failed("the Short changed since the request")
            self.conn.execute(
                "UPDATE commentary_regenerations SET status = ?, new_version = ?,"
                " worker_id = NULL, updated_at = ? WHERE id = ?",
                (rq.DONE, version, stamp, request.id),
            )
            self._release(job.id, self.worker_id)
            # Files last, still inside the fenced transaction: a failed publish rolls the
            # rows back and `_fail` removes what it left.
            rendered.staged.publish()
            rendered.staged.discard()
            (self.media_root / job.ref.key / CREDIT_MARKER).unlink(missing_ok=True)

    # --- interruptions and failures ---------------------------------------------------------

    def _forget(self, job: Job, request: rq.Request, version: int | None) -> None:
        """The attempt's files: its voice track, its staged work dir, any file a failed
        publish left behind, and the credit marker a deferred script call wrote. Called only
        inside a transaction that confirmed this worker holds the lease."""
        media_dir = self.media_root / job.ref.key
        (media_dir / CREDIT_MARKER).unlink(missing_ok=True)
        row = self.conn.execute(
            "SELECT rank FROM clips WHERE id = ?", (request.clip_id,)
        ).fetchone()
        if row is None or version is None:
            return
        clip_dir = media_dir / cv.CLIPS_DIR / str(int(row[0]))
        shutil.rmtree(clip_dir / cv.VOICE_DIR / f"v{version}", ignore_errors=True)
        shutil.rmtree(clip_dir / f".v{version}.work", ignore_errors=True)
        for ext in ("mp4", "jpg", "json"):
            with contextlib.suppress(OSError):
                (clip_dir / f"v{version}.{ext}").unlink(missing_ok=True)

    def _close(
        self, request: rq.Request, job: Job, reason: str, stamp: str, *, status: str,
        worker_id: str | None,
    ) -> bool:  # fmt: skip
        """Inside the caller's transaction: the request failed and the Short back in
        `pending_review` on the version the reviewer saw, only when the request is still
        `status` under `worker_id`. True when this update closed it (that worker alerts)."""
        closed = self.conn.execute(
            "UPDATE commentary_regenerations SET status = ?, error = ?, worker_id = NULL,"
            " updated_at = ? WHERE id = ? AND status = ? AND worker_id IS ?",
            (rq.FAILED, reason, stamp, request.id, status, worker_id),
        ).rowcount
        if not closed:  # another worker settled it first (and told the reviewer)
            return False
        self.conn.execute(
            "UPDATE clips SET status = ?, updated_at = ?"
            " WHERE id = ? AND status = ? AND current_version = ?",
            (
                str(ClipStatus.PENDING_REVIEW),
                stamp,
                request.clip_id,
                str(ClipStatus.RE_RENDERING),
                request.from_version,
            ),
        )
        if worker_id is not None:
            self._release(job.id, worker_id)
        return True

    def _fail(self, request: rq.Request, job: Job, version: int | None, reason: str) -> bool:
        """A real failure of this worker's attempt: fenced on the lease, the attempt's files
        removed, the request failed, one alert. Returns whether this worker held the lease
        and closed the request; a lost lease touches nothing."""
        now = self.clock()
        try:
            with transaction(self.conn):
                hold_lease(self.conn, job.id, self.worker_id, now)
                self._forget(job, request, version)
                closed = self._close(
                    request, job, reason, to_iso(now), status=rq.RUNNING,
                    worker_id=self.worker_id,
                )  # fmt: skip
        except JobConflict:
            logger.warning("regenerate %d: lease lost; left to the new holder", request.id)
            return False
        if closed:
            self._report(request, job, reason)
        return closed

    def _past_bound(self, request: rq.Request, stops: int, at: datetime, cause: str) -> str | None:
        """Why a retry at `at` after `stops` stops is not allowed, or None when it is."""
        if stops > MAX_STOPS:
            return f"the worker stopped {stops} times mid-regenerate"
        if at > _deadline(request):
            return f"{cause}; the next try would be past the {_hours(MAX_WAIT)} limit"
        return None

    def _requeue(
        self, request: rq.Request, job: Job, worker_id: str, stops: int, at: datetime
    ) -> None:
        """Inside the caller's transaction: back to the queue until `at`, no attempt used."""
        self.conn.execute(
            "UPDATE commentary_regenerations SET status = ?, worker_id = NULL, stops = ?,"
            " next_attempt_at = ?, updated_at = ? WHERE id = ?",
            (rq.QUEUED, stops, to_iso(at), to_iso(self.clock()), request.id),
        )
        self._release(job.id, worker_id)

    def _interrupted(
        self, request: rq.Request, job: Job, version: int | None, cause: str, *,
        until: datetime | None = None,
    ) -> int:  # fmt: skip
        """Not the Short's fault: a deferral (`until`) or a stop (no `until`, counted).
        Fenced on the lease, the attempt's files removed and the request requeued with no
        attempt used and no alert, unless the bound is reached: then it fails like a real
        failure. Returns 1 when that failure closed the request, else 0."""
        now = self.clock()
        reason: str | None = None
        closed = False
        try:
            with transaction(self.conn):
                hold_lease(self.conn, job.id, self.worker_id, now)
                found = self.conn.execute(
                    "SELECT stops FROM commentary_regenerations"
                    " WHERE id = ? AND status = ? AND worker_id = ?",
                    (request.id, rq.RUNNING, self.worker_id),
                ).fetchone()
                if found is None:
                    return 0
                stops = int(found[0]) + (0 if until else 1)
                at = max(until, now) if until else now + _backoff(stops)
                reason = self._past_bound(request, stops, at, cause)
                self._forget(job, request, version)
                if reason is None:
                    self._requeue(request, job, self.worker_id, stops, at)
                else:
                    closed = self._close(
                        request, job, reason, to_iso(now), status=rq.RUNNING,
                        worker_id=self.worker_id,
                    )  # fmt: skip
        except JobConflict:
            logger.warning("regenerate %d: lease lost; left to the new holder", request.id)
            return 0
        if reason is None:
            logger.warning(
                "regenerate %d: %s; retrying at %s (no attempt used)", request.id, cause,
                to_iso(at),
            )  # fmt: skip
            return 0
        if closed:
            self._report(request, job, reason)
        return int(closed)

    def _recover_stale(self) -> int:
        """Requests left `running` by a worker that no longer holds the day's lease."""
        stamp = to_iso(self.clock())
        rows = self.conn.execute(
            "SELECT r.id FROM commentary_regenerations r JOIN jobs j ON j.id = r.job_id"
            " WHERE r.status = ? AND NOT (j.worker_id IS r.worker_id AND j.lease_until > ?)",
            (rq.RUNNING, stamp),
        ).fetchall()
        finished = 0
        for (request_id,) in rows:
            request = rq.get_request(self.conn, int(request_id))
            assert request is not None
            finished += self._recover(request)
        return finished

    def _recover(self, request: rq.Request) -> int:
        """A stopped worker's request: requeued counting one stop, or failed past the bound.
        Only when it is still `running` under that worker, so two workers recovering the
        same request count it once. Its files are left to the next attempt (no lease)."""
        job = _job(self.conn, request.job_id)
        dead = request.worker_id
        now = self.clock()
        reason: str | None = None
        closed = False
        with transaction(self.conn):
            found = self.conn.execute(
                "SELECT stops FROM commentary_regenerations"
                " WHERE id = ? AND status = ? AND worker_id IS ?",
                (request.id, rq.RUNNING, dead),
            ).fetchone()
            if found is None or dead is None:
                return 0
            stops = int(found[0]) + 1
            at = now + _backoff(stops)
            reason = self._past_bound(request, stops, at, STALE)
            if reason is None:
                self._requeue(request, job, dead, stops, at)
            else:
                closed = self._close(request, job, reason, to_iso(now), status=rq.RUNNING,
                                     worker_id=dead)  # fmt: skip
        if reason is None:
            logger.warning(
                "regenerate %d: %s (%s); retrying at %s (no attempt used)", request.id, STALE,
                dead, to_iso(at),
            )  # fmt: skip
            return 0
        if closed:
            self._report(request, job, reason)
        return int(closed)

    def _expire_waiting(self) -> int:
        """Queued requests older than MAX_WAIT, whatever kept them waiting (busy slots, a
        day running again, deferrals): failed, one alert each."""
        now = self.clock()
        reason = f"waited {_hours(MAX_WAIT)} without finishing"
        rows = self.conn.execute(
            "SELECT id FROM commentary_regenerations WHERE status = ? AND created_at <= ?",
            (rq.QUEUED, to_iso(now - MAX_WAIT)),
        ).fetchall()
        finished = 0
        for (request_id,) in rows:
            request = rq.get_request(self.conn, int(request_id))
            assert request is not None
            job = _job(self.conn, request.job_id)
            with transaction(self.conn):
                closed = self._close(
                    request, job, reason, to_iso(now), status=rq.QUEUED, worker_id=None
                )
            if closed:
                self._report(request, job, reason)
                finished += 1
        return finished

    def _report(self, request: rq.Request, job: Job, reason: str) -> None:
        logger.warning("regenerate %d (clip %d) failed: %s", request.id, request.clip_id, reason)
        if self.alert is None:
            return
        text = (
            f"Commentary regenerate failed for clip {request.clip_id} ({job.ref.key}):"
            f" {reason}. It is back in review on v{request.from_version}; this request counts"
            f" toward the {rq.MAX_REGENERATES} allowed."
        )
        try:
            self.alert(text)
        except Exception as exc:
            logger.warning("regenerate %d: alert not sent: %s", request.id, redact(str(exc)))


def _job(conn: sqlite3.Connection, job_id: int) -> Job:
    return Job.from_row(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
