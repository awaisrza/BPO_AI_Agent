# Parasite GPU agent image (fleet supervisor + bot workers + inference pool + voice library).
#
# Built by .github/workflows/gpu-image.yml and pushed to
#   ghcr.io/awaisrza/parasite-agent:<branch>   (e.g. :v2, :main)
#   ghcr.io/awaisrza/parasite-agent:<git sha>
#
# Run on any NVIDIA GPU host (RunPod, Vast, …):
#   - expose TCP 10100 (supervisor) and 10200-10205 (one per bot)
#   - mount persistent storage at /workspace (models, voice-line cache, logs)
#   - settings as env vars, or a file at /workspace/agent.env (see docker/README.md)
#
# chatterbox-tts pins torch 2.6.0 (CUDA 12.4) and pipecat-ai >= 1.3 needs Python >= 3.11,
# so the base is the official PyTorch 2.6 / CUDA 12.4 image (Python 3.11, torch preinstalled).
# Versions are pinned by requirements-gpu.lock (tested install: Python 3.11, all app modules import).
FROM pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/workspace/.cache/huggingface \
    AUDIO_LIBRARY_DIR=/workspace/.cache/voice-lines \
    VOICE_BACKEND=chatterbox \
    SUPERVISOR_PORT=10100 \
    FLEET_MEDIA_BASE_PORT=10200

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential git curl ca-certificates ffmpeg portaudio19-dev \
        openssh-server iproute2 psmisc procps tini \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/sshd

WORKDIR /app/agent

# Dependencies first so code-only changes reuse this (large) layer.
# pkuseg (via chatterbox) builds from source and needs numpy + cython at build time.
# Chatterbox Turbo (chatterbox.tts_turbo) first shipped in chatterbox-tts 0.1.6. Its
# declared pins (numpy<1.26, gradio for the demo UI) clash with the lock, so it's
# installed on its own, plus the two libraries Turbo itself imports.
COPY requirements.txt requirements-gpu.txt requirements-gpu.lock ./
RUN python -m pip install --upgrade pip setuptools wheel \
    && python -m pip install -c requirements-gpu.lock numpy cython \
    && python -m pip install --no-build-isolation -c requirements-gpu.lock pkuseg \
    && python -m pip install -r requirements-gpu.txt -c requirements-gpu.lock \
    && python -m pip install --no-deps chatterbox-tts==0.1.6 \
    && python -m pip install -c requirements-gpu.lock pyloudnorm omegaconf \
    && python -c "import torch, chatterbox, pipecat, faster_whisper; from chatterbox.tts_turbo import ChatterboxTurboTTS; print('deps ok', torch.__version__)"

COPY . .
RUN chmod +x docker/start.sh scripts/*.sh \
    && python -c "import app.pipeline, app.fleet_supervisor, app.inference_pool, app.voice_library_builder; print('app ok')"

ARG GIT_SHA=unknown
ENV PARASITE_BUILD=${GIT_SHA}

EXPOSE 22 10100 10200 10201 10202 10203 10204 10205

HEALTHCHECK --interval=30s --timeout=5s --start-period=300s --retries=3 \
    CMD curl -fs "http://127.0.0.1:${SUPERVISOR_PORT:-10100}/health" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/app/agent/docker/start.sh"]
