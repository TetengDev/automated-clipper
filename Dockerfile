# syntax=docker/dockerfile:1
# Node LTS for the Remotion renderer (render/). Only the node binary + bundled npm are
# copied into the Python image below.
FROM node:24.22.2-bookworm-slim@sha256:01d566e8d94d8c619591d78652babfccd3c6992a3dffa9ed5ab39e11cf6c70e9 AS node

FROM node AS render-deps
WORKDIR /app/render
COPY render/package.json render/package-lock.json ./
# Runtime deps only (no typescript/vitest), then fetch Remotion's pinned
# chrome-headless-shell into node_modules/.remotion at build time (the container's root
# filesystem is read-only at runtime, and renders must not hit the network).
# --ignore-scripts: no dependency lifecycle scripts at build time (only esbuild has one, a
# binary self-check; its platform binary comes from the optional dependency anyway).
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund \
    && npx --no-install remotion browser ensure \
    && npm cache clean --force

# Claude Code CLI for `selector: claude_cli` (CLP-81), pinned. --ignore-scripts: its
# postinstall only copies the native binary out of the platform package, which is done here
# instead; only that binary goes into the image (it needs no Node.js at runtime).
FROM node AS claude-cli
RUN npm install --prefix /cli --ignore-scripts --no-audit --no-fund \
        @anthropic-ai/claude-code@2.1.295 \
    && cp "/cli/node_modules/@anthropic-ai/claude-code-linux-$(node -p process.arch)/claude" /claude \
    && /claude --version

FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

COPY --from=ghcr.io/astral-sh/uv:0.11.31@sha256:ecd4de2f060c64bea0ff8ecb182ddf46ba3fcccdc8a60cfdbaf20d1a047d7437 /uv /usr/local/bin/uv

# ffmpeg/tini for the pipeline; the lib* packages are the shared libraries Chrome
# headless shell needs on Debian (https://www.remotion.dev/docs/miscellaneous/linux-dependencies);
# libegl1/libgles2 (GL loader stubs) are linked by mediapipe even on its CPU path.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg ca-certificates tini fonts-dejavu-core fonts-noto-color-emoji \
        libnss3 libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 libgbm1 libasound2 \
        libxrandr2 libxkbcommon0 libxfixes3 libxcomposite1 libxdamage1 \
        libpango-1.0-0 libcairo2 libcups2 libegl1 libgles2 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=claude-cli /claude /usr/local/bin/claude

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    CLIPPER_RENDER_DIR=/app/render \
    # Channel icons for the commentary Shorts' watermark and end card (CLP-148a).
    CLIPPER_BRAND_DIR=/app/assets/brand \
    # Deno (yt-dlp[pin-deno] wheel, /opt/venv/bin/deno) solves YouTube's player challenges.
    # yt-dlp counts any Deno stderr as a failed solve, so: cache on the tmpfs (the rootfs is
    # read-only; Deno 2.9.8 tolerates that silently, later versions might warn), and no
    # update check notice.
    DENO_DIR=/tmp/deno \
    DENO_NO_UPDATE_CHECK=1 \
    # yt-dlp's cache (solved player signatures) on the tmpfs too: ~/.cache is read-only.
    # Passed as --cache-dir, not XDG_CACHE_HOME, so no other tool's cache moves.
    CLIPPER_YTDLP_CACHE_DIR=/tmp/yt-dlp

WORKDIR /app

# Dependencies first for layer caching.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY --from=render-deps /app/render/node_modules ./render/node_modules
COPY render/package.json render/package-lock.json render/remotion.config.ts render/tsconfig.json ./render/
COPY render/schema ./render/schema
COPY render/src ./render/src
COPY assets/brand ./assets/brand

COPY src ./src
# Kokoro TTS (CLP-147): the package and espeak-ng come as wheels; the model files are not
# baked in, the first voicing fetches them into $CLIPPER_MODELS_DIR/kokoro (pinned SHA256).
# espeak-ng is copied to a temp dir and loaded from there, so the synth child's TMPDIR is
# on the data volume (<job media>/.tts_tmp), never the noexec /tmp tmpfs.
RUN uv sync --locked --no-dev \
    && python -I -c "import cv2, scenedetect, mediapipe.tasks.python.vision, kokoro_onnx, espeakng_loader"

RUN useradd --create-home --uid 10001 clipper \
    && mkdir -p /app/data /app/output /app/config \
    && chown -R clipper:clipper /app/data /app/output
USER clipper

ENTRYPOINT ["tini", "--", "clipper"]
CMD ["--help"]
