import { NextResponse } from "next/server";
import { getProfile } from "@/lib/auth";
import { getGpuOrchestratorConfig, getGpuScheduleConfig } from "@/lib/gpu/config";
import { loadGpuHost, recentGpuEvents } from "@/lib/gpu/host-registry";
import {
  bringRunPodUp,
  computeDesiredState,
  holdGpuOn,
  runGpuSchedule,
  scheduleEnabled,
  setScheduleEnabled,
  stopGpuNow,
  updateGpuImage,
} from "@/lib/gpu/scheduler";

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
    schedule: { ...sched, enabled: scheduleEnabled(host), envEnabled: sched.enabled },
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

type ControlBody = { action?: "check" | "enable" | "disable" | "keep_on" | "stop" | "update"; minutes?: number };

/**
 * Settings → GPU buttons:
 *   check    — run one scheduler pass now
 *   enable / disable — turn the auto schedule on or off (no redeploy)
 *   keep_on  — start the GPU if needed and keep it on for `minutes` (default 120)
 *   stop     — stop the GPU now
 *   update   — restart the GPU on the newest agent build (like RunPod Edit Pod → Save)
 */
export async function POST(request: Request) {
  if (!(await requireAdmin())) {
    return NextResponse.json({ error: "Only owners/admins can control the GPU." }, { status: 403 });
  }
  const body = ((await request.json().catch(() => ({}))) ?? {}) as ControlBody;
  const action = body.action ?? "check";
  try {
    if (action === "enable" || action === "disable") {
      await setScheduleEnabled(action === "enable");
      const result = await runGpuSchedule({ manual: true });
      return NextResponse.json({
        ...result,
        detail: `Auto schedule ${action === "enable" ? "on" : "off"}. ${result.detail}`,
      });
    }
    if (action === "keep_on") {
      const minutes = Math.min(Math.max(Number(body.minutes) || 120, 15), 12 * 60);
      await holdGpuOn(minutes);
      const config = getGpuOrchestratorConfig();
      if (!config?.runpodApiKey) {
        return NextResponse.json({ ok: false, detail: "RUNPOD_API_KEY missing." }, { status: 500 });
      }
      const up = await bringRunPodUp(config, `kept on from the dashboard for ${minutes} min`);
      const status = await runGpuSchedule({ manual: true });
      return NextResponse.json({
        ok: true,
        action: up.action,
        detail: `GPU kept on for ${minutes} min. ${up.action === "none" ? status.detail : up.detail}`,
      });
    }
    if (action === "update") {
      const result = await updateGpuImage();
      return NextResponse.json(result, { status: result.ok ? 200 : 500 });
    }
    if (action === "stop") {
      const result = await stopGpuNow();
      return NextResponse.json(result, { status: result.ok ? 200 : 500 });
    }
    const result = await runGpuSchedule({ manual: true });
    return NextResponse.json(result, { status: result.ok ? 200 : 500 });
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    const hint = /schedule_enabled/.test(message)
      ? " Run dashboard/supabase/add-gpu-hosts.sql again in Supabase (it adds the new column)."
      : "";
    return NextResponse.json({ ok: false, detail: message + hint }, { status: 500 });
  }
}
