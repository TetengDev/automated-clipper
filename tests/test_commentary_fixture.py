"""The CLP-147 live-check seeder (`scripts/commentary_fixture.py`), on a small fake studio
tree: no studio volume, no Twitch."""

from __future__ import annotations

import json
import sqlite3
import types
from pathlib import Path

import pytest

from clipper.pipeline import commentary_voice as cv

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "commentary_fixture.py"
# Loaded from source, so no __pycache__ lands in scripts/ (test_accounts reads every file there).
fx = types.ModuleType("commentary_fixture")
fx.__file__ = str(SCRIPT)
exec(compile(SCRIPT.read_text("utf-8"), str(SCRIPT), "exec"), fx.__dict__)  # noqa: S102


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), "utf-8")


def _studio(root: Path) -> Path:
    clips = root / "assets/clips/b1123"
    for stem, slug, channel in (
        ("caseoh_cooked", "CaseClip-AbC", "caseoh_"),
        ("speed_lost_save", "SpeedClip-DeF", "IShowSpeed"),
    ):
        _write(
            clips / f"{stem}.info.json",
            {
                "display_id": slug, "channel": channel, "uploader_id": "9", "title": "t",
                "webpage_url": f"https://www.twitch.tv/{channel}/clip/{slug}",
                "view_count": 2000, "duration": 30, "timestamp": 1795184112,
            },
        )  # fmt: skip
        (clips / f"{stem}.mp4").write_bytes(b"mp4")
    words = [{"w": "no", "s": 0.0, "e": 0.2, "p": 0.9}, {"w": "way", "s": 0.2, "e": 0.5, "p": 0.9}]
    _write(root / "out/b1123-caseoh/transcripts/caseoh_cooked.json", words)
    _write(root / "out/b1123-speed/transcripts/speed_lost_save.json", words)
    yellow, white = "#FFD400", "#FFFFFF"
    caption = lambda start, end, color, *ws: {  # noqa: E731
        "start": start, "end": end, "color": color,
        "words": [{"text": w, "start": start, "end": end} for w in ws],
    }  # fmt: skip
    props = {
        "stem": "b1123-caseoh",
        "durationInFrames": 900,
        "captions": [
            caption(0.05, 0.6, yellow, "Watch", "this."),
            caption(0.7, 1.2, white, "streamer", "talks"),
            caption(5.0, 5.5, yellow, "So,", "CaseOh"),
            caption(5.5, 6.0, yellow, "drives", "away"),
            caption(9.0, 9.5, yellow, "No", "way"),
        ],
        "callouts": [{"text": "LOOK UP!", "from": 21, "y": 845, "duration": 18}],
        "segments": [
            {"kind": "clip", "clip": "caseoh", "from": 0, "duration": 600},
            {"kind": "card", "title": "PAYBACK?", "from": 600, "duration": 90},
        ],
        "thumbnail": {"text": "DID YOU SEE THAT?"},
    }
    spec = {
        "timeline": [
            {"id": "hit", "clip": "caseoh", "in_s": 1.0, "out_s": 21.0},
            {"id": "ask", "card": {"title": "x"}, "dur_s": 3.0},
        ]
    }
    _write(root / "remotion/src/props_b1123-caseoh.json", props)
    _write(root / "out/b1123-caseoh/spec.json", spec)
    speed = {**props, "stem": "b1123-speed", "durationInFrames": 960}
    _write(root / "remotion/src/props_b1123-speed.json", speed)
    timeline = [
        {"id": "a", "clip": "beat", "in_s": 0.0, "out_s": 10.0},
        {"id": "b", "clip": "save", "in_s": 2.0, "out_s": 20.0},
    ]
    _write(root / "out/b1123-speed/spec.json", {"timeline": timeline})
    return root


