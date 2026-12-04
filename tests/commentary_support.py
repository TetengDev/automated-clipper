"""Shared helpers for the commentary rendering tests (CLP-148a): a fake render runner and a
seeded, voiced story (the scripting and voicing stages' output) built from
`tests/fixtures/commentary`."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

FIXTURE = Path(__file__).parent / "fixtures" / "commentary"
STORY = json.loads((FIXTURE / "story.json").read_text())
NOW = "2026-11-29T10:00:00Z"


# --- fake render tools ---------------------------------------------------------------------------


def loudnorm_stderr(i: float, tp: float = -3.0) -> str:
    return (
        "[Parsed_loudnorm_0 @ 0x1]\n{\n"
        f'\t"input_i" : "{i:.2f}",\n\t"input_tp" : "{tp:.2f}",\n\t"input_lra" : "4.00",\n'
        f'\t"input_thresh" : "{i - 10:.2f}",\n\t"target_offset" : "0.10"\n}}\n'
    )


def ebur128_stderr(i: float, peak: float) -> str:
    return (
        "[Parsed_ebur128_0]\nSummary:\n\n  Integrated loudness:\n"
        f"    I:  {i:.1f} LUFS\n  True peak:\n    Peak: {peak:.1f} dBFS\n"
    )


STILL_JPEG = b"\xff\xd8\xff\xe0still"
"""What the fake `remotion still` writes: a JPEG's magic bytes and a marker."""


