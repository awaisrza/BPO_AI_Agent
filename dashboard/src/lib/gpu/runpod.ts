type RunPodGraphqlResponse<T> = {
  data?: T;
  errors?: { message: string }[];
};

type PodResumeData = {
  podResume: { id: string; desiredStatus: string };
};

type PodStopData = {
  podStop: { id: string; desiredStatus: string };
};

type PodQueryData = {
  pod: { id: string; desiredStatus: string; runtime?: { uptimeInSeconds?: number } | null } | null;
};

const RUNPOD_GRAPHQL = "https://api.runpod.io/graphql";

async function runpodGraphql<T>(
  apiKey: string,
  query: string,
  variables?: Record<string, unknown>,
): Promise<T> {
  // Newer RunPod keys (rpa_…) authenticate with a Bearer header; older ones with
  // ?api_key=. Send both so either kind works.
  const res = await fetch(`${RUNPOD_GRAPHQL}?api_key=${encodeURIComponent(apiKey)}`, {
    method: "POST",
    headers: { "content-type": "application/json", authorization: `Bearer ${apiKey}` },
    body: JSON.stringify(variables ? { query, variables } : { query }),
    cache: "no-store",
  });

  const text = await res.text();
  const snippet = text.replace(/\s+/g, " ").slice(0, 200);
  let json: RunPodGraphqlResponse<T> & { error?: string; message?: string };
  try {
    json = JSON.parse(text) as RunPodGraphqlResponse<T> & { error?: string; message?: string };
  } catch {
    throw new Error(`RunPod API returned HTTP ${res.status}: ${snippet}`);
  }
  if (json.errors?.length) {
    throw new Error(json.errors.map((e) => e.message).join("; "));
  }
  if (res.status === 401 || res.status === 403) {
    throw new Error(
      `RunPod rejected the API key (HTTP ${res.status}). Create a key with Read/Write ("All") access and put it in RUNPOD_API_KEY.`,
    );
  }
  if (!json.data) {
    throw new Error(`RunPod API returned no data (HTTP ${res.status}): ${json.error ?? json.message ?? snippet}`);
  }
  return json.data;
}

export async function resumeRunPodPod(apiKey: string, podId: string) {
  const data = await runpodGraphql<PodResumeData>(
    apiKey,
    `mutation { podResume(input: { podId: "${podId}", gpuCount: 1 }) { id desiredStatus } }`,
  );
  return data.podResume;
}

export async function stopRunPodPod(apiKey: string, podId: string) {
  const data = await runpodGraphql<PodStopData>(
    apiKey,
    `mutation { podStop(input: { podId: "${podId}" }) { id desiredStatus } }`,
  );
  return data.podStop;
}

export async function getRunPodPodStatus(apiKey: string, podId: string) {
  const data = await runpodGraphql<PodQueryData>(
    apiKey,
    `query { pod(input: { podId: "${podId}" }) { id desiredStatus runtime { uptimeInSeconds } } }`,
  );
  return data.pod;
}

export async function waitForRunPodRunning(
  apiKey: string,
  podId: string,
  timeoutMs = 180_000,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const pod = await getRunPodPodStatus(apiKey, podId);
    const status = pod?.desiredStatus?.toUpperCase() ?? "";
    if (status === "RUNNING") return;
    await new Promise((r) => setTimeout(r, 5000));
  }
  throw new Error(`RunPod pod ${podId} did not reach RUNNING within ${timeoutMs / 1000}s.`);
}

// ---------------------------------------------------------------------------
// v2: pod details with public ports, deploy from template, terminate.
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
  desiredStatus: string;
  costPerHr?: number | null;
  gpuTypeId?: string | null;
  uptimeInSeconds: number | null;
  ports: RunPodPort[];
};

type PodDetailsData = {
  pod: {
    id: string;
    name?: string | null;
    desiredStatus: string;
    costPerHr?: number | null;
    machine?: { gpuTypeId?: string | null } | null;
    runtime?: { uptimeInSeconds?: number | null; ports?: RunPodPort[] | null } | null;
  } | null;
};

/** Pod status plus the public IP/port for each exposed TCP port (null if the pod is gone). */
export async function getRunPodPod(apiKey: string, podId: string): Promise<RunPodPodDetails | null> {
  const data = await runpodGraphql<PodDetailsData>(
    apiKey,
    `query Pod($input: PodFilter) {
      pod(input: $input) {
        id name desiredStatus costPerHr
        machine { gpuTypeId }
        runtime { uptimeInSeconds ports { ip isIpPublic privatePort publicPort type } }
      }
    }`,
    { input: { podId } },
  );
  const pod = data.pod;
  if (!pod) return null;
  return {
    id: pod.id,
    name: pod.name,
    desiredStatus: pod.desiredStatus,
    costPerHr: pod.costPerHr ?? null,
    gpuTypeId: pod.machine?.gpuTypeId ?? null,
    uptimeInSeconds: pod.runtime?.uptimeInSeconds ?? null,
    ports: pod.runtime?.ports ?? [],
  };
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
  ports?: string;
  env?: Record<string, string>;
};

type DeployData = { podFindAndDeployOnDemand: { id: string; desiredStatus: string } | null };

/**
 * Create a new pod from the saved RunPod template. Tries each GPU type in order
 * until one has capacity (RunPod answers "no instances available" otherwise).
 */
export async function deployRunPodPod(
  apiKey: string,
  options: DeployPodOptions,
): Promise<{ id: string; desiredStatus: string; gpuTypeId: string }> {
  const errors: string[] = [];
  for (const gpuTypeId of options.gpuTypeIds) {
    const input: Record<string, unknown> = {
      templateId: options.templateId,
      name: options.name,
      gpuTypeId,
      gpuCount: 1,
      cloudType: options.cloudType ?? "SECURE",
      supportPublicIp: true,
      volumeInGb: 0,
      containerDiskInGb: options.containerDiskInGb ?? 30,
      ports: options.ports ?? "22/tcp,10100/tcp,10200/tcp,10201/tcp,10202/tcp,10203/tcp,10204/tcp,10205/tcp",
      volumeMountPath: "/workspace",
    };
    if (options.networkVolumeId) input.networkVolumeId = options.networkVolumeId;
    if (options.dataCenterId) input.dataCenterIds = [options.dataCenterId];
    if (options.env && Object.keys(options.env).length) {
      input.env = Object.entries(options.env).map(([key, value]) => ({ key, value }));
    }
    try {
      const data = await runpodGraphql<DeployData>(
        apiKey,
        `mutation Deploy($input: PodFindAndDeployOnDemandInput) {
          podFindAndDeployOnDemand(input: $input) { id desiredStatus }
        }`,
        { input },
      );
      const pod = data.podFindAndDeployOnDemand;
      if (pod?.id) return { ...pod, gpuTypeId };
      errors.push(`${gpuTypeId}: no pod returned`);
    } catch (err) {
      errors.push(`${gpuTypeId}: ${err instanceof Error ? err.message : String(err)}`);
    }
  }
  throw new Error(`No GPU available to deploy (${errors.join(" | ")}).`);
}

/** Delete a pod for good. Its network volume (if any) is kept. */
export async function terminateRunPodPod(apiKey: string, podId: string): Promise<void> {
  await runpodGraphql<{ podTerminate: unknown }>(
    apiKey,
    `mutation Terminate($input: PodTerminateInput!) { podTerminate(input: $input) }`,
    { input: { podId } },
  );
}
