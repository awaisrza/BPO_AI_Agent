# Audio library (v2)

Bots no longer generate their script on the GPU for every start. Each line the bot can say
(greeting, pitch, questions, knowledge-base answers, fallbacks) is recorded **once**, stored in
Supabase, and played back instantly. The GPU only speaks lines that are not in the library.

## Flow

1. **Save a campaign** in the dashboard → a build job is queued (`voice_library_jobs`).
2. **GPU builder** (`agent/run_voice_library_builder.py`, started by
   `scripts/restart_fleet_supervisor.sh`) picks up the job, records only the missing lines through
   the inference pool and uploads them to the private `voice-lines` bucket.
   If the GPU is off, the job waits in the queue.
3. **Bots** load the clips at startup (Supabase → local disk cache). Lines still missing are
   recorded at startup as before and written back to the library.

The campaign editor's **Overview** tab shows the status: *Waiting for GPU → Recording → Ready*.

## Storage

| What | Where |
|---|---|
| Clips | Storage bucket `voice-lines`: `{org_id}/{voice_id}/{line_key}.wav` (16 kHz, 16-bit mono, ~32 KB/s) |
| Manifest | Table `voice_lines` (unique on `org_id, line_key`) |
| Local copy | `agent/.cache/voice-lines/` (override with `AUDIO_LIBRARY_DIR`) |

`line_key` hashes the voice settings and the exact text, so a sentence shared by two campaigns
is recorded once, and changing the voice (reference WAV) or Chatterbox settings creates new
clips automatically.

## Setup (once)

1. Supabase → SQL editor → run `dashboard/supabase/add-voice-library.sql`.
2. GPU host: `git pull`, then `bash scripts/restart_fleet_supervisor.sh`
   (log: `/tmp/voice_library.log`).

## Settings

| Env var | Default | Meaning |
|---|---|---|
| `AUDIO_LIBRARY_ENABLED` | `true` | Turn the library off entirely |
| `AUDIO_VOICE_ID` | hash of reference WAV | Name the voice explicitly |
| `AUDIO_LIBRARY_DIR` | `agent/.cache/voice-lines` | Local clip cache |
| `VOICE_LIBRARY_POLL_SEC` | `10` | How often the builder checks the queue |
| `VOICE_LIBRARY_POOL_WAIT_SEC` | `300` | Wait this long for the inference pool before loading Chatterbox locally |

## Manual commands (GPU host)

```bash
python run_voice_library_builder.py --campaign <campaign-uuid>   # record one campaign now
python run_voice_library_builder.py --once                       # drain the queue and exit
```
