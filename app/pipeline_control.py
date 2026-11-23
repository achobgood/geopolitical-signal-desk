"""Fail-closed pipeline control and process-local Supabase usage accounting."""
import asyncio
from collections import Counter, deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
import json
import logging
import os
import time


class PipelineStopped(Exception):
    pass


class PipelineLimitExceeded(Exception):
    pass


def _setting(name, default, maximum):
    try:
        number = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return number if 0 < number <= maximum else default


def limits():
    return {
        "rows_per_read": _setting("SIGNAL_DESK_MAX_ROWS", 500, 1000),
        "response_bytes": _setting("SIGNAL_DESK_MAX_RESPONSE_BYTES", 10 * 1024**2, 32 * 1024**2),
        "requests_per_run": _setting("SIGNAL_DESK_MAX_RUN_REQUESTS", 600, 2000),
        "bytes_per_run": _setting("SIGNAL_DESK_MAX_RUN_BYTES", 12 * 1024**2, 64 * 1024**2),
        "seconds_per_run": _setting("SIGNAL_DESK_MAX_RUN_SECONDS", 180, 210),
        "daily_bytes": _setting("SIGNAL_DESK_MAX_DAILY_BYTES", 120 * 1024**2, 512 * 1024**2),
        "quota_pause_seconds": _setting("SIGNAL_DESK_QUOTA_PAUSE_SECONDS", 86400, 86400),
        "store_retries": 0,
    }


def pipeline_enabled():
    return os.getenv("PIPELINE_ENABLED", "false").strip().lower() == "true"


def require_pipeline_enabled():
    if not pipeline_enabled():
        raise PipelineStopped("pipeline_disabled")


@dataclass
class RunUsage:
    requests: int = 0
    response_bytes: int = 0
    quota_responses: int = 0
    limits_hit: int = 0


@dataclass
class DailyUsage:
    date: str = ""
    requests: int = 0
    response_bytes: int = 0
    decoded_bytes: int = 0
    statuses: Counter = field(default_factory=Counter)
    endpoints: dict = field(default_factory=dict)
    quota_until: float = 0
    recent_runs: deque = field(default_factory=lambda: deque(maxlen=20))


usage = DailyUsage()
current_run = ContextVar("signal_desk_run_usage", default=None)
logger = logging.getLogger("signal_desk.usage")

# Reserve completion writes so a stopped work loop can report partial progress.
FINISH_OPERATIONS = {
    ("PATCH", "collection_runs"), ("PATCH", "market_feed_runs"),
    ("POST", "rpc/signal_pipeline_finish_v1"),
    ("POST", "rpc/market_forecast_run_finish_v1"),
}


def _roll_day():
    today = datetime.now(timezone.utc).date().isoformat()
    if usage.date != today:
        usage.date = today
        usage.requests = usage.response_bytes = usage.decoded_bytes = 0
        usage.statuses.clear()
        usage.endpoints.clear()


def _limit(run, code):
    if run is not None:
        run.limits_hit += 1
    raise PipelineLimitExceeded(code)


def _check_circuit(config):
    if usage.quota_until > time.monotonic():
        raise PipelineStopped("storage_quota_restricted")
    if usage.response_bytes >= config["daily_bytes"]:
        raise PipelineStopped("storage_daily_budget_reached")


def start_store_request(method, path, params, config):
    _roll_day()
    run = current_run.get()
    if method == "GET" and not 0 < int((params or {}).get("limit", 0)) <= config["rows_per_read"]:
        _limit(run, "storage_row_limit")
    if run is not None:
        if (method, path) not in FINISH_OPERATIONS:
            _check_circuit(config)
            if run.requests >= config["requests_per_run"]:
                _limit(run, "storage_run_request_limit")
            if run.response_bytes >= config["bytes_per_run"]:
                _limit(run, "storage_run_byte_limit")
        run.requests += 1
    usage.requests += 1


def record_store_response(path, status, wire_bytes, decoded_bytes, config):
    _roll_day()
    usage.statuses[status] += 1
    usage.response_bytes += wire_bytes
    usage.decoded_bytes += decoded_bytes
    # Paths are application-controlled table/RPC names. No filters, IDs or bodies.
    name = path if path in usage.endpoints or len(usage.endpoints) < 128 else "other"
    endpoint = usage.endpoints.setdefault(name, Counter())
    endpoint["requests"] += 1
    endpoint["response_bytes"] += wire_bytes
    if status == 402:
        endpoint["quota_responses"] += 1
        # A 402 is a permanent restriction until checked again after cooldown.
        usage.quota_until = time.monotonic() + config["quota_pause_seconds"]
    run = current_run.get()
    if run is not None:
        run.response_bytes += wire_bytes
        run.quota_responses += int(status == 402)


def check_response_size(decoded_bytes, max_bytes):
    if decoded_bytes > max_bytes:
        _limit(current_run.get(), "storage_response_limit")


def _outcome(result):
    receipt = result.get("run", result)
    details = receipt.get("details", {})
    providers = details.get("providers") or receipt.get("provider_results") or []
    records = sum(
        item.get("new_leads", item.get("new_records", 0)) for item in providers
    ) + receipt.get("new_leads", 0) + sum(
        not item.get("reused", False) for item in result.get("evaluation", [])
    ) + sum(item.get("status") in {"UP", "DOWN", "ABSTAIN"} for item in result.get("issuance", []))
    duplicate = result.get("duplicate", False) or result.get("status") == "ALREADY_RECORDED"
    state = receipt.get("run_status") or receipt.get("status") or result.get("status") or "completed"
    no_work = not duplicate and state in ("completed", "RECORDED") and records == 0
    return records, duplicate, no_work, state


def pipeline_run(job):
    def decorate(func):
        @wraps(func)
        async def bounded(*args, **kwargs):
            require_pipeline_enabled()
            config = limits()
            _roll_day()
            _check_circuit(config)
            run = RunUsage()
            token = current_run.set(run)
            started = time.monotonic()
            records, duplicate, no_work, state = 0, False, False, "failed"
            try:
                async with asyncio.timeout(config["seconds_per_run"]):
                    result = await func(*args, **kwargs)
                records, duplicate, no_work, state = _outcome(result)
                return result
            except TimeoutError as exc:
                run.limits_hit += 1
                raise PipelineLimitExceeded("pipeline_run_timeout") from exc
            finally:
                current_run.reset(token)
                summary = {
                    "job": job, "duration_ms": round((time.monotonic() - started) * 1000),
                    "requests": run.requests, "response_bytes": run.response_bytes,
                    "quota_responses": run.quota_responses, "limits_hit": run.limits_hit,
                    "records": records, "duplicate": duplicate, "no_work": no_work, "state": state,
                }
                usage.recent_runs.append(summary)
                logger.info("signal_desk_pipeline %s", json.dumps(summary))
        return bounded
    return decorate


def usage_summary():
    _roll_day()
    return {
        "pipeline_enabled": pipeline_enabled(),
        "utc_date": usage.date,
        "scope": "process-local Supabase REST response bytes, excluding vendor traffic and billing",
        "requests": usage.requests,
        "response_bytes": usage.response_bytes,
        "decoded_bytes": usage.decoded_bytes,
        "statuses": dict(usage.statuses),
        "endpoints": {name: dict(value) for name, value in usage.endpoints.items()},
        "quota_pause_remaining_seconds": max(0, int(usage.quota_until - time.monotonic())),
        "recent_runs": list(usage.recent_runs),
        "limits": limits(),
    }
