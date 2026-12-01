# Automated Clipper

24/7 auto-clipper. It watches 6 creators (MrBeast, IShowSpeed, Kai Cenat, Raffy Tulfo in Action, Ivana Alawi, Cong TV) for new long-form videos and stream VODs. For each one it transcribes the audio, has Claude pick the highlights, and renders captioned 9:16 clips. A human then approves or rejects them in a small review app.

- PRD: [docs/PRD.md](docs/PRD.md)
- Review workflow: [docs/REVIEW_WORKFLOW.md](docs/REVIEW_WORKFLOW.md)
- Deployment: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
- Release notes: [RELEASE.md](RELEASE.md)
- Known issues: [ISSUES.md](ISSUES.md)
- Tracking: Linear project "Automated Clipper" (team CLP)

## Quickstart (local)

```bash
brew install ffmpeg               # macOS; the pipeline's only system tool (renders also need Node)
uv sync                           # also brings yt-dlp's Deno runtime (YouTube challenges)
cp .env.example .env              # fill in keys as features need them
uv run clipper check-config       # validate config/creators.yaml
uv run clipper migrate            # create data/state.db
uv run pytest                     # tests
uv run playwright install chromium && uv run pytest tests/e2e -m e2e   # review app in a browser
docker compose build              # image with ffmpeg + yt-dlp + Deno
```

Highlights are picked through the Claude Code CLI on your Claude subscription
(`selector: claude_cli`; a logged-in `claude` locally, or `CLAUDE_CODE_OAUTH_TOKEN` from
`claude setup-token` on a server), so no `ANTHROPIC_API_KEY` is needed. `selector: api` uses
the paid Messages API instead. Details: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#highlight-selection).

Transcription runs locally with faster-whisper by default (`transcriber: local`,
`whisper_model: large-v3-turbo` in `config/creators.yaml`; transcriber, model and compute
type can be set per creator). `GROQ_API_KEY` is needed only with `transcriber: groq`.
The first run downloads the pinned model (about 1.6 GB for large-v3-turbo) into
`CLIPPER_MODELS_DIR` (default `data/models/`), so it needs network access once. Resource
notes are in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#local-transcription). Compare models on
a sample with `uv run clipper bench-transcribe audio.flac --models large-v3-turbo,large-v3`.

Commentary Shorts are voiced locally with Kokoro-82M (`kokoro-onnx`, CLP-147): no TTS
account, no API key. `uv sync` brings espeak-ng as a wheel (`espeakng-loader`), so there is
nothing to `brew install`. The first voicing downloads the pinned model files (about
354 MB, from the kokoro-onnx GitHub release `model-files-v1.1`) into
`CLIPPER_MODELS_DIR/kokoro/`, verified by SHA256; `uv run clipper doctor` reports them
missing or wrong. To fetch them ahead of time:
`uv run python -m clipper.pipeline.tts fetch data/models/kokoro`.

Install with uv only: `pyproject.toml` overrides scenedetect's GUI `opencv-python` dependency
so that only `opencv-python-headless` is installed, and pip does not honour that override.

## Adding a creator

1. Add an entry to `config/creators.yaml`.
2. Run `uv run clipper check-config`.
3. Run `uv run clipper resolve`. This step depends on CLP-22, which isn't built yet.
