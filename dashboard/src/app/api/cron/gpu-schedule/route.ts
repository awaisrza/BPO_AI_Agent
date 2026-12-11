import { NextResponse } from "next/server";
import { hasMachineSecret } from "@/lib/machine-auth";
import { runGpuSchedule } from "@/lib/gpu/scheduler";

export const dynamic = "force-dynamic";
export const maxDuration = 60;

/**
 * Called every ~5 minutes by a cron (GitHub Actions or Vercel Cron) with
 * "Authorization: Bearer $CRON_SECRET". Turns the GPU on/off for calling hours
 * and replaces a dead pod. Add ?dry=1 to see the decision without acting.
 */
async function handle(request: Request) {
  if (!process.env.CRON_SECRET?.trim()) {
    return NextResponse.json({ ok: false, error: "CRON_SECRET is not set in Vercel." }, { status: 503 });
  }
  if (!hasMachineSecret(request, "CRON_SECRET")) {
    return NextResponse.json({ ok: false, error: "Unauthorized." }, { status: 401 });
  }
  const dryRun = new URL(request.url).searchParams.get("dry") === "1";
  const result = await runGpuSchedule({ dryRun });
  return NextResponse.json(result, { status: result.ok ? 200 : 500 });
}

export const GET = handle;
export const POST = handle;
