import { timingSafeEqual } from "node:crypto";

/** Constant-time check of "Authorization: Bearer <secret>" (or ?token= for simple cron hosts). */
export function hasMachineSecret(request: Request, ...envNames: string[]): boolean {
  const header = request.headers.get("authorization") ?? "";
  const bearer = header.toLowerCase().startsWith("bearer ") ? header.slice(7).trim() : "";
  const token = bearer || new URL(request.url).searchParams.get("token")?.trim() || "";
  if (!token) return false;
  for (const name of envNames) {
    const secret = process.env[name]?.trim();
    if (!secret) continue;
    const a = Buffer.from(token);
    const b = Buffer.from(secret);
    if (a.length === b.length && timingSafeEqual(a, b)) return true;
  }
  return false;
}
