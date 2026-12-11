import { NextResponse } from "next/server";
import { requireOrg } from "@/lib/api-auth";

function slugify(name: string): string {
  return (
    name
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "") || "org"
  );
}

function sipDomain(): string {
  return process.env.SIP_EDGE_DOMAIN?.trim() || "bots.yourplatform.com";
}

function buildSipUri(agentUser: string, orgRef: string): string {
  const domain = sipDomain();
  return `sip:${agentUser.trim()}@${orgRef}.${domain}`;
}

export async function GET() {
  const domain = sipDomain();
  const auth = await requireOrg();
  if (!auth.ok) return auth.response;
  const { org } = auth.ctx;

  const orgRef = process.env.SIP_ORG_USE_UUID === "true" ? org.id : slugify(org.name);

  const { data } = await auth.ctx.supabase
    .from("bots")
    .select("id, name, vicidial_agent_user")
    .eq("org_id", org.id)
    .order("name", { ascending: true });
  const bots = (data ?? [])
    .filter((b) => (b.vicidial_agent_user ?? "").trim())
    .map((b) => ({
      id: b.id as string,
      name: b.name as string,
      agent_user: b.vicidial_agent_user!.trim(),
      sip_uri: buildSipUri(b.vicidial_agent_user!.trim(), orgRef),
    }));

  return NextResponse.json({
    domain,
    org_id: org.id,
    org_slug: slugify(org.name),
    org_ref: orgRef,
    template: `sip:{agent}@${orgRef}.${domain}`,
    example: bots[0]?.sip_uri ?? buildSipUri("6666", orgRef),
    bots,
    note: "Point each ViciDial remote agent external address at the matching SIP URI. No AGI script on the BPO server.",
  });
}
