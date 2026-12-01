"""Local TTS (CLP-147): word timings, the Kokoro child process, the model store.

Kokoro is faked at the class seam (`tts.main(kokoro_class=...)`) and at the runner seam
(`KokoroSynth(runner=...)`); the model download at the HTTP transport. One `slow` test
runs the real model (CLIPPER_SLOW_TESTS=1 and the pinned files in the models dir).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from clipper.jobs.stages import PermanentError
from clipper.pipeline import tts
from clipper.pipeline.common import MediaError

# --- helpers -----------------------------------------------------------------------------


def timed(
    phonemes: str, *, step: float = 0.05, lead: float = 0.05
) -> list[tuple[str, float, float]]:
    """Kokoro-like timings: one entry per phoneme character, `step` seconds each; marks
    (punctuation) take no time, as Kokoro reports them at a batch end."""
    out: list[tuple[str, float, float]] = []
    t = lead
    for ch in phonemes:
        if ch != " " and not tts.is_phone(ch) and ch not in tts.STRESS:
            out.append((ch, t, t))
            continue
        out.append((ch, t, t + step))
        t += step
    return out


def spans_of(
    phonemes: str, timings: Sequence[tuple[str, float, float]]
) -> list[tuple[float, float]]:
    """The expected span of each space-separated group, from its first to last phone."""
    spans: list[tuple[float, float]] = []
    current: list[float] | None = None
    for ph, start, end in timings:
        if ph == " ":
            current = None
            continue
        if not tts.is_phone(ph):
            continue
        if current is None:
            current = [start, end]
            spans.append((start, end))
        else:
            current[1] = end
            spans[-1] = (current[0], end)
    return spans


def flat(spans: Sequence[tuple[float, float]] | None) -> list[float]:
    assert spans is not None
    return [v for span in spans for v in span]


# --- word timings ------------------------------------------------------------------------


def test_one_group_per_word_maps_one_to_one() -> None:
    line = "wˈɑːtʃ ðˈɪs."
    timings = timed(line)
    words = tts.align_words(["Watch", "this."], ["wˈɑːtʃ", "ðˈɪs."], timings)
    assert flat(words) == pytest.approx(flat(spans_of(line, timings)))


def test_stress_and_vowel_changes_in_context_still_align() -> None:
    """Isolated tokens get other stress marks and reduced vowels than the whole line."""
    line = "ɹˈaɪt ˌʌp ˌɑːntʊ ðɪ ˌoʊvɚpˈæs."
    timings = timed(line)
    words = tts.align_words(
        ["right", "up", "onto", "the", "overpass."],
        ["ɹˈaɪt", "ˈʌp", "ˈɑːntʊ", "ðə", "ˌoʊvɚpˈæs."],
        timings,
    )
    assert flat(words) == pytest.approx(flat(spans_of(line, timings)))


def test_espeak_merge_of_in_the_splits_by_phoneme_share() -> None:
    """espeak-ng phonemizes "in the" as one word (ɪnðə): each token gets its own phones."""
    line = "tˈɛl mˌiː ɪnðə kˈɑːmɛnts bᵻlˈoʊ."
    timings = timed(line)
    words = tts.align_words(
        ["Tell", "me", "in", "the", "comments", "below."],
        ["tˈɛl", "mˈiː", "ˈɪn", "ðə", "kˈɑːmɛnts", "bᵻlˈoʊ."],
        timings,
    )
    assert words is not None
    groups = spans_of(line, timings)
    merged = groups[2]
    assert words[0] == pytest.approx(groups[0])
    assert words[1] == pytest.approx(groups[1])
    # ɪ n | ð ə: two phones each, 0.05 s apiece
    assert words[2] == pytest.approx((merged[0], merged[0] + 0.10))
    assert words[3] == pytest.approx((merged[0] + 0.10, merged[1]))
    assert words[4] == pytest.approx(groups[3])
    assert words[5] == pytest.approx(groups[4])


def test_a_token_spoken_as_two_words_spans_both() -> None:
    line = "sˈoʊ, kˈeɪs ˈoʊ dɹˈaɪvz."
    timings = timed(line)
    words = tts.align_words(
        ["So,", "CaseOh", "drives."], ["sˈoʊ,", "kˈeɪs ˈoʊ", "dɹˈaɪvz."], timings
    )
    groups = spans_of(line, timings)
    assert flat(words) == pytest.approx(flat([groups[0], (groups[1][0], groups[2][1]), groups[3]]))


def test_a_token_espeak_splits_only_in_context_spans_both_groups() -> None:
    line = "kˈeɪs ˈoʊ wˈʌn"
    timings = timed(line)
    words = tts.align_words(["CaseOh", "won"], ["kˈeɪsoʊ", "wˈʌn"], timings)
    groups = spans_of(line, timings)
    assert flat(words) == pytest.approx(flat([(groups[0][0], groups[1][1]), groups[2]]))


def test_a_punctuation_only_token_takes_no_time_at_the_previous_word_end() -> None:
    line = "pɚsˈɛnt — dʒˌiːtˌiːˈeɪ sˈɪks!"
    timings = timed(line)
    words = tts.align_words(
        ["percent", "—", "GTA", "6!"], ["pɚsˈɛnt", "—", "dʒˌiːtˌiːˈeɪ", "sˈɪks!"], timings
    )
    groups = spans_of(line, timings)
    assert flat(words) == pytest.approx(
        flat([groups[0], (groups[0][1], groups[0][1]), groups[1], groups[2]])
    )


def test_the_last_word_ends_at_its_last_phone_not_the_final_mark() -> None:
    line = "wˈɑːtʃ ðˈɪs."
    timings = [*timed(line), (".", 9.0, 9.0)]  # Kokoro reports the mark at the audio end
    words = tts.align_words(["Watch", "this."], ["wˈɑːtʃ", "ðˈɪs."], timings)
    assert words is not None
    assert words[-1][1] < 1.0


def test_unrelated_phonemes_do_not_align() -> None:
    timings = timed("ɑː ɑː ɑː ɑː ɑː ɑː ɑː ɑː")
    tokens = ["Subscribe", "for", "more"]
    assert tts.align_words(tokens, ["səbskɹˈaɪb", "fɔːɹ", "mˈoːɹ"], timings) is None


def test_no_timings_do_not_align() -> None:
    assert tts.align_words(["hi"], ["hˈaɪ"], []) is None


def test_proportional_fallback_splits_the_line_by_characters() -> None:
    words = tts.proportional_words(["ab", "cdef", "—", "gh"], 1.0, 3.0)
    assert flat(words) == pytest.approx(flat([(1.0, 1.5), (1.5, 2.5), (2.5, 2.5), (2.5, 3.0)]))


def test_speech_bounds_skip_spaces_and_marks() -> None:
    timings = [(" ", 0.0, 0.2), ("h", 0.2, 0.3), ("ˈ", 0.3, 0.3), ("aɪ", 0.3, 0.5), ("!", 0.9, 0.9)]
    assert tts.speech_bounds(timings) == pytest.approx((0.2, 0.5))
    assert tts.speech_bounds([(".", 1.0, 1.0)]) is None


def test_word_spans_fall_back_to_proportional_inside_the_spoken_part() -> None:
    timings = timed("ɑː ɑː ɑː ɑː ɑː ɑː ɑː ɑː")
    spans, source = tts.word_spans(
        ["Subscribe", "for", "more"], ["səbskɹˈaɪb", "fɔːɹ", "mˈoːɹ"], timings, np.ones(10)
    )
    assert source == "proportional"
    onset, offset = tts.speech_bounds(timings) or (0, 0)
    assert spans[0][0] == pytest.approx(onset)
    assert spans[-1][1] == pytest.approx(offset)


def test_word_spans_without_timings_use_the_audible_part() -> None:
    audio = np.zeros(tts.SAMPLE_RATE, dtype=np.float32)
    audio[6000:18000] = 0.5
    spans, source = tts.word_spans(["one", "two"], ["wˈʌn", "tˈuː"], [], audio)
    assert source == "proportional"
    assert spans[0][0] == pytest.approx(0.25, abs=0.011)
    assert spans[-1][1] == pytest.approx(0.75, abs=0.011)


def test_word_spans_report_kokoro_when_aligned() -> None:
    line = "wˈɑːtʃ ðˈɪs."
    spans, source = tts.word_spans(["Watch", "this."], ["wˈɑːtʃ", "ðˈɪs."], timed(line), np.ones(4))
    assert source == "kokoro"
    assert flat(spans) == pytest.approx(flat(spans_of(line, timed(line))))


# --- the child process ---------------------------------------------------------------------


class FakeTiming:
    def __init__(self, phoneme: str, start: float, end: float) -> None:
        self.phoneme, self.start, self.end = phoneme, start, end


class FakeTokenizer:
    def phonemize(self, text: str, lang: str = "en-us") -> str:
        return "".join(c for c in text.lower() if c.isalpha() or c == " ")


class FakeKokoro:
    """Kokoro's surface the child uses: voices, tokenizer, create_timed."""

    loaded: list[tuple[str, str]] = []

    def __init__(self, model_path: str, voices_path: str) -> None:
        FakeKokoro.loaded.append((model_path, voices_path))
        self.voices = {"am_fenrir": np.zeros(1)}
        self.tokenizer = FakeTokenizer()

    def create_timed(self, text: str, voice: str, speed: float, **kwargs: Any) -> Any:
        if not any(c.isalpha() for c in text):
            raise ValueError(f"Nothing to synthesize, {text!r} produced no phonemes")
        phonemes = self.tokenizer.phonemize(text)
        timings = [FakeTiming(p, s, e) for p, s, e in timed(phonemes, step=0.05 / speed)]
        samples = int((timings[-1].end + 0.05) * 24000)
        return np.full(samples, 0.25, dtype=np.float32), 24000, timings


