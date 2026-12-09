import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { db } from "./support/fake-admin.ts";
import { runGpuSchedule } from "../src/lib/gpu/scheduler.ts";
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
  if (url.startsWith("https://api.runpod.io/graphql")) {
    const body = JSON.parse(String(init?.body));
    const q: string = body.query;
    const v = body.variables ?? {};
    const reply = (data: unknown) => new Response(JSON.stringify({ data }));
    if (q.includes("podFindAndDeployOnDemand")) {
      calls.push(`deploy:${v.input.gpuTypeId}`);
      const id = `new${Object.keys(pods).length}`;
      pods[id] = { id, desiredStatus: "RUNNING", ports: [] };
      return reply({ podFindAndDeployOnDemand: { id, desiredStatus: "RUNNING" } });
    }
    if (q.includes("podTerminate")) { calls.push(`terminate:${v.input.podId}`); delete pods[v.input.podId]; return reply({ podTerminate: null }); }
    if (q.includes("podResume")) {
      const id = q.match(/podId: "([^"]+)"/)![1];
      calls.push(`resume:${id}`);
      if (resumeFails) return new Response(JSON.stringify({ errors: [{ message: "There are not enough free GPUs on the host machine" }] }));
      pods[id].desiredStatus = "RUNNING";
      return reply({ podResume: { id, desiredStatus: "RUNNING" } });
    }
    if (q.includes("podStop")) {
      const id = q.match(/podId: "([^"]+)"/)![1];
      calls.push(`stop:${id}`); pods[id].desiredStatus = "EXITED";
      return reply({ podStop: { id, desiredStatus: "EXITED" } });
    }
    if (q.includes("query Pod")) {
      const pod = pods[v.input.podId];
      return reply({ pod: pod ? { ...pod, runtime: pod.desiredStatus === "RUNNING" ? { uptimeInSeconds: 60, ports: pod.ports } : null } : null });
    }
  }
  if (url.startsWith("http://1.2.3.4:40100/health")) return supervisorUp ? new Response("{}") : Promise.reject(new Error("refused"));
  if (url.startsWith("http://1.2.3.4:40100/sync")) { calls.push("sync"); return new Response("{}"); }
  throw new Error(`unexpected fetch ${url}`);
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
