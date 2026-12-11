"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Trash2, Upload } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { readJsonResponse } from "@/lib/fetch-json";
import type { VoiceOption } from "@/lib/voices";

type VoicesResponse = { voices: VoiceOption[]; uploads: "ok" | "not_installed"; message?: string };

/** Load the voice list once for a page (Settings → Voices, campaign editor). */
export function useVoices() {
  const [data, setData] = useState<VoicesResponse | null>(null);
  const [error, setError] = useState("");
  const reload = useCallback(async () => {
    try {
      const res = await fetch("/api/voices", { cache: "no-store" });
      const json = await readJsonResponse<VoicesResponse & { error?: string }>(res);
      if (!res.ok) throw new Error(json.error || "Could not load voices.");
      setData(json);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load voices.");
    }
  }, []);
  useEffect(() => {
    void reload();
  }, [reload]);
  return { data, error, reload };
}

export function VoicesPanel() {
  const { data, error, reload } = useVoices();
  const [name, setName] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ kind: "error" | "success"; text: string } | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  async function upload() {
    if (!file) return;
    setBusy(true);
    setMessage(null);
    try {
      const form = new FormData();
      form.append("file", file);
      form.append("name", name.trim() || file.name.replace(/\.wav$/i, ""));
      const res = await fetch("/api/voices", { method: "POST", body: form });
      const json = await readJsonResponse<{ error?: string; name?: string }>(res);
      if (!res.ok) throw new Error(json.error || "Upload failed.");
      setMessage({ kind: "success", text: `Uploaded “${json.name}”. Pick it in a campaign's Details tab.` });
      setName("");
      setFile(null);
      if (fileInput.current) fileInput.current.value = "";
      await reload();
    } catch (err) {
      setMessage({ kind: "error", text: err instanceof Error ? err.message : "Upload failed." });
    } finally {
      setBusy(false);
    }
  }

  async function remove(voice: VoiceOption) {
    if (!window.confirm(`Delete “${voice.name}”? Campaigns using it go back to the default voice.`)) return;
    setBusy(true);
    setMessage(null);
    try {
      const res = await fetch(`/api/voices/${voice.id}`, { method: "DELETE" });
      const json = await readJsonResponse<{ error?: string; campaignsReset?: number }>(res);
      if (!res.ok) throw new Error(json.error || "Delete failed.");
      const n = json.campaignsReset ?? 0;
      setMessage({
        kind: "success",
        text: n ? `Deleted. ${n} campaign(s) switched to the default voice.` : "Deleted.",
      });
      await reload();
    } catch (err) {
      setMessage({ kind: "error", text: err instanceof Error ? err.message : "Delete failed." });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-5">
      <p className="text-caption text-foreground-muted">
        The bot clones the voice in the sample. Pick a voice per campaign in the campaign&apos;s
        Details tab; the next call uses it.
      </p>

      {error && <Alert>{error}</Alert>}
      {message && <Alert variant={message.kind}>{message.text}</Alert>}

      <div className="divide-y divide-surface-border rounded-lg border border-surface-border">
        {!data && <p className="px-4 py-3 text-sm text-foreground-muted">Loading voices…</p>}
        {data?.voices.map((v) => (
          <div key={v.id} className="flex flex-wrap items-center gap-3 px-4 py-3">
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <p className="text-body font-medium text-foreground">{v.name}</p>
                {v.builtin && <Badge variant="default">Built-in</Badge>}
              </div>
              <p className="text-caption text-foreground-muted">{v.description}</p>
            </div>
            {v.url && (
              <audio controls preload="none" src={v.url} className="h-8 max-w-[240px]" />
            )}
            {!v.builtin && (
              <Button
                variant="danger"
                size="sm"
                disabled={busy}
                onClick={() => void remove(v)}
                aria-label={`Delete ${v.name}`}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            )}
          </div>
        ))}
      </div>

      <div className="space-y-3 rounded-lg border border-surface-border px-4 py-4">
        <p className="text-body font-medium text-foreground">Upload a voice</p>
        {data?.uploads === "not_installed" ? (
          <Alert variant="warning">{data.message}</Alert>
        ) : (
          <>
            <p className="text-caption text-foreground-muted">
              WAV file, 10–30 seconds of one person talking naturally, no music or background noise.
              The bot copies its energy and pace, so a confident, upbeat sample sounds best.
            </p>
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
              <Input
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Voice name, e.g. Sarah — upbeat"
                maxLength={80}
                className="sm:max-w-xs"
              />
              <input
                ref={fileInput}
                type="file"
                accept=".wav,audio/wav,audio/x-wav"
                onChange={(e) => setFile(e.target.files?.[0] ?? null)}
                className="text-caption text-foreground-secondary"
              />
              <Button size="sm" disabled={!file || busy} onClick={() => void upload()}>
                <Upload className="h-3.5 w-3.5" />
                {busy ? "Uploading…" : "Upload"}
              </Button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
