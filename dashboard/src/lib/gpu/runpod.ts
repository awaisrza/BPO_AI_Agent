/**
 * RunPod REST API v2 (https://api.runpod.io/v2), authenticated with
 * "Authorization: Bearer <key>". Works with RunPod's fine-grained API keys
 * (Pods: Read + Write is enough; Templates/Volumes Read for deploys).
 *
 * The older GraphQL API rejects fine-grained keys with HTTP 401, which is why
 * this module no longer uses it.
 */

const RUNPOD_API = "https://api.runpod.io/v2";

export class RunPodApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function runpodRequest<T>(
  apiKey: string,
  method: "GET" | "POST" | "DELETE" | "PATCH",
  path: string,
  body?: unknown,
): Promise<T | null> {
  const res = await fetch(`${RUNPOD_API}${path}`, {
    method,
    headers: {
      authorization: `Bearer ${apiKey}`,
      accept: "application/json",
      ...(body !== undefined ? { "content-type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });

  if (res.status === 204) return null;
  const text = await res.text();
  let json: unknown = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    json = null;
  }

  if (!res.ok) {
    const obj = (json ?? {}) as { message?: string; error?: string; detail?: string; title?: string };
    const reason = obj.message ?? obj.detail ?? obj.error ?? obj.title ?? text.replace(/\s+/g, " ").slice(0, 200);
    if (res.status === 401) {
      throw new RunPodApiError(
        `RunPod rejected the API key (HTTP 401): ${reason}. Check RUNPOD_API_KEY was pasted whole.`,
        401,
      );
    }
    if (res.status === 403) {
      throw new RunPodApiError(
        `RunPod API key lacks permission (HTTP 403): ${reason}. Give it Pods Read + Write.`,
        403,
      );
    }
    throw new RunPodApiError(`RunPod API ${method} ${path} failed (HTTP ${res.status}): ${reason}`, res.status);
  }
  return json as T;
}

// ---------------------------------------------------------------------------
// Shapes from the v2 API.
// ---------------------------------------------------------------------------

type ApiRuntimePort = { private: number; public: number | null; type: string; ip: string | null };

type ApiPod = {
  id: string;
  name?: string | null;
  status: string; // PROVISIONING | STARTING | RUNNING | EXITED | ERROR | TERMINATED
  image?: string | null;
  cost?: number | null;
  gpu?: { id?: string | null; count?: number } | null;
  runtime?: { uptime?: number | null; ports?: ApiRuntimePort[] | null } | null;
};

// ---------------------------------------------------------------------------
// Public helpers (same names the rest of the dashboard already uses).
// ---------------------------------------------------------------------------

export type RunPodPort = {
  ip: string;
  isIpPublic: boolean;
  privatePort: number;
  publicPort: number;
  type: string;
};

export type RunPodPodDetails = {
  id: string;
  name?: string | null;
  /** RUNNING when the container is up; EXITED when stopped. */
  desiredStatus: string;
  costPerHr?: number | null;
  gpuTypeId?: string | null;
  /** Container image the pod runs, e.g. ghcr.io/x/y:v2 or ghcr.io/x/y@sha256:… */
  image?: string | null;
  uptimeInSeconds: number | null;
  ports: RunPodPort[];
};

function toDetails(pod: ApiPod): RunPodPodDetails {
  const ports: RunPodPort[] = (pod.runtime?.ports ?? [])
    .filter((p) => p.public && p.ip)
    .map((p) => ({
      ip: p.ip as string,
      isIpPublic: true,
      privatePort: p.private,
      publicPort: p.public as number,
      type: p.type,
    }));
  return {
    id: pod.id,
    name: pod.name ?? null,
    desiredStatus: (pod.status ?? "").toUpperCase(),
    costPerHr: pod.cost ?? null,
    gpuTypeId: pod.gpu?.id ?? null,
    image: pod.image ?? null,
    uptimeInSeconds: pod.runtime?.uptime ?? null,
    ports,
  };
}

/** Pod status plus public IP/port per exposed TCP port. null if the pod doesn't exist. */
export async function getRunPodPod(apiKey: string, podId: string): Promise<RunPodPodDetails | null> {
  try {
    const pod = await runpodRequest<ApiPod>(apiKey, "GET", `/pods/${encodeURIComponent(podId)}`);
    if (!pod) return null;
    if ((pod.status ?? "").toUpperCase() === "TERMINATED") return null;
    return toDetails(pod);
  } catch (err) {
    if (err instanceof RunPodApiError && err.status === 404) return null;
    throw err;
  }
}

async function podAction(apiKey: string, podId: string, action: "start" | "stop" | "restart" | "terminate") {
  await runpodRequest(apiKey, "POST", `/pods/${encodeURIComponent(podId)}/action`, { action });
  return { id: podId, desiredStatus: action === "start" ? "RUNNING" : action === "stop" ? "EXITED" : action };
}

/** Start a stopped pod. Throws if RunPod can't (e.g. no free GPU on its machine). */
export async function resumeRunPodPod(apiKey: string, podId: string) {
  return podAction(apiKey, podId, "start");
}

export async function stopRunPodPod(apiKey: string, podId: string) {
  return podAction(apiKey, podId, "stop");
}

/** Restart a running pod's container in place. */
export async function restartRunPodPod(apiKey: string, podId: string) {
  return podAction(apiKey, podId, "restart");
}

/**
 * Point the pod at another container image (same as RunPod's Edit Pod → Save).
 * A new image reference makes RunPod pull it when the container (re)starts.
 */
export async function setRunPodPodImage(apiKey: string, podId: string, image: string): Promise<void> {
  await runpodRequest(apiKey, "PATCH", `/pods/${encodeURIComponent(podId)}`, { image });
}

/** Delete a pod for good. Its network volume (if any) is kept. */
export async function terminateRunPodPod(apiKey: string, podId: string): Promise<void> {
  try {
    await runpodRequest(apiKey, "DELETE", `/pods/${encodeURIComponent(podId)}`);
  } catch (err) {
    if (err instanceof RunPodApiError && err.status === 404) return;
    throw err;
  }
}

export async function getRunPodPodStatus(apiKey: string, podId: string) {
  const pod = await getRunPodPod(apiKey, podId);
  return pod ? { id: pod.id, desiredStatus: pod.desiredStatus, runtime: { uptimeInSeconds: pod.uptimeInSeconds } } : null;
}

export async function waitForRunPodRunning(
  apiKey: string,
  podId: string,
  timeoutMs = 180_000,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const pod = await getRunPodPod(apiKey, podId);
    if (pod?.desiredStatus === "RUNNING") return;
    await new Promise((r) => setTimeout(r, 5000));
  }
  throw new Error(`RunPod pod ${podId} did not reach RUNNING within ${timeoutMs / 1000}s.`);
}

/** Public IP and internal→public TCP port map, once RunPod has assigned them. */
export function publicEndpointFromPorts(
  ports: RunPodPort[],
): { ip: string; portMap: Record<string, number> } | null {
  const tcp = ports.filter((p) => p.isIpPublic && p.type?.toLowerCase() === "tcp" && p.publicPort);
  if (!tcp.length) return null;
  const portMap: Record<string, number> = {};
  for (const p of tcp) portMap[String(p.privatePort)] = p.publicPort;
  return { ip: tcp[0].ip, portMap };
}

export type DeployPodOptions = {
  templateId: string;
  name: string;
  gpuTypeIds: string[];
  cloudType?: "SECURE" | "COMMUNITY" | "ALL";
  networkVolumeId?: string;
  dataCenterId?: string;
  containerDiskInGb?: number;
  ports?: string[];
};

const DEFAULT_PORTS = [
  "22/tcp",
  "10100/tcp",
  "10200/tcp",
  "10201/tcp",
  "10202/tcp",
  "10203/tcp",
  "10204/tcp",
  "10205/tcp",
];

/**
 * Create a new pod from the saved RunPod template. Tries each GPU type in order
 * until one has capacity. With a network volume, RunPod places the pod in the
 * volume's data center.
 */
export async function deployRunPodPod(
  apiKey: string,
  options: DeployPodOptions,
): Promise<{ id: string; desiredStatus: string; gpuTypeId: string }> {
  const errors: string[] = [];
  for (const gpuTypeId of options.gpuTypeIds) {
    const body: Record<string, unknown> = {
      name: options.name,
      templateId: options.templateId,
      gpu: { id: gpuTypeId, count: 1 },
      disk: options.containerDiskInGb ?? 30,
      ports: options.ports ?? DEFAULT_PORTS,
    };
    if (options.cloudType && options.cloudType !== "ALL") body.cloud = options.cloudType;
    if (options.networkVolumeId) {
      body.mounts = { network: [{ volumeId: options.networkVolumeId, path: "/workspace" }] };
    }
    if (options.dataCenterId) body.dataCenterIds = [options.dataCenterId];
    try {
      const pod = await runpodRequest<ApiPod>(apiKey, "POST", "/pods", body);
      if (pod?.id) return { id: pod.id, desiredStatus: (pod.status ?? "PROVISIONING").toUpperCase(), gpuTypeId };
      errors.push(`${gpuTypeId}: no pod returned`);
    } catch (err) {
      if (err instanceof RunPodApiError && (err.status === 401 || err.status === 403)) throw err;
      errors.push(`${gpuTypeId}: ${err instanceof Error ? err.message : String(err)}`);
    }
  }
  throw new Error(`No GPU available to deploy (${errors.join(" | ")}).`);
}
