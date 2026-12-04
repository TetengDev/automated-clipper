"""The face detector of commentary face zooms (CLP-148b part 2):
`clipper.commentary.face_detect`, ported from the studio's `face_zoom_v5.py`.

The pure parts (the tile scan's regions, IoU dedupe, best-face pick, the display chain, the
parent's reading of the child's answer) run here with fakes. The `slow` test at the end
runs the real MediaPipe model in the hardened child on clips built from
`tests/fixtures/face.jpg` (NASA's public-domain portrait of Eileen Collins).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from clipper.commentary import face_detect as fd
from clipper.pipeline import reframe as rf
from clipper.pipeline.transcribe import models_dir
from clipper.render import FFMPEG_INPUT_GUARD

FACE = Path(__file__).parent / "fixtures" / "face.jpg"


# --- the tile scan --------------------------------------------------------------------------------


def test_the_scan_looks_at_the_whole_frame_then_2x2_3x3_and_5x5_overlapping_tiles() -> None:
    regions = fd.regions(1920, 1080)
    assert len(regions) == 1 + 4 + 9 + 25
    assert regions[0] == (0, 0, 1920, 1080)
    # 2x2: tiles 2/3 of the frame, half a tile apart (they overlap by half).
    assert regions[1:5] == [(0, 0, 1280, 720), (0, 360, 1280, 1080), (640, 0, 1920, 720),
                            (640, 360, 1920, 1080)]  # fmt: skip
    # 3x3: tiles half the frame, a quarter apart.
    assert regions[5] == (0, 0, 960, 540)
    assert regions[13] == (960, 540, 1920, 1080)
    # 5x5: tiles a third of the frame (640x360 here), a sixth apart: small enough that a
    # corner facecam's face is big enough for the 128 px model.
    assert regions[14] == (0, 0, 640, 360)
    assert regions[-1] == (1280, 720, 1920, 1080)


def test_iou_of_boxes() -> None:
    a = (0.0, 0.0, 10.0, 10.0, 0.9)
    assert fd.iou(a, a) == pytest.approx(1.0)
    assert fd.iou(a, (20.0, 20.0, 5.0, 5.0, 0.9)) == 0.0
    assert fd.iou(a, (5.0, 0.0, 10.0, 10.0, 0.9)) == pytest.approx(50 / 150)


def test_one_face_seen_in_overlapping_tiles_is_kept_once_with_its_best_score() -> None:
    found: list[fd.Face] = []
    for face in [(100.0, 100.0, 50.0, 60.0, 0.6), (102.0, 98.0, 50.0, 62.0, 0.9)]:
        found = fd.merge(found, face)
    assert found == [(102.0, 98.0, 50.0, 62.0, 0.9)]
    found = fd.merge(found, (101.0, 99.0, 50.0, 60.0, 0.7))  # weaker duplicate: ignored
    assert found == [(102.0, 98.0, 50.0, 62.0, 0.9)]
    found = fd.merge(found, (500.0, 100.0, 40.0, 40.0, 0.8))  # elsewhere: a second face
    assert len(found) == 2


def test_the_best_face_is_the_largest_area_times_score() -> None:
    small_sure = (0.0, 0.0, 10.0, 10.0, 0.99)
    big_unsure = (50.0, 50.0, 40.0, 40.0, 0.55)
    assert fd.best([small_sure, big_unsure]) == big_unsure
    assert fd.best([]) is None


class Tiles:
    """A region detector that sees one face at `face` (image px), and only in regions at
    most `max_side` px on their long side (a facecam too small for the whole frame)."""

    def __init__(self, face: tuple[float, float, float, float], max_side: int, score: float = 0.9):
        self.face, self.max_side, self.score = face, max_side, score
        self.seen: list[tuple[int, int, int, int]] = []

    def __call__(self, x0: int, y0: int, x1: int, y1: int) -> list[fd.Face]:
        self.seen.append((x0, y0, x1, y1))
        x, y, w, h = self.face
        inside = x0 <= x and y0 <= y and x + w <= x1 and y + h <= y1
        return (
            [(x, y, w, h, self.score)] if inside and max(x1 - x0, y1 - y0) <= self.max_side else []
        )


def _seeing(faces: list[fd.Face]) -> Any:
    """A region detector that sees each face whose centre is in the region."""

    def detect(x0: int, y0: int, x1: int, y1: int) -> list[fd.Face]:
        return [f for f in faces if x0 <= f[0] + f[2] / 2 <= x1 and y0 <= f[1] + f[3] / 2 <= y1]

    return detect


def test_a_small_corner_facecam_is_found_through_the_tiles() -> None:
    detector = Tiles((60.0, 500.0, 70.0, 90.0), max_side=640)
    (face,) = fd.detect_frame(detector, 1920, 1080)
    assert face == pytest.approx((60 / 1920, 500 / 1080, 70 / 1920, 90 / 1080, 0.9), abs=1e-4)
    assert len(detector.seen) == 39 + 1  # the tiles, then one close-up look at the face


def test_no_face_in_any_region_is_no_face() -> None:
    assert fd.detect_frame(lambda *r: [], 1080, 1920) == []


def test_a_face_under_the_minimum_score_is_ignored() -> None:
    detector = Tiles((100.0, 100.0, 200.0, 200.0), max_side=5000, score=0.4)
    assert fd.detect_frame(detector, 1080, 1920) == []


def test_a_face_the_close_up_look_does_not_confirm_is_dropped() -> None:
    # Gameplay that passes for a face in a wide tile but not in a close-up around it.
    def wide_only(x0: int, y0: int, x1: int, y1: int) -> list[fd.Face]:
        return [(1500.0, 300.0, 250.0, 250.0, 0.63)] if x1 - x0 >= 960 else []

    assert fd.detect_frame(wide_only, 1920, 1080) == []


def test_a_face_keeps_the_score_of_its_close_up_look() -> None:
    def sharper_close(x0: int, y0: int, x1: int, y1: int) -> list[fd.Face]:
        return [(150.0, 520.0, 80.0, 80.0, 0.55 if x1 - x0 > 300 else 0.85)]

    ((*_, score),) = fd.detect_frame(sharper_close, 1920, 1080)
    assert score == 0.85


@pytest.mark.parametrize(("close_up_score", "kept"), [(0.61, False), (0.67, False), (0.72, True)])
def test_the_close_up_look_keeps_real_faces_and_drops_gameplay(
    close_up_score: float, kept: bool
) -> None:
    # Measured on the studio's clips: the airliner scored 0.54-0.61 in the close-up, real
    # faces 0.72-0.92.
    def detect(x0: int, y0: int, x1: int, y1: int) -> list[fd.Face]:
        return [(150.0, 520.0, 80.0, 80.0, 0.9 if x1 - x0 > 300 else close_up_score)]

    assert bool(fd.detect_frame(detect, 1920, 1080)) is kept
    assert 0.61 < fd.VERIFY_SCORE < 0.72


def test_a_box_touching_the_frame_edge_stays_inside_it_after_rounding() -> None:
    """The child sends 4 decimals; a box that ends at the frame's edge must still end
    inside it once rounded (the parent refuses one past the edge)."""
    for step in range(200):
        x = 1000.0 + step * 0.01
        edge = _seeing([(x, 900.0 + step * 0.01, 1920.0 - x + 40.0, 260.0, 0.9)])
        (face,) = fd.detect_frame(edge, 1920, 1080)
        assert all(round(v, 4) == v for v in face)
        assert face[0] + face[2] <= 1.0 and face[1] + face[3] <= 1.0
        assert fd._faces({"faces": [[list(face)]]}, 1) == [[face]]


def test_the_parent_takes_a_box_rounded_just_past_the_edge_as_ending_at_it() -> None:
    ((face,),) = fd._faces({"faces": [[[0.5211, 0.1, 0.4790, 0.2, 0.9]]]}, 1)
    assert face[0] + face[2] == pytest.approx(1.0) and face[0] + face[2] <= 1.0


def test_the_close_up_look_is_three_times_the_face_clamped_to_the_frame() -> None:
    assert fd.close_up((150.0, 520.0, 80.0, 80.0, 0.9), 1920, 1080) == (70, 440, 310, 680)
    assert fd.close_up((0.0, 0.0, 80.0, 80.0, 0.9), 1920, 1080) == (0, 0, 160, 160)


def test_the_faces_of_a_frame_come_largest_times_score_first() -> None:
    faces = [(10.0, 10.0, 50.0, 50.0, 0.9), (500.0, 500.0, 200.0, 200.0, 0.7)]
    found = fd.detect_frame(_seeing(faces), 1080, 1920)
    assert [f[2] for f in found] == pytest.approx([200 / 1080, 50 / 1080], abs=1e-4)


def test_a_face_box_is_clipped_to_the_frame() -> None:
    edge = _seeing([(-20.0, 1800.0, 200.0, 200.0, 0.9)])
    ((x, y, w, h, _),) = fd.detect_frame(edge, 1080, 1920)
    assert (x, y) == (0.0, pytest.approx(1800 / 1920, abs=1e-4))
    assert w == pytest.approx(180 / 1080, abs=1e-4)
    assert y + h == pytest.approx(1.0)


# --- display space --------------------------------------------------------------------------------


def test_frames_are_decoded_in_the_shorts_display_space() -> None:
    # A vertical clip fills 1080x1920; a landscape one fills the 16:9 window (decoded at
    # 1920x1080: same fractions). Cover-scale, then centre-crop, as the Short shows them.
    assert fd.display_size("vertical") == (1080, 1920)
    assert fd.display_size("landscape") == (1920, 1080)
    argv = fd.frame_argv("ffmpeg", Path("/m/clip.mp4"), 4.5, "vertical")
    assert argv[argv.index("-ss") + 1] == "4.500"
    assert argv[argv.index("-map") + 1] == "0:v:0"  # the stream the pre-cut keeps
    assert argv[argv.index("-vf") + 1] == (
        "scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:1920"
    )
    guard = list(FFMPEG_INPUT_GUARD)
    i = argv.index(guard[0])
    assert argv[i : i + len(guard)] == guard and i < argv.index("-i")
    assert argv[-5:] == ["-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"]
    assert "-xerror" in argv  # a decoder error fails the frame, not a garbled frame
    assert argv[argv.index("-threads") + 1] == "2"  # harden's two decoder threads


class Decode:
    """`subprocess.run` stand-in for the child's ffmpeg: answers `stdout` with `code`."""

    def __init__(self, stdout: bytes, code: int = 0) -> None:
        self.stdout, self.code = stdout, code
        self.argv: list[str] = []

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        self.argv = argv
        return subprocess.CompletedProcess(argv, self.code, self.stdout, b"decode error")


