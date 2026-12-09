"use client";

import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";

type Status = {
  schedule: {
    enabled: boolean;
    leadMinutes: number;
    idleGraceMinutes: number;
    replaceAfterMinutes: number;
    autoReplace: boolean;
    offMode: "stop" | "terminate";
  };
  configured: Record<string, boolean>;
  host: {
    pod_id: string | null;
    public_ip: string | null;
    port_map: Record<string, number>;
    status: string;
    gpu_type: string | null;
    cost_per_hr: number | null;
    last_check_at: string | null;
    last_action: string | null;
    last_error: string | null;
    hold_on_until: string | null;
  } | null;
  decision: {
    wantOn: boolean;
    reasons: string[];
    campaigns: { id: string; name: string; inHours: boolean; hours: string }[];
  };
  events: { action: string; detail: string | null; created_at: string }[];
};

const STATUS_VARIANT: Record<string, "success" | "warning" | "danger" | "default" | "info"> = {
  running: "success",
  starting: "info",
  replacing: "warning",
  stopped: "default",
  error: "danger",
};

const SETUP_LABELS: Record<string, string> = {
  runpodApiKey: "RUNPOD_API_KEY",
  podId: "Pod (RUNPOD_POD_ID or deployed)",
  templateId: "RUNPOD_TEMPLATE_ID (auto-replace)",
  networkVolume: "RUNPOD_NETWORK_VOLUME_ID",
  cronSecret: "CRON_SECRET",
  registryTable: "Database table (add-gpu-hosts.sql)",
};

function ago(iso: string | null): string {
  if (!iso) return "never";
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return `${Math.round(s / 3600)} h ago`;
}

export function GpuSchedulePanel() {
  const [data, setData] = useState<Status | null>(null);
  const [error, setError] = useState("");
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState("");

  const load = useCallback(async () => {
    try {
      const res = await fetch("/api/gpu/schedule", { cache: "no-store" });
      const body = await res.json();
      if (!res.ok) throw new Error(body.error ?? `HTTP ${res.status}`);
      setData(body as Status);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load GPU status.");
    }
  }, []);

  useEffect(() => {
    void load();
    const id = setInterval(load, 30_000);
    return () => clearInterval(id);
  }, [load]);

  async function checkNow() {
    setRunning(true);
    setResult("");
    try {
      const res = await fetch("/api/gpu/schedule", { method: "POST" });
      const body = await res.json();
      setResult(body.detail ?? body.error ?? "Done.");
      await load();
    } catch (err) {
      setResult(err instanceof Error ? err.message : "Check failed.");
    } finally {
      setRunning(false);
    }
  }

  if (error) return <Alert variant="error">{error}</Alert>;
  if (!data) return <p className="text-sm text-foreground-muted">Loading GPU status…</p>;

  const host = data.host;
  const missing = Object.entries(data.configured).filter(([, ok]) => !ok);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant={STATUS_VARIANT[host?.status ?? ""] ?? "default"} dot>
          GPU {host?.status ?? "unknown"}
        </Badge>
        <Badge variant={data.decision.wantOn ? "success" : "default"}>
          Schedule wants it {data.decision.wantOn ? "ON" : "OFF"}
        </Badge>
        <Badge variant={data.schedule.enabled ? "brand" : "warning"}>
          Auto schedule {data.schedule.enabled ? "enabled" : "off (GPU_SCHEDULE_ENABLED)"}
        </Badge>
      </div>

      <p className="text-caption text-foreground-muted">{data.decision.reasons.join(" · ")}</p>

      {missing.length > 0 && (
        <Alert variant="warning">
          Not set up yet: {missing.map(([k]) => SETUP_LABELS[k] ?? k).join(", ")}.
        </Alert>
      )}

      <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-caption">
        <dt className="text-foreground-faint">Pod</dt>
        <dd className="font-mono text-foreground-secondary">{host?.pod_id ?? "—"}</dd>
        <dt className="text-foreground-faint">GPU</dt>
        <dd className="text-foreground-secondary">
          {host?.gpu_type ?? "—"}
          {host?.cost_per_hr ? ` · $${Number(host.cost_per_hr).toFixed(2)}/h` : ""}
        </dd>
        <dt className="text-foreground-faint">Address</dt>
        <dd className="font-mono text-foreground-secondary">
          {host?.public_ip
            ? `${host.public_ip} (supervisor :${host.port_map?.["10100"] ?? "?"}, bot 1 :${host.port_map?.["10200"] ?? "?"})`
            : "—"}
        </dd>
        <dt className="text-foreground-faint">Last check</dt>
        <dd className="text-foreground-secondary">
          {ago(host?.last_check_at ?? null)}
          {host?.last_action ? ` · last action: ${host.last_action}` : ""}
        </dd>
        {host?.hold_on_until && new Date(host.hold_on_until) > new Date() && (
          <>
            <dt className="text-foreground-faint">Manual hold</dt>
            <dd className="text-foreground-secondary">
              on until {new Date(host.hold_on_until).toLocaleTimeString()}
            </dd>
          </>
        )}
        <dt className="text-foreground-faint">Rules</dt>
        <dd className="text-foreground-secondary">
          start {data.schedule.leadMinutes} min early · off after {data.schedule.idleGraceMinutes} min idle ·
          replace after {data.schedule.replaceAfterMinutes} min dead
          {data.schedule.autoReplace ? "" : " (auto-replace off)"} · off = {data.schedule.offMode}
        </dd>
      </dl>

      {host?.last_error && <Alert variant="warning">Last problem: {host.last_error}</Alert>}

      {data.decision.campaigns.length > 0 && (
        <div>
          <p className="mb-1 text-2xs font-semibold uppercase tracking-[0.12em] text-foreground-faint">
            Running campaigns
          </p>
          <ul className="space-y-1 text-caption">
            {data.decision.campaigns.map((c) => (
              <li key={c.id} className="flex items-center justify-between gap-3">
                <span className="truncate text-foreground-secondary">{c.name}</span>
                <span className={c.inHours ? "text-status-success" : "text-foreground-faint"}>
                  {c.inHours ? "in hours" : "outside hours"} · {c.hours}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="flex items-center gap-3">
        <Button type="button" size="sm" onClick={checkNow} disabled={running}>
          {running ? "Checking…" : "Check now"}
        </Button>
        {result && <span className="text-caption text-foreground-muted">{result}</span>}
      </div>

      {data.events.length > 0 && (
        <div>
          <p className="mb-1 text-2xs font-semibold uppercase tracking-[0.12em] text-foreground-faint">
            Recent GPU activity
          </p>
          <ul className="space-y-1 text-caption">
            {data.events.map((e, i) => (
              <li key={i} className="text-foreground-muted">
                <span className="text-foreground-faint">{new Date(e.created_at).toLocaleString()}</span>{" "}
                <span className="font-medium text-foreground-secondary">{e.action}</span> {e.detail}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
