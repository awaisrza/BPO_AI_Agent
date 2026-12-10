-- v2 GPU scheduler: the dashboard remembers which GPU pod is live and its public
-- ports, so nobody has to paste a new IP/port into Vercel or the dialer after a
-- restart. Safe to run multiple times.
--
-- Only the server (service role) reads or writes these tables; RLS is on with no
-- policies, so browser clients can't touch them.

create table if not exists gpu_hosts (
  id text primary key default 'primary',
  provider text not null default 'runpod',          -- runpod | vast | manual
  pod_id text,                                       -- RunPod pod id currently in use
  public_ip text,
  port_map jsonb not null default '{}'::jsonb,       -- {"10100": 41234, "10200": 41235, ...}
  status text not null default 'unknown',            -- running | starting | stopped | replacing | error | unknown
  desired_on boolean not null default false,
  gpu_type text,
  cost_per_hr numeric,
  on_since timestamptz,
  off_since timestamptz,                             -- first check that wanted it off
  unhealthy_since timestamptz,                       -- first failed health check while on
  last_check_at timestamptz,
  last_action text,
  last_error text,
  updated_at timestamptz not null default now()
);

alter table gpu_hosts enable row level security;

create table if not exists gpu_host_events (
  id bigserial primary key,
  host_id text not null default 'primary',
  action text not null,                              -- start | stop | replace | deploy | terminate | error | ports
  detail text,
  created_at timestamptz not null default now()
);

create index if not exists gpu_host_events_recent on gpu_host_events (host_id, created_at desc);

alter table gpu_host_events enable row level security;

insert into gpu_hosts (id) values ('primary') on conflict (id) do nothing;

-- Keep the GPU on after a manual "Run" outside calling hours (test calls).
alter table gpu_hosts add column if not exists hold_on_until timestamptz;

-- Dashboard on/off switch for the auto schedule (null = use GPU_SCHEDULE_ENABLED).
alter table gpu_hosts add column if not exists schedule_enabled boolean;