def _synth_args(tmp_path: Path, lines: list[dict[str, Any]], speed: str = "1.15") -> list[str]:
    model, voices = tmp_path / "model.onnx", tmp_path / "voices.bin"
    model.write_bytes(b"m")
    voices.write_bytes(b"v")
    spec = tmp_path / "lines.json"
    spec.write_text(json.dumps(lines))
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    return ["synth", str(model), str(voices), "am_fenrir", speed, str(spec), str(out_dir)]


def test_child_synthesises_each_line_with_timings_and_token_phonemes(tmp_path: Path) -> None:
    args = _synth_args(tmp_path, [{"index": 0, "text": "Watch this."}, {"index": 3, "text": "Go"}])
    out = io.StringIO()
    assert tts.main(args, out, kokoro_class=FakeKokoro) == 0
    result = json.loads(out.getvalue())
    assert result["sample_rate"] == 24000
    assert result["engine_version"]
    first, second = result["lines"]
    assert first["index"] == 0
    assert first["tokens"] == [["Watch", "watch"], ["this.", "this"]]
    assert first["timings"][0] == ["w", 0.05, pytest.approx(0.05 + 0.05 / 1.15)]
    audio = np.load(tmp_path / "out" / first["audio"], allow_pickle=False)
    assert audio.dtype == np.float32
    assert len(audio) == first["samples"]
    assert second["index"] == 3


