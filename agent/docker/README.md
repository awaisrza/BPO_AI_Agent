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

## Automatic start/stop (v2 scheduler)

Once this is set up you no longer copy IPs/ports anywhere: the dashboard starts the
GPU before calling hours, stops it when nothing needs it, deploys a new pod when the
old one is dead or can't resume, and tells the dialer where the GPU is.

1. Supabase → SQL editor → run `dashboard/supabase/add-gpu-hosts.sql`.
2. Vercel env vars (Production + Preview):

   | Variable | Value |
   | --- | --- |
   | `RUNPOD_API_KEY` | RunPod → Settings → API Keys (read/write) |
   | `RUNPOD_TEMPLATE_ID` | id of the template above (Templates page) |
   | `RUNPOD_NETWORK_VOLUME_ID` | id of the network volume (Storage page) |
   | `RUNPOD_POD_ID` | optional: an existing pod to start with |
   | `RUNPOD_GPU_TYPES` | optional, in order of preference, e.g. `NVIDIA RTX A5000,NVIDIA L4,NVIDIA RTX 4090` |
   | `RUNPOD_CLOUD_TYPE` | optional: `SECURE` (default), `COMMUNITY` or `ALL` |
   | `CRON_SECRET` | any long random string |
   | `GPU_ENDPOINT_TOKEN` | another long random string (for the dialer) |
   | `GPU_SCHEDULE_ENABLED` | `true` |

   Optional knobs: `GPU_SCHEDULE_LEAD_MIN` (10), `GPU_IDLE_GRACE_MIN` (15),
   `GPU_REPLACE_AFTER_MIN` (10), `GPU_AUTO_REPLACE` (`false` to disable),
   `GPU_OFF_MODE` (`stop` keeps the pod, `terminate` deletes it — cheapest, needs the
   network volume), `GPU_MANUAL_HOLD_MIN` (120: a campaign Run outside hours keeps
   the GPU on this long).
3. GitHub → repo Settings → Secrets → Actions: `DASHBOARD_URL` and `CRON_SECRET`
   (the `GPU schedule` workflow calls the scheduler every 5 minutes).
4. Dialer: in `/etc/ai-fronter/agent_port_map.json` add `dashboard_url` and
   `dashboard_token` (= `GPU_ENDPOINT_TOKEN`). See `agent_port_map.example.json`.
5. Calling hours come from Settings → Organization (e.g. `Mon–Fri 9am–5pm`).
   Settings → GPU shows what the scheduler sees and has a **Check now** button.
