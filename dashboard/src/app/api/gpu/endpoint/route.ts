import { NextResponse } from "next/server";
import { hasMachineSecret } from "@/lib/machine-auth";
import { resolveDialerEndpoint } from "@/lib/gpu/host-registry";

export const dynamic = "force-dynamic";

/**
 * For the ViciDial bridge (agi_bridge.py): where the GPU is right now.
 * Auth: "Authorization: Bearer $GPU_ENDPOINT_TOKEN".
 * Returns { gpu_host, supervisor_port, port_map: {"10200": 41235, ...} }.
 */
export async function GET(request: Request) {
  if (!process.env.GPU_ENDPOINT_TOKEN?.trim()) {
    return NextResponse.json({ ok: false, error: "GPU_ENDPOINT_TOKEN is not set in Vercel." }, { status: 503 });
  }
  if (!hasMachineSecret(request, "GPU_ENDPOINT_TOKEN")) {
    return NextResponse.json({ ok: false, error: "Unauthorized." }, { status: 401 });
  }
  const endpoint = await resolveDialerEndpoint();
  if (!endpoint) {
    return NextResponse.json({ ok: false, error: "No GPU address known yet." }, { status: 404 });
  }
  return NextResponse.json({ ok: true, ...endpoint });
}
