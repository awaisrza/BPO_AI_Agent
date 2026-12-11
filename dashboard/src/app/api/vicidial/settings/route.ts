import { NextResponse } from "next/server";
import { requireOrg } from "@/lib/api-auth";
import { createAdminClient } from "@/lib/supabase/admin";
import { normalizeVicidialUrl } from "@/lib/vicidial/connection";

type SaveBody = {
  vicidial_url?: string;
  vicidial_user?: string;
  vicidial_pass?: string;
};

export async function GET() {
  const auth = await requireOrg();
  if (!auth.ok) return auth.response;
  const { org } = auth.ctx;

  return NextResponse.json({
    vicidial_url: org.vicidial_url ?? "",
    vicidial_user: org.vicidial_user ?? "",
    password_set: Boolean(org.vicidial_pass),
    configured: Boolean(org.vicidial_url && org.vicidial_user && org.vicidial_pass),
  });
}

export async function PATCH(request: Request) {
  const auth = await requireOrg();
  if (!auth.ok) return auth.response;
  const { org } = auth.ctx;

  let body: SaveBody = {};
  try {
    body = (await request.json()) as SaveBody;
  } catch {
    return NextResponse.json({ error: "Invalid request body." }, { status: 400 });
  }

  const url = normalizeVicidialUrl(body.vicidial_url ?? "");
  const user = body.vicidial_user?.trim() ?? "";
  if (!url || !user) {
    return NextResponse.json({ error: "Server URL and API user are required." }, { status: 400 });
  }

  const update: Record<string, string> = {
    vicidial_url: url,
    vicidial_user: user,
  };
  if (body.vicidial_pass?.trim()) {
    update.vicidial_pass = body.vicidial_pass.trim();
  } else if (!org.vicidial_pass) {
    return NextResponse.json({ error: "API password is required the first time." }, { status: 400 });
  }

  // Own-org update: RLS ("Admins update own org") allows it with the user's session.
  // The service-role client is only a fallback for projects with older policies;
  // org.id always comes from the caller's own profile.
  const { data: updated, error } = await auth.ctx.supabase
    .from("organizations")
    .update(update)
    .eq("id", org.id)
    .select("id");
  if (error || !updated?.length) {
    const admin = createAdminClient();
    if (!admin) {
      return NextResponse.json(
        { error: error?.message ?? "Could not save ViciDial settings." },
        { status: 500 },
      );
    }
    const { error: adminError } = await admin.from("organizations").update(update).eq("id", org.id);
    if (adminError) {
      return NextResponse.json({ error: adminError.message }, { status: 500 });
    }
  }

  return NextResponse.json({ ok: true });
}