class Script:
    """A fake render runner: records each argv and answers by step from queues of stderr
    (the last answer repeats). Writes each step's output file. `fail` makes one step exit
    1, `hang` makes one time out; the thumbnail still writes `still_bytes`. The face
    detection child (CLP-148b) answers `faces(source, orientation, times)`: no face by
    default."""

    def __init__(self, **answers: list[str]) -> None:
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls: list[dict[str, Any]] = []
        self.fail: str | None = None
        self.hang: str | None = None
        self.fail_stderr = "boom"
        self.props: Any = None
        self.thumb_props: Any = None
        self.still_bytes = STILL_JPEG
        self.faces: Callable[[str, str, list[float]], list[list[list[float]]]] = (
            lambda source, orientation, times: [[] for _ in times]
        )

    @staticmethod
    def step(argv: list[str]) -> str:
        joined = " ".join(argv)
        if "clipper.commentary.face_detect" in argv:
            return "faces"
        if any(a.endswith("remotion-cli.js") for a in argv):
            return "still" if argv[2] == "still" else "remotion"
        if "image2" in argv and Path(argv[-1]).parent.name == "thumb":
            return "frame"
        if "alimiter" in joined:
            return "limiter"
        if "ebur128" in joined:
            return "ebur128"
        if "-aac_coder" in argv:
            return "mux"
        if "loudnorm" in joined and "print_format=json" in joined:
            return "measure_wav" if any(a.endswith(".wav") for a in argv) else "measure"
        if "image2" in argv:
            return "thumb"
        if "-t" in argv:
            return "precut"
        return "other"

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        step = self.step(argv)
        self.calls.append({"step": step, "argv": argv, **kw})
        if step == self.fail:
            return subprocess.CompletedProcess(argv, 1, "", self.fail_stderr)
        if step == self.hang:
            raise subprocess.TimeoutExpired(argv, kw.get("timeout", 0), stderr="still waiting")
        stderr = ""
        if step == "faces":
            faces = self.faces(argv[5], argv[6], json.loads(argv[7]))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"faces": faces}), "")
        queue = self.answers.get(step)
        if queue:
            stderr = queue.pop(0) if len(queue) > 1 else queue[0]
        if step == "remotion":
            props = next(a for a in argv if a.startswith("--props="))[len("--props=") :]
            self.props = json.loads(Path(props).read_text())
            Path(argv[5]).write_bytes(b"raw")
        elif step == "still":
            props = next(a for a in argv if a.startswith("--props="))[len("--props=") :]
            self.thumb_props = json.loads(Path(props).read_text())
            Path(argv[5]).write_bytes(self.still_bytes)
        elif step in ("precut", "limiter", "mux", "thumb", "frame"):
            out = Path(argv[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(step.encode())
        return subprocess.CompletedProcess(argv, 0, "", stderr)

    def steps(self) -> list[str]:
        return [c["step"] for c in self.calls]


def good_runner() -> Script:
    """Every step succeeds; the master lands at -13.0 LUFS, -2.2 dBTP."""
    return Script(
        measure=[loudnorm_stderr(-20.0)],
        measure_wav=[loudnorm_stderr(-13.05)],
        ebur128=[ebur128_stderr(-13.0, -2.2)],
    )


def fake_render_dir(root: Path) -> Path:
    """A `render/` package with just the files `clipper.render` checks for."""
    from clipper.render import REMOTION_CLI

    d = root / "render"
    (d / "src").mkdir(parents=True, exist_ok=True)
    (d / "src" / "index.ts").write_text("// entry")
    cli = d / REMOTION_CLI
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text("// cli")
    return d


# --- a seeded story ------------------------------------------------------------------------------


def insert_job(
    conn: sqlite3.Connection,
    job_id: int,
    day: str,
    *,
    account: str = "random_gaming_yt",
    status: str = "rendering",
) -> None:
    conn.execute(
        "INSERT INTO jobs (id, platform, item_id, creator, source_url, status, created_at,"
        " updated_at) VALUES (?, 'commentary', ?, ?, '', ?, ?, ?)",
        (job_id, f"{account}:{day}", account, status, NOW, NOW),
    )


def _transcript(words: Sequence[tuple[str, float, float]]) -> dict[str, Any]:
    text = " ".join(w[0] for w in words)
    return {
        "language": "en",
        "segments": [{"start": words[0][1], "end": words[-1][2], "text": text}] if words else [],
        "words": [{"word": w, "start": a, "end": b} for w, a, b in words],
    }


STREAMER_WORDS = [
    ("no", 3.2, 3.4), ("way", 3.4, 3.7), ("bro", 3.7, 4.0), ("they", 6.4, 6.6),
    ("are", 6.6, 6.8), ("right", 6.8, 7.0), ("behind", 7.0, 7.3), ("me", 7.3, 7.5),
    ("go", 9.5, 9.8), ("go", 9.8, 10.1), ("go", 10.1, 10.4),
]  # fmt: skip
"""Clip-time words of each fixture candidate (inside the 3.0-17.0 and 2.0-14.0 excerpts)."""


def seed_story(
    conn: sqlite3.Connection,
    media_dir: Path,
    *,
    job_id: int,
    rank: int,
    sources: Sequence[tuple[Path, str]],
    voiced: bool = True,
    status: str = "re_rendering",
    story_format: dict[str, Any] | None = None,
) -> int:
    """A scripted (and, unless `voiced` is False, voiced) story from story.json: candidates
    with their source file (`sources`: (file, source_kind) per story clip) and transcript,
    the clip and its version 1, the story row, and the voice files. Returns the clip id."""
    excerpts = []
    candidate_ids = []
    for index, (clip, (source, kind)) in enumerate(zip(STORY["clips"], sources, strict=True)):
        twitch_id = f"{clip['clip_id']}-{job_id}-{rank}"
        cid = conn.execute(
            "INSERT INTO story_candidates (job_id, account_id, twitch_clip_id, broadcaster_id,"
            " broadcaster_login, broadcaster_name, game_id, title, url, language, view_count,"
            " duration_s, clip_created_at, score, created_at, updated_at, source_kind)"
            " VALUES (?, 'random_gaming_yt', ?, ?, ?, ?, '1867279146', 't', ?, 'en', 50000,"
            " 30, ?, 5, ?, ?, ?)",
            (
                job_id, twitch_id, str(100 + index), clip["login"], clip["name"],
                f"https://clips.twitch.tv/{twitch_id}", NOW, NOW, NOW, kind,
            ),
        ).lastrowid  # fmt: skip
        assert cid is not None
        cdir = media_dir / "candidates" / str(cid)
        cdir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, cdir / f"source{source.suffix}")
        (cdir / "transcript.json").write_text(json.dumps(_transcript(STREAMER_WORDS)))
        conn.execute(
            "UPDATE story_candidates SET source_path = ?, transcript_path = ? WHERE id = ?",
            (
                f"candidates/{cid}/source{source.suffix}",
                f"candidates/{cid}/transcript.json",
                cid,
            ),
        )
        candidate_ids.append(int(cid))
        excerpts.append(
            {
                "clip_id": clip["clip_id"],
                "start_s": clip["start_s"],
                "end_s": clip["end_s"],
                "at_s": clip["at_s"],
                "candidate_id": int(cid),
                "login": clip["login"],
                "url": f"https://clips.twitch.tv/{twitch_id}",
                "source_kind": kind,
            }
        )
    clip_id = conn.execute(
        "INSERT INTO clips (job_id, rank, status, current_version, created_at, updated_at)"
        " VALUES (?, ?, ?, 1, ?, ?)",
        (job_id, rank, status, NOW, NOW),
    ).lastrowid
    assert clip_id is not None
    conn.execute(
        "INSERT INTO clip_versions (clip_id, version, start_s, end_s, title, caption, hashtags,"
        " prompt_version, created_at) VALUES (?, 1, 0, ?, ?, ?, ?, 'commentary_gaming_v1', ?)",
        (
            clip_id,
            STORY["runtime_s"],
            "He drove into the bank with no plan",
            "CaseOh tries the worst heist plan in GTA 6.\n\nClip: twitch.tv/caseoh_ x",
            json.dumps(["#gta6", "#caseoh"]),
            NOW,
        ),
    )
    conn.execute(
        "INSERT INTO commentary_stories (clip_id, version, hook, script, excerpts, guardrails,"
        " created_at, format) VALUES (?, 1, ?, ?, ?, '{}', ?, ?)",
        (
            clip_id,
            STORY["hook"],
            json.dumps(STORY["script"]),
            json.dumps(excerpts),
            NOW,
            json.dumps(story_format or STORY["format"]),
        ),
    )
    conn.executemany(
        "UPDATE story_candidates SET used_by_clip_id = ? WHERE id = ?",
        [(clip_id, cid) for cid in candidate_ids],
    )
    if voiced:
        voice = media_dir / "clips" / str(rank) / "voice" / "v1"
        voice.mkdir(parents=True, exist_ok=True)
        for name in ("narration.wav", "voice.json"):
            shutil.copyfile(FIXTURE / "voice" / "v1" / name, voice / name)
    return int(clip_id)
