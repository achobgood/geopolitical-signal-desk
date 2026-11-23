-- Keep the operator RPCs and data contracts. Collapse automatic correlation to
-- one transaction using the same write and provenance rules for new work.
create function public.signal_correlate_batch_v1(p_topics jsonb, p_relationships jsonb, p_triage jsonb)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
 item jsonb;
 receipt jsonb;
 links integer := 0;
 triage integer := 0;
 skipped integer := 0;
begin
 if jsonb_typeof(p_topics) is distinct from 'array'
 or jsonb_typeof(p_relationships) is distinct from 'array'
 or jsonb_typeof(p_triage) is distinct from 'array' then
  raise exception 'Correlation batch requires arrays';
 end if;
 if jsonb_array_length(p_topics) > 300 or jsonb_array_length(p_relationships) > 299
 or jsonb_array_length(p_triage) > 3 then
  raise exception 'Correlation batch exceeds its cap';
 end if;

 -- Serialize automated comparison and writes, including runs with different
 -- claim keys. Existing uniqueness handles overlap with the operator RPCs.
 perform pg_catalog.pg_advisory_xact_lock(147817264, 1);

 for item in select value from jsonb_array_elements(p_relationships) loop
  if item->>'relation_type' is distinct from 'same_origin' then
   raise exception 'Invalid automated relation';
  end if;
  if exists (select 1 from public.lead_relations
    where lead_id = (item->>'lead_id')::bigint and other_lead_id = (item->>'other_lead_id')::bigint
      and relation_type = 'same_origin') then
   skipped := skipped + 1;
   continue;
  end if;
  receipt := public.signal_relation_v1(item, 'pipeline:origin-trace');
  links := links + (receipt->>'created')::boolean::integer;
 end loop;

 for item in select value from jsonb_array_elements(p_topics) loop
  if coalesce(item->>'canonical_key', '') !~ '^topic-review:[0-9a-f]{64}$'
   or jsonb_typeof(item->'lead_ids') is distinct from 'array' then
   raise exception 'Invalid topic queue';
  end if;
  if jsonb_array_length(item->'lead_ids') not between 1 and 100 then
   raise exception 'Topic queue exceeds its cap';
  end if;
  if not exists (select 1 from jsonb_array_elements_text(item->'lead_ids') as ids(id)
    where not exists (
      select 1 from public.clusters c join public.cluster_leads m on m.cluster_id = c.id
      where c.canonical_key = item->>'canonical_key' and m.lead_id = ids.id::bigint
    )) then
   skipped := skipped + 1;
   continue;
  end if;
  perform public.signal_cluster_v1(item, 'pipeline:topic-review');
 end loop;

 for item in select value from jsonb_array_elements(p_triage) loop
  if item->'payload'->>'assessment_origin' is distinct from 'automated_triage'
   or item->'payload'->>'hypothesis_key' is distinct from 'needs-source-review-v1'
   or coalesce(item->>'request_key', '') !~ '^[0-9a-f]{64}$' then
   raise exception 'Invalid automated triage task';
  end if;
  if exists (select 1 from public.assessments where request_key = item->>'request_key') then
   skipped := skipped + 1;
   continue;
  end if;
  receipt := public.signal_record_v1('assessment', item->'payload', item->>'request_key', 'pipeline:automated-triage');
  triage := triage + (receipt->>'created')::boolean::integer;
 end loop;
 return jsonb_build_object('new_same_origin_relations', links, 'new_triage_tasks', triage,
                           'duplicate_correlation_operations', skipped);
end $$;
revoke all on function public.signal_correlate_batch_v1(jsonb,jsonb,jsonb) from public,anon,authenticated;
grant execute on function public.signal_correlate_batch_v1(jsonb,jsonb,jsonb) to service_role;

-- Fetch one cluster's snapshot at a time. A 101st membership or version
-- preserves the existing truncation signal while actual evidence caps at 100.
create function public.signal_investigation_inputs_v1(p_cluster_id bigint)
returns jsonb language sql stable security invoker set search_path = '' as $$
 with links as materialized (
  select lead_id, rationale from public.cluster_leads where cluster_id = p_cluster_id
  order by lead_id desc limit 101
 ), versions as (
  select id, created_at, scenario, confidence, rationale,
     analysis->'as_of' as as_of, analysis->'assessment_origin' as assessment_origin,
     analysis->'hypothesis_key' as hypothesis_key, analysis->'evidence' as evidence,
     analysis->'strengthening_conditions' as strengthening_conditions,
     analysis->'falsification_criteria' as falsification_criteria
  from public.assessments where cluster_id = p_cluster_id order by id desc limit 101
 ), observations as (
  select l.id, l.source_url, l.observation, l.source_kind, l.status, l.original_posted_at,
     l.claimed_event_at, l.created_at, l.capture_time_note, l.source_platform, l.provenance
  from public.leads l join (select lead_id from links order by lead_id desc limit 100) m on m.lead_id = l.id
 )
 select jsonb_build_object(
  'links', coalesce((select jsonb_agg(to_jsonb(links) order by lead_id desc) from links), '[]'::jsonb),
  'versions', coalesce((select jsonb_agg(to_jsonb(versions) order by id desc) from versions), '[]'::jsonb),
  'leads', coalesce((select jsonb_agg(to_jsonb(observations) order by id desc) from observations), '[]'::jsonb)
 )
