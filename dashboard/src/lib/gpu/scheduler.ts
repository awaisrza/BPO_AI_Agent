import { createAdminClient } from "@/lib/supabase/admin";
import { mergeOrgSettings } from "@/lib/org-settings";
import {
  getGpuOrchestratorConfig,
  getGpuScheduleConfig,
  type GpuOrchestratorConfig,
} from "@/lib/gpu/config";
import {
  SUPERVISOR_INTERNAL_PORT,
  loadGpuHost,
  logGpuEvent,
  saveGpuHost,
  type GpuHostRow,
} from "@/lib/gpu/host-registry";
import {
  deployRunPodPod,
  getRunPodPod,
  publicEndpointFromPorts,
  restartRunPodPod,
  setRunPodPodImage,
  resumeRunPodPod,
  stopRunPodPod,
  terminateRunPodPod,
  type RunPodPodDetails,
} from "@/lib/gpu/runpod";
import { describeCallingWindow, isWithinCallingHours } from "@/lib/gpu/schedule";
import { gpuImageRef, imageName, latestImageDigest } from "@/lib/gpu/image";

/**
 * GPU scheduler (v2). Runs every few minutes from a cron:
 *   - GPU ON  when a campaign is running inside its org's calling hours
 *             (or a manual Run is holding it on), starting a few minutes early.
 *   - GPU OFF after a grace period once nothing needs it → no paying for idle GPUs.
 *   - Dead GPU → deploy a fresh pod from the RunPod template, switch over, and
 *     remember its new IP/ports so the dashboard and dialer follow automatically.
 * Each run makes at most one change and returns quickly (no waiting for boot).
 */

export type ScheduleDecision = {
  wantOn: boolean;
  reasons: string[];
  campaigns: { id: string; name: string; inHours: boolean; hours: string }[];
};

export type ScheduleRunResult = {
  ok: boolean;
  skipped?: string;
  decision?: ScheduleDecision;
  action: string;
  detail: string;
  host?: Partial<GpuHostRow>;
};

const RUNNING = "RUNNING";
/** Pod is booting: leave it alone, check again next run. */
const BOOTING = new Set(["PROVISIONING", "STARTING"]);

function minutesSince(iso: string | null | undefined, now: Date): number {
  if (!iso) return 0;
  return (now.getTime() - new Date(iso).getTime()) / 60_000;
}

export async function computeDesiredState(now: Date, hold?: string | null): Promise<ScheduleDecision> {
  const admin = createAdminClient();
  const reasons: string[] = [];
  const campaigns: ScheduleDecision["campaigns"] = [];
  if (!admin) return { wantOn: false, reasons: ["Supabase service key missing"], campaigns };

  const { data: running } = await admin
    .from("campaigns")
    .select("id, name, org_id")
    .eq("status", "running");
  const rows = (running ?? []) as { id: string; name: string | null; org_id: string }[];

  const orgIds = [...new Set(rows.map((r) => r.org_id))];
  const orgSettings = new Map<string, ReturnType<typeof mergeOrgSettings>>();
  if (orgIds.length) {
    const { data: orgs } = await admin.from("organizations").select("id, settings_json").in("id", orgIds);
    for (const org of (orgs ?? []) as { id: string; settings_json: unknown }[]) {
      orgSettings.set(org.id, mergeOrgSettings(org.settings_json));
    }
  }

  const { leadMinutes } = getGpuScheduleConfig();
  for (const row of rows) {
    const settings = orgSettings.get(row.org_id) ?? mergeOrgSettings(null);
    const inHours = isWithinCallingHours(settings.calling_hours, settings.timezone, now, leadMinutes);
    campaigns.push({
      id: row.id,
      name: row.name ?? row.id,
      inHours,
      hours: `${describeCallingWindow(settings.calling_hours)} (${settings.timezone})`,
    });
  }

  const active = campaigns.filter((c) => c.inHours);
  if (active.length) reasons.push(`${active.length} running campaign(s) inside calling hours`);
  else if (campaigns.length) reasons.push(`${campaigns.length} running campaign(s), all outside calling hours`);
  else reasons.push("no running campaigns");

  const holding = Boolean(hold && new Date(hold).getTime() > now.getTime());
  if (holding) reasons.push(`kept on manually until ${new Date(hold as string).toISOString()}`);

  return { wantOn: active.length > 0 || holding, reasons, campaigns };
}

