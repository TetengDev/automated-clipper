"""What the clip page shows for a commentary Short (CLP-149b).

For a clip whose job has `platform = 'commentary'`: the hook, the script as one timeline
with each line marked ours (spoken or a callout) or the streamer's (their speech inside
each used excerpt, from the candidate's transcript), the cards, each used clip (streamer,
title, a Twitch link built from the validated clip id, score, rank and the excerpt range),
the clips-first figures, the day's trending-streamer ranking, and the regenerate state.

Everything here is read defensively: a story row that is missing or unreadable shows
less, never an error page. Clip titles, transcripts and streamer names are untrusted; the
template autoescapes them.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clipper.clips import ClipDetail
from clipper.commentary import regenerate
from clipper.pipeline.commentary_script import read_transcript
from clipper.pipeline.commentary_sources import CANDIDATES_DIR, TRANSCRIPT_NAME, Drop, clip_url
from clipper.urls import COMMENTARY, InvalidSourceURL, SourceRef


@dataclass(frozen=True)
class ScriptLine:
    time_s: float
    text: str
    ours: bool
    kind: str = ""
    """`spoken` or `callout` for our lines; empty for the streamer's speech."""
    login: str = ""
    """The streamer whose speech this is (their lines only)."""


@dataclass(frozen=True)
class Card:
    text: str
    after_clip: int
    duration_s: float


@dataclass(frozen=True)
class UsedClip:
    login: str
    name: str
    title: str
    url: str | None
    score: float | None
    rank: int | None
    start_s: float
    end_s: float
    at_s: float


@dataclass(frozen=True)
class Ranked:
    rank: int
    login: str
    name: str
    views_per_hour: float
    clip_count: int
    pinned: bool


@dataclass(frozen=True)
class CommentaryView:
    hook: str
    lines: tuple[ScriptLine, ...]
    cards: tuple[Card, ...]
    clips: tuple[UsedClip, ...]
    clip_share: float | None
    max_gap_s: float | None
    ranking: tuple[Ranked, ...]
    regenerate: regenerate.RegenerateState


def _loads(raw: object) -> Any:
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _our_lines(script: object) -> list[ScriptLine]:
    lines = script.get("lines") if isinstance(script, dict) else None
    out = []
    for line in lines if isinstance(lines, list) else ():
        if not isinstance(line, dict):
            continue
        at = _number(line.get("time_s"))
        kind = line.get("kind")
        if at is None or kind not in ("spoken", "callout"):
            continue
        out.append(ScriptLine(at, str(line.get("text") or ""), ours=True, kind=str(kind)))
    return out


def _cards(script: object) -> list[Card]:
    cards = script.get("cards") if isinstance(script, dict) else None
    out = []
    for card in cards if isinstance(cards, list) else ():
        if not isinstance(card, dict):
            continue
        after, duration = card.get("after_clip"), _number(card.get("duration_s"))
        if not isinstance(after, int) or isinstance(after, bool) or duration is None:
            continue
        out.append(Card(str(card.get("text") or ""), after, duration))
    return out


def _excerpts(raw: object) -> list[dict[str, Any]]:
    """The clip plan's excerpts that have the fields the page needs."""
    out = []
    for e in raw if isinstance(raw, list) else ():
        if not isinstance(e, dict):
            continue
        times = [_number(e.get(k)) for k in ("start_s", "end_s", "at_s")]
        cid = e.get("candidate_id")
        if None in times or not isinstance(cid, int) or isinstance(cid, bool):
            continue
        out.append({**e, "start_s": times[0], "end_s": times[1], "at_s": times[2]})
    return out


def _day_ranks(conn: sqlite3.Connection, job_id: int) -> dict[int, int]:
    """Each candidate's rank among the day's clips that passed the filters, in the day's
    order (`discovery.day_candidates`): pinned first, then score, then the newer clip."""
    rows = conn.execute(
        "SELECT id FROM story_candidates WHERE job_id = ? AND skip_reason IS NULL"
        " ORDER BY pinned DESC, score DESC, clip_created_at DESC, twitch_clip_id",
        (job_id,),
    ).fetchall()
    return {int(row[0]): rank for rank, row in enumerate(rows, start=1)}


