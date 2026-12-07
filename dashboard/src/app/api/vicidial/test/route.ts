import { NextResponse } from "next/server";
import { requireOrg } from "@/lib/api-auth";
import { resolveVicidialCreds, testVicidialConnection } from "@/lib/vicidial/connection";

type TestBody = {
  vicidial_url?: string;
  vicidial_user?: string;
  vicidial_pass?: string;
};

export async function POST(request: Request) {
  let body: TestBody = {};
  try {
    body = (await request.json()) as TestBody;
  } catch {
    body = {};
  }

  // Signed-in users only: this route makes the server call a URL the user typed.
  const auth = await requireOrg();
  if (!auth.ok) return auth.response;
  const { org } = auth.ctx;

  const creds = resolveVicidialCreds(org, {
    vicidial_url: body.vicidial_url,
    vicidial_user: body.vicidial_user,
    vicidial_pass: body.vicidial_pass || undefined,
  });

  if (!creds.configured) {
    return NextResponse.json(
      {
        error: "Enter your ViciDial server URL, API user, and API password.",
      },
      { status: 400 },
    );
  }

  try {
    const result = await testVicidialConnection(creds);
    return NextResponse.json({
      ok: true,
      message: result.message,
      agentCount: result.agentCount,
    });
  } catch (err) {
    const message =
      err instanceof Error ? err.message : "Could not connect to ViciDial.";
    return NextResponse.json({ error: message }, { status: 502 });
  }
}
