"""Local TTS with Kokoro-82M (CLP-147): the child process, word timings and the model store.

The worker never loads Kokoro itself. Each synthesis runs in a child, like local Whisper
(`local_asr`): isolated Python, the clean env of `render.child_env` (no secrets), its own
process group killed on timeout (`render.run_process`), and the model's memory returned
when it exits.

    python -I -m clipper.pipeline.tts synth
        <model.onnx> <voices.bin> <voice> <speed> <lines.json> <out_dir>
      lines.json: [{"index", "text"}]
      stdout: {"engine_version", "sample_rate", "load_s",
               "lines": [{"index", "audio", "samples", "synth_s", "timings": [[phoneme,
               start, end]], "tokens": [[token, phonemes]]} | {"index", "error"}]}
      Each line's audio is `<out_dir>/<audio>`, float32 mono at 24 kHz (`numpy.save`).
      A line Kokoro cannot speak (no phonemes) is reported with its error; the run goes on.
    python -I -m clipper.pipeline.tts fetch <kokoro_dir>
        downloads each pinned file that is missing or wrong, verified by size and SHA256.

`TMPDIR` points at a dir on the media volume: espeak-ng is copied into a temp dir and
loaded from there (`espeakng_loader`), which fails on the container's noexec `/tmp`
(spike log `kokoro-voice-baseline-tmp-noexec-FAIL.log`). It is set in the child's env,
never in the worker: `tempfile` caches its dir on first use.

Word timings come from Kokoro itself: `create_timed()` gives one `Timing(phoneme, start,
end)` per phoneme with the `model-files-v1.1` exports (they have a `duration` output).
`align_words` groups the line's phonemes at spaces and matches the groups to the script's
tokens by their own phonemes (`tokenizer.phonemize` per token), stress marks left out.
espeak-ng phonemizes some pairs as one word ("in the" is `ɪnðə`); such a group is split
between its tokens by each token's share of the phoneme characters, using the phonemes'
own times. A line that still does not align is split by characters inside the spoken part
of Kokoro's audio (`proportional_words`, matched within 0.015 s on all 11 spike lines).

The model files are pinned to the upstream `model-files-v1.1` release of kokoro-onnx (the
studio's local `kokoro-v1.1.onnx` is that release's `kokoro-v1.0.onnx`, renamed: same
size and SHA256). `ensure_model` keeps them in `<models dir>/kokoro/` under a store lock,
fetches them on first use and checks them before each use (a full hash, skipped while
the file's size and mtime still match the marker written at the last full hash).
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

logger = logging.getLogger(__name__)

SAMPLE_RATE = 24000
"""Kokoro's native rate; the narration track keeps it."""
ENGINE = "kokoro-onnx"
KOKORO_DIR = "kokoro"
"""The model files' dir inside the models dir (CLIPPER_MODELS_DIR, else data/models)."""
MARKER = ".clipper-verified.json"
"""Size, mtime and SHA256 of each file at its last full hash."""
TTS_COMMAND = (sys.executable, "-I", "-m", "clipper.pipeline.tts")
"""The TTS child: isolated Python (no PYTHON* env, no cwd on sys.path)."""
SENTENCE_PAUSE_S = 0.05
CLAUSE_PAUSE_S = 0.03
"""Pauses after a full stop or a comma inside one line (the studio v5 and spike values)."""
MIN_SPEED, MAX_ENGINE_SPEED = 0.5, 2.0
"""What Kokoro accepts."""
SYNTH_BASE_TIMEOUT_S = 120.0
SYNTH_LINE_TIMEOUT_S = 30.0
"""A synth child may take this, plus this per line (CPU RTF about 0.7; a line is <4 s)."""
MODEL_FETCH_TIMEOUT_S = 30 * 60.0
FETCH_READ_TIMEOUT_S = 60.0
MAX_REDIRECTS = 5
CHUNK_BYTES = 1 << 20

