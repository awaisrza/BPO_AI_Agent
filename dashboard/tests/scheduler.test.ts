import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { db } from "./support/fake-admin.ts";
import { runGpuSchedule, setScheduleEnabled, stopGpuNow } from "../src/lib/gpu/scheduler.ts";
import { publicEndpointFromPorts } from "../src/lib/gpu/runpod.ts";

// ---- fake RunPod + supervisor over fetch ----
type Pod = { id: string; desiredStatus: string; ports: unknown[] };
let pods: Record<string, Pod>;
let calls: string[];
let supervisorUp: boolean;
let resumeFails: boolean;

const PORTS = [
  { ip: "1.2.3.4", isIpPublic: true, privatePort: 10100, publicPort: 40100, type: "tcp" },
  { ip: "1.2.3.4", isIpPublic: true, privatePort: 10200, publicPort: 40200, type: "tcp" },
];

globalThis.fetch = (async (input: string | URL, init?: RequestInit) => {
  const url = String(input);
  const method = (init?.method ?? "GET").toUpperCase();
  const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
  if (url.startsWith("https://api.runpod.io/v2/")) {
    assert.equal((init?.headers as Record<string, string>).authorization, "Bearer k");
    const path = url.slice("https://api.runpod.io/v2".length);
    if (path === "/pods" && method === "POST") {
      const body = JSON.parse(String(init?.body));
      calls.push(`deploy:${body.gpu.id}`);
      assert.deepEqual(body.mounts, { network: [{ volumeId: "vol", path: "/workspace" }] });
      const id = `new${Object.keys(pods).length}`;
      pods[id] = { id, desiredStatus: "RUNNING", ports: [] };
      return json({ id, status: "PROVISIONING" }, 201);
    }
    const m = path.match(/^\/pods\/([^/]+)(\/action)?$/);
    if (m) {
      const id = m[1];
      if (m[2]) {
        const action = JSON.parse(String(init?.body)).action;
        calls.push(`${action === "start" ? "resume" : action}:${id}`);
        if (action === "start" && resumeFails) return json({ message: "There are not enough free GPUs on the host machine" }, 409);
        if (action === "start") pods[id].desiredStatus = "RUNNING";
        if (action === "stop") pods[id].desiredStatus = "EXITED";
        return new Response(null, { status: 204 });
      }
      if (method === "DELETE") { calls.push(`terminate:${id}`); delete pods[id]; return new Response(null, { status: 204 }); }
      const pod = pods[id];
      if (!pod) return json({ message: "not found" }, 404);
      const ports = (pod.ports as { ip: string; privatePort: number; publicPort: number; type: string }[]).map((p) => ({ private: p.privatePort, public: p.publicPort, ip: p.ip, type: p.type }));
      return json({ id, status: pod.desiredStatus, cost: 0.69, gpu: { id: "NVIDIA L4", count: 1 }, runtime: pod.desiredStatus === "RUNNING" ? { uptime: 60, ports } : null });
    }
  }
  if (url.startsWith("http://1.2.3.4:40100/health")) return supervisorUp ? new Response("{}") : Promise.reject(new Error("refused"));
  if (url.startsWith("http://1.2.3.4:40100/sync")) { calls.push("sync"); return new Response("{}"); }
  throw new Error(`unexpected fetch ${method} ${url}`);
}) as typeof fetch;

const ORG = "org1";
// Wed 2026-12-09 15:00 UTC = 10:00 ET (inside 9–8); 03:00 UTC = 22:00 ET (outside).
const IN_HOURS = new Date("2026-12-09T15:00:00Z");
const OUT_HOURS = new Date("2026-12-10T03:00:00Z");
const host = () => db.gpu_hosts[0] as Record<string, any>;

beforeEach(() => {
  process.env.GPU_SCHEDULE_ENABLED = "true";
  process.env.RUNPOD_API_KEY = "k";
  process.env.RUNPOD_POD_ID = "pod1";
  process.env.RUNPOD_TEMPLATE_ID = "tmpl";
  process.env.RUNPOD_NETWORK_VOLUME_ID = "vol";
  process.env.RUNPOD_GPU_TYPES = "NVIDIA RTX A5000,NVIDIA L4";
  delete process.env.GPU_OFF_MODE;
  pods = { pod1: { id: "pod1", desiredStatus: "EXITED", ports: PORTS } };
  calls = [];
  supervisorUp = true;
  resumeFails = false;
  db.campaigns = [{ id: "c1", name: "Medicare", org_id: ORG, status: "running" }];
  db.organizations = [{ id: ORG, settings_json: { timezone: "US Eastern (ET)", calling_hours: "9:00 AM – 8:00 PM" } }];
  db.gpu_hosts = [{ id: "primary", port_map: {}, status: "unknown", pod_id: null }];
  db.gpu_host_events = [];
});

