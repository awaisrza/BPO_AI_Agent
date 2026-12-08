"use client";

import { useCallback, useEffect, useState } from "react";
import { AudioLines, RefreshCw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ProgressBar } from "@/components/ui/progress-bar";
import { readJsonResponse } from "@/lib/fetch-json";

export type VoiceLibraryStatus = {
  status: "none" | "queued" | "building" | "ready" | "failed" | "not_installed";
  total_lines?: number;
  ready_lines?: number;
  new_lines?: number;
  error?: string | null;
  message?: string;
  requested_at?: string;
  finished_at?: string | null;
  updated_at?: string;
};

const BADGE: Record<VoiceLibraryStatus["status"], { label: string; variant: "default" | "success" | "warning" | "danger" | "info" }> = {
  none: { label: "Not recorded", variant: "default" },
  queued: { label: "Waiting for GPU", variant: "warning" },
  building: { label: "Recording", variant: "info" },
  ready: { label: "Ready", variant: "success" },
  failed: { label: "Partly recorded", variant: "danger" },
  not_installed: { label: "Not set up", variant: "default" },
};

function describe(s: VoiceLibraryStatus): string {
  switch (s.status) {
    case "none":
      return "Save the campaign to record its script lines. Bots then play them instantly instead of generating them on the GPU.";
    case "queued":
      return "Queued. Lines are recorded as soon as the GPU is running; bots still work meanwhile (they record missing lines at startup).";
    case "building":
      return "The GPU is recording this campaign's lines now.";
    case "ready":
      return s.new_lines
        ? `All lines recorded (${s.new_lines} new this time). Bots load them at startup with no GPU work.`
        : "All lines recorded. Bots load them at startup with no GPU work.";
    case "failed":
      return s.error ?? "Some lines could not be recorded; bots will speak them live.";
    case "not_installed":
      return s.message ?? "Run dashboard/supabase/add-voice-library.sql in Supabase.";
  }
}

/** Audio library status for a campaign. Bump ``refreshKey`` after a save to reload. */
export function VoiceLibraryPanel({
  campaignId,
  refreshKey = 0,
}: {
  campaignId: string;
  refreshKey?: number;
}) {
  const [state, setState] = useState<VoiceLibraryStatus | null>(null);
  const [error, setError] = useState("");
  const [requesting, setRequesting] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await fetch(`/api/campaigns/${campaignId}/voice-library`, { cache: "no-store" });
      const data = await readJsonResponse<VoiceLibraryStatus & { error?: string }>(res);
      if (!res.ok) throw new Error(data.error ?? "Could not load audio library status.");
      setState(data);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load audio library status.");
    }
  }, [campaignId]);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  // Poll while the GPU has work to do.
  useEffect(() => {
    if (state?.status !== "queued" && state?.status !== "building") return;
    const timer = setInterval(() => void load(), 5000);
    return () => clearInterval(timer);
  }, [state?.status, load]);

  async function recordNow() {
    setRequesting(true);
    try {
      const res = await fetch(`/api/campaigns/${campaignId}/voice-library`, { method: "POST" });
      const data = await readJsonResponse<VoiceLibraryStatus & { error?: string }>(res);
      if (!res.ok && data.status !== "not_installed") {
        throw new Error(data.error ?? "Could not queue recording.");
      }
      setState(data);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not queue recording.");
    } finally {
      setRequesting(false);
    }
  }

  const status = state?.status ?? "none";
  const badge = BADGE[status];
  const total = state?.total_lines ?? 0;
  const ready = state?.ready_lines ?? 0;

  return (
    <div className="space-y-3 rounded-md border border-surface-border-subtle bg-surface-overlay/50 px-3 py-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2">
          <AudioLines className="h-4 w-4 shrink-0 text-foreground-muted" />
          <p className="truncate text-body text-foreground-secondary">Audio library</p>
          {state && (
            <Badge variant={badge.variant} dot>
              {badge.label}
            </Badge>
          )}
        </div>
        {status !== "not_installed" && (
          <Button
            variant="secondary"
            size="sm"
            onClick={() => void recordNow()}
            disabled={requesting || status === "queued" || status === "building"}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            {requesting ? "Queuing…" : status === "none" ? "Record lines" : "Re-check lines"}
          </Button>
        )}
      </div>

      {total > 0 && (status === "building" || status === "ready" || status === "failed") && (
        <ProgressBar value={ready} max={total} label="Lines recorded" />
      )}

      {state && <p className="text-caption text-foreground-muted">{describe(state)}</p>}
      {error && <p className="text-caption text-status-danger">{error}</p>}
    </div>
  );
}

/** Queue a recording after the campaign is saved. Never throws — saving must not fail on this. */
export async function requestVoiceLibraryBuild(campaignId: string): Promise<void> {
  try {
    await fetch(`/api/campaigns/${campaignId}/voice-library`, { method: "POST" });
  } catch {
    // The panel shows the status; a failed queue request is retried on the next save.
  }
}
