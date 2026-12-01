"""Commentary job stages (CLP-142), registered by `clipper.pipeline.build_commentary_stages`.

A commentary job (`platform = 'commentary'`, one per channel per local day, made by the
monitor) runs detected -> discovering -> fetching_sources -> transcribing -> scripting ->
voicing -> rendering -> clips_ready. Each stage ships with its own story. Until then its
placeholder here ends the day's job as `skipped`, naming that story: a skip sends no
alert and keeps the job out of every clip stage. A day's job is only useful that day, so
it is skipped rather than deferred (deferred days would pile up and all run at once when
the stage ships). `clipper retry <id>` re-runs a skipped day by hand.
"""

from __future__ import annotations

from collections.abc import Mapping

from clipper.commentary import discovery
from clipper.jobs.models import Job, JobStatus
from clipper.jobs.stages import SkipJob, StageContext, StageDef
from clipper.pipeline import (
    commentary_render,
    commentary_script,
    commentary_sources,
    commentary_voice,
)

NOT_BUILT: Mapping[JobStatus, tuple[str, str]] = {}
"""Status -> (what the stage does, the story that builds it)."""


def _not_built(what: str, issue: str) -> StageDef:
    def run(job: Job, ctx: StageContext) -> None:
        raise SkipJob(f"commentary {what} is not built yet ({issue})")

    return StageDef(run)


BUILT: Mapping[JobStatus, StageDef] = {
    JobStatus.DISCOVERING: discovery.STAGE,  # CLP-144
    JobStatus.FETCHING_SOURCES: commentary_sources.FETCH_STAGE,  # CLP-145
    JobStatus.TRANSCRIBING: commentary_sources.TRANSCRIBE_STAGE,  # CLP-145
    JobStatus.SCRIPTING: commentary_script.STAGE,  # CLP-146
    JobStatus.VOICING: commentary_voice.STAGE,  # CLP-147
    JobStatus.RENDERING: commentary_render.STAGE,  # CLP-148a
}
"""Stages whose story has shipped."""

STAGES: Mapping[JobStatus, StageDef] = {
    **{status: _not_built(what, issue) for status, (what, issue) in NOT_BUILT.items()},
    **BUILT,
}