async function supervisorHealthy(ip: string, port: number, secret: string): Promise<boolean> {
  const headers: Record<string, string> = {};
  if (secret) {
    headers.authorization = `Bearer ${secret}`;
    headers["x-supervisor-secret"] = secret;
  }
  try {
    const res = await fetch(`http://${ip}:${port}/health`, {
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    });
    return res.ok;
  } catch {
    return false;
  }
}

async function syncRunningCampaigns(ip: string, port: number, secret: string): Promise<number> {
  const admin = createAdminClient();
  if (!admin) return 0;
  const { data } = await admin.from("campaigns").select("id").eq("status", "running");
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (secret) {
    headers.authorization = `Bearer ${secret}`;
    headers["x-supervisor-secret"] = secret;
  }
  let synced = 0;
  for (const row of (data ?? []) as { id: string }[]) {
    try {
      const res = await fetch(`http://${ip}:${port}/sync?campaign_id=${encodeURIComponent(row.id)}`, {
        method: "POST",
        headers,
        cache: "no-store",
        signal: AbortSignal.timeout(8000),
      });
      if (res.ok) synced++;
    } catch {
      // Supervisor's own poll loop picks the campaign up anyway.
    }
  }
  return synced;
}

export async function currentRunPodPodId(config: GpuOrchestratorConfig): Promise<string> {
  const row = await loadGpuHost({ fresh: true });
  return row?.pod_id || config.runpodPodId;
}

function canDeploy(config: GpuOrchestratorConfig): boolean {
  return Boolean(config.runpodApiKey && config.runpodTemplateId && config.runpodGpuTypes.length);
}

/** Deploy a fresh pod from the template; terminate the old one if data lives on a network volume. */
export async function replaceRunPodPod(
  config: GpuOrchestratorConfig,
  oldPodId: string | null,
  why: string,
): Promise<{ id: string; gpuTypeId: string }> {
  const pod = await deployRunPodPod(config.runpodApiKey, {
    templateId: config.runpodTemplateId,
    name: `ai-fronter-gpu-${new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "")}`,
    gpuTypeIds: config.runpodGpuTypes,
    cloudType: config.runpodCloudType,
    networkVolumeId: config.runpodNetworkVolumeId || undefined,
  });
  await saveGpuHost({
    provider: "runpod",
    pod_id: pod.id,
    public_ip: null,
    port_map: {},
    status: "starting",
    gpu_type: pod.gpuTypeId,
    on_since: new Date().toISOString(),
    unhealthy_since: null,
    last_action: "deploy",
    last_error: null,
  });
  await logGpuEvent("deploy", `New pod ${pod.id} (${pod.gpuTypeId}) — ${why}`);

  if (oldPodId && oldPodId !== pod.id) {
    if (config.runpodNetworkVolumeId) {
      try {
        await terminateRunPodPod(config.runpodApiKey, oldPodId);
        await logGpuEvent("terminate", `Old pod ${oldPodId} deleted (data is on the network volume).`);
      } catch (err) {
        await logGpuEvent("error", `Could not delete old pod ${oldPodId}: ${(err as Error).message}`);
      }
    } else {
      try {
        await stopRunPodPod(config.runpodApiKey, oldPodId);
      } catch {
        // Already stopped or gone.
      }
      await logGpuEvent(
        "stop",
        `Old pod ${oldPodId} stopped, not deleted (no RUNPOD_NETWORK_VOLUME_ID, its disk may hold data). Delete it in RunPod when you're sure.`,
      );
    }
  }
  return pod;
}

/**
 * Make sure a pod is starting or running. Used by the cron and by the
 * campaign Run button. Returns without waiting for boot.
 */