def test_child_reports_a_line_kokoro_cannot_speak_without_failing(tmp_path: Path) -> None:
    args = _synth_args(tmp_path, [{"index": 0, "text": "!!!"}, {"index": 1, "text": "ok"}])
    out = io.StringIO()
    assert tts.main(args, out, kokoro_class=FakeKokoro) == 0
    bad, good = json.loads(out.getvalue())["lines"]
    assert "Nothing to synthesize" in bad["error"]
    assert "audio" not in bad
    assert good["audio"]


@pytest.mark.parametrize(
    "message",
    [
        "Nothing to synthesize, '...' produced no phonemes",
        "No phonemes of '…' are in the model vocabulary",
    ],
)
def test_child_only_kokoros_no_phonemes_errors_are_line_errors(
    tmp_path: Path, message: str
) -> None:
    class NoPhonemes(FakeKokoro):
        def create_timed(self, text: str, voice: str, speed: float, **kwargs: Any) -> Any:
            raise ValueError(message)

    out = io.StringIO()
    args = _synth_args(tmp_path, [{"index": 0, "text": "hi"}])
    assert tts.main(args, out, kokoro_class=NoPhonemes) == 0
    assert json.loads(out.getvalue())["lines"][0]["error"] == message


def test_child_any_other_value_error_exits_for_a_retry(tmp_path: Path) -> None:
    class Broken(FakeKokoro):
        def create_timed(self, text: str, voice: str, speed: float, **kwargs: Any) -> Any:
            raise ValueError("operands could not be broadcast together")

    args = _synth_args(tmp_path, [{"index": 0, "text": "hi"}])
    assert tts.main(args, io.StringIO(), kokoro_class=Broken) == tts.EXIT_RETRY


