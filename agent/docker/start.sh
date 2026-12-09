#!/usr/bin/env bash
# Container entrypoint: settings -> SSH -> supervisor + voice library builder -> follow logs.
set -uo pipefail
cd /app/agent

echo "=== Parasite agent image build ${PARASITE_BUILD:-unknown} ==="

# 1. Settings. Pod env vars always win; /workspace/agent.env fills in the rest
#    (handy for secrets you don't want in the RunPod template).
if [ -f /workspace/agent.env ]; then
  : > .env.local
  while IFS= read -r line || [ -n "$line" ]; do
    key="${line%%=*}"
    case "$line" in ''|\#*) continue ;; esac
    # Skip keys already set on the pod so template env vars take priority.
    if [ -z "${!key+x}" ]; then printf '%s\n' "$line" >> .env.local; fi
  done < <(tr -d '\r' < /workspace/agent.env)
  echo "Using settings file /workspace/agent.env (pod env vars take priority)"
fi
export SUPERVISOR_PORT="${SUPERVISOR_PORT:-10100}"
export FLEET_MEDIA_BASE_PORT="${FLEET_MEDIA_BASE_PORT:-10200}"
export GPU_PUBLIC_HOST="${GPU_PUBLIC_HOST:-${RUNPOD_PUBLIC_IP:-${PUBLIC_IPADDR:-}}}"

# Voice sample: CHATTERBOX_REFERENCE_AUDIO, else /workspace/voice.wav, else the bundled one.
if [ -z "${CHATTERBOX_REFERENCE_AUDIO:-}" ] && [ -f /workspace/voice.wav ]; then
  export CHATTERBOX_REFERENCE_AUDIO=/workspace/voice.wav
fi

# 2. Persistent folders on the mounted volume (models + recorded lines survive restarts).
mkdir -p /workspace/.cache/huggingface /workspace/.cache/voice-lines /workspace/logs 2>/dev/null || true

# 3. SSH (RunPod / Vast inject PUBLIC_KEY) so you can log in to debug.
if [ -n "${PUBLIC_KEY:-}" ]; then
  mkdir -p /root/.ssh && chmod 700 /root/.ssh
  echo "$PUBLIC_KEY" >> /root/.ssh/authorized_keys
  chmod 600 /root/.ssh/authorized_keys
  /usr/sbin/sshd || echo "sshd failed to start (continuing)"
fi

# 4. Fleet: supervisor (+ inference pool + workers) and the voice library builder.
bash scripts/restart_fleet_supervisor.sh || echo "restart script reported a problem — see logs below"

# 5. Keep the container alive and stream logs to the provider's log viewer.
touch /tmp/supervisor.log /tmp/voice_library.log /tmp/inference_pool.log
exec tail -n 50 -F /tmp/supervisor.log /tmp/voice_library.log /tmp/inference_pool.log
