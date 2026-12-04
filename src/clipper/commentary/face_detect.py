"""The face detector of commentary face zooms (CLP-148b part 2), ported from the studio v5
sample's `face_zoom_v5.py`.

`find_faces` runs one hardened child per excerpt (`python -I -m clipper.commentary.face_detect`,
the address-space and thread limits of `clipper.pipeline.boundaries.harden`) and reads back
the faces at each asked time of the source clip, best first (largest area x score), at most
MAX_FACES. Which face a zoom follows is `clipper.commentary.face_zoom.face_track`'s choice.

The child decodes each frame with ffmpeg only (clip files are untrusted; the same input
guard as the render), through the cover-scale + centre-crop chain the Short shows that clip
with (`display_size`), so a box comes out in display fractions: of the full 1080x1920 frame
for a vertical clip, of the 16:9 window for a landscape one. The detector is the repo's
pinned MediaPipe BlazeFace short-range model (`clipper.pipeline.reframe`, SHA-256 checked
again in the child). It sees 128x128 px, so a small facecam is found by also scanning
overlapping tiles (`regions`: the whole frame, then TILE_GRIDS tiles), each resized so its
long side is TILE_PX. The studio scanned 2x2 and 3x3 tiles and narrowed the search to the
facecam by hand (`focus_search`); with no hand here, a 5x5 level is added: a corner
facecam's face (about 66 px wide in a 1920 px frame) is found in a tile of 640 px or less,
not in a 3x3 tile (960 px), measured on the studio's b1203 speed clip. Faces seen in
several regions are merged (IoU over MERGE_IOU keeps the higher score).

Small tiles also make gameplay pass for a face (an airliner's windows at 0.63 on that clip),
which the hand-picked region kept out in the studio. So each face found gets a close-up
look (`close_up`: a square CLOSE_UP times its size around it, the way the studio's search
region upscaled the facecam): it is kept only if the detector finds it there again at
VERIFY_SCORE or more, with that score. On the studio's clips real faces scored 0.72-0.92 in
the close-up and the airliner 0.54-0.61.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

Orientation = Literal["vertical", "landscape"]
Face = tuple[float, float, float, float, float]
"""(x, y, w, h, score): in image px inside the scan, in display fractions once returned."""

MIN_SCORE = 0.5
TILE_PX = 640
"""Each region is resized so its long side is this many px before detection."""
TILE_GRIDS = (2, 3, 5)
"""n x n tile levels after the whole frame (2 / (n + 1) of the frame, half a tile apart)."""
CLOSE_UP = 3.0
VERIFY_SCORE = 0.68
"""A face is kept when the close-up look finds it again at this score or more: between
the airliner's 0.54-0.61 and real faces' 0.72-0.92 on the studio's clips."""
EDGE_SLACK = 1e-3
"""The parent reads a box ending this little past the frame's edge (4-decimal rounding)
as ending at it."""
MERGE_IOU = 0.3
"""Faces overlapping more than this are one face."""
MAX_FACES = 6
"""Faces kept per frame (the best)."""
MAX_TIMES = 200
"""Most frames one child looks at (a Short has at most a few dozen per excerpt)."""
DETECT_TIMEOUT_S = 120.0
"""One detection child (one excerpt: every sampled frame of its zooms and its callouts);
counted per clip in the rendering stage's worst case."""
FRAME_TIMEOUT_S = 20.0
"""One frame's decode, inside the child."""
CHILD_ENV = {"MALLOC_ARENA_MAX": "2"}


class FaceDetectionError(RuntimeError):
    """The child failed, timed out or answered something that is not face data."""


# --- the tile scan (pure) ---------------------------------------------------------------------


def regions(width: int, height: int) -> list[tuple[int, int, int, int]]:
    """(x0, y0, x1, y1) of the whole frame, then each TILE_GRIDS level of overlapping tiles
    (each tile 2 / (n + 1) of the frame, half a tile apart)."""
    out = [(0, 0, width, height)]
    for n in TILE_GRIDS:
        tw, th = width * 2 / (n + 1), height * 2 / (n + 1)
        for i in range(n):
            for j in range(n):
                x0, y0 = i * tw / 2, j * th / 2
                out.append((int(x0), int(y0), int(x0 + tw), int(y0 + th)))
    return out


def iou(a: Face, b: Face) -> float:
    iw = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    ih = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = iw * ih
    return inter / max(1e-9, a[2] * a[3] + b[2] * b[3] - inter)