test("ports → endpoint", () => {
  assert.deepEqual(publicEndpointFromPorts(PORTS as never), { ip: "1.2.3.4", portMap: { "10100": 40100, "10200": 40200 } });
});

test("disabled scheduler does nothing", async () => {
  process.env.GPU_SCHEDULE_ENABLED = "false";
  const r = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r.action, "none");
  assert.deepEqual(calls, []);
});

test("in hours: resumes stopped pod, then records ports and syncs", async () => {
  const r1 = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r1.action, "start");
  assert.deepEqual(calls, ["resume:pod1"]);
  const r2 = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r2.action, "ready");
  assert.equal(host().public_ip, "1.2.3.4");
  assert.equal(host().port_map["10100"], 40100);
  assert.ok(calls.includes("sync"));
  const r3 = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r3.action, "none");
});

test("resume fails (no GPU on host) → deploys new pod and deletes old", async () => {
  resumeFails = true;
  const r = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r.action, "replace");
  assert.deepEqual(calls, ["resume:pod1", "deploy:NVIDIA RTX A5000", "terminate:pod1"]);
  assert.match(host().pod_id, /^new/);
});

test("outside hours: waits for grace, then stops", async () => {
  pods.pod1.desiredStatus = "RUNNING";
  const r1 = await runGpuSchedule({ now: OUT_HOURS });
  assert.equal(r1.action, "wait");
  const r2 = await runGpuSchedule({ now: new Date(OUT_HOURS.getTime() + 16 * 60_000) });
  assert.equal(r2.action, "stop");
  assert.deepEqual(calls, ["stop:pod1"]);
});

test("manual hold keeps GPU on outside hours", async () => {
  pods.pod1.desiredStatus = "RUNNING";
  host().hold_on_until = new Date(OUT_HOURS.getTime() + 60 * 60_000).toISOString();
  const r = await runGpuSchedule({ now: OUT_HOURS });
  assert.equal(r.decision?.wantOn, true);
  assert.notEqual(r.action, "stop");
});

test("dead GPU: replaced after the threshold", async () => {
  pods.pod1.desiredStatus = "RUNNING";
  supervisorUp = false;
  const r1 = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r1.action, "wait");
  const r2 = await runGpuSchedule({ now: new Date(IN_HOURS.getTime() + 11 * 60_000) });
  assert.equal(r2.action, "replace");
  assert.ok(calls.includes("terminate:pod1"));
});

test("paused campaigns → no GPU", async () => {
  db.campaigns = [];
  const r = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r.decision?.wantOn, false);
  assert.deepEqual(calls, []);
});

test("booting pod is left alone", async () => {
  pods.pod1.desiredStatus = "STARTING";
  const r = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r.action, "wait");
  assert.deepEqual(calls, []);
});

test("bad key surfaces a clear error", async () => {
  const realFetch = globalThis.fetch;
  globalThis.fetch = (async () => new Response(JSON.stringify({ message: "invalid token" }), { status: 401 })) as typeof fetch;
  try {
    const r = await runGpuSchedule({ now: IN_HOURS });
    assert.equal(r.ok, false);
    assert.match(r.detail, /HTTP 401/);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("dashboard switch off: cron does nothing, Check now only refreshes", async () => {
  pods.pod1.desiredStatus = "RUNNING";
  await setScheduleEnabled(false);
  const cron = await runGpuSchedule({ now: OUT_HOURS });
  assert.equal(cron.skipped, "Auto schedule is off");
  const later = await runGpuSchedule({ now: new Date(OUT_HOURS.getTime() + 60 * 60_000), manual: true });
  assert.equal(later.action, "none");
  assert.equal(host().port_map["10100"], 40100); // address still tracked
  // Never stopped, even way past the grace period; only told the campaigns once it saw the GPU healthy.
  assert.deepEqual(calls, ["sync"]);
});

test("dashboard switch beats the env var", async () => {
  process.env.GPU_SCHEDULE_ENABLED = "false";
  await setScheduleEnabled(true);
  const r = await runGpuSchedule({ now: IN_HOURS });
  assert.equal(r.action, "start");
});

test("stop now stops a running pod and clears the hold", async () => {
  pods.pod1.desiredStatus = "RUNNING";
  host().hold_on_until = new Date(Date.now() + 3600_000).toISOString();
  const r = await stopGpuNow();
  assert.equal(r.ok, true);
  assert.deepEqual(calls, ["stop:pod1"]);
  assert.equal(host().hold_on_until, null);
});