export async function bringRunPodUp(
  config: GpuOrchestratorConfig,
  reason: string,
): Promise<{ action: string; detail: string; pod: RunPodPodDetails | null; podId: string }> {
  const podId = await currentRunPodPodId(config);
  const pod = podId ? await getRunPodPod(config.runpodApiKey, podId) : null;

  if (!pod) {
    if (!canDeploy(config)) {
      throw new Error(
        podId
          ? `RunPod pod ${podId} no longer exists. Set RUNPOD_TEMPLATE_ID so the dashboard can deploy a new one.`
          : "No RunPod pod yet. Set RUNPOD_POD_ID, or RUNPOD_TEMPLATE_ID to let the dashboard create one.",
      );
    }
    const fresh = await replaceRunPodPod(config, null, podId ? `pod ${podId} was gone` : reason);
    return { action: "deploy", detail: `Deployed pod ${fresh.id} (${fresh.gpuTypeId}).`, pod: null, podId: fresh.id };
  }

  if (pod.desiredStatus === RUNNING) {
    return { action: "none", detail: `Pod ${pod.id} already running.`, pod, podId: pod.id };
  }
  if (BOOTING.has(pod.desiredStatus)) {
    return { action: "wait", detail: `Pod ${pod.id} is starting (${pod.desiredStatus.toLowerCase()}).`, pod, podId: pod.id };
  }
  if (pod.desiredStatus === "ERROR" && canDeploy(config)) {
    const fresh = await replaceRunPodPod(config, pod.id, "pod is in an error state");
    return { action: "replace", detail: `Pod ${pod.id} was in error; deployed ${fresh.id}.`, pod: null, podId: fresh.id };
  }

  try {
    await resumeRunPodPod(config.runpodApiKey, pod.id);
    await saveGpuHost({
      provider: "runpod",
      pod_id: pod.id,
      status: "starting",
      on_since: new Date().toISOString(),
      unhealthy_since: null,
      off_since: null,
      last_action: "start",
      last_error: null,
    });
    await logGpuEvent("start", `Resumed pod ${pod.id} — ${reason}`);
    return { action: "start", detail: `Resumed pod ${pod.id}.`, pod, podId: pod.id };
  } catch (err) {
    // Typical RunPod failure: the machine the stopped pod lives on has no free GPU.
    const message = (err as Error).message;
    if (!canDeploy(config)) {
      throw new Error(`Could not resume pod ${pod.id}: ${message}. Set RUNPOD_TEMPLATE_ID to auto-deploy a new pod.`);
    }
    await logGpuEvent("error", `Resume failed for ${pod.id}: ${message}`);
    const fresh = await replaceRunPodPod(config, pod.id, `resume failed (${message})`);
    return {
      action: "replace",
      detail: `Pod ${pod.id} couldn't resume; deployed ${fresh.id} (${fresh.gpuTypeId}).`,
      pod: null,
      podId: fresh.id,
    };
  }
}

/** Read the pod's public IP/ports into the registry. Returns the endpoint when assigned. */
export async function refreshRunPodEndpoint(
  config: GpuOrchestratorConfig,
  pod: RunPodPodDetails,
  row: GpuHostRow | null,
): Promise<{ ip: string; portMap: Record<string, number> } | null> {
  const endpoint = publicEndpointFromPorts(pod.ports);
  if (!endpoint) return null;
  const changed =
    row?.public_ip !== endpoint.ip || JSON.stringify(row?.port_map ?? {}) !== JSON.stringify(endpoint.portMap);
  if (changed) {
    await saveGpuHost({
      provider: "runpod",
      pod_id: pod.id,
      public_ip: endpoint.ip,
      port_map: endpoint.portMap,
      gpu_type: pod.gpuTypeId ?? row?.gpu_type ?? null,
      cost_per_hr: pod.costPerHr ?? null,
    });
    const sup = endpoint.portMap[String(SUPERVISOR_INTERNAL_PORT)];
    await logGpuEvent(
      "ports",
      `GPU address ${endpoint.ip}; supervisor ${sup ? `port ${sup}` : "port not exposed"}; ` +
        Object.entries(endpoint.portMap)
          .map(([k, v]) => `${k}→${v}`)
          .join(", "),
    );
  }
  return endpoint;
}

