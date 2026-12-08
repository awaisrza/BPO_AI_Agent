-- v2 audio library: pre-recorded script lines (safe to run multiple times).
--
-- How it fits together:
--   1. Dashboard saves a campaign  -> request_voice_library_build(campaign) queues a job.
--   2. GPU builder (agent/run_voice_library_builder.py) claims queued jobs, works out every
--      line the bot can say, records only the ones not already in the library, uploads
--      them to the private "voice-lines" bucket and records them in voice_lines.
--   3. Bots load the clips at startup and play them instantly; the GPU only speaks
--      lines that are not in the library (rare, off-script answers).
--
-- Clips are content-addressed per org: {org_id}/{voice_id}/{line_key}.wav, where
-- line_key = sha256(voice settings + text). The same sentence used in two campaigns
-- is recorded once.

-- -----------------------------------------------------------------------------
-- 1. Manifest of recorded clips
-- -----------------------------------------------------------------------------
create table if not exists voice_lines (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references organizations(id) on delete cascade,
  voice_id text not null,
  line_key text not null,
  text text not null,
  sample_rate integer not null,
  storage_path text not null,
  bytes integer not null default 0,
  duration_ms integer not null default 0,
  created_at timestamptz not null default now(),
  last_used_at timestamptz,
  unique (org_id, line_key)
);

create index if not exists voice_lines_org_voice_idx on voice_lines (org_id, voice_id);

alter table voice_lines enable row level security;

drop policy if exists "org voice_lines select" on voice_lines;
create policy "org voice_lines select" on voice_lines
  for select using (org_id = auth_org_id());
-- Writes come only from the GPU builder (service role bypasses RLS).

-- -----------------------------------------------------------------------------
-- 2. Build queue: one row per campaign
-- -----------------------------------------------------------------------------
create table if not exists voice_library_jobs (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references organizations(id) on delete cascade,
  campaign_id uuid not null unique references campaigns(id) on delete cascade,
  status text not null default 'queued'
    check (status in ('queued', 'building', 'ready', 'failed')),
  -- Bumped on every save so a builder that finishes an older version
  -- can't mark a newer request as ready.
  generation integer not null default 1,
  voice_id text,
  total_lines integer not null default 0,
  ready_lines integer not null default 0,
  new_lines integer not null default 0,
  error text,
  requested_at timestamptz not null default now(),
  started_at timestamptz,
  finished_at timestamptz,
  updated_at timestamptz not null default now()
);

create index if not exists voice_library_jobs_status_idx
  on voice_library_jobs (status, requested_at);

alter table voice_library_jobs enable row level security;

drop policy if exists "org voice_library_jobs select" on voice_library_jobs;
create policy "org voice_library_jobs select" on voice_library_jobs
  for select using (org_id = auth_org_id());
-- Inserts/updates from the dashboard go through request_voice_library_build().

create or replace function request_voice_library_build(p_campaign_id uuid)
returns voice_library_jobs
language plpgsql
security definer
set search_path = public
as $$
declare
  v_org uuid;
  v_row voice_library_jobs;
begin
  select org_id into v_org from campaigns where id = p_campaign_id;
  if v_org is null then
    raise exception 'Campaign not found' using errcode = 'P0002';
  end if;
  -- Signed-in users may only queue their own org's campaigns.
  -- (auth.uid() is null for the service role, which may queue anything.)
  if auth.uid() is not null and v_org is distinct from auth_org_id() then
    raise exception 'Not allowed' using errcode = '42501';
  end if;

  insert into voice_library_jobs as j
    (org_id, campaign_id, status, generation, requested_at, updated_at, error)
  values
    (v_org, p_campaign_id, 'queued', 1, now(), now(), null)
  on conflict (campaign_id) do update
    set status = 'queued',
        generation = j.generation + 1,
        requested_at = now(),
        updated_at = now(),
        error = null
  returning * into v_row;

  return v_row;
end;
$$;

revoke all on function request_voice_library_build(uuid) from public;
grant execute on function request_voice_library_build(uuid) to authenticated, service_role;

-- -----------------------------------------------------------------------------
-- 3. Private storage bucket for the clips
-- -----------------------------------------------------------------------------
insert into storage.buckets (id, name, public)
values ('voice-lines', 'voice-lines', false)
on conflict (id) do nothing;

-- Org members can listen to their own clips (first folder = org id).
drop policy if exists "org voice-lines read" on storage.objects;
create policy "org voice-lines read" on storage.objects
  for select to authenticated
  using (
    bucket_id = 'voice-lines'
    and (storage.foldername(name))[1] = auth_org_id()::text
  );

notify pgrst, 'reload schema';