def test_child_uses_the_short_espeak_temp_dir_when_one_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(tts, "_espeak_tempdir", lambda: str(tmp_path / "short"))
    args = _synth_args(tmp_path, [{"index": 0, "text": "hi"}])
    assert tts.main(args, io.StringIO(), kokoro_class=FakeKokoro) == 0
    assert tempfile.tempdir == str(tmp_path / "short")


def test_child_unknown_voice_is_its_own_exit_code(tmp_path: Path) -> None:
    args = _synth_args(tmp_path, [{"index": 0, "text": "hi"}])
    args[3] = "am_nobody"
    assert tts.main(args, io.StringIO(), kokoro_class=FakeKokoro) == tts.EXIT_VOICE


@pytest.mark.parametrize(
    "change",
    [
        lambda a: a.__setitem__(4, "fast"),
        lambda a: a.__setitem__(4, "2.5"),
        lambda a: a.__setitem__(3, "AM FENRIR"),
        lambda a: a.pop(),
    ],
)
def test_child_bad_arguments_are_usage_errors(tmp_path: Path, change: Any) -> None:
    args = _synth_args(tmp_path, [{"index": 0, "text": "hi"}])
    change(args)
    assert tts.main(args, io.StringIO(), kokoro_class=FakeKokoro) == tts.EXIT_USAGE


def test_child_missing_model_file_is_a_load_failure(tmp_path: Path) -> None:
    args = _synth_args(tmp_path, [{"index": 0, "text": "hi"}])
    Path(args[1]).unlink()
    assert tts.main(args, io.StringIO(), kokoro_class=FakeKokoro) == tts.EXIT_LOAD


# --- the parent side: KokoroSynth ----------------------------------------------------------


