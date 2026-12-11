import { createHash, randomUUID } from "node:crypto";
import { NextResponse } from "next/server";
import { requireOrg } from "@/lib/api-auth";
import { createAdminClient } from "@/lib/supabase/admin";
import { BUILTIN_VOICES, MAX_VOICE_BYTES, inspectWav, type VoiceOption } from "@/lib/voices";

export const dynamic = "force-dynamic";
export const maxDuration = 60;

const BUCKET = "voice-samples";
const NOT_INSTALLED =
  "Voice uploads aren't set up yet. Run dashboard/supabase/add-voice-samples.sql in the Supabase SQL editor.";

function missingSchema(err: { code?: string; message?: string } | null): boolean {
  if (!err) return false;
  return (
    err.code === "42P01" ||
    err.code === "PGRST205" ||
    /voice_samples/.test(err.message ?? "")
  );
}

/** Built-in voices + this org's uploaded samples (with short-lived playback URLs). */
export async function GET() {
  const auth = await requireOrg();
  if (!auth.ok) return auth.response;

  const { data, error } = await auth.ctx.supabase
    .from("voice_samples")
    .select("id, name, storage_path, duration_ms, created_at")
    .eq("org_id", auth.ctx.org.id)
    .order("created_at", { ascending: false });

  if (missingSchema(error)) {
    return NextResponse.json({ voices: BUILTIN_VOICES, uploads: "not_installed", message: NOT_INSTALLED });
  }
  if (error) return NextResponse.json({ error: error.message }, { status: 500 });

  const admin = createAdminClient();
  const uploaded: VoiceOption[] = [];
  for (const row of data ?? []) {
    let url: string | null = null;
    if (admin) {
      const signed = await admin.storage.from(BUCKET).createSignedUrl(row.storage_path, 3600);
      url = signed.data?.signedUrl ?? null;
    }
    const secs = Math.round((row.duration_ms ?? 0) / 1000);
    uploaded.push({
      id: row.id,
      name: row.name,
      description: secs ? `Uploaded · ${secs}s` : "Uploaded",
      builtin: false,
      url,
      created_at: row.created_at,
    });
  }
  return NextResponse.json({ voices: [...BUILTIN_VOICES, ...uploaded], uploads: "ok" });
}

/** Upload a WAV voice sample (multipart: file, name). */
export async function POST(request: Request) {
  const auth = await requireOrg();
  if (!auth.ok) return auth.response;
  const admin = createAdminClient();
  if (!admin) {
    return NextResponse.json({ error: "SUPABASE_SERVICE_ROLE_KEY is not set on the server." }, { status: 503 });
  }

  let form: FormData;
  try {
    form = await request.formData();
  } catch {
    return NextResponse.json({ error: "Send the file as a form upload." }, { status: 400 });
  }
  const file = form.get("file");
  const name = String(form.get("name") ?? "").trim().slice(0, 80);
  if (!(file instanceof File)) {
    return NextResponse.json({ error: "Choose a .wav file to upload." }, { status: 400 });
  }
  if (!name) return NextResponse.json({ error: "Give the voice a name." }, { status: 400 });
  if (file.size > MAX_VOICE_BYTES) {
    return NextResponse.json({ error: "File is over 20 MB. Trim it to 10–30 seconds." }, { status: 413 });
  }

  const bytes = new Uint8Array(await file.arrayBuffer());
  const info = inspectWav(bytes);
  if (!info.ok) return NextResponse.json({ error: info.error }, { status: 400 });

  const id = randomUUID();
  const orgId = auth.ctx.org.id;
  const storagePath = `${orgId}/${id}.wav`;
  const sha256 = createHash("sha256").update(bytes).digest("hex");

  const { error: upErr } = await admin.storage
    .from(BUCKET)
    .upload(storagePath, bytes, { contentType: "audio/wav", upsert: false });
  if (upErr) {
    const msg = /bucket/i.test(upErr.message) ? NOT_INSTALLED : upErr.message;
    return NextResponse.json({ error: msg }, { status: 500 });
  }

  const { error: rowErr } = await admin.from("voice_samples").insert({
    id,
    org_id: orgId,
    name,
    storage_path: storagePath,
    sha256,
    bytes: bytes.length,
    duration_ms: info.durationMs,
  });
  if (rowErr) {
    await admin.storage.from(BUCKET).remove([storagePath]);
    const msg = missingSchema(rowErr) ? NOT_INSTALLED : rowErr.message;
    return NextResponse.json({ error: msg }, { status: 500 });
  }

  return NextResponse.json({ ok: true, id, name, duration_ms: info.durationMs });
}