def _rows(db: Path, sql: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(db) as conn:
        return conn.execute(sql).fetchall()


def test_seeds_a_day_at_voicing_with_two_candidates_and_two_stories(tmp_path: Path) -> None:
    studio, data = _studio(tmp_path / "studio"), tmp_path / "data"
    assert fx.main(["--data", str(data), "--studio", str(studio), "--day", "2026-11-29"]) == 0

    db = data / "state.db"
    assert _rows(db, "SELECT platform, item_id, status FROM jobs") == [
        ("commentary", "random_gaming_yt:2026-11-29", "voicing")
    ]
    candidates = _rows(
        db, "SELECT id, twitch_clip_id, used_by_clip_id, source_path, transcript_path"
        " FROM story_candidates ORDER BY id"
    )  # fmt: skip
    assert [c[1:3] for c in candidates] == [("CaseClip-AbC", 1), ("SpeedClip-DeF", 2)]
    media = data / "media" / "commentary_random_gaming_yt_2026-11-29"
    for cid, _, _, source, transcript in candidates:
        assert (media / str(source)).read_bytes() == b"mp4"
        words = json.loads((media / str(transcript)).read_text())["words"]
        assert words[0] == {"word": "no", "start": 0.0, "end": 0.2}
        assert str(source) == f"candidates/{cid}/source.mp4"
    assert _rows(db, "SELECT rank, status FROM clips ORDER BY rank") == [
        (1, "re_rendering"),
        (2, "re_rendering"),
    ]
    assert _rows(db, "SELECT end_s FROM clip_versions ORDER BY clip_id") == [(30.0,), (32.0,)]
    (raw,) = _rows(db, "SELECT script FROM commentary_stories WHERE clip_id = 1")[0]
    lines = cv.parse_lines(str(raw))
    assert [(x.text, x.kind, x.planned_s) for x in lines] == [
        ("Watch this.", "spoken", 0.05),
        ("LOOK UP!", "callout", 0.7),
        ("So, CaseOh drives away", "spoken", 5.0),
        ("No way", "spoken", 9.0),
    ]
    assert json.loads(str(raw))["cards"] == [
        {"text": "PAYBACK?", "after_clip": 0, "duration_s": 3.0}
    ]
    (excerpts,) = _rows(db, "SELECT excerpts FROM commentary_stories WHERE clip_id = 2")[0]
    beat, save = json.loads(str(excerpts))
    assert beat["candidate_id"] is None and save["candidate_id"] == 2
    assert save["at_s"] == 10.0


def test_a_second_seed_needs_reset(tmp_path: Path) -> None:
    studio, data = _studio(tmp_path / "studio"), tmp_path / "data"
    args = ["--data", str(data), "--studio", str(studio), "--day", "2026-11-29"]
    assert fx.main(args) == 0
    media = data / "media" / "commentary_random_gaming_yt_2026-11-29"
    (media / "clips").mkdir()

    assert fx.main(args) == 1
    assert fx.main([*args, "--reset"]) == 0
    assert not (media / "clips").exists()
    assert len(_rows(data / "state.db", "SELECT id FROM story_candidates")) == 2
    assert len(_rows(data / "state.db", "SELECT id FROM clips")) == 2


def test_reset_only_deletes_the_seeded_days_rows(tmp_path: Path) -> None:
    studio, data = _studio(tmp_path / "studio"), tmp_path / "data"
    assert fx.main(["--data", str(data), "--studio", str(studio), "--day", "2026-11-28"]) == 0
    args = ["--data", str(data), "--studio", str(studio), "--day", "2026-11-29", "--reset"]

    assert fx.main(args) == 1  # the clips belong to the 28th's job, which --reset keeps
    assert _rows(data / "state.db", "SELECT job_id FROM story_candidates") == [(1,), (1,)]


def test_a_reset_that_fails_keeps_the_rows_and_the_media(tmp_path: Path) -> None:
    studio, data = _studio(tmp_path / "studio"), tmp_path / "data"
    args = ["--data", str(data), "--studio", str(studio), "--day", "2026-11-29"]
    assert fx.main(args) == 0
    media = data / "media" / "commentary_random_gaming_yt_2026-11-29"
    (media / "clips" / "1").mkdir(parents=True)
    (media / "clips" / "1" / "voiced.wav").write_bytes(b"wav")
    (studio / "remotion/src/props_b1123-speed.json").unlink()  # fails after the reset

    with pytest.raises(FileNotFoundError):
        fx.main([*args, "--reset"])
    assert len(_rows(data / "state.db", "SELECT id FROM story_candidates")) == 2
    assert (media / "clips" / "1" / "voiced.wav").read_bytes() == b"wav"
