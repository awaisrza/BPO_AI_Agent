import { createAdminClient } from "@/lib/supabase/admin";

/**
 * Where the live GPU is. The scheduler writes this after every start/replace
 * (RunPod gives new public ports each time); everything else reads it.
 * Env vars (GPU_SUPERVISOR_URL / GPU_WORKER_HEALTH_URL) stay as the fallback for
 * hosts the scheduler doesn't manage (e.g. Vast, or before the SQL is run).
 */

export const SUPERVISOR_INTERNAL_PORT = Number(process.env.GPU_SUPERVISOR_INTERNAL_PORT ?? "10100");
export const MEDIA_BASE_INTERNAL_PORT = Number(process.env.GPU_MEDIA_BASE_INTERNAL_PORT ?? "10200");

export type GpuHostRow = {
  id: string;
  provider: string;
  pod_id: string | null;
  public_ip: string | null;
  port_map: Record<string, number>;
  status: string;
  desired_on: boolean;
  gpu_type: string | null;
  cost_per_hr: number | null;
  on_since: string | null;
  off_since: string | null;
  unhealthy_since: string | null;
  last_check_at: string | null;
  last_action: string | null;
  last_error: string | null;
  hold_on_until: string | null;
  /** Dashboard switch. null = follow GPU_SCHEDULE_ENABLED. */
  schedule_enabled: boolean | null;
  updated_at: string;
};

export type GpuHostEvent = { action: string; detail: string | null; created_at: string };

let cache: { at: number; row: GpuHostRow | null } | null = null;
const CACHE_MS = 10_000;

export async function loadGpuHost(options?: { fresh?: boolean }): Promise<GpuHostRow | null> {
  if (!options?.fresh && cache && Date.now() - cache.at < CACHE_MS) return cache.row;
  const admin = createAdminClient();
  if (!admin) return null;
  const { data, error } = await admin.from("gpu_hosts").select("*").eq("id", "primary").maybeSingle();
  // Table missing (SQL not run yet) → behave as before, env vars only.
  const row = error ? null : ((data as GpuHostRow | null) ?? null);
  cache = { at: Date.now(), row };
  return row;
}

export async function saveGpuHost(patch: Partial<GpuHostRow>): Promise<void> {
  const admin = createAdminClient();
  if (!admin) return;
  const { error } = await admin
    .from("gpu_hosts")
    .upsert({ id: "primary", ...patch, updated_at: new Date().toISOString() }, { onConflict: "id" });
  if (error) throw new Error(`Saving GPU host failed: ${error.message}`);
  cache = null;
}

export async function logGpuEvent(action: string, detail?: string): Promise<void> {
  const admin = createAdminClient();
  if (!admin) return;
  await admin.from("gpu_host_events").insert({ host_id: "primary", action, detail: detail ?? null });
}

export async function recentGpuEvents(limit = 15): Promise<GpuHostEvent[]> {
  const admin = createAdminClient();
  if (!admin) return [];
  const { data } = await admin
    .from("gpu_host_events")
    .select("action, detail, created_at")
    .eq("host_id", "primary")
    .order("created_at", { ascending: false })
    .limit(limit);
  return (data as GpuHostEvent[] | null) ?? [];
}

function publicPort(row: GpuHostRow, internal: number): number | null {
  const value = row.port_map?.[String(internal)];
  return typeof value === "number" && value > 0 ? value : null;
}

/** True when the registry has a live address we can use. */
function usable(row: GpuHostRow | null): row is GpuHostRow {
  return Boolean(row && row.public_ip && row.status !== "stopped" && Object.keys(row.port_map ?? {}).length);
}

export async function resolveSupervisorUrl(): Promise<string> {
  const row = await loadGpuHost();
  if (usable(row)) {
    const port = publicPort(row, SUPERVISOR_INTERNAL_PORT);
    if (port) return `http://${row.public_ip}:${port}`;
  }
  return process.env.GPU_SUPERVISOR_URL?.trim().replace(/\/$/, "") ?? "";
}

export async function resolveWorkerHealthUrl(): Promise<string> {
  const row = await loadGpuHost();
  if (usable(row)) {
    const port = publicPort(row, MEDIA_BASE_INTERNAL_PORT);
    if (port) return `http://${row.public_ip}:${port}/health`;
  }
  return process.env.GPU_WORKER_HEALTH_URL?.trim() ?? "";
}

/** What the dialer bridge needs: GPU IP + internal→public port map. */
export async function resolveDialerEndpoint(): Promise<{
  gpu_host: string;
  supervisor_port: number | null;
  port_map: Record<string, number>;
  status: string;
  source: "registry" | "env";
} | null> {
  const row = await loadGpuHost({ fresh: true });
  if (usable(row)) {
    return {
      gpu_host: row.public_ip as string,
      supervisor_port: publicPort(row, SUPERVISOR_INTERNAL_PORT),
      port_map: row.port_map,
      status: row.status,
      source: "registry",
    };
  }
  const url = process.env.GPU_SUPERVISOR_URL?.trim();
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return {
      gpu_host: parsed.hostname,
      supervisor_port: parsed.port ? Number(parsed.port) : null,
      port_map: {},
      status: "unknown",
      source: "env",
    };
  } catch {
    return null;
  }
}