/** Dashboard switch wins; env GPU_SCHEDULE_ENABLED is the default. */
export function scheduleEnabled(row: GpuHostRow | null): boolean {
  if (row && typeof row.schedule_enabled === "boolean") return row.schedule_enabled;
  return getGpuScheduleConfig().enabled;
}

export async function setScheduleEnabled(enabled: boolean): Promise<void> {
  await saveGpuHost({ schedule_enabled: enabled });
  await logGpuEvent("schedule", enabled ? "Auto schedule turned on from the dashboard." : "Auto schedule turned off from the dashboard.");
}

/** "Stop GPU now" button: stop the pod and clear any hold. */
export async function stopGpuNow(): Promise<{ ok: boolean; detail: string }> {
  const config = getGpuOrchestratorConfig();
  if (!config?.runpodApiKey) return { ok: false, detail: "RUNPOD_API_KEY missing." };
  const podId = await currentRunPodPodId(config);
  if (!podId) return { ok: false, detail: "No pod to stop." };
  const pod = await getRunPodPod(config.runpodApiKey, podId);
  if (!pod || (pod.desiredStatus !== RUNNING && !BOOTING.has(pod.desiredStatus))) {
    await saveGpuHost({ status: "stopped", hold_on_until: null });
    return { ok: true, detail: "GPU is already stopped." };
  }
  await stopRunPodPod(config.runpodApiKey, pod.id);
  await saveGpuHost({ status: "stopped", desired_on: false, hold_on_until: null, last_action: "stop", unhealthy_since: null });
  await logGpuEvent("stop", `Pod ${pod.id} stopped from the dashboard.`);
  return { ok: true, detail: `Stopped pod ${pod.id}.` };
}

/**
 * Load the newest GPU agent build onto the pod (dashboard "Update GPU").
 * Same as RunPod's Edit Pod → Save: the pod restarts on the new image, its
 * ports change, and the next Check picks the new address up for the dialer.
 */
export async function updateGpuImage(): Promise<{ ok: boolean; changed: boolean; detail: string }> {
  const config = getGpuOrchestratorConfig();
  if (!config?.runpodApiKey) return { ok: false, changed: false, detail: "RUNPOD_API_KEY missing." };
  const podId = await currentRunPodPodId(config);
  const pod = podId ? await getRunPodPod(config.runpodApiKey, podId) : null;
  if (!pod) return { ok: false, changed: false, detail: "No GPU pod found to update." };

  const ref = gpuImageRef();
  const digest = await latestImageDigest(ref);
  const target = `${imageName(ref)}@${digest}`;
  if (pod.image === target) {
    return { ok: true, changed: false, detail: "GPU already runs the newest version." };
  }

  const running = pod.desiredStatus === RUNNING || BOOTING.has(pod.desiredStatus);
  await setRunPodPodImage(config.runpodApiKey, pod.id, target);
  if (pod.desiredStatus === RUNNING) {
    try {
      await restartRunPodPod(config.runpodApiKey, pod.id);
    } catch (err) {
      // Some RunPod versions already reset the pod on update; a refused restart is fine then.
      await logGpuEvent("update", `Restart after update not needed/refused: ${(err as Error).message}`);
    }
  }
  const short = digest.replace("sha256:", "").slice(0, 12);
  if (running) {
    await saveGpuHost({ status: "starting", last_action: "update", unhealthy_since: null, last_error: null });
    await logGpuEvent("update", `Pod ${pod.id} restarting on the newest version (${short}).`);
    return { ok: true, changed: true, detail: `Updating: the GPU restarts on the newest version (${short}). Calls resume in about 5–10 minutes.` };
  }
  await logGpuEvent("update", `Pod ${pod.id} set to the newest version (${short}); used next time it starts.`);
  return { ok: true, changed: true, detail: `GPU is stopped; it will use the newest version (${short}) next time it starts.` };
}