EXIT_RETRY = 1
"""An uncaught exception (Python's exit code): retryable."""
EXIT_USAGE = 2
"""Bad arguments: a bug in the parent (permanent)."""
EXIT_VOICE = 3
"""The voice is not in the voices file: a config error (permanent)."""
EXIT_LOAD = 4
"""The model files are missing or could not be loaded: retryable. The parent drops the
store's marker first, so the next `ensure_model` hashes the files in full (and fetches
them again when they are damaged) instead of trusting their size and mtime."""
EXIT_FETCH = 5
"""`fetch` failed: network, HTTP status, size or SHA256 (retryable)."""
EXIT_ENGINE = 6
"""kokoro-onnx is not installed (permanent)."""

_VOICE = re.compile(r"^[a-z]{2}_[a-z]+$")
STRESS = frozenset("ˈˌ")
"""espeak-ng stress marks: they move between a word said alone and in a line."""

Timing = tuple[str, float, float]
"""(phoneme, start_s, end_s), as Kokoro's `Timing`."""
Span = tuple[float, float]
TimingSource = Literal["kokoro", "proportional"]


@dataclass(frozen=True)
class ModelFile:
    name: str
    url: str
    sha256: str
    size: int


_RELEASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/"
MODEL = ModelFile(
    "kokoro-v1.0.onnx",
    _RELEASE + "kokoro-v1.0.onnx",
    "beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a",
    325505369,
)
VOICES = ModelFile(
    "voices-v1.0.bin",
    _RELEASE + "voices-v1.0.bin",
    "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
    28214398,
)
FILES: tuple[ModelFile, ...] = (MODEL, VOICES)


# --------------------------------------------------------------------------- word timings


def is_phone(phoneme: str) -> bool:
    """A spoken phoneme: a letter (IPA letters and modifier letters such as `ː` included),
    not a space, a stress mark or punctuation."""
    return any(c not in STRESS and unicodedata.category(c)[0] in "LM" for c in phoneme)


def _phones(text: str) -> str:
    return "".join(c for c in text if is_phone(c))


def speech_bounds(timings: Sequence[Timing]) -> Span | None:
    """From the first spoken phoneme's start to the last one's end; None without one.
    Kokoro reports a final mark (`.`) at the very end of the audio, with no length."""
    phones = [t for t in timings if is_phone(t[0])]
    if not phones:
        return None
    return float(phones[0][1]), float(phones[-1][2])


def _groups(timings: Sequence[Timing]) -> list[list[Timing]]:
    """The line's spoken phonemes, grouped at spaces (espeak-ng's words)."""
    groups: list[list[Timing]] = []
    current: list[Timing] = []
    for t in timings:
        if not t[0].strip():
            if current:
                groups.append(current)
            current = []
        elif is_phone(t[0]):
            current.append((t[0], float(t[1]), float(t[2])))
    if current:
        groups.append(current)
    return groups


MERGE_PENALTY = 1.0
"""Cost (in unmatched phoneme characters) of matching several tokens to one group, or one
token to several: a one-to-one match wins when it fits as well."""
MAX_SPAN = 3
MAX_MISMATCH = 0.5
"""Above this share of unmatched phoneme characters the alignment is not trusted
(proportional fallback)."""


def _cost(a: str, b: str) -> float:
    """Phoneme characters of `a` and `b` left unmatched."""
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return float(len(a) + len(b) - 2 * sum(m.size for m in matcher.get_matching_blocks()))


def align_words(
    tokens: Sequence[str], token_phonemes: Sequence[str], timings: Sequence[Timing]
) -> list[Span] | None:
    """Each token's (start, end) in the line's audio from Kokoro's phoneme timings, or None
    when the phonemes do not match the tokens well enough. `token_phonemes[i]` is token
    i said alone (it may hold several espeak words, e.g. `kˈeɪs ˈoʊ` for CaseOh). A token
    with no phonemes (`—`) takes no time, at the previous token's end."""
    groups = _groups(timings)
    units = [
        (i, word)
        for i, phonemes in enumerate(token_phonemes)
        for word in (_phones(w) for w in phonemes.split())
        if word
    ]
    if not groups or not units:
        return None
    steps = _best_alignment([u for _, u in units], ["".join(p[0] for p in g) for g in groups])
    if steps is None:
        return None
    owned: dict[int, list[Timing]] = {}
    for (u0, u1), (g0, g1) in steps:
        phones = [p for g in groups[g0:g1] for p in g]
        if u1 - u0 == 1:
            owned.setdefault(units[u0][0], []).extend(phones)
            continue
        # several tokens spoken as one espeak word: split by phoneme-character share
        sizes = [len(units[u][1]) for u in range(u0, u1)]
        total, done = sum(sizes), 0
        for u, size in zip(range(u0, u1), sizes, strict=True):
            start = round(len(phones) * done / total)
            done += size
            owned.setdefault(units[u][0], []).extend(
                phones[start : round(len(phones) * done / total)]
            )
    spans: list[Span] = []
    for i in range(len(tokens)):
        mine = owned.get(i)
        if mine:
            spans.append((min(p[1] for p in mine), max(p[2] for p in mine)))
        else:
            at = spans[-1][1] if spans else min(p[1] for g in groups for p in g)
            spans.append((at, at))
    if any(b[0] < a[0] for a, b in zip(spans, spans[1:], strict=False)):
        return None
    return spans


