import asyncio

import pytest

from app.pipeline_control import (
    PipelineLimitExceeded, PipelineStopped, limits, pipeline_run, start_store_request, usage_summary,
)


def test_worker_gate_and_request_budget(monkeypatch):
    calls = []

    @pipeline_run("test")
    async def run():
        calls.append("ran")
        config = limits()
        start_store_request("GET", "leads", {"limit": "1"}, config)
        start_store_request("GET", "leads", {"limit": "1"}, config)

    monkeypatch.setenv("PIPELINE_ENABLED", "false")
    with pytest.raises(PipelineStopped, match="pipeline_disabled"):
        asyncio.run(run())
    assert not calls
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    monkeypatch.setenv("SIGNAL_DESK_MAX_RUN_REQUESTS", "1")
    with pytest.raises(PipelineLimitExceeded, match="storage_run_request_limit"):
        asyncio.run(run())
    summary, = usage_summary()["recent_runs"]
    assert summary["requests"] == summary["limits_hit"] == 1
    assert summary["state"] == "failed"


@pytest.mark.parametrize("params", [{}, {"limit": "0"}, {"limit": "3"}])
def test_unbounded_or_oversized_table_reads_are_rejected(monkeypatch, params):
    monkeypatch.setenv("SIGNAL_DESK_MAX_ROWS", "2")
    with pytest.raises(PipelineLimitExceeded, match="storage_row_limit"):
        start_store_request("GET", "leads", params, limits())
    assert usage_summary()["requests"] == 0