/** Keep the GPU on for a while after a manual Run (test calls outside hours). */
export async function holdGpuOn(minutes = Number(process.env.GPU_MANUAL_HOLD_MIN ?? "120")): Promise<void> {
  try {
    await saveGpuHost({ hold_on_until: new Date(Date.now() + minutes * 60_000).toISOString() });
  } catch {
    // gpu_hosts table not created yet — scheduler not in use.
  }
}

export async function releaseGpuHold(): Promise<void> {
  try {
    await saveGpuHost({ hold_on_until: null });
  } catch {
    // ignore
  }
}

export async function runGpuSchedule(options?: {
  now?: Date;
  dryRun?: boolean;
  /** Run even when GPU_SCHEDULE_ENABLED is off (dashboard "Check now"). */
  manual?: boolean;
}): Promise<ScheduleRunResult> {
  const now = options?.now ?? new Date();
  const sched = getGpuScheduleConfig();
  const config = getGpuOrchestratorConfig();

  if (!config?.runpodApiKey) {
    return { ok: false, skipped: "RUNPOD_API_KEY missing", action: "none", detail: "Add RUNPOD_API_KEY in Vercel." };
  }

  const row = await loadGpuHost({ fresh: true });
  const autoOn = scheduleEnabled(row);
  if (!autoOn && !options?.manual) {
    return { ok: true, skipped: "Auto schedule is off", action: "none", detail: "Auto schedule is off." };
  }
  const decision = await computeDesiredState(now, row?.hold_on_until);
  const podId = row?.pod_id || config.runpodPodId;
  const base = { decision, ok: true };

  if (options?.dryRun) {
    return { ...base, action: "dry-run", detail: decision.wantOn ? "Would keep the GPU on." : "Would turn the GPU off." };
  }

  if (!autoOn) {
    // Auto schedule paused: never start, stop or replace — just refresh where
    // the GPU is and whether it's healthy, so the dashboard and dialer follow it.
    try {
      const pod = podId ? await getRunPodPod(config.runpodApiKey, podId) : null;
      const nowIso = now.toISOString();
      if (!pod || pod.desiredStatus !== RUNNING) {
        await saveGpuHost({ status: pod ? (BOOTING.has(pod.desiredStatus) ? "starting" : "stopped") : "unknown", last_check_at: nowIso });
        return { ...base, action: "none", detail: `Auto schedule is off. GPU is ${pod ? pod.desiredStatus.toLowerCase() : "not found"}.` };
      }
      const endpoint = await refreshRunPodEndpoint(config, pod, row);
      const supPort = endpoint?.portMap[String(SUPERVISOR_INTERNAL_PORT)];
      const healthy = endpoint && supPort ? await supervisorHealthy(endpoint.ip, supPort, config.supervisorSecret) : false;
      await saveGpuHost({ status: healthy ? "running" : "starting", last_check_at: nowIso, last_error: healthy ? null : "supervisor not answering yet" });
      if (healthy && endpoint && supPort && row?.status !== "running") {
        // Back after a restart/update: tell the supervisor which campaigns are running.
        const synced = await syncRunningCampaigns(endpoint.ip, supPort, config.supervisorSecret);
        await logGpuEvent("start", `GPU healthy at ${endpoint.ip}:${supPort}; synced ${synced} campaign(s).`);
      }
      return { ...base, action: "none", detail: `Auto schedule is off. GPU is running${healthy ? " and healthy" : ", bot software not answering yet"}.` };
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      return { ...base, ok: false, action: "error", detail: message };
    }
  }

  try {
    const pod = podId ? await getRunPodPod(config.runpodApiKey, podId) : null;
    const nowIso = now.toISOString();

    if (!decision.wantOn) {
      if (!pod || (pod.desiredStatus !== RUNNING && !BOOTING.has(pod.desiredStatus))) {
        await saveGpuHost({ desired_on: false, status: pod ? "stopped" : "unknown", last_check_at: nowIso, off_since: row?.off_since ?? nowIso });
        return { ...base, action: "none", detail: "GPU is off, nothing needs it." };
      }
      const offSince = row?.off_since ?? nowIso;
      const waited = minutesSince(offSince, now);
      if (waited < sched.idleGraceMinutes) {
        await saveGpuHost({ desired_on: false, off_since: offSince, last_check_at: nowIso });
        return {
          ...base,
          action: "wait",
          detail: `Nothing needs the GPU; stopping in ${Math.ceil(sched.idleGraceMinutes - waited)} min unless a campaign starts.`,
        };
      }
      if (sched.offMode === "terminate" && config.runpodNetworkVolumeId && canDeploy(config)) {
        await terminateRunPodPod(config.runpodApiKey, pod.id);
        await saveGpuHost({ desired_on: false, pod_id: null, public_ip: null, port_map: {}, status: "stopped", last_action: "terminate", last_check_at: nowIso, off_since: offSince, hold_on_until: null });
        await logGpuEvent("terminate", `Pod ${pod.id} deleted outside calling hours (${decision.reasons.join("; ")}).`);
        return { ...base, action: "terminate", detail: `Deleted pod ${pod.id}; a new one is deployed next time.` };
      }
      await stopRunPodPod(config.runpodApiKey, pod.id);
      await saveGpuHost({ desired_on: false, status: "stopped", last_action: "stop", last_check_at: nowIso, off_since: offSince, hold_on_until: null, unhealthy_since: null });
      await logGpuEvent("stop", `Pod ${pod.id} stopped (${decision.reasons.join("; ")}).`);
      return { ...base, action: "stop", detail: `Stopped pod ${pod.id}.` };
    }

    // ---- GPU should be on ----
    if (!pod || pod.desiredStatus !== RUNNING) {
      const up = await bringRunPodUp(config, decision.reasons.join("; "));
      await saveGpuHost({ desired_on: true, off_since: null, last_check_at: nowIso });
      return { ...base, action: up.action, detail: up.detail };
    }

    const endpoint = await refreshRunPodEndpoint(config, pod, row);
    const supPort = endpoint?.portMap[String(SUPERVISOR_INTERNAL_PORT)];
    const healthy = endpoint && supPort ? await supervisorHealthy(endpoint.ip, supPort, config.supervisorSecret) : false;

    if (healthy && endpoint && supPort) {
      const wasDown = row?.status !== "running";
      await saveGpuHost({ desired_on: true, status: "running", off_since: null, unhealthy_since: null, last_check_at: nowIso, last_error: null });
      if (wasDown) {
        const synced = await syncRunningCampaigns(endpoint.ip, supPort, config.supervisorSecret);
        await logGpuEvent("start", `GPU healthy at ${endpoint.ip}:${supPort}; synced ${synced} campaign(s).`);
        return { ...base, action: "ready", detail: `GPU healthy; synced ${synced} campaign(s).` };
      }
      return { ...base, action: "none", detail: "GPU running and healthy." };
    }

    const unhealthySince = row?.unhealthy_since ?? nowIso;
    const sick = minutesSince(unhealthySince, now);
    if (sched.autoReplace && canDeploy(config) && sick >= sched.replaceAfterMinutes) {
      const fresh = await replaceRunPodPod(config, pod.id, `unhealthy for ${Math.round(sick)} min`);
      await saveGpuHost({ desired_on: true, off_since: null, last_check_at: nowIso });
      return { ...base, action: "replace", detail: `GPU unhealthy ${Math.round(sick)} min; deployed ${fresh.id}.` };
    }
    await saveGpuHost({
      desired_on: true,
      status: "starting",
      off_since: null,
      unhealthy_since: unhealthySince,
      last_check_at: nowIso,
      last_error: endpoint ? (supPort ? "supervisor not answering yet" : `port ${SUPERVISOR_INTERNAL_PORT} not exposed on the pod`) : "public ports not assigned yet",
    });
    return {
      ...base,
      action: "wait",
      detail: `Pod running, waiting for the bot software (${Math.round(sick)} min so far).`,
    };
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    try {
      await saveGpuHost({ last_error: message, last_check_at: now.toISOString() });
      await logGpuEvent("error", message);
    } catch {
      // ignore
    }
    return { ...base, ok: false, action: "error", detail: message };
  }
}
