import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { db } from "./support/fake-admin.ts";
import { runGpuSchedule, updateGpuImage } from "../src/lib/gpu/scheduler.ts";
import { parseImageRef } from "../src/lib/gpu/image.ts";

const DIGEST = "sha256:" + "ab".repeat(32);
let pod: { status: string; image: string; ports: unknown[] };
let calls: string[];

globalThis.fetch = (async (input: string | URL, init?: RequestInit) => {
  const url = String(input);
  const method = (init?.method ?? "GET").toUpperCase();
  const json = (d: unknown, status = 200) => new Response(JSON.stringify(d), { status });
  if (url.startsWith("https://ghcr.io/token")) {
    assert.match(url, /repository:awaisrza\/parasite-agent:pull/);
    return json({ token: "anon" });
  }
  if (url === "https://ghcr.io/v2/awaisrza/parasite-agent/manifests/v2") {
    assert.equal(method, "HEAD");
    return new Response(null, { status: 200, headers: { "docker-content-digest": DIGEST } });
  }
  if (url === "https://api.runpod.io/v2/pods/pod1") {
    if (method === "PATCH") {
      const body = JSON.parse(String(init?.body));
      calls.push(`patch:${body.image}`);
      pod.image = body.image;
      return json({ id: "pod1", status: pod.status, image: pod.image });
    }
    return json({
      id: "pod1",
      status: pod.status,
      image: pod.image,
      runtime: pod.status === "RUNNING" ? { uptime: 5, ports: pod.ports } : null,
    });
  }
  if (url === "https://api.runpod.io/v2/pods/pod1/action") {
    calls.push(JSON.parse(String(init?.body)).action);
    return new Response(null, { status: 204 });
  }
  if (url.startsWith("http://5.6.7.8:41100/health")) return new Response("{}");
  if (url.startsWith("http://5.6.7.8:41100/sync")) {
    calls.push("sync");
    return new Response("{}");
  }
  throw new Error(`unexpected fetch ${method} ${url}`);
}) as typeof fetch;

beforeEach(() => {
  process.env.RUNPOD_API_KEY = "k";
  process.env.RUNPOD_POD_ID = "pod1";
  delete process.env.GPU_IMAGE;
  pod = { status: "RUNNING", image: "ghcr.io/awaisrza/parasite-agent:v2", ports: [] };
  calls = [];
  db.campaigns = [{ id: "c1", name: "Medicare", org_id: "o", status: "running" }];
  db.organizations = [{ id: "o", settings_json: {} }];
  db.gpu_hosts = [{ id: "primary", port_map: {}, status: "running", pod_id: "pod1", schedule_enabled: false }];
  db.gpu_host_events = [];
});

test("image refs parse", () => {
  assert.deepEqual(parseImageRef("ghcr.io/awaisrza/parasite-agent:v2"), {
    registry: "ghcr.io",
    repo: "awaisrza/parasite-agent",
    tag: "v2",
  });
});

test("update pins the newest digest and restarts a running pod", async () => {
  const r = await updateGpuImage();
  assert.equal(r.ok, true);
  assert.equal(r.changed, true);
  assert.deepEqual(calls, [`patch:ghcr.io/awaisrza/parasite-agent@${DIGEST}`, "restart"]);
  assert.equal((db.gpu_hosts[0] as Record<string, unknown>).status, "starting");
});

test("already newest: nothing restarts", async () => {
  pod.image = `ghcr.io/awaisrza/parasite-agent@${DIGEST}`;
  const r = await updateGpuImage();
  assert.equal(r.changed, false);
  assert.deepEqual(calls, []);
});

test("stopped pod: new version set, not started", async () => {
  pod.status = "EXITED";
  const r = await updateGpuImage();
  assert.equal(r.changed, true);
  assert.deepEqual(calls, [`patch:ghcr.io/awaisrza/parasite-agent@${DIGEST}`]);
});

test("back after update: Check (auto off) records new ports and restarts campaigns", async () => {
  (db.gpu_hosts[0] as Record<string, unknown>).status = "starting";
  pod.ports = [
    { private: 10100, public: 41100, ip: "5.6.7.8", type: "tcp" },
    { private: 10200, public: 41200, ip: "5.6.7.8", type: "tcp" },
  ];
  const r = await runGpuSchedule({ manual: true });
  assert.match(r.detail, /healthy/);
  const h = db.gpu_hosts[0] as Record<string, any>;
  assert.equal(h.public_ip, "5.6.7.8");
  assert.equal(h.port_map["10100"], 41100);
  assert.equal(h.status, "running");
  assert.deepEqual(calls, ["sync"]);
});