def _best_alignment(
    units: Sequence[str], groups: Sequence[str]
) -> list[tuple[tuple[int, int], tuple[int, int]]] | None:
    """The cheapest monotonic cover of every unit and group by one-to-one, many-to-one and
    one-to-many steps (at most MAX_SPAN), or None when too much is left unmatched."""
    n, m = len(units), len(groups)
    inf = float("inf")
    best = [[inf] * (m + 1) for _ in range(n + 1)]
    back: dict[tuple[int, int], tuple[int, int]] = {}
    best[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            if best[i][j] == inf:
                continue
            moves = [(1, 1)]
            moves += [(k, 1) for k in range(2, MAX_SPAN + 1)]
            moves += [(1, k) for k in range(2, MAX_SPAN + 1)]
            for du, dg in moves:
                if i + du > n or j + dg > m:
                    continue
                cost = _cost("".join(units[i : i + du]), "".join(groups[j : j + dg]))
                if (du, dg) != (1, 1):
                    cost += MERGE_PENALTY
                total = best[i][j] + cost
                if total < best[i + du][j + dg] - 1e-12:
                    best[i + du][j + dg] = total
                    back[(i + du, j + dg)] = (i, j)
    chars = sum(map(len, units)) + sum(map(len, groups))
    if best[n][m] == inf or best[n][m] > MAX_MISMATCH * chars:
        return None
    steps = []
    at = (n, m)
    while at != (0, 0):
        prev = back[at]
        steps.append(((prev[0], at[0]), (prev[1], at[1])))
        at = prev
    return steps[::-1]


def _weight(token: str) -> int:
    return sum(c.isalnum() for c in token)


def proportional_words(tokens: Sequence[str], onset: float, offset: float) -> list[Span]:
    """The spoken part split between the tokens by their letters and digits."""
    weights = [_weight(t) for t in tokens]
    total = sum(weights) or len(tokens)
    if not sum(weights):
        weights = [1] * len(tokens)
    spans, done = [], 0
    for w in weights:
        start = onset + (offset - onset) * done / total
        done += w
        spans.append((start, onset + (offset - onset) * done / total))
    return spans


def audible_bounds(audio: Any) -> Span:
    """Where the audio is above 1 % of its peak (no timings to go by)."""
    import numpy as np

    level = np.abs(np.asarray(audio, dtype=np.float32))
    if not len(level) or float(level.max()) <= 0.0:
        return 0.0, len(level) / SAMPLE_RATE
    loud = np.flatnonzero(level > 0.01 * float(level.max()))
    return float(loud[0]) / SAMPLE_RATE, float(loud[-1] + 1) / SAMPLE_RATE


def word_spans(
    tokens: Sequence[str],
    token_phonemes: Sequence[str],
    timings: Sequence[Timing],
    audio: Any,
) -> tuple[list[Span], TimingSource]:
    """The tokens' spans in the line's own audio, and where they came from."""
    aligned = align_words(tokens, token_phonemes, timings)
    if aligned is not None:
        return aligned, "kokoro"
    onset, offset = speech_bounds(timings) or audible_bounds(audio)
    return proportional_words(tokens, onset, offset), "proportional"


# --------------------------------------------------------------------------- the parent side


@dataclass(frozen=True)
class ModelPaths:
    model: Path
    voices: Path


@dataclass(frozen=True)
class LineRequest:
    index: int
    text: str


@dataclass(frozen=True)
class LineAudio:
    """One synthesised line: float32 mono audio at SAMPLE_RATE with Kokoro's phoneme
    timings and each token's phonemes; or the error Kokoro gave for it."""

    index: int
    speed: float
    audio: Any
    timings: tuple[Timing, ...] = ()
    tokens: tuple[tuple[str, str], ...] = ()
    synth_s: float = 0.0
    error: str | None = None


Runner = Callable[..., subprocess.CompletedProcess[str]]
"""`render.run_process`'s signature: (argv, *, cwd, env, timeout)."""


def _default_runner() -> Runner:
    from clipper import render

    return render.run_process


def _child_env(tmp_dir: Path) -> dict[str, str]:
    from clipper import render

    return render.child_env(tmp_dir)


def _media_error(text: str) -> Exception:
    from clipper.pipeline.common import MediaError

    return MediaError(text)


def _permanent(text: str) -> Exception:
    from clipper.jobs.stages import PermanentError

    return PermanentError(text)


def _tail(text: str | None) -> str:
    from clipper.pipeline.common import stderr_tail

    return stderr_tail(text or "")


@dataclass
class KokoroSynth:
    """Synthesise lines in a Kokoro child. `tmp_root` (on the media volume) holds one dir
    per call, the child's TMPDIR and output, removed when the call returns."""

    paths: ModelPaths
    tmp_root: Path
    runner: Runner | None = None
    engine_version: str = ""

    def __call__(self, lines: Sequence[LineRequest], voice: str, speed: float) -> list[LineAudio]:
        import numpy as np

        if not lines:
            return []
        self.tmp_root.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="synth-", dir=self.tmp_root)).resolve()
        try:
            spec, out_dir = work / "lines.json", work / "out"
            out_dir.mkdir()
            spec.write_text(
                json.dumps([{"index": x.index, "text": x.text} for x in lines]), encoding="utf-8"
            )
            argv = [
                *TTS_COMMAND, "synth",
                str(self.paths.model.resolve()), str(self.paths.voices.resolve()),
                voice, f"{speed:g}", str(spec), str(out_dir),
            ]  # fmt: skip
            timeout = SYNTH_BASE_TIMEOUT_S + SYNTH_LINE_TIMEOUT_S * len(lines)
            result = self._run(argv, work, timeout, voice)
            try:
                return self._parse(result.stdout, lines, speed, out_dir, np)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                raise _media_error(f"tts child returned unexpected output: {exc}") from None
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _run(
        self, argv: list[str], work: Path, timeout: float, voice: str
    ) -> subprocess.CompletedProcess[str]:
        runner = self.runner or _default_runner()
        try:
            result = runner(argv, cwd=work, env=_child_env(work), timeout=timeout)
        except subprocess.TimeoutExpired:
            raise _media_error(f"tts timed out after {timeout:.0f}s") from None
        except OSError as exc:
            raise _media_error(f"tts could not start: {exc}") from None
        code = result.returncode
        if code == EXIT_LOAD:
            _drop_marker(self.paths.model.parent)
        if code == EXIT_VOICE:
            raise _permanent(f"voice {voice!r} is not in the Kokoro voices file")
        if code in (EXIT_USAGE, EXIT_ENGINE):
            raise _permanent(f"tts cannot run (exit {code}): {_tail(result.stderr)}")
        if code != 0:
            raise _media_error(f"tts failed (exit {code}): {_tail(result.stderr)}")
        return result

    def _parse(
        self, stdout: str, lines: Sequence[LineRequest], speed: float, out_dir: Path, np: Any
    ) -> list[LineAudio]:
        body = json.loads(stdout)
        if body.get("sample_rate") != SAMPLE_RATE:
            raise ValueError(f"sample rate {body.get('sample_rate')}")
        self.engine_version = str(body.get("engine_version") or "")
        by_index = {int(x["index"]): x for x in body["lines"]}
        out: list[LineAudio] = []
        for request in lines:
            item = by_index[request.index]
            if item.get("error"):
                out.append(LineAudio(request.index, speed, None, error=str(item["error"])))
                continue
            name = str(item["audio"])
            if Path(name).name != name or not name:
                raise ValueError(f"audio file {name!r}")
            audio = np.load(out_dir / name, allow_pickle=False).astype(np.float32, copy=False)
            if audio.ndim != 1 or len(audio) != int(item["samples"]):
                raise ValueError("audio length")
            timings = tuple((str(p), float(s), float(e)) for p, s, e in item["timings"])
            tokens = tuple((str(t), str(p)) for t, p in item["tokens"])
            out.append(
                LineAudio(request.index, speed, audio, timings, tokens, float(item["synth_s"]))
            )
        return out


