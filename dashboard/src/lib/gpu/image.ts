/**
 * Newest GPU agent image, as an exact digest.
 *
 * CI (.github/workflows/gpu-image.yml) pushes ghcr.io/<owner>/parasite-agent:<branch>
 * on every agent change. A moving tag like ":v2" doesn't make RunPod re-download,
 * so "Update GPU" pins the pod to "<repo>@sha256:<digest>" of the tag's current build:
 * a new reference whenever there's a new build, and nothing to do when there isn't.
 * The package is public, so an anonymous registry token is enough.
 */

export const DEFAULT_GPU_IMAGE = "ghcr.io/awaisrza/parasite-agent:v2";

export function gpuImageRef(): string {
  return (process.env.GPU_IMAGE || DEFAULT_GPU_IMAGE).trim();
}

export type ImageRef = { registry: string; repo: string; tag: string };

export function parseImageRef(ref: string): ImageRef {
  const at = ref.indexOf("@");
  const base = at >= 0 ? ref.slice(0, at) : ref;
  const slash = base.indexOf("/");
  const registry = slash > 0 && /[.:]/.test(base.slice(0, slash)) ? base.slice(0, slash) : "docker.io";
  const rest = registry === "docker.io" && !base.startsWith("docker.io/") ? base : base.slice(slash + 1);
  const colon = rest.lastIndexOf(":");
  const repo = colon > 0 ? rest.slice(0, colon) : rest;
  const tag = colon > 0 ? rest.slice(colon + 1) : "latest";
  return { registry, repo, tag };
}

/** The image without tag/digest, e.g. "ghcr.io/awaisrza/parasite-agent". */
export function imageName(ref: string): string {
  const { registry, repo } = parseImageRef(ref);
  return `${registry}/${repo}`;
}

const ACCEPT = [
  "application/vnd.oci.image.index.v1+json",
  "application/vnd.docker.distribution.manifest.list.v2+json",
  "application/vnd.oci.image.manifest.v1+json",
  "application/vnd.docker.distribution.manifest.v2+json",
].join(", ");

/** sha256 digest the tag points at right now (GHCR). */
export async function latestImageDigest(ref = gpuImageRef()): Promise<string> {
  const { registry, repo, tag } = parseImageRef(ref);
  if (registry !== "ghcr.io") {
    throw new Error(`Only ghcr.io images are supported for updates (got ${registry}).`);
  }
  const tokenRes = await fetch(`https://ghcr.io/token?scope=repository:${repo}:pull`, {
    cache: "no-store",
    signal: AbortSignal.timeout(10_000),
  });
  if (!tokenRes.ok) throw new Error(`GHCR token request failed (HTTP ${tokenRes.status}). Is the package public?`);
  const { token } = (await tokenRes.json()) as { token?: string };
  const res = await fetch(`https://ghcr.io/v2/${repo}/manifests/${tag}`, {
    method: "HEAD",
    headers: { authorization: `Bearer ${token ?? ""}`, accept: ACCEPT },
    cache: "no-store",
    signal: AbortSignal.timeout(10_000),
  });
  const digest = res.headers.get("docker-content-digest");
  if (!res.ok || !digest) {
    throw new Error(`Could not read ${registry}/${repo}:${tag} from GHCR (HTTP ${res.status}).`);
  }
  return digest;
}
