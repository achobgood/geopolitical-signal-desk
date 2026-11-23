-- Roll back only after all four jobs are inactive and the HTTP app is disabled.
-- No historical data or cron job definition is removed.
begin;
do $$
begin
  if exists (
    select 1 from cron.job where jobname in (
      'signal-desk-collection-dispatch', 'market-reference-feeds',
      'market-evidence-watch', 'market-forecast-cycle'
    ) and active
  ) then
    raise exception 'Deactivate Signal Desk jobs before rollback';
  end if;
end;
$$;
drop function private.dispatch_signal_collection(), private.dispatch_market_feeds(),
  private.dispatch_market_forecasts_v1(), private.market_watch_evaluate_v1(text);
alter function private.signal_desk_collection_dispatch_impl() rename to dispatch_signal_collection;
alter function private.signal_desk_market_feed_dispatch_impl() rename to dispatch_market_feeds;
alter function private.signal_desk_forecast_dispatch_impl() rename to dispatch_market_forecasts_v1;
alter function private.signal_desk_market_watch_impl(text) rename to market_watch_evaluate_v1;
drop function private.signal_desk_pipeline_enabled();
drop table private.signal_desk_pipeline_control;
commit;