class FakeRunner:
    """`render.run_process`'s signature; runs the child's `main` in-process."""

    def __init__(self, exit_code: int | None = None, exc: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.exit_code, self.exc = exit_code, exc

    def __call__(
        self, argv: Sequence[str], *, cwd: Path | None = None, env: Any = None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append({"argv": list(argv), "env": dict(env or {}), "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        if self.exit_code is not None:
            return subprocess.CompletedProcess(argv, self.exit_code, "", "boom\n")
        out = io.StringIO()
        code = tts.main(list(argv[len(tts.TTS_COMMAND) :]), out, kokoro_class=FakeKokoro)
        return subprocess.CompletedProcess(argv, code, out.getvalue(), "")


def _synth(tmp_path: Path, runner: FakeRunner) -> tts.KokoroSynth:
    model, voices = tmp_path / "m.onnx", tmp_path / "v.bin"
    model.write_bytes(b"m")
    voices.write_bytes(b"v")
    return tts.KokoroSynth(
        tts.ModelPaths(model, voices), tmp_path / "media" / ".tts_tmp", runner=runner
    )


def test_synth_runs_the_isolated_child_with_tmpdir_on_the_media_volume(tmp_path: Path) -> None:
    runner = FakeRunner()
    synth = _synth(tmp_path, runner)
    lines = synth([tts.LineRequest(2, "Watch this.")], "am_fenrir", 1.2)

    call = runner.calls[0]
    assert call["argv"][: len(tts.TTS_COMMAND)] == list(tts.TTS_COMMAND)
    assert call["argv"][len(tts.TTS_COMMAND)] == "synth"
    assert call["argv"][1] == "-I"
    assert call["argv"][len(tts.TTS_COMMAND) + 3 : len(tts.TTS_COMMAND) + 5] == ["am_fenrir", "1.2"]
    tmp = Path(call["env"]["TMPDIR"])
    assert tmp.parent == tmp_path / "media" / ".tts_tmp"
    assert tmp.is_relative_to(tmp_path / "media" / ".tts_tmp")
    assert not any(k.startswith(("PYTHON", "LD_", "DYLD_")) for k in call["env"])
    assert synth.engine_version
    (line,) = lines
    assert (line.index, line.speed, line.error) == (2, 1.2, None)
    assert line.audio is not None and line.audio.dtype == np.float32
    assert line.tokens == (("Watch", "watch"), ("this.", "this"))
    assert line.timings[0][0] == "w"
    assert not any((tmp_path / "media" / ".tts_tmp").iterdir())  # child files cleaned up


def test_synth_passes_a_line_error_through(tmp_path: Path) -> None:
    (line,) = _synth(tmp_path, FakeRunner())([tts.LineRequest(0, "...")], "am_fenrir", 1.15)
    assert line.audio is None
    assert line.error and "Nothing to synthesize" in line.error


@pytest.mark.parametrize("code", [tts.EXIT_VOICE, tts.EXIT_USAGE, tts.EXIT_ENGINE])
def test_synth_unknown_voice_usage_or_missing_engine_is_permanent(
    tmp_path: Path, code: int
) -> None:
    with pytest.raises(PermanentError):
        _synth(tmp_path, FakeRunner(exit_code=code))([tts.LineRequest(0, "hi")], "am_x", 1.15)


@pytest.mark.parametrize(
    "runner",
    [
        FakeRunner(exit_code=1),
        FakeRunner(exit_code=-9),
        FakeRunner(exit_code=tts.EXIT_LOAD),
        FakeRunner(exc=subprocess.TimeoutExpired(["python"], 5)),
        FakeRunner(exc=OSError("no python")),
    ],
)
def test_synth_crash_timeout_or_oom_is_retryable(tmp_path: Path, runner: FakeRunner) -> None:
    with pytest.raises(MediaError):
        _synth(tmp_path, runner)([tts.LineRequest(0, "hi")], "am_fenrir", 1.15)


def test_synth_load_failure_drops_the_marker_so_the_files_are_hashed_again(
    tmp_path: Path,
) -> None:
    synth = _synth(tmp_path, FakeRunner(exit_code=tts.EXIT_LOAD))
    (tmp_path / tts.MARKER).write_text("{}")  # the model files' dir
    with pytest.raises(MediaError, match="exit 4"):
        synth([tts.LineRequest(0, "hi")], "am_fenrir", 1.15)
    assert not (tmp_path / tts.MARKER).exists()


def test_synth_crash_keeps_the_marker(tmp_path: Path) -> None:
    synth = _synth(tmp_path, FakeRunner(exit_code=1))
    (tmp_path / tts.MARKER).write_text("{}")
    with pytest.raises(MediaError):
        synth([tts.LineRequest(0, "hi")], "am_fenrir", 1.15)
    assert (tmp_path / tts.MARKER).exists()


def test_synth_rejects_a_child_reply_that_is_not_its_shape(tmp_path: Path) -> None:
    class Garbage(FakeRunner):
        def __call__(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, '{"lines": [{"index": 9}]}', "")

    with pytest.raises(MediaError):
        _synth(tmp_path, Garbage())([tts.LineRequest(0, "hi")], "am_fenrir", 1.15)


# --- the model store ---------------------------------------------------------------------


def _pins(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    data = {"kokoro-v1.0.onnx": b"model bytes", "voices-v1.0.bin": b"voice bytes"}
    files = tuple(
        tts.ModelFile(
            name, f"https://example.test/{name}", hashlib.sha256(body).hexdigest(), len(body)
        )
        for name, body in data.items()
    )
    monkeypatch.setattr(tts, "FILES", files)
    monkeypatch.setattr(tts, "MODEL", files[0])
    monkeypatch.setattr(tts, "VOICES", files[1])
    return data


def test_pins_are_the_upstream_model_files_v1_1_release() -> None:
    base = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/"
    assert tts.MODEL.url == base + "kokoro-v1.0.onnx"
    assert tts.MODEL.sha256 == "beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a"
    assert tts.MODEL.size == 325505369
    assert tts.VOICES.url == base + "voices-v1.0.bin"
    assert tts.VOICES.sha256 == "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"
    assert tts.VOICES.size == 28214398


class FetchRunner:
    """Plays the `fetch` child: writes the given bytes for each file."""

    def __init__(self, data: dict[str, bytes]) -> None:
        self.data, self.calls = data, 0

    def __call__(self, argv: Sequence[str], *, env: Any = None, timeout: float, **_: Any) -> Any:
        self.calls += 1
        assert list(argv[: len(tts.TTS_COMMAND) + 1]) == [*tts.TTS_COMMAND, "fetch"]
        directory = Path(argv[-1])
        for name, body in self.data.items():
            (directory / name).write_bytes(body)
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_ensure_model_fetches_verifies_and_marks_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    runner = FetchRunner(data)
    paths = tts.ensure_model(tmp_path, runner=runner)
    assert paths.model == tmp_path / "kokoro" / "kokoro-v1.0.onnx"
    assert paths.voices.read_bytes() == data["voices-v1.0.bin"]
    assert (tmp_path / "kokoro" / tts.MARKER).is_file()
    assert tts.ensure_model(tmp_path, runner=runner) == paths
    assert runner.calls == 1


def test_ensure_model_fetch_hash_mismatch_keeps_nothing_and_is_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    runner = FetchRunner({**data, "kokoro-v1.0.onnx": b"tampered!!!"})
    with pytest.raises(MediaError, match="kokoro-v1.0.onnx"):
        tts.ensure_model(tmp_path, runner=runner)
    assert not (tmp_path / "kokoro" / "kokoro-v1.0.onnx").exists()
    assert not (tmp_path / "kokoro" / tts.MARKER).exists()


def test_ensure_model_verifies_files_already_there_without_fetching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    (tmp_path / "kokoro").mkdir()
    for name, body in data.items():
        (tmp_path / "kokoro" / name).write_bytes(body)
    runner = FetchRunner(data)
    tts.ensure_model(tmp_path, runner=runner)
    assert runner.calls == 0


def test_ensure_model_rehashes_a_file_changed_after_marking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    runner = FetchRunner(data)
    paths = tts.ensure_model(tmp_path, runner=runner)
    paths.model.write_bytes(b"model bytez")  # same size, other bytes, new mtime
    os.utime(paths.model, ns=(1, 1))
    tts.ensure_model(tmp_path, runner=runner)
    assert runner.calls == 2
    assert paths.model.read_bytes() == data["kokoro-v1.0.onnx"]


def test_ensure_model_rewrites_the_marker_after_a_rehash_so_it_is_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FetchRunner(_pins(monkeypatch))
    paths = tts.ensure_model(tmp_path, runner=runner)
    os.utime(paths.model, ns=(1, 1))  # same bytes, new mtime (a copy, a restore)
    hashed: list[str] = []
    real = tts._sha256
    monkeypatch.setattr(tts, "_sha256", lambda path: hashed.append(path.name) or real(path))
    tts.ensure_model(tmp_path, runner=runner)
    tts.ensure_model(tmp_path, runner=runner)
    assert hashed == ["kokoro-v1.0.onnx"]
    assert runner.calls == 1


def test_ensure_model_removes_partial_downloads_left_by_a_killed_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    directory = tmp_path / "kokoro"
    directory.mkdir()
    partial = directory / ".kokoro-v1.0.onnx.x1y2.tmp"
    partial.write_bytes(b"half a model")
    tts.ensure_model(tmp_path, runner=FetchRunner(data))
    assert not partial.exists()
    assert (directory / "kokoro-v1.0.onnx").read_bytes() == data["kokoro-v1.0.onnx"]


def test_ensure_model_fetch_child_failure_is_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pins(monkeypatch)
    with pytest.raises(MediaError):
        tts.ensure_model(tmp_path, runner=FakeRunner(exit_code=tts.EXIT_FETCH))


def test_model_problems_names_missing_and_mismatched_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    directory = tmp_path / "kokoro"
    assert tts.model_problems(directory) == {
        "kokoro-v1.0.onnx": "missing",
        "voices-v1.0.bin": "missing",
    }
    directory.mkdir()
    (directory / "kokoro-v1.0.onnx").write_bytes(data["kokoro-v1.0.onnx"])
    (directory / "voices-v1.0.bin").write_bytes(b"other")
    assert tts.model_problems(directory) == {"voices-v1.0.bin": "size or SHA256 mismatch"}


# --- the fetch child ---------------------------------------------------------------------


def _client(routes: dict[str, httpx.Response]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(str(request.url), httpx.Response(404))

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_fetch_follows_the_release_redirect_and_writes_verified_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    signed = "https://objects.example.test/signed?X-Amz-Signature=secret"
    routes = {
        "https://example.test/kokoro-v1.0.onnx": httpx.Response(302, headers={"location": signed}),
        signed: httpx.Response(200, content=data["kokoro-v1.0.onnx"]),
        "https://example.test/voices-v1.0.bin": httpx.Response(
            200, content=data["voices-v1.0.bin"]
        ),
    }
    assert tts.main(["fetch", str(tmp_path)], io.StringIO(), http=_client(routes)) == 0
    for name, body in data.items():
        assert (tmp_path / name).read_bytes() == body
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_fetch_hash_mismatch_fails_and_keeps_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _pins(monkeypatch)
    routes = {
        "https://example.test/kokoro-v1.0.onnx": httpx.Response(200, content=b"model bytez"),
        "https://example.test/voices-v1.0.bin": httpx.Response(
            200, content=data["voices-v1.0.bin"]
        ),
    }
    assert tts.main(["fetch", str(tmp_path)], io.StringIO(), http=_client(routes)) == tts.EXIT_FETCH
    assert "checksum mismatch for kokoro-v1.0.onnx" in capsys.readouterr().err
    assert not (tmp_path / "kokoro-v1.0.onnx").exists()
    assert list(tmp_path.glob(".*")) == []


def test_fetch_refuses_a_body_longer_than_the_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pins(monkeypatch)
    routes = {"https://example.test/kokoro-v1.0.onnx": httpx.Response(200, content=b"x" * 500)}
    assert tts.main(["fetch", str(tmp_path)], io.StringIO(), http=_client(routes)) == tts.EXIT_FETCH
    assert list(tmp_path.iterdir()) == []


def test_fetch_refuses_a_redirect_off_https_and_never_prints_the_signed_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _pins(monkeypatch)
    plain = "http://objects.example.test/signed?X-Amz-Signature=secret"
    routes = {
        "https://example.test/kokoro-v1.0.onnx": httpx.Response(302, headers={"location": plain})
    }
    assert tts.main(["fetch", str(tmp_path)], io.StringIO(), http=_client(routes)) == tts.EXIT_FETCH
    assert "secret" not in capsys.readouterr().err


def test_fetch_skips_files_already_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _pins(monkeypatch)
    for name, body in data.items():
        (tmp_path / name).write_bytes(body)
    assert tts.main(["fetch", str(tmp_path)], io.StringIO(), http=_client({})) == 0


def test_fetch_needs_its_directory_argument() -> None:
    assert tts.main(["fetch"], io.StringIO()) == tts.EXIT_USAGE


# --- the real model -----------------------------------------------------------------------


@pytest.mark.slow
def test_real_kokoro_voices_a_line_with_an_espeak_merge(tmp_path: Path) -> None:
    """am_fenrir at 1.15 on a line where espeak-ng merges "in the": every word gets its
    own timing from Kokoro (no fallback), and each onset matches the audio within 0.02 s."""
    from clipper.pipeline.transcribe import models_dir

    directory = models_dir() / tts.KOKORO_DIR
    if os.environ.get("CLIPPER_SLOW_TESTS") != "1" or tts.model_problems(directory):
        pytest.skip("set CLIPPER_SLOW_TESTS=1 and fetch the Kokoro files into the models dir")
    synth = tts.KokoroSynth(
        tts.ModelPaths(directory / tts.MODEL.name, directory / tts.VOICES.name),
        tmp_path / ".tts_tmp",
    )
    text = "Tell me in the comments below."
    (line,) = synth([tts.LineRequest(0, text)], "am_fenrir", 1.15)
    assert line.error is None and line.audio is not None
    tokens = [t for t, _ in line.tokens]
    spans, source = tts.word_spans(tokens, [p for _, p in line.tokens], line.timings, line.audio)
    assert source == "kokoro"
    assert len(spans) == 6
    phones = [t for t in line.timings if tts.is_phone(t[0])]
    # Each word starts on a phoneme Kokoro placed; "in" and "the" split the merged group.
    starts = sorted({round(t[1], 6) for t in phones})
    for start, _ in spans:
        assert min(abs(start - s) for s in starts) <= 0.02
    assert spans[2][0] < spans[3][0] < spans[3][1] <= spans[4][0] + 0.02
    # Onsets line up with the audio: the first word starts where the sound starts.
    loud = np.flatnonzero(np.abs(line.audio) > 0.02 * np.abs(line.audio).max())
    assert abs(loud[0] / tts.SAMPLE_RATE - spans[0][0]) <= 0.02


@pytest.mark.parametrize(
    ("data_path", "platform", "expected"),
    [
        ("/opt/venv/lib/python3.12/site-packages/espeakng_loader/espeak-ng-data", "linux", None),
        ("/opt/venv/lib/python3.12/site-packages/espeakng_loader/espeak-ng-data", "darwin", None),
        ("/" + "d" * 170 + "/espeak-ng-data", "linux", None),
        ("/" + "d" * 170 + "/espeak-ng-data", "darwin", "short"),
    ],
)
def test_a_long_espeak_data_path_uses_the_short_user_temp_dir_on_macos_only(
    monkeypatch: pytest.MonkeyPatch, data_path: str, platform: str, expected: str | None
) -> None:
    import espeakng_loader

    monkeypatch.setattr(espeakng_loader, "get_data_path", lambda: data_path)
    monkeypatch.setattr(os, "confstr", lambda name: "/var/folders/xy/T/", raising=False)
    found = tts._espeak_tempdir(platform)
    assert found == (None if expected is None else "/var/folders/xy/T/")
