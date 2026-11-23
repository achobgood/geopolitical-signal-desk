import asyncio
import json

import pytest

from app import pipeline
from app.store import StoreConflict


def test_ordinary_receipt_excludes_bulk_synthesis_without_losing_detail():
    captured_at = "2026-11-22T00:00:00Z"
    packet = {"captured_at": captured_at, "cluster_id": 1,
              "observations": [{"observation": "Archived recorded evidence" * 140} for _ in range(100)]}
    disposition = {"cluster_id": 1, "hypotheses": {"key": "Original rationale"}}
    synthesis = {"version": 1, "captured_at": captured_at, "packets": [packet],
                 "dispositions": [disposition], "scope_truncated": False}
    details = {"providers": [{"provider": "fixture", "status": "completed"}], "error": "",
               "analysis": {"investigation_synthesis": synthesis, "claim_review": {"handled": {"1": "fingerprint"}}}}

    stored, packets, dispositions = pipeline.split_run_details(details)
    assert len(json.dumps(details).encode()) > 350_000
    assert len(json.dumps(stored).encode()) < 1024
    assert stored["analysis"]["claim_review"] == details["analysis"]["claim_review"]
    archived = stored["analysis"]["investigation_synthesis"]
    assert archived["artifacts_version"] == 1
    assert "captured_at" not in packets[0]
    reconstructed = {key: value for key, value in archived.items() if key != "artifacts_version"}
    reconstructed["packets"] = [{**packet, "captured_at": archived["captured_at"]} for packet in packets]
    reconstructed["dispositions"] = dispositions
    assert reconstructed == synthesis


def test_duplicate_compact_receipt_returns_original_detail_shape():
    archived = {"id": 7, "details": {"analysis": {"investigation_synthesis": {"artifacts_version": 1}}}}
    original = {"id": 7, "details": {"analysis": {"investigation_synthesis": {"packets": []}}}}

    class Store:
        async def rpc(self, name, args):
            if name == "signal_pipeline_claim_v1":
                return {"claimed": False, "run": archived}
            assert (name, args) == ("signal_pipeline_detail_v1", {"p_id": 7})
            return original

    assert asyncio.run(pipeline.run_pipeline(Store(), None, "receipt", "test")) == {
        "duplicate": True, "run": original,
    }


def test_concurrent_invocation_with_denied_claim_does_no_work(monkeypatch):
    async def race():
        started = asyncio.Event()
        complete = asyncio.Event()
        calls = []

        async def recover(store):
            calls.append("recover")
            started.set()
            await complete.wait()
            return {"write_failures": 0}

        async def correlate(store):
            calls.append("correlate")
            return {}

        async def synthesize(store, run_id):
            calls.append("synthesize")
            return {"captured_at": "2026-11-22T00:00:00Z", "packets": [], "dispositions": []}

        async def review(*args):
            calls.append("review")
            return {}

        class Store:
            async def rpc(self, name, args):
                if name == "signal_pipeline_claim_v1":
                    return {"claimed": not started.is_set(), "run": {"id": 7, "attempts": 1}}
                calls.append(name)
                assert name == "signal_pipeline_finish_v1"
                return True

        monkeypatch.setattr(pipeline, "PROVIDERS", {})
        monkeypatch.setattr(pipeline, "recover_social", recover)
        monkeypatch.setattr(pipeline, "correlate_and_triage", correlate)
        monkeypatch.setattr(pipeline, "run_scheduled_synthesis", synthesize)
        monkeypatch.setattr(pipeline, "run_claim_review", review)
        store = Store()
        first = asyncio.create_task(pipeline.run_pipeline(store, None, "same-key", "test"))
        await asyncio.wait_for(started.wait(), timeout=1)
        try:
            duplicate = await asyncio.wait_for(pipeline.run_pipeline(store, None, "same-key", "test"), timeout=1)
            assert duplicate["duplicate"] is True
            assert calls == ["recover"]
        finally:
            complete.set()
        assert (await first)["duplicate"] is False
        assert calls == ["recover", "correlate", "synthesize", "review", "signal_pipeline_finish_v1"]

    asyncio.run(race())


@pytest.mark.parametrize("committed", [True, False])
def test_completion_is_bound_to_the_claimed_attempt_and_keeps_the_full_response(monkeypatch, committed):
    captured_at = "2026-11-22T00:00:00Z"
    packet = {"captured_at": captured_at, "cluster_id": 1}
    disposition = {"cluster_id": 1}
    synthesis = {"captured_at": captured_at, "packets": [packet], "dispositions": [disposition]}

    async def recover(*args):
        return {"write_failures": 0}

    async def correlate(*args):
        return {}

    async def synthesize(*args):
        return synthesis

    async def review(*args):
        return {"status": "disabled"}

    monkeypatch.setattr(pipeline, "PROVIDERS", {})
    monkeypatch.setattr(pipeline, "recover_social", recover)
    monkeypatch.setattr(pipeline, "correlate_and_triage", correlate)
    monkeypatch.setattr(pipeline, "run_scheduled_synthesis", synthesize)
    monkeypatch.setattr(pipeline, "run_claim_review", review)

    class Store:
        async def rpc(self, name, args):
            if name == "signal_pipeline_claim_v1":
                return {"claimed": True, "run": {"id": 7, "attempts": 2}}
            assert name == "signal_pipeline_finish_v1"
            assert args["p_id"] == 7 and args["p_attempt"] == 2
            assert args["p_details"]["analysis"]["investigation_synthesis"]["artifacts_version"] == 1
            assert args["p_packets"] == [{"cluster_id": 1}]
            assert args["p_dispositions"] == [disposition]
            return committed

    task = pipeline.run_pipeline(Store(), None, "receipt", "test")
    if not committed:
        with pytest.raises(StoreConflict):
            asyncio.run(task)
    else:
        result = asyncio.run(task)
        assert result["run"]["details"]["analysis"]["investigation_synthesis"] == synthesis
        assert result["run"]["run_status"] == "completed"