def merge(found: Sequence[Face], face: Face) -> list[Face]:
    """`found` with `face` added, or, when it is a face already found (IoU over
    MERGE_IOU), with the higher-scoring of the two kept."""
    if any(iou(face, g) > MERGE_IOU for g in found):
        return [g if iou(face, g) <= MERGE_IOU or g[4] >= face[4] else face for g in found]
    return [*found, face]


def best(found: Sequence[Face]) -> Face | None:
    """The largest face weighted by its score."""
    return max(found, key=lambda f: f[2] * f[3] * f[4], default=None)


def close_up(face: Face, width: int, height: int) -> tuple[int, int, int, int]:
    """The close-up region around `face` (image px): a square CLOSE_UP times its long side,
    centred on it, clamped to the frame."""
    x, y, w, h, _ = face
    half = CLOSE_UP * max(w, h) / 2
    cx, cy = x + w / 2, y + h / 2
    return (
        int(max(0.0, cx - half)),
        int(max(0.0, cy - half)),
        int(min(width, cx + half)),
        int(min(height, cy + half)),
    )


def _confirmed(
    detect_region: Callable[[int, int, int, int], Sequence[Face]],
    face: Face,
    width: int,
    height: int,
) -> Face | None:
    """`face` with the score of its close-up look, or None when that does not confirm it."""
    again = [f for f in detect_region(*close_up(face, width, height)) if iou(f, face) > MERGE_IOU]
    score = max((f[4] for f in again), default=0.0)
    return (*face[:4], score) if score >= VERIFY_SCORE else None


def detect_frame(
    detect_region: Callable[[int, int, int, int], Sequence[Face]], width: int, height: int
) -> list[Face]:
    """The faces in one frame of `width` x `height` px that the close-up look confirms,
    best first (`best`), at most MAX_FACES, as fractions of the frame (clipped to it, 4
    decimals: the corners are rounded, so a box never ends past the edge) with their
    close-up scores. `detect_region(x0, y0, x1, y1)` returns the faces in that region, in
    frame px."""
    found: list[Face] = []
    for r in regions(width, height):
        for f in detect_region(*r):
            cx, cy = f[0] + f[2] / 2, f[1] + f[3] / 2
            if f[4] >= MIN_SCORE and 0 <= cx <= width and 0 <= cy <= height:
                found = merge(found, f)
    kept = [c for f in found if (c := _confirmed(detect_region, f, width, height)) is not None]
    out = []
    for x, y, w, h, score in sorted(kept, key=lambda f: -f[2] * f[3] * f[4])[:MAX_FACES]:
        x0, y0 = round(max(0.0, x / width), 4), round(max(0.0, y / height), 4)
        x1, y1 = round(min(1.0, (x + w) / width), 4), round(min(1.0, (y + h) / height), 4)
        out.append((x0, y0, round(x1 - x0, 4), round(y1 - y0, 4), round(score, 4)))
    return out


# --- display space ------------------------------------------------------------------------------


def display_size(orientation: Orientation) -> tuple[int, int]:
    """The size a frame is decoded at: the Short's full frame for a vertical clip; for a
    landscape clip 1920x1080, which has the window's 16:9 shape (same fractions)."""
    return (1080, 1920) if orientation == "vertical" else (1920, 1080)


def frame_argv(ffmpeg: str, source: Path, at_s: float, orientation: Orientation) -> list[str]:
    """One frame at `at_s` of the first video stream (the one the pre-cut keeps),
    cover-scaled and centre-cropped to `display_size`, as raw BGR on stdout."""
    from clipper.render import FFMPEG_INPUT_GUARD

    w, h = display_size(orientation)
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-xerror",
        "-threads", "2", "-ss", f"{at_s:.3f}", *FFMPEG_INPUT_GUARD, "-i", str(source),
        "-map", "0:v:0", "-frames:v", "1", "-an",
        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h}",
        "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1",
    ]  # fmt: skip


# --- the parent side ----------------------------------------------------------------------------


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("not face data")
    if not (math.isfinite(value) and 0 <= value <= 1):
        raise ValueError("not face data")
    return float(value)


def _face(value: Any) -> Face:
    if not isinstance(value, list) or len(value) != 5:
        raise ValueError("not face data")
    x, y, w, h, score = (_number(v) for v in value)
    if x + w > 1 + EDGE_SLACK or y + h > 1 + EDGE_SLACK:
        raise ValueError("not face data")
    return x, y, w if x + w <= 1 else 1.0 - x, h if y + h <= 1 else 1.0 - y, score


def _faces(data: Any, count: int) -> list[list[Face]]:
    frames = data["faces"] if isinstance(data, dict) else None
    if not isinstance(frames, list) or len(frames) != count:
        raise ValueError("not face data")
    if not all(isinstance(f, list) and len(f) <= MAX_FACES for f in frames):
        raise ValueError("not face data")
    return [[_face(v) for v in faces] for faces in frames]


