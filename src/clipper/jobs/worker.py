"""Single-worker loop: claim a due job, run the stage for its status, persist the outcome.

The stage contract (what CLP-13..16 plug into) is documented in `clipper.jobs.stages`.

Each worker process claims under a unique id, so a crashed worker's job becomes available
again when its lease expires (or immediately via `run-worker --recover-id <dead id>`, which
also hands the dead worker's `uploading` posts to the posting stage's stale pass).

The posting pass (CLP-92, chained with the campaign submission pass of CLP-97) runs on a
thread of its own (CLP-105), once per poll, so a long job stage never delays a due post.
It must therefore use a DB connection of its own.
"""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from clipper.config import AppConfig
from clipper.jobs.heartbeat import lease_heartbeat
from clipper.jobs.models import TERMINAL, Clock, Job, JobKind, JobStatus, chain_for, utcnow
from clipper.jobs.queue import (
    DEFAULT_LEASE,
    JobConflict,
    advance,
    claim_next,
    defer,
    mark_terminal,
    record_failure,
    release_claim,
    release_claims,
)
from clipper.jobs.stages import (
    DEFAULT_STAGES,
    Deferred,
    PermanentError,
    SkipJob,
    StageContext,
    StageDef,
)
from clipper.notify import Notify
from clipper.redact import redact

DEFAULT_MEDIA_ROOT = Path("data/media")
DEFAULT_POLL_SECONDS = 5.0
INTERRUPT_JOIN_SECONDS = 10.0
"""How long an interrupted loop waits for the posting thread before giving up on it."""
MAX_RESTART_DELAY_SECONDS = 300.0
"""Cap of the backoff between restarts of a posting thread that keeps dying."""

logger = logging.getLogger(__name__)


class PeriodicPass(Protocol):
    """Work the loop runs once per poll besides the job stages (CLP-92's posting stage).

    It runs on its own thread, so it must not share the worker's connection.
    """

    def run_once(self) -> int: ...


@runtime_checkable
class RecoverablePass(PeriodicPass, Protocol):
    """A periodic pass that can also release a dead worker's claims (`Worker.recover`)."""

    def recover(self, dead_worker_id: str) -> int: ...


@runtime_checkable
class StoppablePass(PeriodicPass, Protocol):
    """A periodic pass that checks `stop` between items; `run_forever` wires it."""

    stop: threading.Event | None


@dataclass
class ChainedPasses:
    """Several periodic passes run as one (posting, then campaign submissions, CLP-97).
    A pass that raises is logged and does not stop the others.

    The chain is itself recoverable and stoppable (CLP-105): `recover` and `stop` reach
    every pass that has them, so `--recover-id` and shutdown still reach the posting stage,
    and once `stop` is set no further pass starts."""

    passes: Sequence[PeriodicPass]
    _stop: threading.Event | None = field(default=None, init=False, repr=False)

    @property
    def stop(self) -> threading.Event | None:
        return self._stop

    @stop.setter
    def stop(self, event: threading.Event | None) -> None:
        self._stop = event
        for periodic in self.passes:
            if isinstance(periodic, StoppablePass) and periodic.stop is None:
                periodic.stop = event

    def recover(self, dead_worker_id: str) -> int:
        return sum(
            periodic.recover(dead_worker_id)
            for periodic in self.passes
            if isinstance(periodic, RecoverablePass)
        )

    def run_once(self) -> int:
        handled = 0
        for periodic in self.passes:
            if self._stop is not None and self._stop.is_set():
                break
            try:
                handled += periodic.run_once()
            except Exception:
                logger.exception("%s pass failed; retrying next poll", type(periodic).__name__)
        return handled


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


