-- Roll back app code first and keep the owner shutdown gate and disabled cron state.
-- Reverse only Phase Four routines. Dispatch receipts and intelligence history are retained.
begin;
do $rollback$
declare dispatcher name;
begin
  dispatcher := case
    when to_regprocedure('private.signal_desk_collection_dispatch_impl()') is not null
      then 'signal_desk_collection_dispatch_impl'
    else 'dispatch_signal_collection'
  end;
  execute format($definition$
create or replace function private.%I()
returns bigint language plpgsql security invoker set search_path='' as $dispatcher$
declare token text; req bigint; k text;
begin
 update private.signal_dispatches d set status_code=r.status_code,error_message=case when r.error_msg is not null then 'HTTP transport failure' else null end
 from net._http_response r where r.id=d.request_id and d.status_code is null;
 k:='cron:'||to_char(now() at time zone 'UTC','YYYYMMDDHH24')||':'||floor(extract(minute from now() at time zone 'UTC')/15)::text;
 select d.request_id into req from private.signal_dispatches d join net._http_response r on r.id=d.request_id
 where d.run_key=k and private.signal_response_complete(r.status_code,r.content) order by d.dispatched_at desc limit 1;
 if req is not null then return req;end if;
 select decrypted_secret into strict token from vault.decrypted_secrets where name='signal_desk_scheduler';
 req:=net.http_post(url:='https://geopolitical-signal-desk.onrender.com/v1/pipeline/scheduled',
   headers:=jsonb_build_object('Content-Type','application/json','Authorization','Bearer '||token),
   body:=jsonb_build_object('run_key',k),timeout_milliseconds:=240000);
 insert into private.signal_dispatches(request_id,run_key) values(req,k);
 return req;
end;
$dispatcher$;
$definition$, dispatcher);
  execute format('revoke all on function private.%I() from public,anon,authenticated,service_role', dispatcher);
end;
$rollback$;
drop function private.signal_dispatch_outcome_v2(integer,text);
drop function public.signal_investigation_inputs_v1(bigint);
drop function public.signal_correlate_batch_v1(jsonb,jsonb,jsonb);
notify pgrst, 'reload schema';
commit;
