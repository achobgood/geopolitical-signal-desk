"""Collection -> persistent topic correlations -> bounded triage; no alert delivery."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import httpx

from app.pipeline_control import pipeline_run
from app.models import AssessmentIn, ClusterIn, RelationIn
from app.providers import PROVIDERS
from app.social_recovery import recover_social
from app.scheduled_synthesis import run_scheduled_synthesis
from app.claim_review import run_claim_review
from app.store import StoreConflict, StoreQuotaRestricted


def now():return datetime.now(timezone.utc).isoformat()
def key(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()


async def provider_run(provider, store, ingest):
    cap=provider.capabilities
    prior=await store.rows(
        "collection_runs", limit=1, select="finished_at,cursor:details->cursor",
        filters={"collector":"eq."+cap.name,"run_status":"eq.completed"},
    )
    previous=prior[0] if prior else {}
    if previous.get("finished_at") and (datetime.now(timezone.utc)-datetime.fromisoformat(previous["finished_at"].replace("Z","+00:00"))).total_seconds()<cap.min_interval_seconds:
        return {"provider":cap.name,"status":"paced","new_leads":0,"lead_ids":[]}
    run=await store.insert("collection_runs",{"collector":cap.name,"access_limitations":cap.limitations})
    seen=new=0;ids=[];status="completed";error="";details={}
    try:
        batch=await provider.fetch(previous.get("cursor") or {})
        seen=batch.seen;details={"cursor":batch.cursor,"dropped":batch.dropped,"collection_threshold":"Permitted bounded public metadata/headlines; no corroboration gate"}
        for lead in batch.leads:
            result=await ingest(lead,store,"collector:"+cap.name)
            ids.append(result["lead"]["id"]);new+=int(result["created"])
    except StoreQuotaRestricted:
        raise
    except Exception as exc:
        status="partial" if ids else "failed"
        if isinstance(exc,httpx.HTTPStatusError):error=f"Provider returned HTTP {exc.response.status_code}; no restriction bypass attempted"
        elif isinstance(exc,(httpx.TimeoutException,TimeoutError)):error="Provider timed out; retry remains bounded by pacing"
        else:error="Provider parse/ingest failed; no credential or content details logged"
    finished={"run_status":status,"finished_at":now(),"observations_seen":seen,"new_leads":new,"error_summary":error,"details":details}
    await store.patch("collection_runs",run["id"],finished)
    return {"provider":cap.name,"run_id":run["id"],"status":status,"new_leads":new,"seen":seen,"lead_ids":ids}


async def correlate_and_triage(store):
    leads=await store.rows(
        "leads", limit=300,
        select="id,broad_region,source_platform,topic:provenance->>topic,origin_group:provenance->>origin_group",
    )
    relevant=[lead for lead in leads if lead.get("topic") not in (None,"unspecified")]
    groups={};origins={}
    for lead in relevant:
        groups.setdefault(lead["topic"],[]).append(lead)
        origin=lead.get("origin_group") or "unknown"
        if origin!="unknown" and not origin.startswith("UN News;"):origins.setdefault(origin,[]).append(lead)
    relationships = []
    for origin,items in origins.items():
        for other in items[1:]:
            a,b=sorted([items[0]["id"],other["id"]])
            payload=RelationIn(lead_id=a,other_lead_id=b,relation_type="same_origin",rationale="Recorded origin group matches: "+origin).model_dump()
            relationships.append(payload)
    topics = []
    for topic,items in groups.items():
        payload=ClusterIn(canonical_key="topic-review:"+key(topic),title="Topic review: "+topic,broad_region=items[0]["broad_region"],
            scenario="Automated topic queue only. Group membership is not evidence of a shared event, corroboration or escalation.",
            competing_explanations="Unrelated events, reposts, commentary or routine conditions; analyst review required.",lead_ids=[l["id"] for l in items[:100]]).model_dump()
        topics.append(payload)
    triage_tasks = []
    for lead in [l for l in relevant if l["source_platform"]=="mastodon_public"][:3]:
        payload=AssessmentIn(lead_id=lead["id"],assessment_origin="automated_triage",hypothesis_key="needs-source-review-v1",
            scenario="Public-social discovery requires original-source review; no event conclusion",confidence="low",
            rationale="Only public metadata was retained. This triage task does not assert the post's claim, firsthand status or independence.",
            alternative_explanations="Commentary, same-origin repost, unrelated or false allegation; media inaccessible/uninspected",
            falsification_criteria="Inspect the original source and trace references; reject any event hypothesis unsupported by inspected evidence",
            analysis_threshold="Single public lead is sufficient for triage. Corroboration is not required to retain it.",
            source_limitations="Post text/media were not retained or inspected by the collector; no event or escalation assessment",
            strengthening_conditions="A permitted original-source inspection and documented provenance may support a later analyst assessment").model_dump(mode="json")
        triage_tasks.append({"request_key": key(payload), "payload": payload})
    counts = {"new_same_origin_relations": 0, "new_triage_tasks": 0, "duplicate_correlation_operations": 0}
    if topics:
        counts = await store.rpc("signal_correlate_batch_v1", {
            "p_topics": topics, "p_relationships": relationships, "p_triage": triage_tasks,
        })
    return {"topic_queues":len(groups), **counts,
            "notification_decision":"No notification: analyst event/impact threshold not established"}


def split_run_details(details):
    """Keep pacing metadata inline and archive the versioned synthesis arrays."""
    analysis = details["analysis"]
    synthesis = analysis.get("investigation_synthesis")
    if synthesis is None:
        return details, [], []
    captured_at = synthesis["captured_at"]
    packets = []
    for packet in synthesis["packets"]:
        if packet["captured_at"] != captured_at:
            raise ValueError("Inconsistent synthesis capture time")
        packets.append({key: value for key, value in packet.items() if key != "captured_at"})
    stored_synthesis = {
        key: value for key, value in synthesis.items() if key not in {"packets", "dispositions"}
    }
    stored_synthesis["artifacts_version"] = 1
    stored = {**details, "analysis": {**analysis, "investigation_synthesis": stored_synthesis}}
    return stored, packets, synthesis["dispositions"]


@pipeline_run("collection")
async def run_pipeline(store,ingest,run_key,trigger):
    lease=await store.rpc("signal_pipeline_claim_v1",{"p_key":run_key,"p_trigger":trigger})
    run = lease["run"]
    if not lease["claimed"]:
        synthesis = run.get("details", {}).get("analysis", {}).get("investigation_synthesis", {})
        if synthesis.get("artifacts_version") == 1:
            run = await store.rpc("signal_pipeline_detail_v1", {"p_id": run["id"]})
        return {"duplicate": True, "run": run}
    results=[];analysis={};status="completed";error=""
    try:
        # Sequential provider pacing bounds both outbound calls and database concurrency.
        async with asyncio.timeout(150):
            for provider in PROVIDERS.values():results.append(await provider_run(provider,store,ingest))
            social = await recover_social(store)
            analysis = {"social_recovery": social}
            analysis.update(await correlate_and_triage(store))
            analysis["investigation_synthesis"] = await run_scheduled_synthesis(store, run["id"])
            analysis["claim_review"] = await run_claim_review(store, analysis["investigation_synthesis"], run["id"])
            if social["write_failures"]:
                status = "partial"
        if any(r["status"] in ("failed","partial") for r in results):status="partial"
    except StoreQuotaRestricted:
        raise
    except Exception:
        status="partial" if results else "failed";error="Pipeline did not complete; inspect run history and provider limitations"
    finished={"finished_at":now(),"run_status":status,"details":{"providers":results,"analysis":analysis,"error":error}}
    stored, packets, dispositions = split_run_details(finished["details"])
    committed = await store.rpc("signal_pipeline_finish_v1", {
        "p_id": run["id"], "p_attempt": run["attempts"], "p_finished_at": finished["finished_at"],
        "p_status": status, "p_details": stored, "p_packets": packets, "p_dispositions": dispositions,
    })
    if not committed:
        raise StoreConflict()
    return {"duplicate":False,"run":{**run,**finished}}
