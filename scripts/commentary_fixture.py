"""Seed one commentary day at `voicing` from the studio's Twitch fixtures (CLP-147).

    uv run python scripts/commentary_fixture.py --data <dir> [--studio <dir>] [--reset]

No Twitch call: the two studio clips already on disk (`b1123/caseoh_cooked` and
`speed_lost_save`, with their yt-dlp info and transcripts) become the day's
`story_candidates`, fetched and transcribed as CLP-145 leaves them
(`candidates/<id>/source.mp4` and `transcript.json`). The studio's Remotion props
(`props_b1123-caseoh.json`, `props_b1123-speed.json`) become two scripted stories as
CLP-146 stores them (`clips` in `re_rendering`, version 1 in `clip_versions` with the
runtime, `commentary_stories` with the script): our yellow caption lines become spoken
lines (one per sentence, at the first word's time), the callouts caption callouts.

Writes `<data>/state.db` (migrated) and `<data>/media/<job key>/`. Then run one worker
stage on that data dir, e.g. in the image with `<data>` mounted at /app/data:

    clipper run-worker --once

`twitch_clip_id` is unique across days, so a second seed of the same day needs `--reset`,
which deletes that day's job and its rows, and (once that commits) its media dir. Another
day's job is never touched: seed another day into a fresh `--data` dir.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from clipper.db import connect, migrate
from clipper.urls import SourceRef

STUDIO = Path("/Volumes/SSD1TB/Projects/personal/automated-clipper/studio/sample-short")
ACCOUNT = "random_gaming_yt"
CLIPS = {
    # studio clip key -> (clip stem, studio transcript)
    "caseoh": ("caseoh_cooked", "out/b1123-caseoh/transcripts/caseoh_cooked.json"),
    "save": ("speed_lost_save", "out/b1123-speed/transcripts/speed_lost_save.json"),
}
STORIES = (
    ("remotion/src/props_b1123-caseoh.json", "out/b1123-caseoh/spec.json"),
    ("remotion/src/props_b1123-speed.json", "out/b1123-speed/spec.json"),
)
FPS = 30
WHITE = "#FFFFFF"
LINE_GAP_S = 0.3
"""Caption chunks closer than this belong to one line, unless a sentence ends."""
_SENTENCE_END = re.compile(r"[.!?][\"')\]]*$")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def spoken_lines(props: dict[str, Any]) -> list[dict[str, Any]]:
    """Our (non-white) caption chunks joined into lines: a line ends at a sentence end
    or a pause of LINE_GAP_S."""
    lines: list[dict[str, Any]] = []
    current: list[str] = []
    start = end = 0.0
    for chunk in props.get("captions") or []:
        if str(chunk.get("color", WHITE)).upper() == WHITE:
            continue
        text = " ".join(str(w["text"]) for w in chunk["words"]).strip()
        if current and float(chunk["start"]) - end >= LINE_GAP_S:
            lines.append({"text": " ".join(current), "time_s": round(start, 3), "kind": "spoken"})
            current = []
        if not current:
            start = float(chunk["start"])
        current.append(text)
        end = float(chunk["end"])
        if _SENTENCE_END.search(text):
            lines.append({"text": " ".join(current), "time_s": round(start, 3), "kind": "spoken"})
            current = []
    if current:
        lines.append({"text": " ".join(current), "time_s": round(start, 3), "kind": "spoken"})
    return lines


def callout_lines(props: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"text": str(c["text"]), "time_s": round(int(c["from"]) / FPS, 3), "kind": "callout"}
        for c in props.get("callouts") or []
    ]


def script(props: dict[str, Any]) -> dict[str, Any]:
    lines = sorted(spoken_lines(props) + callout_lines(props), key=lambda x: x["time_s"])
    cards = []
    clip_index = -1
    for seg in props.get("segments") or []:
        if seg.get("kind") == "clip":
            clip_index += 1
        elif seg.get("kind") == "card":
            cards.append(
                {
                    "text": str(seg.get("title") or ""),
                    "after_clip": clip_index,
                    "duration_s": round(int(seg["duration"]) / FPS, 3),
                }
            )
    return {"lines": lines, "cards": cards}


def transcript(words: list[dict[str, Any]]) -> dict[str, Any]:
    """The studio's word list (`w`, `s`, `e`) as transcript.json (CLP-145)."""
    out_words = [{"word": str(w["w"]), "start": float(w["s"]), "end": float(w["e"])} for w in words]
    segments = []
    if out_words:
        segments.append(
            {
                "start": out_words[0]["start"],
                "end": out_words[-1]["end"],
                "text": " ".join(w["word"] for w in out_words),
            }
        )
    end = out_words[-1]["end"] if out_words else 0.0
    return {
        "language": "en",
        "duration_s": end,
        "model": "studio",
        "segments": segments,
        "words": out_words,
    }