def find_faces(
    model: Path,
    source: Path,
    orientation: Orientation,
    times: Sequence[float],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    env: Mapping[str, str],
    timeout_s: float,
) -> list[list[Face]]:
    """The faces at each of `times` (seconds of `source`), in display fractions, best
    first. One hardened child; FaceDetectionError on any failure."""
    if len(times) > MAX_TIMES:
        raise FaceDetectionError(f"too many frames to scan ({len(times)})")
    argv = [
        sys.executable, "-I", "-m", __name__, str(model), str(source), orientation,
        json.dumps([float(t) for t in times]),
    ]  # fmt: skip
    try:
        out = runner(argv, env={**env, **CHILD_ENV}, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise FaceDetectionError(f"face detection timed out after {timeout_s:g}s") from None
    except OSError as exc:
        raise FaceDetectionError(f"face detection could not start: {exc}") from None
    if out.returncode != 0:
        tail = (out.stderr or "").strip().splitlines()[-1:] or [""]
        raise FaceDetectionError(f"face detection failed (exit {out.returncode}): {tail[0]}")
    try:
        return _faces(json.loads(out.stdout), len(times))
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise FaceDetectionError(f"face detection: {exc}") from None


# --- the child side -----------------------------------------------------------------------------


def _frame(
    source: Path,
    at_s: float,
    orientation: Orientation,
    *,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> Any:
    """The decoded frame (H x W x 3 BGR). FaceDetectionError when ffmpeg fails (a decoder
    error, under -xerror) or gives less than a whole frame (past the end: the asked times
    are inside the excerpt, so that is a broken clip too); the child then fails."""
    import numpy as np

    w, h = display_size(orientation)
    proc = run(  # a fixed argv, no shell
        frame_argv("ffmpeg", source, at_s, orientation),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=FRAME_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0 or len(proc.stdout) != w * h * 3:
        raise FaceDetectionError(f"no frame at {at_s:.3f} s (ffmpeg exit {proc.returncode})")
    return np.frombuffer(proc.stdout, dtype=np.uint8).reshape(h, w, 3)


def scan(
    model: Path, source: Path, orientation: Orientation, times: Sequence[float]
) -> dict[str, Any]:  # pragma: no cover - runs in the child (the slow test covers it)
    """Run the detector in this process (the child side of `find_faces`)."""
    import cv2
    import mediapipe as mp
    from mediapipe.tasks.python import BaseOptions, vision

    from clipper.pipeline.reframe import read_model

    model_data = read_model(model)  # checked again here: the file may change after the parent
    if model_data is None:
        raise ValueError("face model checksum mismatch")
    options = vision.FaceDetectorOptions(
        base_options=BaseOptions(model_asset_buffer=model_data, delegate=BaseOptions.Delegate.CPU),
        min_detection_confidence=MIN_SCORE,
    )
    frames: list[list[list[float]]] = []
    with vision.FaceDetector.create_from_options(options) as detector:
        for t in times:
            img = _frame(source, t, orientation)

            def region(x0: int, y0: int, x1: int, y1: int, img: Any = img) -> list[Face]:
                crop = img[y0:y1, x0:x1]
                h, w = crop.shape[:2]
                if w < 8 or h < 8:
                    return []
                k = TILE_PX / max(w, h)
                size = (max(1, round(w * k)), max(1, round(h * k)))
                crop = cv2.resize(
                    crop, size, interpolation=cv2.INTER_CUBIC if k > 1 else cv2.INTER_AREA
                )
                image = mp.Image(
                    image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
                )
                faces = []
                for d in detector.detect(image).detections:
                    b = d.bounding_box
                    score = d.categories[0].score if d.categories else 0.0
                    faces.append(
                        (x0 + b.origin_x / k, y0 + b.origin_y / k, b.width / k, b.height / k, score)
                    )
                return faces

            frames.append([list(f) for f in detect_frame(region, img.shape[1], img.shape[0])])
    return {"faces": frames}


if __name__ == "__main__":  # pragma: no cover - child process of find_faces
    from clipper.pipeline.boundaries import harden

    harden()
    model_arg, source_arg, orientation_arg, times_arg = sys.argv[1:5]
    if orientation_arg not in ("vertical", "landscape"):
        raise SystemExit("bad orientation")
    found_times = [float(t) for t in json.loads(times_arg)]
    print(json.dumps(scan(Path(model_arg), Path(source_arg), orientation_arg, found_times)))  # type: ignore[arg-type]
