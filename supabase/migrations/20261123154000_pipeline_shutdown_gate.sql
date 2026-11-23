-- Keep existing cron records and entry-point names. The database owner must
-- enable this switch explicitly, independently of the web process environment.
create table private.signal_desk_pipeline_control (
  singleton boolean primary key default true check (singleton),
  enabled boolean not null default false
);
alter table private.signal_desk_pipeline_control enable row level security;
revoke all on private.signal_desk_pipeline_control from public, anon, authenticated, service_role;
insert into private.signal_desk_pipeline_control(singleton, enabled) values (true, false);

create function private.signal_desk_pipeline_enabled()
returns boolean language sql stable security invoker set search_path = '' as $$
  select coalesce((select enabled from private.signal_desk_pipeline_control where singleton), false)
$$;
revoke all on function private.signal_desk_pipeline_enabled() from public, anon, authenticated, service_role;

alter function private.dispatch_signal_collection() rename to signal_desk_collection_dispatch_impl;
alter function private.dispatch_market_feeds() rename to signal_desk_market_feed_dispatch_impl;
alter function private.dispatch_market_forecasts_v1() rename to signal_desk_forecast_dispatch_impl;
alter function private.market_watch_evaluate_v1(text) rename to signal_desk_market_watch_impl;

create function private.dispatch_signal_collection()
returns bigint language plpgsql security invoker set search_path = '' as $$
begin
  if not private.signal_desk_pipeline_enabled() then return null; end if;
  return private.signal_desk_collection_dispatch_impl();
end;
$$;

create function private.dispatch_market_feeds()
returns bigint language plpgsql security invoker set search_path = '' as $$
begin
  if not private.signal_desk_pipeline_enabled() then return null; end if;
  return private.signal_desk_market_feed_dispatch_impl();
end;
$$;

create function private.dispatch_market_forecasts_v1()
returns bigint language plpgsql security invoker set search_path = '' as $$
begin
  if not private.signal_desk_pipeline_enabled() then return null; end if;
  return private.signal_desk_forecast_dispatch_impl();
end;
$$;

create function private.market_watch_evaluate_v1(p_trigger text default 'manual')
returns jsonb language plpgsql security invoker set search_path = '' as $$
begin
  if not private.signal_desk_pipeline_enabled() then
    return pg_catalog.jsonb_build_object('status', 'pipeline_disabled', 'new_signals', 0, 'orders_placed', false);
  end if;
  return private.signal_desk_market_watch_impl(p_trigger);
end;
$$;

revoke all on function private.dispatch_signal_collection(), private.dispatch_market_feeds(),
  private.dispatch_market_forecasts_v1(), private.market_watch_evaluate_v1(text),
  private.signal_desk_collection_dispatch_impl(), private.signal_desk_market_feed_dispatch_impl(),
  private.signal_desk_forecast_dispatch_impl(), private.signal_desk_market_watch_impl(text)
  from public, anon, authenticated, service_role;
