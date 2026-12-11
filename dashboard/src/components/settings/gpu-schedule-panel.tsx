"use client";

import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";

type Status = {
  schedule: {
    enabled: boolean;
    envEnabled: boolean;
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
  // A PC clock a few minutes off can make this negative; show "just now" then.
  if (s < 60) return s <= 5 ? "just now" : `${s}s ago`;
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

  // After an update the pod restarts on new ports: keep checking (which also
  // re-points the dialer and restarts the campaigns) until it's healthy again.
  const [followUntil, setFollowUntil] = useState(0);
  useEffect(() => {
    if (!followUntil) return;
    const id = setInterval(async () => {
      if (Date.now() > followUntil) {
        setFollowUntil(0);
        return;
      }
      try {
        const res = await fetch("/api/gpu/schedule", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "check" }),
        });
        const body = await res.json();
        await load();
        if (/healthy/.test(body.detail ?? "") && !/not answering/.test(body.detail ?? "")) {
          setResult("GPU is back on the newest version and healthy. Calls can run again.");
          setFollowUntil(0);
        }
      } catch {
        // keep trying until the deadline
      }
    }, 20_000);
    return () => clearInterval(id);
  }, [followUntil, load]);

  async function control(
    action: "check" | "enable" | "disable" | "keep_on" | "stop" | "update",
    label: string,
  ) {
    if (action === "stop" && !window.confirm("Stop the GPU now? Any calls in progress will drop.")) return;
    if (
      action === "update" &&
      !window.confirm(
        "Restart the GPU on the newest version? Calls in progress will drop and bots are offline for about 5–10 minutes.",
      )
    )
      return;
    setRunning(true);
    setResult(`${label}…`);
    try {
      const res = await fetch("/api/gpu/schedule", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(action === "keep_on" ? { action, minutes: 120 } : { action }),
      });
      const body = await res.json();
      setResult(body.detail ?? body.error ?? "Done.");
      if (action === "update" && body.ok && body.changed && /restart/i.test(body.detail ?? "")) {
        setFollowUntil(Date.now() + 20 * 60_000);
      }
      await load();
    } catch (err) {
      setResult(err instanceof Error ? err.message : `${label} failed.`);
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
      </div>

      <div className="flex items-center justify-between gap-4 rounded-lg border border-surface-border px-4 py-3">
        <div>
          <p className="text-body font-medium text-foreground">Auto schedule</p>
          <p className="text-caption text-foreground-muted">
            {data.schedule.enabled
              ? "On: the GPU starts before calling hours and stops when nothing needs it."
              : "Off: the GPU is never started or stopped automatically. Use the buttons below."}
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={data.schedule.enabled}
          aria-label="Auto schedule"
          disabled={running}
          onClick={() => control(data.schedule.enabled ? "disable" : "enable", data.schedule.enabled ? "Turning off" : "Turning on")}
          className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors disabled:opacity-40 ${
            data.schedule.enabled ? "bg-brand" : "bg-surface-border"
          }`}
        >
          <span
            className={`inline-block h-5 w-5 rounded-full bg-white shadow transition-transform ${
              data.schedule.enabled ? "translate-x-5" : "translate-x-0.5"
            }`}
          />
        </button>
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

      <div className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" size="sm" onClick={() => control("check", "Checking")} disabled={running}>
            Check now
          </Button>
          <Button
            type="button"
            size="sm"
            variant="secondary"
            onClick={() => control("keep_on", "Starting")}
            disabled={running}
          >
            Keep GPU on for 2 hours
          </Button>
          <Button
            type="button"
            size="sm"
            variant="secondary"
            onClick={() => control("update", "Checking for a newer version")}
            disabled={running || followUntil > 0}
          >
            {followUntil > 0 ? "Updating…" : "Update GPU to newest version"}
          </Button>
          <Button type="button" size="sm" variant="danger" onClick={() => control("stop", "Stopping")} disabled={running}>
            Stop GPU now
          </Button>
        </div>
        {result && <p className="text-caption text-foreground-muted">{result}</p>}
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