def test_a_decoded_frame_is_the_display_size_in_bgr() -> None:
    frame = fd._frame(Path("c.mp4"), 1.0, "landscape", run=Decode(bytes(1920 * 1080 * 3)))
    assert frame.shape == (1080, 1920, 3)


@pytest.mark.parametrize(
    "decode",
    [
        Decode(b"", code=1),  # ffmpeg failed (a decoder error under -xerror)
        Decode(bytes(1080 * 1920 * 3), code=183),
        Decode(bytes(100)),  # a short read: past the end, or a cut-off frame
        Decode(b""),
    ],
)
def test_a_frame_ffmpeg_cannot_decode_fails_the_child(decode: Decode) -> None:
    with pytest.raises(fd.FaceDetectionError, match="no frame at 4.500 s"):
        fd._frame(Path("c.mp4"), 4.5, "vertical", run=decode)


# --- the parent side ----------------------------------------------------------------------------


def _answer(faces: Any, code: int = 0) -> Any:
    calls: list[dict[str, Any]] = []

    def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, **kw})
        return subprocess.CompletedProcess(argv, code, json.dumps({"faces": faces}), "err")

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def test_the_child_runs_isolated_with_its_own_timeout() -> None:
    runner = _answer([[[0.1, 0.2, 0.3, 0.4, 0.9], [0.5, 0.5, 0.1, 0.1, 0.6]], []])
    faces = fd.find_faces(
        Path("/m/model.tflite"), Path("/m/clip.mp4"), "landscape", [1.0, 2.5],
        runner=runner, env={"PATH": "/bin"}, timeout_s=33.0,
    )  # fmt: skip
    assert faces == [[(0.1, 0.2, 0.3, 0.4, 0.9), (0.5, 0.5, 0.1, 0.1, 0.6)], []]
    (call,) = runner.calls
    assert call["argv"][:4] == [sys.executable, "-I", "-m", "clipper.commentary.face_detect"]
    assert call["argv"][4:] == ["/m/model.tflite", "/m/clip.mp4", "landscape", "[1.0, 2.5]"]
    assert call["timeout"] == 33.0
    assert call["env"]["MALLOC_ARENA_MAX"] == "2" and call["env"]["PATH"] == "/bin"


