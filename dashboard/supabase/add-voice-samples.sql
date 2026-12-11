-- v2 voice picker: uploaded voice samples (safe to run multiple times).
--
-- Settings → Voices uploads a WAV. A campaign picks a voice in its editor
-- (campaigns.voice_id). The GPU downloads the clip once, caches it on the volume
-- and clones that voice for the campaign's calls.
--
-- campaigns.voice_id holds either:
--   * null                -> GPU default voice
--   * 'builtin:<name>'    -> a voice shipped in the GPU image (no row here)
--   * a voice_samples.id  -> an uploaded sample (this table)

create table if not exists voice_samples (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references organizations(id) on delete cascade,
  name text not null check (char_length(name) between 1 and 80),
  storage_path text not null,
  sha256 text not null,
  bytes integer not null default 0,
  duration_ms integer not null default 0,
  created_at timestamptz not null default now()
);

create index if not exists voice_samples_org_idx on voice_samples (org_id, created_at desc);

alter table voice_samples enable row level security;

drop policy if exists "org voice_samples select" on voice_samples;
create policy "org voice_samples select" on voice_samples
  for select using (org_id = auth_org_id());
-- Inserts/deletes go through /api/voices (service role), which checks the org.

-- Private bucket for the clips: {org_id}/{sample_id}.wav
insert into storage.buckets (id, name, public)
values ('voice-samples', 'voice-samples', false)
on conflict (id) do nothing;

drop policy if exists "org voice-samples read" on storage.objects;
create policy "org voice-samples read" on storage.objects
  for select using (
    bucket_id = 'voice-samples'
    and (storage.foldername(name))[1] = auth_org_id()::text
  );

-- Reload PostgREST so the new table is visible immediately.
notify pgrst, 'reload schema';
