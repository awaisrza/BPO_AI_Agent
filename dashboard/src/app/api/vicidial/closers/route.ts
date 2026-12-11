import { NextResponse } from "next/server";
import { requireCampaign, requireOrg } from "@/lib/api-auth";
import { fetchVicidialClosers } from "@/lib/vicidial/closers";
import { resolveVicidialCreds } from "@/lib/vicidial/connection";

export async function GET(request: Request) {
  const campaignId = new URL(request.url).searchParams.get("campaignId")?.trim();
  // With a campaignId, also confirm the campaign belongs to the caller's org.
  const auth = campaignId ? await requireCampaign(campaignId) : await requireOrg();
  if (!auth.ok) return auth.response;
  const { org } = auth.ctx;

  const { baseUrl, user, pass, userGroups, configured } = resolveVicidialCreds(org);

  if (!configured) {
    return NextResponse.json(
      {
        error: "ViciDial is not connected yet. Add your dialer URL and API login under Integrations.",
        closers: [],
      },
      { status: 400 },
    );
  }

  try {
    const closers = await fetchVicidialClosers({
      baseUrl,
      user,
      pass,
      userGroups,
    });

    return NextResponse.json({ closers });
  } catch (err) {
    const message =
      err instanceof Error ? err.message : "Could not load closers from ViciDial.";
    if (message.includes("NO LOGGED IN AGENTS")) {
      return NextResponse.json({ closers: [] });
    }
    return NextResponse.json({ error: message, closers: [] }, { status: 502 });
  }
}