$$;
revoke all on function public.signal_investigation_inputs_v1(bigint) from public,anon,authenticated;
grant execute on function public.signal_investigation_inputs_v1(bigint) to service_role;

create function private.signal_dispatch_outcome_v2(p_status integer, p_content text)
returns integer language plpgsql immutable security invoker set search_path = '' as $$
begin
 if p_status = 503 and p_content::jsonb->>'code' = 'storage_quota_restricted' then
  return 402;
 end if;
 if p_status = 200 and not private.signal_response_complete(p_status, p_content) then
  return 502;
 end if;
 return coalesce(p_status, 504);
exception when invalid_text_representation then
 return p_status;
end $$;
revoke all on function private.signal_dispatch_outcome_v2(integer,text) from public,anon,authenticated,service_role;

create or replace function private.dispatch_signal_collection()
returns bigint language plpgsql security invoker set search_path = '' as $$
declare
 token text;
 req bigint;
 k text;
 instant timestamptz := clock_timestamp();
 recent record;
 attempts integer := 0;
 cooldown_seconds double precision;
begin
 if not pg_catalog.pg_try_advisory_xact_lock(147817264, 2) then return null; end if;
 k := 'cron:' || to_char(instant at time zone 'UTC','YYYYMMDDHH24') || ':'
      || floor(extract(minute from instant at time zone 'UTC') / 15)::text;

 -- Limit inspection to the latest six receipts. Four minutes is the pg_net
 -- request deadline, so an unresolved recent dispatch suppresses overlap.
 for recent in
  select d.request_id, d.run_key, d.dispatched_at, r.content,
    case when r.id is not null then private.signal_dispatch_outcome_v2(r.status_code, r.content)
         when d.status_code is not null then d.status_code
         when instant - d.dispatched_at >= interval '4 minutes' then 504 end as outcome
  from (select * from private.signal_dispatches order by request_id desc limit 6) d
  left join net._http_response r on r.id = d.request_id
  order by d.request_id desc
 loop
  if recent.outcome is not null then
   update private.signal_dispatches d set status_code = recent.outcome,
    error_message = case recent.outcome when 402 then 'Upstream storage quota restricted'
                    when 504 then 'Dispatch timed out or its receipt expired' end
   where d.request_id = recent.request_id and d.status_code is distinct from recent.outcome;
  end if;
  if recent.run_key = k then
   attempts := attempts + 1;
   if private.signal_response_complete(recent.outcome, recent.content)
    or (recent.outcome between 400 and 499 and recent.outcome not in (408, 429)) then
    return recent.request_id;
   end if;
  end if;
  if recent.outcome is null then return recent.request_id; end if;
  if recent.outcome = 402 and instant - recent.dispatched_at < interval '24 hours' then return null; end if;
  if recent.outcome between 200 and 299 and recent.outcome <> 207 then exit; end if;
  if req is null then
   req := recent.request_id;
   -- Persisted dispatch time anchors exponential backoff. Stable per-request
   -- jitter keeps repeated cron ticks from moving the deadline.
   cooldown_seconds := 30 + (recent.request_id % 31)
      + least(1800, 120 * power(2, least(4,
           (select count(*) from (
             select d2.status_code from private.signal_dispatches d2
             where d2.request_id < recent.request_id order by d2.request_id desc limit 4
           ) previous where previous.status_code >= 300 or previous.status_code = 207)
         )));
   if instant - recent.dispatched_at < make_interval(secs := cooldown_seconds) then return null; end if;
  end if;
 end loop;
 if attempts >= 2 then return null; end if;

 select decrypted_secret into strict token from vault.decrypted_secrets where name = 'signal_desk_scheduler';
 req := net.http_post(url := 'https://geopolitical-signal-desk.onrender.com/v1/pipeline/scheduled',
   headers := jsonb_build_object('Content-Type', 'application/json', 'Authorization', 'Bearer ' || token),
   body := jsonb_build_object('run_key', k), timeout_milliseconds := 240000);
 insert into private.signal_dispatches(request_id, run_key) values(req, k);
 return req;
end $$;
revoke all on function private.dispatch_signal_collection() from public,anon,authenticated,service_role;
notify pgrst, 'reload schema';