@pytest.mark.parametrize(
    "answer",
    [
        [[[0.1, 0.2, 0.3, 0.4, 0.9]]],  # faces for one of two times
        [[[0.1, 0.2, 0.3, 1.4, 0.9]], []],  # out of the frame
        [[[0.1, 0.2, 0.3, "x", 0.9]], []],
        [[[0.1, 0.2, 0.3, True, 0.9]], []],
        [[[0.1, 0.2, 0.3]], []],
        [[[0.1, 0.2, 0.3, 0.4, 0.9]] * (fd.MAX_FACES + 1), []],
        [None, []],
        "nope",
    ],
)
def test_an_answer_that_is_not_face_data_is_a_failure(answer: Any) -> None:
    with pytest.raises(fd.FaceDetectionError, match="not face data"):
        fd.find_faces(
            Path("m"), Path("c"), "vertical", [1.0, 2.0], runner=_answer(answer), env={},
            timeout_s=5.0,
        )  # fmt: skip


def test_a_child_that_fails_is_a_failure() -> None:
    with pytest.raises(fd.FaceDetectionError, match="exit 1"):
        fd.find_faces(
            Path("m"), Path("c"), "vertical", [1.0], runner=_answer([[]], code=1), env={},
            timeout_s=5.0,
        )  # fmt: skip


