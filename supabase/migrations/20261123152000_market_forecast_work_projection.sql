-- Preserve existing RPCs for historical and external consumers. The forecast
-- worker only needs the selected work fields and its latest evaluation receipt.
create function public.market_pending_forecasts_v2()
returns jsonb language sql stable security invoker set search_path = '' as $$
  with due as materialized (
    select f.id, f.symbol, f.issued_at, f.target_session, f.reference_session,
      f.reference_close::text as reference_close, f.direction,
      (select e.target_close::text from public.market_forecast_evaluations e
        where e.forecast_id = f.id and e.status = 'OBSERVED'
        order by e.id limit 1) as previous_target_close
    from public.market_forecasts f
    where clock_timestamp() >= (f.target_session + time '16:30') at time zone 'America/New_York'
      and not exists (select 1 from public.market_forecast_evaluations e
        where e.forecast_id = f.id and e.status = 'UNSCORABLE_ABSTENTION')
      and (f.target_session >= (clock_timestamp() at time zone 'America/New_York')::date - 10
        or not exists (select 1 from public.market_forecast_evaluations e
          where e.forecast_id = f.id and e.status = 'OBSERVED'))
    order by f.id limit 100
  )
  select coalesce(jsonb_agg(to_jsonb(work) order by work.id), '[]'::jsonb)
  from (
    select due.*, latest.status as last_evaluation_status,
      latest.capture_id as last_evaluation_capture_id,
      latest.target_close::text as last_evaluation_target_close
    from due left join lateral (
      select e.status, e.capture_id, e.target_close
      from public.market_forecast_evaluations e
      where e.forecast_id = due.id order by e.id desc limit 1
    ) latest on true
  ) work
$$;

create function public.market_capture_forecast_prices_receipt_v1(p jsonb)
returns jsonb language sql volatile security invoker set search_path = '' as $$
  with stored as materialized (select public.market_capture_forecast_prices_v1(p) as receipt)
  select case when receipt->'input_bars' = p->'input_bars' then receipt - 'input_bars'
    else receipt end
  from stored
$$;

create function public.market_record_risk_brief_receipt_v1(p jsonb)
returns jsonb language sql volatile security invoker set search_path = '' as $$
  select public.market_record_risk_brief_v1(p) - 'payload'
$$;

revoke all on function public.market_pending_forecasts_v2(),
  public.market_capture_forecast_prices_receipt_v1(jsonb),
  public.market_record_risk_brief_receipt_v1(jsonb) from public, anon, authenticated;
grant execute on function public.market_pending_forecasts_v2(),
  public.market_capture_forecast_prices_receipt_v1(jsonb),
  public.market_record_risk_brief_receipt_v1(jsonb) to service_role;
notify pgrst, 'reload schema';
