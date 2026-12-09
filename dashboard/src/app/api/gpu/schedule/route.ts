import { NextResponse } from "next/server";
import { getProfile } from "@/lib/auth";
import { getGpuOrchestratorConfig, getGpuScheduleConfig } from "@/lib/gpu/config";
import { loadGpuHost, recentGpuEvents } from "@/lib/gpu/host-registry";
import { computeDesiredState, runGpuSchedule } from "@/lib/gpu/scheduler";

export const dynamic = "force-dynamic";
export const maxDuration = 60;

async function requireAdmin() {
  const profile = await getProfile();
  if (!profile?.org_id) return null;
  if (profile.role && !["owner", "admin"].includes(profile.role)) return null;
  return profile;
}

/** GPU schedule status for Settings → GPU. */
export async function GET() {
  if (!(await requireAdmin())) {
    return NextResponse.json({ error: "Only owners/admins can view GPU status." }, { status: 403 });
  }
  const sched = getGpuScheduleConfig();
  const config = getGpuOrchestratorConfig();
  const host = await loadGpuHost({ fresh: true });
  const decision = await computeDesiredState(new Date(), host?.hold_on_until);
  return NextResponse.json({
    schedule: sched,
    configured: {
      runpodApiKey: Boolean(config?.runpodApiKey),
      podId: Boolean(host?.pod_id || config?.runpodPodId),
      templateId: Boolean(config?.runpodTemplateId),
      networkVolume: Boolean(config?.runpodNetworkVolumeId),
      cronSecret: Boolean(process.env.CRON_SECRET?.trim()),
      registryTable: host !== null,
    },
    host: host
      ? {
          provider: host.provider,
          pod_id: host.pod_id,
          public_ip: host.public_ip,
          port_map: host.port_map,
          status: host.status,
          gpu_type: host.gpu_type,
          cost_per_hr: host.cost_per_hr,
          last_check_at: host.last_check_at,
          last_action: host.last_action,
          last_error: host.last_error,
          hold_on_until: host.hold_on_until,
        }
      : null,
    decision,
    events: await recentGpuEvents(12),
  });
}

/** "Check now" button: run one scheduler pass immediately. */
export async function POST() {
  if (!(await requireAdmin())) {
    return NextResponse.json({ error: "Only owners/admins can control the GPU." }, { status: 403 });
  }
  const result = await runGpuSchedule({ manual: true });
  return NextResponse.json(result, { status: result.ok ? 200 : 500 });
}