def _streamer_lines(media_dir: Path | None, excerpt: dict[str, Any]) -> list[ScriptLine]:
    """The streamer's speech inside one excerpt, on the Short's timeline. The transcript is
    read from its fixed path, never from a stored one."""
    if media_dir is None:
        return []
    path = media_dir / CANDIDATES_DIR / str(excerpt["candidate_id"]) / TRANSCRIPT_NAME
    transcript = read_transcript(path)
    if transcript is None:
        return []
    start, end, at = excerpt["start_s"], excerpt["end_s"], excerpt["at_s"]
    login = str(excerpt.get("login") or "")
    return [
        ScriptLine(round(at + max(s, start) - start, 2), text, ours=False, login=login)
        for s, e, text in transcript.segments
        if text and e > start and s < end
    ]


def _media_dir(media_root: Path, clip: ClipDetail) -> Path | None:
    try:
        return media_root / SourceRef(clip.platform, clip.item_id).key  # type: ignore[arg-type]
    except InvalidSourceURL:
        return None


def _job_id(conn: sqlite3.Connection, clip_id: int) -> int:
    return int(conn.execute("SELECT job_id FROM clips WHERE id = ?", (clip_id,)).fetchone()[0])


def _used_clips(
    conn: sqlite3.Connection, job_id: int, excerpts: list[dict[str, Any]]
) -> list[UsedClip]:
    ranks = _day_ranks(conn, job_id)
    ids = [int(e["candidate_id"]) for e in excerpts]
    marks = ", ".join("?" * len(ids))
    found = {
        int(r[0]): r[1:]
        for r in conn.execute(
            "SELECT id, twitch_clip_id, broadcaster_login, broadcaster_name, title, score"  # noqa: S608 - placeholders
            f" FROM story_candidates WHERE job_id = ? AND id IN ({marks})",
            (job_id, *ids),
        )
    }  # one query for the story's clips
    out = []
    for e in excerpts:
        row = found.get(int(e["candidate_id"]))
        if row is None:
            continue
        try:
            url: str | None = clip_url(str(row[0]))
        except Drop:
            url = None
        out.append(
            UsedClip(
                login=str(row[1]),
                name=str(row[2] or row[1]),
                title=str(row[3] or ""),
                url=url,
                score=_number(row[4]),
                rank=ranks.get(int(e["candidate_id"])),
                start_s=e["start_s"],
                end_s=e["end_s"],
                at_s=e["at_s"],
            )
        )
    return out


def _ranking(conn: sqlite3.Connection, job_id: int) -> list[Ranked]:
    rows = conn.execute(
        "SELECT rank, broadcaster_login, broadcaster_name, views_per_hour, clip_count, pinned"
        " FROM streamer_rankings WHERE job_id = ? ORDER BY rank",
        (job_id,),
    ).fetchall()
    return [
        Ranked(int(r[0]), str(r[1]), str(r[2] or r[1]), float(r[3]), int(r[4]), bool(r[5]))
        for r in rows
    ]


def commentary_view(
    conn: sqlite3.Connection, media_root: Path, clip: ClipDetail
) -> CommentaryView | None:
    """The commentary sections of `clip`'s page; None for an ordinary clip."""
    if clip.platform != COMMENTARY:
        return None
    job_id = _job_id(conn, clip.id)
    row = conn.execute(
        "SELECT hook, script, excerpts, guardrails FROM commentary_stories"
        " WHERE clip_id = ? AND version = ?",
        (clip.id, clip.current_version),
    ).fetchone()
    hook, script, excerpts, figures = (
        (str(row[0]), _loads(row[1]), _excerpts(_loads(row[2])), _loads(row[3]))
        if row is not None
        else ("", None, [], None)
    )
    media_dir = _media_dir(media_root, clip)
    lines = _our_lines(script)
    for excerpt in excerpts:
        lines += _streamer_lines(media_dir, excerpt)
    lines.sort(key=lambda line: (line.time_s, not line.ours))
    figures = figures if isinstance(figures, dict) else {}
    return CommentaryView(
        hook=hook,
        lines=tuple(lines),
        cards=tuple(_cards(script)),
        clips=tuple(_used_clips(conn, job_id, excerpts)),
        clip_share=_number(figures.get("clip_share")),
        max_gap_s=_number(figures.get("max_gap_s")),
        ranking=tuple(_ranking(conn, job_id)),
        regenerate=regenerate.state(conn, clip.id, clip.status),
    )
