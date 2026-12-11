import { NextResponse } from "next/server";
import type { User } from "@supabase/supabase-js";
import { bootstrapUserProfile } from "@/lib/bootstrap-profile";
import { createAdminClient } from "@/lib/supabase/admin";
import { isSupabaseConfigured } from "@/lib/supabase/config";
import { createClient } from "@/lib/supabase/server";
import type { OrganizationRow } from "@/lib/types/database";

/**
 * Server-side auth for API routes.
 *
 * Every API route calls `requireOrg()` (or `requireCampaign()`) first. The org is
 * ALWAYS the logged-in user's own org, resolved from their profile. There is no
 * fallback to "some other org" — that used to leak one BPO's dialer settings to
 * anyone who opened the dashboard URL.
 */

export type SessionSupabase = Awaited<ReturnType<typeof createClient>>;

export type OrgContext = {
  user: User;
  supabase: SessionSupabase;
  org: OrganizationRow;
};

export type AuthResult<T> = { ok: true; ctx: T } | { ok: false; response: NextResponse };

const ORG_SELECT =
  "id, name, plan, vicidial_url, vicidial_user, vicidial_pass, transfer_preset";

function deny(status: number, error: string): { ok: false; response: NextResponse } {
  return { ok: false, response: NextResponse.json({ error }, { status }) };
}

async function loadOrgById(
  supabase: SessionSupabase,
  orgId: string,
): Promise<OrganizationRow | null> {
  // RLS lets a user read their own org; the admin client is only a fallback for
  // projects whose policies are older. The id always comes from the user's own
  // profile, never from the request.
  const { data } = await supabase
    .from("organizations")
    .select(ORG_SELECT)
    .eq("id", orgId)
    .maybeSingle();
  if (data) return data as OrganizationRow;

  const admin = createAdminClient();
  if (!admin) return null;
  const { data: viaAdmin } = await admin
    .from("organizations")
    .select(ORG_SELECT)
    .eq("id", orgId)
    .maybeSingle();
  return (viaAdmin as OrganizationRow | null) ?? null;
}

/** The logged-in user + their own organization, or a 401/403/503 response. */
export async function requireOrg(): Promise<AuthResult<OrgContext>> {
  if (!isSupabaseConfigured()) {
    return deny(503, "Supabase is not configured.");
  }

  let supabase: SessionSupabase;
  try {
    supabase = await createClient();
  } catch (err) {
    return deny(503, err instanceof Error ? err.message : "Supabase is not configured.");
  }

  const {
    data: { user },
  } = await supabase.auth.getUser();
  if (!user) {
    return deny(401, "Sign in to continue.");
  }

  const { data: profile } = await supabase
    .from("profiles")
    .select("org_id")
    .eq("id", user.id)
    .maybeSingle();

  let orgId: string | null = profile?.org_id ?? null;
  if (!orgId) {
    // First login: create this user's own org + profile (never attach to another org).
    const boot = await bootstrapUserProfile(user, supabase);
    orgId = boot.orgId;
  }
  if (!orgId) {
    return deny(403, "Your workspace is not set up yet. Sign out and sign in again.");
  }

  const org = await loadOrgById(supabase, orgId);
  if (!org) {
    return deny(403, "Your workspace could not be loaded. Sign out and sign in again.");
  }

  return { ok: true, ctx: { user, supabase, org } };
}

export type CampaignContext = OrgContext & { campaignId: string };

/** Like `requireOrg()`, plus a 404 unless the campaign belongs to the user's org. */
export async function requireCampaign(
  campaignId: string | undefined,
): Promise<AuthResult<CampaignContext>> {
  const id = campaignId?.trim();
  if (!id) return deny(400, "Campaign id required.");

  const auth = await requireOrg();
  if (!auth.ok) return auth;

  const { data } = await auth.ctx.supabase
    .from("campaigns")
    .select("id")
    .eq("id", id)
    .eq("org_id", auth.ctx.org.id)
    .maybeSingle();
  if (!data) return deny(404, "Campaign not found.");

  return { ok: true, ctx: { ...auth.ctx, campaignId: id } };
}
