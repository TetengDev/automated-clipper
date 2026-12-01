"""Stage contract: what a pipeline stage is and how it reports outcomes (CLP-13..16).

- A stage is registered as `StageDef(run, artifact)` keyed by the status it processes, in
  its job kind's map: `clipper.pipeline.build_stages()` for clip jobs,
  `build_commentary_stages()` for commentary jobs (CLP-142). `run(job, ctx)` does the work
  for that status; returning normally advances the job.
- `artifact` (relative to the job's media dir) marks the stage as done: if it already
  exists the stage is not run again, and `run` must create it, atomically (write a temp
  file, then rename), or the attempt counts as failed. This is what makes a killed worker
  resume without redoing earlier stages.
- Raise `SkipJob` to end the job as `skipped`, `PermanentError` to end it as `failed`,
  `Deferred(until, reason)` to try again at `until` without using up an attempt (budget
  caps, a source that is not ready yet); any other exception is retried later with
  backoff (status unchanged) and counts as an attempt.
- Exception messages are stored in the DB and logged, so they must never contain secrets
  (API keys, tokens, signed URLs); `clipper.redact` scrubs known shapes only as a backstop.
- A status with no registered stage in a job's kind map is never claimed for that kind:
  such jobs stay put until a worker that handles them runs (e.g. `waiting_vod` until the
  VOD poller exists).
- While a stage runs, the worker's heartbeat renews the claim lease (DEFAULT_LEASE) every
  quarter lease (`clipper.jobs.heartbeat`). Only a worker that stalls for longer than the
  lease loses the job to another worker; its late result is dropped. A DB write a stage
  makes besides its outcome that must not land after the lease is lost is fenced with
  `hold_lease` on `ctx.worker_id`, in the write's own transaction. Today that is the clip
  insert (rendering). The only other stage DB writes are spend-ledger rows
  (`clipper.pipeline.common.reserve_spend`, transcribing and selecting); they are not
  fenced on purpose, since they record money a call really spent. Files a stage writes
  outside its artifact (caches, render failure markers) are not fenced either. Every
  claim counts as an attempt, so a stage that keeps killing its worker ends the job as
  failed after MAX_ATTEMPTS claims.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from clipper.config import AppConfig
from clipper.jobs.models import Clock, Job, JobStatus, utcnow


class SkipJob(Exception):
    """Stage decided the job should not be clipped (message becomes skip_reason)."""


class PermanentError(Exception):
    """Stage failed in a way retrying cannot fix (message becomes last_error)."""


class Deferred(Exception):
    """Not now: run this stage again at `until` (UTC). Does not consume an attempt."""

    def __init__(self, until: datetime, reason: str) -> None:
        if until.tzinfo is None:
            raise ValueError("Deferred.until must be timezone-aware")
        super().__init__(reason)
        self.until = until
        self.reason = reason


@dataclass(frozen=True)
class StageContext:
    media_dir: Path
    conn: sqlite3.Connection
    config: AppConfig
    clock: Clock = utcnow
    worker_id: str | None = None
    """The claim the stage runs under (None outside the worker): fence writes that must not
    land after the lease is lost on it with `clipper.jobs.queue.hold_lease`."""


Stage = Callable[[Job, StageContext], None]


@dataclass(frozen=True)
class StageDef:
    run: Stage
    artifact: str | None = None
    on_give_up: Callable[[sqlite3.Connection, Path, int], None] | None = None
    """Called as (conn, media_dir, job_id) after the queue gave a job at this status up at
    claim (its claimers died mid-stage, so the stage never runs again): frees what the
    stage holds outside the job row. The worker logs, never raises, what it raises."""

    def __post_init__(self) -> None:
        if self.artifact is not None:
            path = PurePosixPath(self.artifact)
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise ValueError(f"artifact must be a relative path: {self.artifact!r}")


def _pass_through(job: Job, ctx: StageContext) -> None:
    """`detected` has no work of its own; the job just enters the pipeline."""


DEFAULT_STAGES: Mapping[JobStatus, StageDef] = {JobStatus.DETECTED: StageDef(_pass_through)}
