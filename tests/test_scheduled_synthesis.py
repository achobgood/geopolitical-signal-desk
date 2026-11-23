from app.scheduled_synthesis import compare_packet


def packet(version=10, confidence="low", evidence=(1,)):
    return {"cluster_id": 3, "observations": [{"id": i} for i in evidence],
            "prior_assessments": [{"id": version, "key": "one", "scenario": "Claim unresolved",
                                   "confidence": confidence, "rationale": "Attribution uncertain"}]}


def test_identical_hypothesis_version_does_not_count_as_material_change():
    baseline = compare_packet(packet(), None, {1}, set())
    assert baseline["baseline_initialized"]
    assert compare_packet(packet(version=11), baseline, {1}, set())["outcome"] == "no_material_change"
    delta = compare_packet(packet(version=11, confidence="medium"), baseline, {1}, set())
    assert delta["outcome"] == "changed"
    assert delta["assessment_deltas"][0]["before"]["confidence"] == "low"


def test_substantive_unreviewed_evidence_persists_across_cycles():
    baseline = compare_packet(packet(), None, {1}, set())
    new = packet(evidence=(1, 2, 3))
    delta = compare_packet(new, baseline, {1}, {3})
    assert delta["outcome"] == "review_required"
    assert delta["pending_review_ids"] == [2]
    assert compare_packet(new, delta, {1}, {3})["pending_review_ids"] == [2]
    assert compare_packet(new, delta, {1, 2}, {3})["outcome"] == "no_material_change"


def test_batched_investigation_retains_order_and_truncation():
    import asyncio

    from app.scheduled_synthesis import run_scheduled_synthesis

    class Store:
        calls = []

        async def rows(self, table, **kwargs):
            assert table == "clusters"
            return [{"id": 3, "canonical_key": "event-review:one", "title": "One",
                     "scenario": "Review", "broad_region": "Europe"}]

        async def rpc(self, name, args):
            self.calls.append((name, args))
            if name == "signal_pipeline_synthesis_baseline_v1":
                return None
            return {
                "links": [{"lead_id": i, "rationale": "Explicit analyst linkage"}
                          for i in range(101, 0, -1)],
                "versions": [{"id": 23, "scenario": "Prior", "confidence": "low",
                              "rationale": "Review pending", "hypothesis_key": "one",
                              "assessment_origin": "analyst", "evidence": [{"lead_id": 101}]}],
                "leads": [{"id": i, "source_url": "https://example.org/fixture",
                           "observation": "Stored information", "status": "unverified",
                           "created_at": "2026-11-01T00:00:00Z", "source_platform": "fixture"}
                          for i in range(101, 1, -1)],
            }

    store = Store()
    result = asyncio.run(run_scheduled_synthesis(store, 30))
    assert store.calls == [
        ("signal_pipeline_synthesis_baseline_v1", {"p_before": 30}),
        ("signal_investigation_inputs_v1", {"p_cluster_id": 3}),
    ]
    packet, = result["packets"]
    assert packet["truncated"] is True
    assert [lead["id"] for lead in packet["observations"]] == list(range(101, 1, -1))
    assert all(lead["link_basis"] == "analyst_reviewed" for lead in packet["observations"])
    delta, = result["dispositions"]
    assert delta["outcome"] == "review_required"
    assert 101 not in delta["pending_review_ids"]
