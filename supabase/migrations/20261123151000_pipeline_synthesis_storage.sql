-- Existing run rows are retained without backfill. Archive new immutable
-- synthesis snapshots by their content, and keep receipts small.
create table public.pipeline_synthesis_artifacts (
  digest bytea primary key check (octet_length(digest) = 32),
  payload jsonb not null check (jsonb_typeof(payload) = 'object')
);
create table public.pipeline_run_artifacts (
  run_id bigint not null references public.pipeline_runs(id),
  attempt integer not null check (attempt > 0),
  kind text not null check (kind in ('packet', 'disposition')),
  ordinal integer not null check (ordinal between 1 and 24),
  digest bytea not null references public.pipeline_synthesis_artifacts(digest),
  primary key (run_id, attempt, kind, ordinal)
);
alter table public.pipeline_synthesis_artifacts enable row level security;
alter table public.pipeline_run_artifacts enable row level security;
revoke all on public.pipeline_synthesis_artifacts, public.pipeline_run_artifacts
  from public, anon, authenticated, service_role;
grant select, insert on public.pipeline_synthesis_artifacts, public.pipeline_run_artifacts
  to service_role;

create function public.signal_pipeline_finish_v1(
  p_id bigint, p_attempt integer, p_finished_at timestamptz, p_status text,
  p_details jsonb, p_packets jsonb, p_dispositions jsonb
)
returns boolean language plpgsql security invoker set search_path = '' as $$
declare
  receipt public.pipeline_runs;
  receipt_key text;
begin
  select run_key into receipt_key from public.pipeline_runs where id = p_id;
  if not found then return false; end if;

  -- Share the claim lock. A superseded attempt cannot publish artifacts or
  -- overwrite the active receipt, even if the old worker finishes late.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(receipt_key, 0));
  select * into receipt from public.pipeline_runs where id = p_id for update;
  if not found or receipt.attempts is distinct from p_attempt or receipt.run_status <> 'running' then
    return false;
  end if;

  if p_status is null or p_status not in ('completed', 'partial', 'failed')
     or p_finished_at is null
     or jsonb_typeof(p_details) is distinct from 'object'
     or octet_length(p_details::text) > 65536
     or jsonb_typeof(p_packets) is distinct from 'array'
     or jsonb_typeof(p_dispositions) is distinct from 'array' then
    raise exception 'Invalid pipeline receipt' using errcode = '22023';
  end if;
  if jsonb_array_length(p_packets) <> jsonb_array_length(p_dispositions)
     or jsonb_array_length(p_packets) > 24 then
    raise exception 'Invalid synthesis artifact count' using errcode = '22023';
  end if;
  if p_details #> '{analysis,investigation_synthesis}' is not null then
    if (p_details #>> '{analysis,investigation_synthesis,artifacts_version}') is distinct from '1'
       or jsonb_typeof(p_details #> '{analysis,investigation_synthesis,captured_at}') is distinct from 'string'
       or p_details #> '{analysis,investigation_synthesis,packets}' is not null
       or p_details #> '{analysis,investigation_synthesis,dispositions}' is not null then
      raise exception 'Invalid synthesis artifact receipt' using errcode = '22023';
    end if;
  elsif jsonb_array_length(p_packets) > 0 then
    raise exception 'Missing synthesis artifact receipt' using errcode = '22023';
  end if;

  -- Use a stable insert order so concurrent runs agree on artifact lock order.
  with payloads as (
    select value as payload from jsonb_array_elements(p_packets)
    union
    select value from jsonb_array_elements(p_dispositions)
  )
  insert into public.pipeline_synthesis_artifacts (digest, payload)
  select sha256(convert_to(payload::text, 'UTF8')), payload
    from payloads order by 1
  on conflict (digest) do nothing;

  insert into public.pipeline_run_artifacts (run_id, attempt, kind, ordinal, digest)
  select p_id, p_attempt, 'packet', ordinal::integer, sha256(convert_to(payload::text, 'UTF8'))
  from jsonb_array_elements(p_packets) with ordinality as packet(payload, ordinal)
  union all
  select p_id, p_attempt, 'disposition', ordinal::integer, sha256(convert_to(payload::text, 'UTF8'))
  from jsonb_array_elements(p_dispositions) with ordinality as disposition(payload, ordinal);

  update public.pipeline_runs
     set finished_at = p_finished_at, run_status = p_status, details = p_details
   where id = p_id;
  return true;
end $$;

create function public.signal_pipeline_artifacts_v1(p_id bigint, p_attempt integer, p_kind text)
returns jsonb language sql stable security invoker set search_path = '' as $$
  select coalesce(jsonb_agg(artifact.payload order by reference.ordinal), '[]'::jsonb)
  from public.pipeline_run_artifacts reference
  join public.pipeline_synthesis_artifacts artifact using (digest)
  where reference.run_id = p_id and reference.attempt = p_attempt and reference.kind = p_kind;
$$;

create function public.signal_pipeline_synthesis_baseline_v1(p_before bigint)
returns jsonb language sql stable security invoker set search_path = '' as $$
  select case when (run.details #>> '{analysis,investigation_synthesis,artifacts_version}') = '1'
    then public.signal_pipeline_artifacts_v1(run.id, run.attempts, 'disposition')
    else run.details #> '{analysis,investigation_synthesis,dispositions}'
  end
  from public.pipeline_runs run
  where run.id < p_before and run.run_status = 'completed'
    and run.details #> '{analysis,investigation_synthesis}' is not null
  order by run.id desc limit 1;
$$;

create function public.signal_pipeline_detail_v1(p_id bigint)
returns jsonb language sql stable security invoker set search_path = '' as $$
  select case when (run.details #>> '{analysis,investigation_synthesis,artifacts_version}') = '1' then
    jsonb_set(to_jsonb(run), '{details,analysis,investigation_synthesis}',
      ((run.details #> '{analysis,investigation_synthesis}') - 'artifacts_version')
      || jsonb_build_object(
        'packets', (
          select coalesce(jsonb_agg(
            snapshot.payload || jsonb_build_object('captured_at', run.details #> '{analysis,investigation_synthesis,captured_at}')
            order by snapshot.ordinal), '[]'::jsonb)
          from jsonb_array_elements(public.signal_pipeline_artifacts_v1(run.id, run.attempts, 'packet'))
               with ordinality as snapshot(payload, ordinal)
        ),
        'dispositions', public.signal_pipeline_artifacts_v1(run.id, run.attempts, 'disposition')
      )
    )
  else to_jsonb(run) end
  from public.pipeline_runs run where run.id = p_id;
$$;

revoke all on function public.signal_pipeline_finish_v1(bigint,integer,timestamptz,text,jsonb,jsonb,jsonb),
  public.signal_pipeline_artifacts_v1(bigint,integer,text),
  public.signal_pipeline_synthesis_baseline_v1(bigint), public.signal_pipeline_detail_v1(bigint)
  from public, anon, authenticated;
grant execute on function public.signal_pipeline_finish_v1(bigint,integer,timestamptz,text,jsonb,jsonb,jsonb),
  public.signal_pipeline_artifacts_v1(bigint,integer,text),
  public.signal_pipeline_synthesis_baseline_v1(bigint), public.signal_pipeline_detail_v1(bigint)
  to service_role;
notify pgrst, 'reload schema';
