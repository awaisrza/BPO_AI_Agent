import { NextResponse } from "next/server";
import { requireOrg } from "@/lib/api-auth";
import { createAdminClient } from "@/lib/supabase/admin";
import { isBuiltinVoice } from "@/lib/voices";

export const dynamic = "force-dynamic";

type RouteParams = { params: Promise<{ id: string }> };

/** Delete an uploaded voice. Campaigns using it go back to the default voice. */
export async function DELETE(_request: Request, { params }: RouteParams) {
  const { id } = await params;
  if (isBuiltinVoice(id)) {
    return NextResponse.json({ error: "Built-in voices can't be deleted." }, { status: 400 });
  }
  const auth = await requireOrg();
  if (!auth.ok) return auth.response;
  const admin = createAdminClient();
  if (!admin) {
    return NextResponse.json({ error: "SUPABASE_SERVICE_ROLE_KEY is not set on the server." }, { status: 503 });
  }

  const orgId = auth.ctx.org.id;
  const { data: row } = await admin
    .from("voice_samples")
    .select("id, storage_path")
    .eq("id", id)
    .eq("org_id", orgId)
    .maybeSingle();
  if (!row) return NextResponse.json({ error: "Voice not found." }, { status: 404 });

  const { data: users } = await admin
    .from("campaigns")
    .update({ voice_id: null })
    .eq("org_id", orgId)
    .eq("voice_id", id)
    .select("id");

  await admin.from("voice_samples").delete().eq("id", id).eq("org_id", orgId);
  await admin.storage.from("voice-samples").remove([row.storage_path]);

  // Re-record the affected campaigns' lines in the default voice.
  for (const c of users ?? []) {
    await admin.rpc("request_voice_library_build", { p_campaign_id: c.id });
  }

  return NextResponse.json({ ok: true, campaignsReset: users?.length ?? 0 });
}
