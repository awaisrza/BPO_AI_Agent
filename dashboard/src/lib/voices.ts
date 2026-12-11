/**
 * Voices a campaign can speak with.
 *
 * Built-in voices ship inside the GPU image (agent/app/voices.py BUILTIN_VOICES —
 * keep the ids in step). Uploaded voices live in the voice_samples table and the
 * private "voice-samples" storage bucket.
 */

export type VoiceOption = {
  id: string;
  name: string;
  description: string;
  builtin: boolean;
  /** Short-lived signed URL for playback (uploaded voices only). */
  url?: string | null;
  created_at?: string;
};

export const BUILTIN_VOICES: VoiceOption[] = [
  {
    id: "builtin:benu_v5",
    name: "Benu v5 — Confident",
    description: "Pro cold-caller energy: brighter, faster, more pitch movement.",
    builtin: true,
  },
  {
    id: "builtin:benu_v3",
    name: "Benu v3 — Lively",
    description: "Strong pitch movement, tighter pauses.",
    builtin: true,
  },
  {
    id: "builtin:benu_v2",
    name: "Benu v2 — Livelier",
    description: "Moderate pitch movement, tighter pauses.",
    builtin: true,
  },
  {
    id: "builtin:original",
    name: "Benu — Original",
    description: "The original sample.",
    builtin: true,
  },
];

export const MAX_VOICE_BYTES = 20 * 1024 * 1024;

export function isBuiltinVoice(id: string | null | undefined): boolean {
  return Boolean(id && id.startsWith("builtin:"));
}

export type WavInfo = { ok: true; durationMs: number } | { ok: false; error: string };

/** Check the bytes are a PCM WAV a voice can be cloned from (3–60 s). */
export function inspectWav(buf: Uint8Array): WavInfo {
  const text = (a: number, b: number) => String.fromCharCode(...buf.subarray(a, b));
  if (buf.length < 44 || text(0, 4) !== "RIFF" || text(8, 12) !== "WAVE") {
    return { ok: false, error: "Upload a .wav file (other formats aren't supported yet)." };
  }
  if (buf.length > MAX_VOICE_BYTES) {
    return { ok: false, error: "File is over 20 MB. Trim it to 10–30 seconds." };
  }
  const view = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  let pos = 12;
  let byteRate = 0;
  let dataBytes = 0;
  while (pos + 8 <= buf.length) {
    const id = text(pos, pos + 4);
    const size = view.getUint32(pos + 4, true);
    if (id === "fmt " && pos + 16 <= buf.length) {
      byteRate = view.getUint32(pos + 16, true);
    } else if (id === "data") {
      dataBytes = Math.min(size, buf.length - pos - 8);
      break;
    }
    pos += 8 + size + (size % 2);
  }
  if (!byteRate || !dataBytes) {
    return { ok: false, error: "This WAV file looks damaged (no audio data found)." };
  }
  const durationMs = Math.round((dataBytes / byteRate) * 1000);
  if (durationMs < 3000) {
    return { ok: false, error: "Sample is too short — use 10–30 seconds of clear speech." };
  }
  if (durationMs > 60000) {
    return { ok: false, error: "Sample is over 60 seconds — trim it to 10–30 seconds." };
  }
  return { ok: true, durationMs };
}