def test_a_child_that_hangs_is_a_failure() -> None:
    def hang(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    with pytest.raises(fd.FaceDetectionError, match="timed out"):
        fd.find_faces(Path("m"), Path("c"), "vertical", [1.0], runner=hang, env={}, timeout_s=5.0)


def test_an_answer_nested_too_deep_to_read_is_a_failure() -> None:
    def deep(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, "[" * 100_000, "")

    with pytest.raises(fd.FaceDetectionError):
        fd.find_faces(Path("m"), Path("c"), "vertical", [1.0], runner=deep, env={}, timeout_s=5.0)


def test_too_many_sample_times_are_refused() -> None:
    with pytest.raises(fd.FaceDetectionError, match="too many"):
        fd.find_faces(
            Path("m"), Path("c"), "vertical", [0.1] * (fd.MAX_TIMES + 1), runner=_answer([]),
            env={}, timeout_s=5.0,
        )  # fmt: skip


# --- the real detector ----------------------------------------------------------------------------


def _model() -> Path:
    """The face model the way the rendering stage finds it (`reframe.ensure_model`: under
    CLIPPER_MODELS_DIR, verified). The nightly slow job sets CLIPPER_MODELS_DIR and fetches
    it first. Missing, it is fetched only with CLIPPER_SLOW_TESTS=1 (network); else skip."""
    path = models_dir() / rf.MODEL_NAME
    if rf.read_model(path) is not None:
        return path
    if os.environ.get("CLIPPER_SLOW_TESTS") != "1":
        pytest.skip("face model not in CLIPPER_MODELS_DIR; set CLIPPER_SLOW_TESTS=1 to fetch it")
    fetched = rf.ensure_model()
    if fetched is None:
        pytest.skip("face model could not be fetched")
    return fetched


def _ffmpeg(*args: str) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg not installed")
    subprocess.run([ffmpeg, "-v", "error", "-y", *args], check=True, timeout=120)  # noqa: S603


@pytest.mark.slow
def test_the_real_detector_finds_a_full_frame_face_and_a_small_corner_facecam(
    tmp_path: Path,
) -> None:
    """A 1080x1920 portrait clip with the face large in its upper half, and a 1920x1080
    landscape clip with the face small in the bottom-left corner (a facecam over
    gameplay). Each runs through the hardened child; the corner face is only found
    through the tiles."""
    model = _model()
    portrait = tmp_path / "portrait.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=0x406080:s=1080x1920:r=30:d=2",
        "-loop", "1", "-i", str(FACE),
        "-filter_complex", "[1:v]scale=480:600[f];[0:v][f]overlay=x=300:y=400:shortest=1[v]",
        "-map", "[v]", "-t", "2", "-pix_fmt", "yuv420p", "-c:v", "libx264", str(portrait),
    )  # fmt: skip
    landscape = tmp_path / "landscape.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=0x305030:s=1920x1080:r=30:d=2",
        "-loop", "1", "-i", str(FACE),
        "-filter_complex",
        "[1:v]scale=128:160[f];[0:v]drawgrid=w=160:h=90:t=4:c=0x80a080[b];"
        "[b]drawbox=x=40:y=820:w=176:h=200:color=0x303030:t=fill[g];"
        "[g][f]overlay=x=80:y=860:shortest=1[v]",
        "-map", "[v]", "-t", "2", "-pix_fmt", "yuv420p", "-c:v", "libx264", str(landscape),
    )  # fmt: skip
    from clipper.render import child_env, run_process

    env = child_env(tmp_path)
    (big,) = fd.find_faces(
        model, portrait, "vertical", [1.0], runner=run_process, env=env, timeout_s=120.0
    )
    assert big
    x, y, w, h, _ = big[0]
    assert 300 / 1080 - 0.05 < x + w / 2 < 780 / 1080 + 0.05
    assert 400 / 1920 < y + h / 2 < 1000 / 1920
    assert h > 0.1  # a large face

    (small,) = fd.find_faces(
        model, landscape, "landscape", [1.0], runner=run_process, env=env, timeout_s=120.0
    )
    assert small
    x, y, w, h, _ = small[0]
    assert 80 / 1920 <= x + w / 2 <= 208 / 1920
    assert 860 / 1080 <= y + h / 2 <= 1020 / 1080
    assert h < 0.12  # small: only the tiles see it


