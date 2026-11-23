-- Roll the application back first. These worker-only wrappers hold no state.
drop function public.market_pending_forecasts_v2();
drop function public.market_capture_forecast_prices_receipt_v1(jsonb);
drop function public.market_record_risk_brief_receipt_v1(jsonb);
notify pgrst, 'reload schema';