def reset(conn: sqlite3.Connection, ref: SourceRef) -> None:
    """The day's job and its rows only; the caller removes the media dir after commit."""
    row = conn.execute(
        "SELECT id FROM jobs WHERE platform = ? AND item_id = ?", (ref.platform, ref.item_id)
    ).fetchone()
    if row is not None:
        job_id = row[0]
        clip_ids = [r[0] for r in conn.execute("SELECT id FROM clips WHERE job_id = ?", (job_id,))]
        for clip_id in clip_ids:
            conn.execute("DELETE FROM commentary_stories WHERE clip_id = ?", (clip_id,))
            conn.execute("DELETE FROM clip_versions WHERE clip_id = ?", (clip_id,))
        conn.execute("DELETE FROM story_candidates WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM clips WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM spend WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))


def seed(data: Path, studio: Path, account: str, day: str, *, do_reset: bool) -> tuple[int, Path]:
    data.mkdir(parents=True, exist_ok=True)
    ref = SourceRef("commentary", f"{account}:{day}")
    media = data / "media" / ref.key
    infos = {
        key: json.loads((studio / "assets/clips/b1123" / f"{stem}.info.json").read_text("utf-8"))
        for key, (stem, _) in CLIPS.items()
    }
    conn = connect(data / "state.db")
    try:
        migrate(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if do_reset:
                reset(conn, ref)
            job_id, files = _seed(conn, ref, studio, account, infos)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()
    if do_reset:
        shutil.rmtree(media, ignore_errors=True)
    for cid, stem, transcript_path in files:
        cdir = media / "candidates" / str(cid)
        cdir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(studio / "assets/clips/b1123" / f"{stem}.mp4", cdir / "source.mp4")
        words = json.loads((studio / transcript_path).read_text("utf-8"))
        (cdir / "transcript.json").write_text(json.dumps(transcript(words)), "utf-8")
    return job_id, media


def _seed(
    conn: sqlite3.Connection,
    ref: SourceRef,
    studio: Path,
    account: str,
    infos: dict[str, dict[str, Any]],
) -> tuple[int, list[tuple[int, str, str]]]:
    """The day's rows; returns the job id and each candidate's media files to write."""
    now = _now()
    job_id = conn.execute(
        "INSERT INTO jobs (platform, item_id, creator, source_url, status, created_at,"
        " updated_at) VALUES (?, ?, ?, '', 'voicing', ?, ?)",
        (ref.platform, ref.item_id, account, now, now),
    ).lastrowid
    assert job_id is not None
    candidates: dict[str, tuple[int, dict[str, Any]]] = {}
    files: list[tuple[int, str, str]] = []
    for key, (stem, transcript_path) in CLIPS.items():
        info = infos[key]
        created = datetime.fromtimestamp(int(info["timestamp"]), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        login = str(info["channel"]).lower()
        cid = conn.execute(
            "INSERT INTO story_candidates (job_id, account_id, twitch_clip_id, broadcaster_id,"
            " broadcaster_login, broadcaster_name, game_id, title, url, language, view_count,"
            " duration_s, clip_created_at, score, created_at, updated_at, source_kind,"
            " loudness_peaks) VALUES (?, ?, ?, ?, ?, ?, '1867279146', ?, ?, 'en', ?, ?, ?, ?,"
            " ?, ?, 'vertical', '[]')",
            (
                job_id, account, info["display_id"], str(info.get("uploader_id") or "0"), login,
                info["channel"], info.get("title"), info["webpage_url"], int(info["view_count"]),
                float(info["duration"]), created, float(info["view_count"]) / 1000, now, now,
            ),
        ).lastrowid  # fmt: skip
        assert cid is not None
        files.append((int(cid), stem, str(transcript_path)))
        conn.execute(
            "UPDATE story_candidates SET source_path = ?, transcript_path = ? WHERE id = ?",
            (f"candidates/{cid}/source.mp4", f"candidates/{cid}/transcript.json", cid),
        )
        candidates[key] = (int(cid), info)
    for rank, (props_path, spec_path) in enumerate(STORIES, start=1):
        props = json.loads((studio / props_path).read_text("utf-8"))
        spec = json.loads((studio / spec_path).read_text("utf-8"))
        _story(conn, int(job_id), rank, props, spec, candidates, now)
    return int(job_id), files


def _story(
    conn: sqlite3.Connection,
    job_id: int,
    rank: int,
    props: dict[str, Any],
    spec: dict[str, Any],
    candidates: dict[str, tuple[int, dict[str, Any]]],
    now: str,
) -> None:
    runtime = round(int(props["durationInFrames"]) / FPS, 3)
    clip_id = conn.execute(
        "INSERT INTO clips (job_id, rank, status, current_version, created_at, updated_at)"
        " VALUES (?, ?, 're_rendering', 1, ?, ?)",
        (job_id, rank, now, now),
    ).lastrowid
    title = f"Fixture story {rank} ({props.get('stem')})"
    conn.execute(
        "INSERT INTO clip_versions (clip_id, version, start_s, end_s, title, caption, hashtags,"
        " prompt_version, created_at) VALUES (?, 1, 0, ?, ?, '', '[]', 'fixture', ?)",
        (clip_id, runtime, title, now),
    )
    excerpts, at = [], 0.0
    for seg in spec.get("timeline") or []:
        if "card" in seg:
            at += float(seg.get("dur_s") or 0)
            continue
        cid, info = candidates.get(seg["clip"], (None, {}))
        excerpts.append(
            {
                "clip_id": info.get("display_id"),
                "start_s": seg["in_s"],
                "end_s": seg["out_s"],
                "at_s": round(at, 3),
                "candidate_id": cid,
                "login": str(info.get("channel") or "").lower() or None,
                "url": info.get("webpage_url"),
                "source_kind": "vertical" if cid else None,
            }
        )
        at += float(seg["out_s"]) - float(seg["in_s"])
    hook = (props.get("thumbnail") or {}).get("text") or "Fixture hook"
    fmt = {"hook_type": "question", "structure": "story_arc", "topic": "fixture"}
    conn.execute(
        "INSERT INTO commentary_stories (clip_id, version, hook, script, excerpts, guardrails,"
        " created_at, format) VALUES (?, 1, ?, ?, ?, '{}', ?, ?)",
        (clip_id, hook, json.dumps(script(props)), json.dumps(excerpts), now, json.dumps(fmt)),
    )
    used = {e["candidate_id"] for e in excerpts if e["candidate_id"] is not None}
    for cid in used:
        conn.execute(
            "UPDATE story_candidates SET used_by_clip_id = ? WHERE id = ? AND used_by_clip_id"
            " IS NULL",
            (clip_id, cid),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, required=True, help="data dir (state.db, media/)")
    parser.add_argument("--studio", type=Path, default=STUDIO)
    parser.add_argument("--account", default=ACCOUNT)
    parser.add_argument("--day", default=datetime.now(UTC).date().isoformat())
    parser.add_argument("--reset", action="store_true", help="delete the day's rows first")
    args = parser.parse_args(argv)
    try:
        job_id, media = seed(args.data, args.studio, args.account, args.day, do_reset=args.reset)
    except sqlite3.IntegrityError as exc:
        print(
            f"already seeded ({exc}); pass --reset for the same --day, or use a fresh --data",
            file=sys.stderr,
        )
        return 1
    print(f"job {job_id} at voicing; media {media}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
