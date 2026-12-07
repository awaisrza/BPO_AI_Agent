import { createClient } from "@/lib/supabase/server";
import { isSupabaseConfigured } from "@/lib/supabase/config";
import { bootstrapUserProfile } from "@/lib/bootstrap-profile";
import type { OrganizationRow, ProfileRow } from "@/lib/types/database";
export async function getSessionUser() {
  if (!isSupabaseConfigured()) return null;

  try {
    const supabase = await createClient();
    const {
      data: { user },
    } = await supabase.auth.getUser();
    return user;
  } catch {
    return null;
  }
}

export async function getProfile(): Promise<ProfileRow | null> {
  if (!isSupabaseConfigured()) return null;

  try {
    const supabase = await createClient();
    const {
      data: { user },
    } = await supabase.auth.getUser();
    if (!user) return null;

    const { data, error } = await supabase
      .from("profiles")
      .select("id, org_id, email, name, role")
      .eq("id", user.id)
      .maybeSingle();

    if (error) return null;
    return data;
  } catch {
    return null;
  }
}

/** Create org + profile for accounts that exist in auth but not in profiles. */
export async function ensureUserProfile(): Promise<string | null> {
  const user = await getSessionUser();
  if (!user) return null;

  const existing = await getProfile();
  if (existing?.org_id) {
    const org = await getOrganization();
    if (org) return existing.org_id;
  }

  try {
    const supabase = await createClient();
    const result = await bootstrapUserProfile(user, supabase);
    return result.orgId;
  } catch {
    return null;
  }
}
export async function getOrganization(): Promise<OrganizationRow | null> {
  const profile = await getProfile();
  if (!profile) return null;

  const supabase = await createClient();
  const { data, error } = await supabase
    .from("organizations")
    .select(
      "id, name, plan, vicidial_url, vicidial_user, vicidial_pass, transfer_preset",
    )
    .eq("id", profile.org_id)
    .maybeSingle();

  if (error || !data) return null;
  return data;
}

export type OrgSummary = {
  name: string;
  plan: string;
  botsIncluded: number;
  botsActive: number;
  pilot: boolean;
};

export const DEFAULT_ORG_SUMMARY: OrgSummary = {
  name: "My Call Center",
  plan: "pilot",
  botsIncluded: 10,
  botsActive: 0,
  pilot: true,
};

export async function getOrgSummary(): Promise<OrgSummary | null> {
  if (!isSupabaseConfigured()) return null;

  try {
    let org = await getOrganization();
    if (!org) {
      await ensureUserProfile();
      org = await getOrganization();
    }
    if (!org) return null;

    const supabase = await createClient();
    const { count, error: botsError } = await supabase
      .from("bots")
      .select("*", { count: "exact", head: true });

    return {
      name: org.name,
      plan: org.plan,
      botsIncluded: org.bots_included ?? 10,
      botsActive: botsError ? 0 : (count ?? 0),
      pilot: org.plan === "pilot",
    };
  } catch {
    return null;
  }
}
