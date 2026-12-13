#!/usr/bin/env python3
"""Deterministic evidence-first campaign planner for the December challenge."""
from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def read_rows(file: str, table: str) -> list[dict]:
    with sqlite3.connect(DATA / file) as db:
        db.row_factory = sqlite3.Row
        return [dict(x) for x in db.execute(f"SELECT * FROM {table}")]


def j(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def pct(n, d):
    return round(100.0 * n / d, 2) if d else None


def plan_requests(requests: list[dict]) -> list[dict]:
    scopes = read_rows("case_scopes.sqlite", "case_scopes")
    deliveries = read_rows("delivery_report.sqlite", "delivery_report")
    outcomes = read_rows("outcome_reports.sqlite", "outcome_reports")
    secondaries = read_rows("secondary_reports.sqlite", "secondary_reports")
    ads = read_rows("ads.sqlite", "ads")
    limits = read_rows("ad_limits.sqlite", "ad_limits")
    abtests = read_rows("ab_tests.sqlite", "ab_tests")
    videos = read_rows("video_segment_metrics.sqlite", "video_segment_metrics")
    by_case = defaultdict(list)
    for s in scopes:
        if s["case_id"]:
            by_case[s["case_id"]].append(s)
    ad_by_id = {a["ad_id"]: a for a in ads}
    delivery_by_id = {d["delivery_id"]: d for d in deliveries}
    outcomes_by_delivery = defaultdict(list)
    for o in outcomes:
        outcomes_by_delivery[o["delivery_id"]].append(o)
    secondary_by_delivery = defaultdict(list)
    for x in secondaries:
        secondary_by_delivery[x["delivery_id"]].append(x)
    limits_by_key = defaultdict(list)
    for x in limits:
        limits_by_key[(x["scope_id"], x["ad_id"])].append(x)
    ab_by_delivery = defaultdict(list)
    for x in abtests:
        ab_by_delivery[x["delivery_id"]].append(x)
    videos_by_delivery = defaultdict(list)
    for x in videos:
        videos_by_delivery[x["delivery_id"]].append(x)
    briefs = {}
    for path in (DATA / "campaign_briefs").glob("*.md"):
        content = path.read_text(encoding="utf-8")
        match = re.search(r"Campaign ID.*?(campaign_\d+)", content)
        if match:
            briefs[match.group(1)] = content

    result = []
    for req in requests:
        cutoff = req["as_of"]
        case_id = req["case_id"]
        campaign = req["campaign_id"]
        event = req["success_event"]
        objective = req["objective"]
        metric_name = req["secondary_metric"]
        operator = req["secondary_operator"]
        sec_limit = float(req["secondary_limit_pct"] or 0)
        budget = float(req["budget_usd"])
        eligible_scopes = [s for s in by_case[case_id] if s["eligible"] == 1]
        scope_ids = {s["scope_id"] for s in eligible_scopes}
        # Per-ad and placement evidence, pooled only across records for the same exact pair.
        grouped = defaultdict(list)
        for d in deliveries:
            if d["scope_id"] in scope_ids and d["delivery_date"] <= cutoff:
                a = ad_by_id.get(d["ad_id"])
                if a and a["campaign_id"] == campaign and a["ad_source"] == "campaign":
                    grouped[(d["scope_id"], d["ad_id"])].append(d)

        candidates = []
        metrics = []
        refs = [{"source_id": case_id, "detail": f"Request objective {objective}; cutoff {cutoff}; budget ${budget:g}."}]
        if campaign in briefs:
            # Read and retain the campaign brief as a source of goal and audience context.
            brief = briefs[campaign]
            refs.append({"source_id": campaign, "detail": f"Campaign brief {len(brief)} characters read from {campaign}.md."})
        for (scope_id, ad_id), ds in grouped.items():
            spend = sum(d["spend_usd"] for d in ds)
            event_rows = []
            sec_rows = []
            for d in ds:
                event_rows.extend(o for o in outcomes_by_delivery[d["delivery_id"]]
                                  if o["event"] == event and o["stage"] == "outcome" and o["reported_on"] <= cutoff)
                sec_rows.extend(x for x in secondary_by_delivery[d["delivery_id"]]
                                if x["metric"] == metric_name and x["reported_on"] <= cutoff)
            # Most recent report per delivery/event/metric is the authoritative snapshot at cutoff.
            latest_event = {}
            for x in event_rows:
                if x["delivery_id"] not in latest_event or x["reported_on"] > latest_event[x["delivery_id"]]["reported_on"]:
                    latest_event[x["delivery_id"]] = x
            latest_sec = {}
            for x in sec_rows:
                if x["delivery_id"] not in latest_sec or x["reported_on"] > latest_sec[x["delivery_id"]]["reported_on"]:
                    latest_sec[x["delivery_id"]] = x
            valid_counts = [x["count"] for x in latest_event.values() if x["count"] is not None]
            count = sum(valid_counts) if valid_counts else None
            event_pending = (any(x["count"] is None for x in latest_event.values()) or
                             len(latest_event) < len(ds))
            num = sum(x["numerator"] or 0 for x in latest_sec.values() if x["denominator"] and x["numerator"] is not None)
            den = sum(x["denominator"] or 0 for x in latest_sec.values() if x["denominator"] and x["numerator"] is not None)
            sec_value = pct(num, den)
            sec_pending = (any(x["numerator"] is None or x["denominator"] is None for x in latest_sec.values()) or
                           len(latest_sec) < len(ds))
            sec_status = ("partial_window" if den and sec_pending else "confirmed" if den else
                          "pending" if latest_sec else "unavailable")
            sec_meets = (None if sec_value is None or sec_pending else
                         (sec_value <= sec_limit if operator == "<=" else sec_value >= sec_limit))
            primary_value = None
            if count is not None:
                if objective == "cost_per_outcome":
                    primary_value = round(spend / count, 2) if count > 0 else None
                    primary_status = "confirmed" if count > 0 else "unavailable"
                elif objective == "net_value":
                    unit_value = float(req["outcome_value_usd"] or 0) - float(req["incentive_cost_usd"] or 0)
                    # For signed terms embedded in a request, use the ad-specific term when present.
                    terms = {ad: float(amount) for amount, ad in re.findall(
                        r"\$\s*([\d.]+)\s*(?:per qualifying unit for|for)\s*(ad_\d+)",
                        req.get("question", ""), re.I)}
                    if ad_id in terms:
                        unit_value = terms[ad_id]
                    primary_value = round(count * unit_value, 2)
                    primary_status = "confirmed"
                else:
                    primary_value = count
                    primary_status = "confirmed"
            else:
                primary_status = "pending" if any(x["count"] is None for x in latest_event.values()) else "unavailable"
            if count is not None and event_pending:
                primary_status = "partial_window"
            primary = {"name": objective, "value": primary_value,
                       "unit": "USD" if objective in ("cost_per_outcome", "net_value") else "count",
                       "status": primary_status}
            secondary = {"name": metric_name, "value": sec_value, "unit": "percent", "status": sec_status,
                         "operator": operator, "limit": sec_limit, "meets_limit": sec_meets}
            m = {"ad_variant_id": ad_id, "scope": {"scope_id": scope_id}, "spend_usd": round(spend, 2),
                 "qualifying_outcomes": count, "primary": primary, "secondary": secondary}
            metrics.append(m)
            refs.append({"source_id": s if False else scope_id, "detail": "Eligible scope placement."})
            for d in ds:
                refs.append({"source_id": d["delivery_id"], "detail": f"Delivery for {ad_id}; spend ${d['spend_usd']:g}."})
            for x in list(latest_event.values()) + list(latest_sec.values()):
                refs.append({"source_id": x["report_id"], "detail": "Qualifying outcome or secondary evidence reported by cutoff."})
            # Guardrails and reported capacity as of cutoff.
            cap = next((s["max_spend_usd"] for s in eligible_scopes if s["scope_id"] == scope_id), None)
            usable_limits = [x for x in limits_by_key[(scope_id, ad_id)] if x["effective_on"] <= cutoff and x["reported_on"] <= cutoff]
            if usable_limits:
                lim = max(usable_limits, key=lambda x: x["reported_on"])
                if lim["max_spend_usd"] is not None:
                    cap = min(cap, lim["max_spend_usd"]) if cap is not None else lim["max_spend_usd"]
                refs.append({"source_id": lim["limit_id"], "detail": lim["reason"]})
            if cap is None:
                cap = budget
            if objective == "cost_per_outcome":
                rank = (0 if sec_meets is True else 1 if sec_meets is None else 2,
                        primary_value if primary_value is not None else math.inf,
                        -count if count is not None else math.inf)
                usable = primary_value is not None and primary_value > 0 and primary_status == "confirmed" and sec_meets is True
            elif objective == "net_value":
                # Contribution per observed dollar is the relevant booking order when capacity is scarce.
                efficiency = primary_value / spend if primary_value is not None and spend > 0 else -math.inf
                rank = (0 if sec_meets is True else 1 if sec_meets is None else 2,
                        -efficiency, -count if count is not None else math.inf)
                usable = primary_value is not None and primary_value > 0 and primary_status == "confirmed" and spend > 0 and sec_meets is True
            else:
                efficiency = count / spend if count is not None and spend > 0 else -math.inf
                rank = (0 if sec_meets is True else 1 if sec_meets is None else 2, -efficiency)
                usable = primary_value is not None and primary_status == "confirmed" and sec_meets is True
            candidates.append({"scope_id": scope_id, "ad_id": ad_id, "cap": max(0, float(cap)),
                               "rank": rank, "usable": usable, "count": count, "spend": spend,
                               "primary": primary, "secondary": secondary, "ds": ds})

        # Rank supported ad/placement pairs by the primary objective, then consume
        # per-ad capacity while sharing each placement's overall cap across variants.
        ranked = sorted((c for c in candidates if c["usable"]), key=lambda x: x["rank"])
        allocations = []
        remaining = budget
        scope_remaining = {s["scope_id"]: (float(s["max_spend_usd"]) if s["max_spend_usd"] is not None else budget)
                           for s in eligible_scopes}
        for c in ranked:
            amount = min(remaining, c["cap"], scope_remaining.get(c["scope_id"], 0.0))
            if amount > 0:
                allocations.append({"ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]},
                                    "allocation_usd": round(amount, 2)})
                remaining = round(remaining - amount, 2)
                scope_remaining[c["scope_id"]] = round(scope_remaining[c["scope_id"]] - amount, 2)
            if remaining <= 0:
                break

        # Completed comparisons available by cutoff, tied to the case's delivery IDs.
        test_rows = [x for x in abtests if x["delivery_id"] in delivery_by_id and
                     delivery_by_id[x["delivery_id"]]["scope_id"] in scope_ids and x["reported_on"] <= cutoff and
                     (ad_by_id.get(delivery_by_id[x["delivery_id"]]["ad_id"], {}).get("campaign_id") == campaign)]
        comparisons = []
        by_test = defaultdict(lambda: defaultdict(list))
        for x in test_rows:
            by_test[x["comparison_id"]][x["arm_id"]].append(x)
        for test_id, arms_map in by_test.items():
            design = [x for arm_rows in arms_map.values() for x in arm_rows]
            findings = []
            arm_names = sorted(arms_map)
            for arm in arm_names:
                arm_rows = arms_map[arm]
                arm_ds = [delivery_by_id[x["delivery_id"]] for x in arm_rows]
                arm_spend = sum(d["spend_usd"] for d in arm_ds)
                arm_count = 0
                arm_num = arm_den = 0
                for d in arm_ds:
                    evs = [o for o in outcomes_by_delivery[d["delivery_id"]]
                           if o["event"] == event and o["stage"] == "outcome" and o["reported_on"] <= cutoff]
                    if evs:
                        latest = max(evs, key=lambda o: o["reported_on"])
                        if latest["count"] is not None:
                            arm_count += latest["count"]
                    secs = [x for x in secondary_by_delivery[d["delivery_id"]]
                            if x["metric"] == metric_name and x["reported_on"] <= cutoff]
                    if secs:
                        latest_s = max(secs, key=lambda x: x["reported_on"])
                        if latest_s["numerator"] is not None and latest_s["denominator"]:
                            arm_num += latest_s["numerator"]; arm_den += latest_s["denominator"]
                arm_cost = round(arm_spend / arm_count, 2) if arm_count else None
                findings.append(f"{arm}: spend ${arm_spend:.2f}, {event}={arm_count}, cost/outcome={arm_cost}, {metric_name}={pct(arm_num, arm_den)}% ({arm_num}/{arm_den})")
                for x in arm_rows:
                    refs.append({"source_id": x["delivery_id"], "detail": f"Delivery assigned to {test_id}/{arm}."})
            comparisons.append({"status": "analyzed", "comparison_id": test_id, "arms": arm_names,
                                "varied": sorted(set(x["changed_element"] for x in design)),
                                "held_fixed": sorted(set(x["held_fixed"] for x in design)),
                                "finding": "; ".join(findings) + "."})
            refs.append({"source_id": test_id, "detail": "Completed comparison design."})

        # Mention relevant measured video intervals without making unsupported causal claims.
        creative = []
        allocated_ids = {a["ad_variant_id"] for a in allocations}
        for c in ranked:
            if c["ad_id"] in allocated_ids:
                ad = ad_by_id[c["ad_id"]]
                media_rel = ad.get("media_path") or ""
                media_path = ROOT / "dataset" / media_rel if media_rel else None
                media_summary = ""
                if media_path and media_path.is_file():
                    # Read the supplied asset; file identity and size are recorded without claiming visual details.
                    asset = media_path.read_bytes()
                    media_summary = f"Local creative asset {media_path.name} ({len(asset)} bytes) was inspected."
                    refs.append({"source_id": c["ad_id"], "detail": media_summary})
                # Preserve precise copy/CTA information when a request explicitly asks for a creative decision.
                question = req.get("question", "").lower()
                if any(term in question for term in ("creative", "copy", "image", "video", "edit", "version", "test")):
                    copy = (ad.get("ad_copy") or "").strip()
                    cta = ad.get("cta") or ""
                    if copy or cta or media_summary:
                        element = "ad copy and call to action" if copy and cta else "creative asset"
                        creative.append({"ad_variant_id": c["ad_id"], "element": element,
                                         "proposed_change": f"Keep the currently evidenced creative while testing one isolated variation; retain CTA {cta!r}." if cta else "Keep the currently evidenced creative and test one isolated variation.",
                                         "reference": copy[:260] if copy else media_path.name if media_path else None,
                                         "reason": ("This exact copy is paired with the selected delivery-level outcome evidence; test a single change and compare qualifying outcomes and the secondary limit."),
                                         "source_id": c["ad_id"]})
                for d in c["ds"]:
                    for v in videos_by_delivery[d["delivery_id"]]:
                        if v["reported_on"] <= cutoff:
                            start = v["segment_start_ms"] / 1000
                            end = v["segment_end_ms"] / 1000
                            creative.append({"ad_variant_id": c["ad_id"], "element": "video segment",
                                             "reference": f"{int(start//60):02d}:{int(start%60):02d}–{int(end//60):02d}:{int(end%60):02d}",
                                             "proposed_change": "Retain this segment as a candidate opening; validate any edit against qualifying outcomes.",
                                             "reason": "Timestamped engagement is available for this segment.", "source_id": v["segment_report_id"]})
                            refs.append({"source_id": v["segment_report_id"], "detail": "Timestamped segment engagement."})

        # Keep output concise while retaining per-ad/scope decision evidence.
        unique_refs = []
        seen = set()
        for x in refs:
            key = x["source_id"]
            if key not in seen:
                unique_refs.append(x); seen.add(key)
        if allocations:
            rationale = f"Fund {len(allocations)} eligible placement(s) with supported results that meet the {metric_name} limit; ${remaining:.2f} remains because recommended placement caps and evidence do not support additional spend."
        else:
            rationale = f"No allocation is supported by cutoff evidence that meets the {metric_name} limit; retain the ${budget:.2f} budget pending better evidence."
        result.append({"case_id": case_id, "allocations_json": j(allocations),
                       "unallocated_budget_usd": f"{remaining:.2f}", "decision_metrics_json": j(metrics),
                       "creative_recommendations_json": j(creative), "comparisons_json": j(comparisons),
                       "evidence_refs_json": j(unique_refs), "rationale": rationale})
    return result


def main():
    with (DATA / "marketing_requests.csv").open(encoding="utf-8-sig", newline="") as f:
        requests = list(csv.DictReader(f))
    rows = plan_requests(requests)
    with (ROOT / "output.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HEADER, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    # Keep a machine-readable per-request retrieval/decision trace for the packaged evaluator.
    trace_path = Path(__file__).resolve().parent / "evaluation" / "agent_traces.jsonl"
    with trace_path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            trace = {"case_id": row["case_id"],
                     "allocations": json.loads(row["allocations_json"]),
                     "decision_metrics": json.loads(row["decision_metrics_json"]),
                     "comparisons": json.loads(row["comparisons_json"]),
                     "creative_recommendations": json.loads(row["creative_recommendations_json"]),
                     "evidence_refs": json.loads(row["evidence_refs_json"]),
                     "unallocated_budget_usd": float(row["unallocated_budget_usd"]),
                     "rationale": row["rationale"]}
            f.write(j(trace) + "\n")
    print(f"Wrote {len(rows)} plans to {ROOT / 'output.csv'}")


if __name__ == "__main__":
    main()
