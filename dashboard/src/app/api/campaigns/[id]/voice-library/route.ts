import { NextResponse } from "next/server";
import { requireCampaign } from "@/lib/api-auth";
import { isSupabaseConfigured } from "@/lib/supabase/config";

type RouteParams = { params: Promise<{ id: string }> };

const JOB_SELECT =
  "status, generation, voice_id, total_lines, ready_lines, new_lines, error, requested_at, started_at, finished_at, updated_at";

const NOT_INSTALLED =
  "Audio library is not set up in Supabase yet. Run dashboard/supabase/add-voice-library.sql in the Supabase SQL editor.";

function isMissingSchema(err: { code?: string; message?: string } | null): boolean {
  if (!err) return false;
  // 42P01 undefined table, 42883 undefined function, PGRST202/PGRST205 not in schema cache.
  return (
    err.code === "42P01" ||
    err.code === "42883" ||
    err.code === "PGRST202" ||
    err.code === "PGRST205" ||
    /voice_library_jobs|request_voice_library_build/.test(err.message ?? "")
  );
}

/** Audio library build status for one campaign. */
export async function GET(_request: Request, { params }: RouteParams) {
  if (!isSupabaseConfigured()) {
    return NextResponse.json({ error: "Supabase is not configured." }, { status: 503 });
  }
  const { id } = await params;
  const auth = await requireCampaign(id);
  if (!auth.ok) return auth.response;

  const { data, error } = await auth.ctx.supabase
    .from("voice_library_jobs")
    .select(JOB_SELECT)
    .eq("campaign_id", id)
    .maybeSingle();

  if (isMissingSchema(error)) {
    return NextResponse.json({ status: "not_installed", message: NOT_INSTALLED });
  }
  if (error) {
    return NextResponse.json({ error: error.message }, { status: 500 });
  }
  if (!data) {
    return NextResponse.json({ status: "none" });
  }
  return NextResponse.json(data);
}

/** Queue (or re-queue) recording of this campaign's script lines. */
export async function POST(_request: Request, { params }: RouteParams) {
  if (!isSupabaseConfigured()) {
    return NextResponse.json({ error: "Supabase is not configured." }, { status: 503 });
  }
  const { id } = await params;
  const auth = await requireCampaign(id);
  if (!auth.ok) return auth.response;

  const { data, error } = await auth.ctx.supabase.rpc("request_voice_library_build", {
    p_campaign_id: id,
  });

  if (isMissingSchema(error)) {
    return NextResponse.json({ status: "not_installed", message: NOT_INSTALLED }, { status: 501 });
  }
  if (error) {
    return NextResponse.json({ error: error.message }, { status: 500 });
  }
  return NextResponse.json(data ?? { status: "queued" });
}
