# GPU agent container

Every push to `main` or `v2` that changes `agent/` builds a ready-to-run image
(GitHub → Actions → "GPU agent image", ~20–30 min first time, a few minutes after):

```
ghcr.io/awaisrza/parasite-agent:v2        # latest v2
ghcr.io/awaisrza/parasite-agent:sha-1a2b3c4   # exact commit (for rollbacks)
```

A new GPU no longer needs `git clone` / `pip install`: start the image and the
supervisor, inference pool, bot workers and voice-library builder come up by themselves.

## One-time: let RunPod pull the private image

1. GitHub → your avatar → Settings → Developer settings → Personal access tokens →
   **Fine-grained** or **classic** with only `read:packages`. Copy it.
2. RunPod → Settings → **Container Registry Auth** → Add:
   registry `ghcr.io`, username `awaisrza`, password = that token.

## RunPod template (create once, reuse for every pod)

RunPod → Templates → New Template:

| Field | Value |
|---|---|
| Container image | `ghcr.io/awaisrza/parasite-agent:v2` |
| Registry credentials | the ghcr.io entry above |
| Container disk | 30 GB |
| Volume mount path | `/workspace` |
| Expose TCP ports | `22, 10100, 10200, 10201, 10202, 10203, 10204, 10205` |
| Env vars | see below |

Env vars (non-secret ones can go in the template; put secrets in
`/workspace/agent.env` on the volume instead if you prefer — pod env vars win):

```
VOICE_BACKEND=chatterbox
SUPERVISOR_PORT=10100
FLEET_MEDIA_BASE_PORT=10200
NEXT_PUBLIC_SUPABASE_URL=...
SUPABASE_SERVICE_ROLE_KEY=...
GOOGLE_API_KEY=...
GPU_SUPERVISOR_SECRET=...
```

`GPU_PUBLIC_HOST` is filled in automatically from RunPod's `RUNPOD_PUBLIC_IP`.
Custom voice: upload a 10–20 s WAV to `/workspace/voice.wav` (otherwise the bundled
`models/benu.wav` is used).

## Each new pod

1. Deploy from the template (any GPU with ≥ 24 GB), attach the network volume.
2. Open the pod **Logs** — the start script prints the public IP/ports and the exact
   `GPU_SUPERVISOR_URL` for Vercel, plus the address for the dialer bridge.
3. First start downloads the AI models to `/workspace/.cache` (a few minutes);
   later starts reuse them.

## Updating code

Push to `v2` → wait for the Action to finish → RunPod: pod menu → **Restart** isn't
enough (it keeps the old image); use **Edit Pod → Save** (re-pulls `:v2`) or
deploy a new pod from the template. To roll back, set the image to an older
`:sha-…` tag.