# --------------------------------------------------------------------------- the model store


def models_dir() -> Path:
    from clipper.pipeline.transcribe import models_dir as root

    return root() / KOKORO_DIR


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _read_marker(directory: Path) -> dict[str, Any]:
    try:
        data = json.loads((directory / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _drop_marker(directory: Path) -> None:
    """Make the next `ensure_model` hash the files in full: the model failed to load, and
    a damaged file can keep its size and mtime."""
    try:
        (directory / MARKER).unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("kokoro model: load failed; marker kept: %s", exc)
        return
    logger.warning("kokoro model: load failed; files to be verified again")


def model_problems(directory: Path, *, use_marker: bool = True) -> dict[str, str]:
    """Each pinned file that is not there or not the pinned bytes, with why. A file whose
    size and mtime match the marker's entry for the pinned hash is not hashed again."""
    marker = _read_marker(directory) if use_marker else {}
    problems: dict[str, str] = {}
    for pin in FILES:
        path = directory / pin.name
        try:
            info = os.lstat(path)
        except OSError:
            problems[pin.name] = "missing"
            continue
        if not stat.S_ISREG(info.st_mode):
            problems[pin.name] = "not a regular file"
            continue
        seen = marker.get(pin.name)
        if seen == {"sha256": pin.sha256, "size": info.st_size, "mtime_ns": info.st_mtime_ns}:
            continue
        try:
            ok = info.st_size == pin.size and _sha256(path) == pin.sha256
        except OSError:
            ok = False
        if not ok:
            problems[pin.name] = "size or SHA256 mismatch"
    return problems


def _marker_entries(directory: Path) -> dict[str, dict[str, Any]]:
    entries = {}
    for pin in FILES:
        info = os.lstat(directory / pin.name)
        entries[pin.name] = {
            "sha256": pin.sha256,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
        }
    return entries


def _write_marker(directory: Path) -> None:
    entries = _marker_entries(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f"{MARKER}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh)
        os.replace(tmp, directory / MARKER)
    finally:
        Path(tmp).unlink(missing_ok=True)


def ensure_model(
    root: Path | None = None,
    *,
    runner: Runner | None = None,
    timeout_s: float = MODEL_FETCH_TIMEOUT_S,
) -> ModelPaths:
    """The verified model files in `<root>/kokoro/` (root: the models dir), fetched by the
    `fetch` child when missing or wrong, all under the store lock. Files that fail the
    check after a fetch are deleted and a retryable `MediaError` is raised."""
    from clipper.pipeline.transcribe import _store_lock
    from clipper.pipeline.transcribe import models_dir as models_root

    directory = ((root if root is not None else models_root()) / KOKORO_DIR).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    what = "fetching the Kokoro model"
    with _store_lock(directory, timeout_s, what):
        # Partial downloads of a fetch child killed on its timeout (up to the model's
        # 325 MB each): no other fetch runs while the lock is held.
        for partial in directory.glob(".*.tmp"):
            with contextlib.suppress(OSError):
                partial.unlink()
        problems = model_problems(directory)
        if problems:
            logger.info("kokoro model: fetching (%s)", _describe(problems))
            run = runner or _default_runner()
            argv = [*TTS_COMMAND, "fetch", str(directory)]
            try:
                result = run(argv, cwd=directory, env=_child_env(directory), timeout=timeout_s)
            except subprocess.TimeoutExpired:
                raise _media_error(f"{what} timed out after {timeout_s:.0f}s") from None
            except OSError as exc:
                raise _media_error(f"{what}: could not start: {exc}") from None
            if result.returncode != 0:
                raise _media_error(
                    f"{what} failed (exit {result.returncode}): {_tail(result.stderr)}"
                )
            problems = model_problems(directory, use_marker=False)
            if problems:
                for name in problems:
                    with contextlib.suppress(OSError):
                        (directory / name).unlink()
                raise _media_error(f"{what}: verification failed: {_describe(problems)}")
            _write_marker(directory)
        elif _read_marker(directory) != _marker_entries(directory):
            # Verified now, by hash where the marker was missing or stale: record it, so
            # the next check does not hash 350 MB again.
            _write_marker(directory)
    return ModelPaths(directory / MODEL.name, directory / VOICES.name)


def _describe(problems: dict[str, str]) -> str:
    return "; ".join(f"{name} {why}" for name, why in problems.items())


# --------------------------------------------------------------------------- the child


class _FetchError(Exception):
    """Safe to print: never a (signed) URL."""


def _download(pin: ModelFile, directory: Path, http: Any) -> None:
    url = pin.url
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{pin.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            for _ in range(MAX_REDIRECTS + 1):
                if not url.startswith("https://"):
                    raise _FetchError("refused a redirect that is not https")
                with http.stream("GET", url) as response:
                    if response.is_redirect:
                        url = str(response.next_request.url) if response.next_request else ""
                        continue
                    if response.status_code != 200:
                        raise _FetchError(f"HTTP {response.status_code}")
                    digest, size = hashlib.sha256(), 0
                    for chunk in response.iter_bytes(CHUNK_BYTES):
                        size += len(chunk)
                        if size > pin.size:
                            raise _FetchError("larger than the pinned size")
                        digest.update(chunk)
                        fh.write(chunk)
                    break
            else:
                raise _FetchError("too many redirects")
            fh.flush()
            os.fsync(fh.fileno())
        if size != pin.size or digest.hexdigest() != pin.sha256:
            raise _FetchError(f"checksum mismatch for {pin.name}")
        os.chmod(tmp, 0o644)  # mkstemp's 0600 would hide it from `clipper doctor` as another uid
        os.replace(tmp, directory / pin.name)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _fetch(directory: Path, http: Any) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    problems = model_problems(directory, use_marker=False)
    for pin in FILES:
        if pin.name not in problems:
            continue
        try:
            _download(pin, directory, http)
        except _FetchError as exc:
            print(f"fetch {pin.name}: {exc}", file=sys.stderr)
            return EXIT_FETCH
        except Exception as exc:  # httpx errors may carry the signed URL: name only
            print(f"fetch {pin.name}: {type(exc).__name__}", file=sys.stderr)
            return EXIT_FETCH
        print(f"fetched {pin.name}", file=sys.stderr)
    return 0


def _usage(message: str) -> int:
    print(f"tts: {message}", file=sys.stderr)
    return EXIT_USAGE


def _read_lines(path: str) -> list[tuple[int, str]] | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        lines = [(x["index"], x["text"]) for x in data]
    except (OSError, ValueError, TypeError, KeyError):
        return None
    ok = all(isinstance(i, int) and isinstance(t, str) for i, t in lines)
    return lines if ok else None


LINE_ERRORS = ("Nothing to synthesize", "No phonemes")
"""kokoro-onnx's ValueErrors for text with nothing it can speak: that line's error. Any
other ValueError is the engine's, and the stage retries."""

ESPEAK_PATH_BYTES = 160
"""espeak-ng keeps its data path in a buffer this long (`N_PATH_HOME`)."""


def _espeak_tempdir(platform: str = sys.platform) -> str | None:
    """The temp dir to use instead of TMPDIR, or None to keep it.

    When espeak-ng's data path is too long for its buffer (a venv deep in a dev checkout;
    never the image's /opt/venv), phonemizer links the data into its temp dir and passes
    that dir instead, which is again too long when TMPDIR is deep in the media dir:
    espeak-ng then fails to find `phontab`. macOS has no noexec /tmp, so there the user's
    own (short) temp dir is used. On Linux TMPDIR is kept."""
    import espeakng_loader

    if len(espeakng_loader.get_data_path().encode()) < ESPEAK_PATH_BYTES:
        return None
    if platform != "darwin":
        return None
    try:
        return os.confstr("CS_DARWIN_USER_TEMP_DIR") or "/tmp"  # noqa: S108 - macOS only
    except (ValueError, OSError):
        return "/tmp"  # noqa: S108 - macOS only


def _synth(argv: Sequence[str], out: IO[str], kokoro_class: Any) -> int:
    if len(argv) != 6:
        return _usage("synth needs <model> <voices> <voice> <speed> <lines.json> <out_dir>")
    model, voices, voice, speed_text, spec, out_dir = argv
    if not _VOICE.match(voice):
        return _usage(f"bad voice {voice!r}")
    try:
        speed = float(speed_text)
    except ValueError:
        return _usage(f"bad speed {speed_text!r}")
    if not MIN_SPEED <= speed <= MAX_ENGINE_SPEED:
        return _usage(f"speed {speed:g} is outside {MIN_SPEED:g}-{MAX_ENGINE_SPEED:g}")
    lines = _read_lines(spec)
    if lines is None or not os.path.isdir(out_dir):
        return _usage("bad lines.json or out_dir")
    if not (os.path.isfile(model) and os.path.isfile(voices)):
        print("model files missing", file=sys.stderr)
        return EXIT_LOAD
    started = time.monotonic()
    try:
        if kokoro_class is None:
            from kokoro_onnx import Kokoro as kokoro_class
        if short := _espeak_tempdir():
            tempfile.tempdir = short
        from importlib.metadata import version

        engine_version = version(ENGINE)
    except ImportError as exc:
        print(f"kokoro-onnx is not installed: {exc}", file=sys.stderr)
        return EXIT_ENGINE
    try:
        kokoro = kokoro_class(model, voices)
    except Exception as exc:  # damaged files, out of memory: retryable after a re-check
        print(f"model load failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_LOAD
    if voice not in kokoro.voices:
        print(f"voice {voice} is not in the voices file", file=sys.stderr)
        return EXIT_VOICE
    load_s = time.monotonic() - started
    import numpy as np

    results = []
    for index, text in lines:
        tokens = [[t, kokoro.tokenizer.phonemize(t)] for t in text.split()]
        began = time.monotonic()
        try:
            audio, rate, timings = kokoro.create_timed(
                text,
                voice,
                speed=speed,
                sentence_pause=SENTENCE_PAUSE_S,
                clause_pause=CLAUSE_PAUSE_S,
            )
        except ValueError as exc:
            if not str(exc).startswith(LINE_ERRORS):
                print(f"create_timed failed: {exc}"[:500], file=sys.stderr)
                return EXIT_RETRY
            results.append({"index": index, "error": str(exc)[:300]})  # cannot be spoken
            continue
        if rate != SAMPLE_RATE:
            print(f"unexpected sample rate {rate}", file=sys.stderr)
            return EXIT_RETRY
        name = f"line-{index}.npy"
        samples = np.asarray(audio, dtype=np.float32).ravel()
        np.save(os.path.join(out_dir, name), samples, allow_pickle=False)
        results.append(
            {
                "index": index,
                "audio": name,
                "samples": len(samples),
                "synth_s": round(time.monotonic() - began, 3),
                "timings": [[t.phoneme, float(t.start), float(t.end)] for t in timings],
                "tokens": tokens,
            }
        )
    json.dump(
        {
            "engine_version": engine_version,
            "sample_rate": SAMPLE_RATE,
            "load_s": round(load_s, 3),
            "lines": results,
        },
        out,
        ensure_ascii=False,
    )
    return 0


def main(
    argv: Sequence[str], out: IO[str] = sys.stdout, kokoro_class: Any = None, http: Any = None
) -> int:
    if argv[:1] == ["fetch"]:
        if len(argv) != 2:
            return _usage("fetch needs <kokoro_dir>")
        if http is None:
            import httpx

            timeout = httpx.Timeout(FETCH_READ_TIMEOUT_S)
            with httpx.Client(follow_redirects=False, timeout=timeout) as client:
                return _fetch(Path(argv[1]), client)
        return _fetch(Path(argv[1]), http)
    if argv[:1] == ["synth"]:
        return _synth(argv[1:], out, kokoro_class)
    return _usage("expected synth or fetch")


if __name__ == "__main__":  # pragma: no cover - exercised as a real child process
    from clipper.pipeline.local_asr import run_with_json_stdout

    sys.exit(run_with_json_stdout(lambda out: main(sys.argv[1:], out)))