@pytest.mark.slow
def test_the_real_detector_gives_no_zoom_on_a_faceless_test_pattern(tmp_path: Path) -> None:
    """ffmpeg's testsrc2 (1920x1080: moving shapes, colour bars, digits) has no face: the
    five sampled frames of a zoom give no face track, so no zoom."""
    from clipper.commentary import face_zoom as fz
    from clipper.render import child_env, run_process

    model = _model()
    pattern = tmp_path / "pattern.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=3",
        "-pix_fmt", "yuv420p", "-c:v", "libx264", str(pattern),
    )  # fmt: skip
    times = [0.3, 0.5, 0.7, 0.9, 1.1, 2.0, 2.5]
    faces = fd.find_faces(
        model, pattern, "landscape", times, runner=run_process, env=child_env(tmp_path),
        timeout_s=120.0,
    )  # fmt: skip
    assert fz.face_track(faces[:5]) is None
    assert sum(len(f) for f in faces) <= 1, faces

    # The real child decodes the latest time it is ever asked for (END_MARGIN_S before
    # the clip's end), and fails (it does not answer "no face") past the end or on a file
    # that is not video.
    last = fd.find_faces(
        model, pattern, "landscape", [3.0 - fz.END_MARGIN_S], runner=run_process,
        env=child_env(tmp_path), timeout_s=120.0,
    )  # fmt: skip
    assert len(last) == 1
    garbage = tmp_path / "garbage.mp4"
    garbage.write_bytes(b"not a video" * 100)
    for source, at_s in ((pattern, 5.0), (garbage, 0.5)):
        with pytest.raises(fd.FaceDetectionError, match="exit"):
            fd.find_faces(
                model, source, "landscape", [at_s], runner=run_process,
                env=child_env(tmp_path), timeout_s=120.0,
            )  # fmt: skip
