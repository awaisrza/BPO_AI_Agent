export type GpuOrchestratorConfig = {
  supervisorUrl: string;
  supervisorSecret: string;
  runpodApiKey: string;
  runpodPodId: string;
  /** RunPod template the scheduler deploys from when the pod is dead or gone. */
  runpodTemplateId: string;
  runpodNetworkVolumeId: string;
  runpodGpuTypes: string[];
  runpodCloudType: "SECURE" | "COMMUNITY" | "ALL";
  vastApiKey: string;
  vastInstanceId: string;
  stopPodOnIdle: boolean;
  healthTimeoutMs: number;
};

export function getGpuOrchestratorConfig(): GpuOrchestratorConfig | null {
  const supervisorUrl = process.env.GPU_SUPERVISOR_URL?.trim().replace(/\/$/, "") ?? "";
  const vastApiKey = process.env.VAST_API_KEY?.trim() ?? "";
  const vastInstanceId = process.env.VAST_INSTANCE_ID?.trim() ?? "";
  const runpodApiKey = process.env.RUNPOD_API_KEY?.trim() ?? "";
  const runpodPodId = process.env.RUNPOD_POD_ID?.trim() ?? "";
  const runpodTemplateId = process.env.RUNPOD_TEMPLATE_ID?.trim() ?? "";

  const hasSupervisor = Boolean(supervisorUrl);
  const hasVast = Boolean(vastApiKey && vastInstanceId);
  const hasRunpod = Boolean(runpodApiKey && (runpodPodId || runpodTemplateId));
  if (!hasSupervisor && !hasVast && !hasRunpod) return null;

  return {
    supervisorUrl,
    supervisorSecret: process.env.GPU_SUPERVISOR_SECRET?.trim() ?? "",
    runpodApiKey,
    runpodPodId,
    runpodTemplateId,
    runpodNetworkVolumeId: process.env.RUNPOD_NETWORK_VOLUME_ID?.trim() ?? "",
    runpodGpuTypes: (process.env.RUNPOD_GPU_TYPES ?? "NVIDIA RTX A5000,NVIDIA L4,NVIDIA RTX A4500,NVIDIA RTX 4090,NVIDIA A40")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean),
    runpodCloudType: (["SECURE", "COMMUNITY", "ALL"].includes(
      (process.env.RUNPOD_CLOUD_TYPE ?? "").toUpperCase(),
    )
      ? (process.env.RUNPOD_CLOUD_TYPE as string).toUpperCase()
      : "SECURE") as "SECURE" | "COMMUNITY" | "ALL",
    vastApiKey,
    vastInstanceId,
    stopPodOnIdle: process.env.GPU_STOP_POD_ON_IDLE === "true",
    healthTimeoutMs: Number(process.env.GPU_HEALTH_TIMEOUT_MS ?? "300000"),
  };
}

export function isGpuOrchestratorConfigured() {
  return getGpuOrchestratorConfig() !== null;
}

export function isVastAutoStartConfigured() {
  return Boolean(
    process.env.VAST_API_KEY?.trim() && process.env.VAST_INSTANCE_ID?.trim(),
  );
}

/** Scheduler knobs (all optional). */
export function getGpuScheduleConfig() {
  const num = (name: string, fallback: number) => {
    const v = Number(process.env[name]);
    return Number.isFinite(v) && v >= 0 ? v : fallback;
  };
  return {
    /** Master switch: the cron does nothing unless this is "true". */
    enabled: process.env.GPU_SCHEDULE_ENABLED === "true",
    /** Start the GPU this many minutes before calling hours open. */
    leadMinutes: num("GPU_SCHEDULE_LEAD_MIN", 10),
    /** Wait this long after hours close / campaigns pause before stopping. */
    idleGraceMinutes: num("GPU_IDLE_GRACE_MIN", 15),
    /** Replace a pod that should be on but stays unhealthy this long. */
    replaceAfterMinutes: num("GPU_REPLACE_AFTER_MIN", 10),
    /** Allow the scheduler to deploy new pods / terminate dead ones. */
    autoReplace: process.env.GPU_AUTO_REPLACE !== "false",
    /** "stop" keeps the pod (fast resume, small disk fee); "terminate" deletes it (needs a network volume + template). */
    offMode: process.env.GPU_OFF_MODE === "terminate" ? ("terminate" as const) : ("stop" as const),
  };
}