@dataclass
class Worker:
    conn: sqlite3.Connection
    config: AppConfig
    worker_id: str
    stages: Mapping[JobStatus, StageDef] = field(default_factory=lambda: dict(DEFAULT_STAGES))
    """Clip jobs' stages by status (`clipper.pipeline.build_stages`)."""
    media_root: Path = DEFAULT_MEDIA_ROOT
    alert: Notify | None = None
    """Told when a job reaches `failed` (CLP-34); run-worker passes the alerts webhook."""
    clock: Clock = utcnow
    lease: timedelta = DEFAULT_LEASE
    posting: PeriodicPass | None = None
    """Posting pass (`clipper.posting.stage.PostingStage`), run once per poll on its own
    thread by `run_forever`."""
    review: PeriodicPass | None = None
    """Commentary review work (CLP-149b: the daily ready ping, then one "regenerate with
    note" request), run on the job thread before each claim, so a regenerate shares the
    worker with the job stages. A pass that raises is logged; the job loop goes on."""
    commentary_stages: Mapping[JobStatus, StageDef] = field(default_factory=dict)
    """Commentary jobs' stages by status (`clipper.pipeline.build_commentary_stages`,
    CLP-142). Empty: this worker never claims a commentary job."""
    _posting_thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _posting_restarts: int = field(default=0, init=False, repr=False)
    _posting_restart_at: float | None = field(default=None, init=False, repr=False)
    _posting_started: float = field(default=0.0, init=False, repr=False)

    @property
    def posting_running(self) -> bool:
        """Whether the posting thread is still running (its connection is in use)."""
        return self._posting_thread is not None and self._posting_thread.is_alive()

    def recover(self, dead_worker_id: str) -> int:
        """Release claims of a worker known to be dead, without waiting for lease expiry.
        Returns the number of jobs released; the posting pass releases the dead worker's
        uploads too (its own count is logged)."""
        released = release_claims(self.conn, dead_worker_id, self.clock())
        logger.info("released %d job(s) claimed by %s", released, dead_worker_id)
        if isinstance(self.posting, RecoverablePass):
            self.posting.recover(dead_worker_id)
        return released

    def run_once(self) -> bool:
        """Run the review pass, then process one stage of one due job. Returns False when
        neither had anything to do. The review pass never takes the job's turn, so
        `run-worker --once` still runs its one job."""
        reviewed = self._run_review()
        job: Job | None = None
        try:
            gave_up: list[tuple[sqlite3.Row, str]] = []
            job = claim_next(
                self.conn,
                self.clock(),
                worker_id=self.worker_id,
                statuses=self.stages.keys(),
                commentary_statuses=self.commentary_stages.keys(),
                lease=self.lease,
                gave_up=gave_up,
            )
            for row, reason in gave_up:  # read raw: the row may not decode into a Job
                where = f"{row['platform']}_{row['item_id']}, {row['creator']}"
                self._alert(row["id"], where, row["status"], redact(reason))
                self._free_given_up(row)
            if job is None:
                return reviewed
            self._run_stage(job)
        except BaseException:
            # Interrupted or the outcome write failed: hand the job back now rather than
            # leaving it claimed until the lease runs out.
            if job is not None:
                with contextlib.suppress(Exception):
                    release_claim(self.conn, job, self.worker_id, self.clock())
            raise
        return True

    def _run_review(self) -> bool:
        """Run the review pass once; True when it finished something."""
        if self.review is None:
            return False
        try:
            return self.review.run_once() > 0
        except Exception:
            logger.exception("commentary review pass failed; retrying next poll")
            return False

    def _free_given_up(self, row: sqlite3.Row) -> None:
        """Run the `on_give_up` hook of the stage a job given up at claim was in."""
        try:
            job = Job.from_row(row)
            stage = self._stages_for(job).get(job.status)
            if stage is not None and stage.on_give_up is not None:
                stage.on_give_up(self.conn, self.media_root / job.ref.key, job.id)
        except Exception as exc:
            logger.error(
                "job %s given up: could not free what its stage holds: %s",
                row["id"],
                redact(f"{type(exc).__name__}: {exc}"),
            )

    def _run_stage(self, job: Job) -> None:
        stage = self._stages_for(job)[job.status]
        media_dir = self.media_root / job.ref.key
        artifact = media_dir / stage.artifact if stage.artifact else None
        log = f"job {job.id} ({job.ref.key}) {job.status}"
        try:
            self._run_and_record(job, stage, media_dir, artifact, log)
        except JobConflict as exc:
            logger.warning("%s: result dropped: %s", log, exc)

    def _stages_for(self, job: Job) -> Mapping[JobStatus, StageDef]:
        """The stage map of the job's kind; `claim_next` only hands out a job whose status
        that map holds."""
        return self.commentary_stages if job.kind is JobKind.COMMENTARY else self.stages

    def _unhandled(self) -> str:
        """Statuses of each kind's chain that no stage handles, for the start log."""
        parts = []
        for kind, stages in (
            (JobKind.CLIP, self.stages),
            (JobKind.COMMENTARY, self.commentary_stages),
        ):
            missing = [s.value for s in chain_for(kind) if s not in stages and s not in TERMINAL]
            parts.append(f"{kind}: {', '.join(missing) or 'none'}")
        return "; ".join(parts)

    def _run_and_record(
        self, job: Job, stage: StageDef, media_dir: Path, artifact: Path | None, log: str
    ) -> None:
        try:
            if artifact is not None and artifact.is_file():
                logger.info("%s: artifact %s exists, skipping stage", log, stage.artifact)
            else:
                media_dir.mkdir(parents=True, exist_ok=True)
                ctx = StageContext(
                    media_dir, self.conn, self.config, self.clock, worker_id=self.worker_id
                )
                with lease_heartbeat(self.conn, job, self.worker_id, self.lease, self.clock):
                    stage.run(job, ctx)
                if artifact is not None and not artifact.is_file():
                    raise RuntimeError(f"stage finished without producing {stage.artifact}")
        except Deferred as exc:
            reason = redact(f"deferred: {exc.reason}")
            logger.info("%s: %s; next try at %s", log, reason, exc.until.isoformat())
            defer(self.conn, job, exc.until, reason, self.clock(), worker_id=self.worker_id)
        except SkipJob as exc:
            reason = redact(str(exc)) or "skipped"
            logger.info("%s: skipped: %s", log, reason)
            self._terminal(job, JobStatus.SKIPPED, reason)
        except PermanentError as exc:
            error = redact(f"{type(exc).__name__}: {exc}")
            logger.error("%s: failed permanently: %s", log, error)
            self._terminal(job, JobStatus.FAILED, error)
            self._alert_failed(job, error)
        except JobConflict:
            raise  # the stage found its lease lost (hold_lease): nothing to record
        except Exception as exc:
            error = redact(f"{type(exc).__name__}: {exc}")
            logger.error("%s: stage error: %s", log, error)
            logger.debug("%s: stage error traceback", log, exc_info=True)  # unredacted
            retry_at = record_failure(self.conn, job, error, self.clock(), worker_id=self.worker_id)
            if retry_at is None:
                logger.error("%s: out of attempts, marked failed", log)
                self._alert_failed(job, f"gave up after {job.attempts} attempts: {error}")
            else:
                logger.info("%s: retry at %s", log, retry_at.isoformat())
        else:
            nxt = advance(self.conn, job, self.clock(), worker_id=self.worker_id)
            logger.info("%s -> %s", log, nxt)

    def _alert_failed(self, job: Job, reason: str) -> None:
        self._alert(job.id, f"{job.ref.key}, {job.creator}", job.status, reason)

    def _alert(self, job_id: int, where: str, status: str, reason: str) -> None:
        """Send a failed-job alert; one that cannot be sent is only logged."""
        if self.alert is None:
            return
        text = f"Job {job_id} failed ({where}) at {status}: {reason}."
        try:
            self.alert(f"{text} Run `clipper retry {job_id}` to try again.")
        except Exception as exc:
            logger.warning("job %s: failure alert not sent: %s", job_id, redact(str(exc)))

    def _terminal(self, job: Job, status: JobStatus, reason: str) -> None:
        mark_terminal(self.conn, job, status, reason, self.clock(), worker_id=self.worker_id)

    def run_forever(
        self, stop_event: threading.Event, poll_seconds: float = DEFAULT_POLL_SECONDS
    ) -> None:
        """Loop until `stop_event` is set; a running stage (and upload) always finishes first.

        Errors outside a stage (e.g. DB locked while recording an outcome) are logged and
        retried after `poll_seconds`; only BaseException (interrupt, exit) stops the loop.
        The posting pass runs on its own thread, once per `poll_seconds`, and stops with
        the loop.
        """
        logger.info("worker %s started; not handling %s", self.worker_id, self._unhandled())
        self._start_posting(stop_event, poll_seconds)
        try:
            while not stop_event.is_set():
                self._check_posting(stop_event, poll_seconds)
                try:
                    busy = self.run_once()
                except Exception:
                    logger.exception("worker loop error; retrying in %ss", poll_seconds)
                    busy = False
                if not busy:
                    stop_event.wait(poll_seconds)
        except BaseException:
            # Interrupted: stop the posting thread, but wait only briefly for it.
            stop_event.set()
            if self._posting_thread is not None:
                self._posting_thread.join(INTERRUPT_JOIN_SECONDS)
            raise
        if self._posting_thread is not None:
            if self._posting_thread.is_alive():
                logger.info("waiting for the posting pass to stop")
            self._posting_thread.join()

    def _start_posting(self, stop_event: threading.Event, poll_seconds: float) -> None:
        if self.posting is None:
            return
        if isinstance(self.posting, StoppablePass) and self.posting.stop is None:
            self.posting.stop = stop_event  # stop claiming new posts on shutdown
        self._posting_thread = threading.Thread(
            target=self._posting_loop,
            args=(self.posting, stop_event, poll_seconds),
            name="posting",
            daemon=True,  # an interrupted process must not hang on an upload
        )
        self._posting_thread.start()
        self._posting_started = time.monotonic()

    def _check_posting(self, stop_event: threading.Event, poll_seconds: float) -> None:
        """Restart the posting thread if an exit it does not catch ended it, after a
        backoff that doubles per restart (capped), so a pass that keeps dying cannot spin."""
        now = time.monotonic()
        if self._posting_thread is None or self._posting_thread.is_alive():
            if self._posting_restarts and now - self._posting_started > MAX_RESTART_DELAY_SECONDS:
                self._posting_restarts = 0  # healthy for a while: next death restarts fast
            return
        if stop_event.is_set():
            return
        if self._posting_restart_at is None:
            exponent = min(self._posting_restarts, 16)
            delay = min(MAX_RESTART_DELAY_SECONDS, poll_seconds * 2**exponent)
            logger.error("posting thread died; restarting it in %.1fs", delay)
            self._posting_restart_at = now + delay
        if now < self._posting_restart_at:
            return
        self._posting_restarts += 1
        self._posting_restart_at = None
        self._start_posting(stop_event, poll_seconds)

    @staticmethod
    def _posting_loop(
        posting: PeriodicPass, stop_event: threading.Event, poll_seconds: float
    ) -> None:
        while not stop_event.is_set():
            try:
                posting.run_once()
            except (KeyboardInterrupt, SystemExit):
                raise  # an exit request ends the thread; the job loop decides what next
            except BaseException:
                logger.exception("posting pass failed; retrying next poll")
            stop_event.wait(poll_seconds)
