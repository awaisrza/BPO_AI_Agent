// Minimal in-memory stand-in for the Supabase query builder used by the GPU scheduler.
type Row = Record<string, unknown>;
export const db: Record<string, Row[]> = { campaigns: [], organizations: [], gpu_hosts: [], gpu_host_events: [] };

class Query {
  private filters: ((r: Row) => boolean)[] = [];
  private limitN = Infinity;
  private table: string;
  constructor(table: string) { this.table = table; }
  select() { return this; }
  eq(col: string, val: unknown) { this.filters.push((r) => r[col] === val); return this; }
  neq(col: string, val: unknown) { this.filters.push((r) => r[col] !== val); return this; }
  in(col: string, vals: unknown[]) { this.filters.push((r) => vals.includes(r[col])); return this; }
  order() { return this; }
  limit(n: number) { this.limitN = n; return this; }
  private rows() { return (db[this.table] ?? []).filter((r) => this.filters.every((f) => f(r))).slice(0, this.limitN); }
  maybeSingle() { return Promise.resolve({ data: this.rows()[0] ?? null, error: null }); }
  then(resolve: (v: { data: Row[]; error: null }) => unknown) { return Promise.resolve({ data: this.rows(), error: null }).then(resolve); }
  insert(row: Row) { (db[this.table] ??= []).push({ ...row, created_at: new Date().toISOString() }); return Promise.resolve({ error: null }); }
  upsert(row: Row) {
    const list = (db[this.table] ??= []);
    const i = list.findIndex((r) => r.id === row.id);
    if (i >= 0) list[i] = { ...list[i], ...row }; else list.push({ port_map: {}, status: "unknown", ...row });
    return Promise.resolve({ error: null });
  }
}

export function createAdminClient() {
  return { from: (table: string) => new Query(table) };
}
export function isAdminConfigured() { return true; }
