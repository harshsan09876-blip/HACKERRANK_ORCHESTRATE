#!/usr/bin/env python3
"""Deterministic structural and evidence-bound checks for the scored run."""
from __future__ import annotations

import csv
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"
HEADERS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def table(file, name):
    with sqlite3.connect(DATA / file) as db:
        return db.execute(f"SELECT * FROM {name}").fetchall()


def main():
    requests = {r["case_id"]: r for r in csv.DictReader((DATA / "marketing_requests.csv").open(encoding="utf-8-sig"))}
    scopes = {r[0]: r for r in table("case_scopes.sqlite", "case_scopes")}
    ads = {r[0]: r for r in table("ads.sqlite", "ads")}
    deliveries = {r[0]: r for r in table("delivery_report.sqlite", "delivery_report")}
    limits = defaultdict(list)
    for r in table("ad_limits.sqlite", "ad_limits"):
        limits[(r[1], r[2])].append(r)
    outcomes = defaultdict(list)
    outcome_by_id = {}
    for r in table("outcome_reports.sqlite", "outcome_reports"):
        outcomes[r[1]].append(r)
        outcome_by_id[r[0]] = r
    secondaries = defaultdict(list)
    secondary_by_id = {}
    for r in table("secondary_reports.sqlite", "secondary_reports"):
        secondaries[r[1]].append(r)
        secondary_by_id[r[0]] = r
    all_scope_limits = {(r[1], r[2]): r for r in table("ad_limits.sqlite", "ad_limits")}

    output = list(csv.DictReader(OUTPUT.open(encoding="utf-8-sig", newline="")))
    if list(output[0]) != HEADERS:
        raise SystemExit("Output header does not match the required schema")
    by_case = {r["case_id"]: r for r in output}
    if len(output) != len(requests) or set(by_case) != set(requests):
        raise SystemExit(f"Case coverage mismatch: output={len(output)} requests={len(requests)}")

    verdicts = []
    totals = defaultdict(int)
    for case_id, req in requests.items():
        row = by_case[case_id]
        errors = []
        decoded = {}
        for key in HEADERS:
            if key.endswith("_json"):
                try:
                    decoded[key] = json.loads(row[key])
                    if not isinstance(decoded[key], list) or any(not isinstance(x, dict) for x in decoded[key]):
                        errors.append(f"{key} is not an array of objects")
                except Exception:
                    decoded[key] = []
                    errors.append(f"{key} is invalid JSON")
        try:
            budget = float(req["budget_usd"])
            used = sum(float(a["allocation_usd"]) for a in decoded.get("allocations_json", []))
            left = float(row["unallocated_budget_usd"])
            if abs(used + left - budget) > 0.011:
                errors.append(f"budget does not reconcile ({used:.2f}+{left:.2f}!={budget:.2f})")
            if left < -0.01:
                errors.append("negative unallocated budget")
        except Exception:
            errors.append("budget/allocation values are not numeric")
            used = 0

        evidence_ids = {x.get("source_id") for x in decoded.get("evidence_refs_json", [])}
        metric_by_pair = {(m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")): m
                          for m in decoded.get("decision_metrics_json", [])}
        scope_spend = defaultdict(float)
        ad_scope_spend = defaultdict(float)
        for alloc in decoded.get("allocations_json", []):
            ad_id = alloc.get("ad_variant_id")
            scope_id = (alloc.get("scope") or {}).get("scope_id")
            scope = scopes.get(scope_id)
            ad = ads.get(ad_id)
            amount = float(alloc.get("allocation_usd", 0) or 0)
            scope_spend[scope_id] += amount
            ad_scope_spend[(scope_id, ad_id)] += amount
            if not scope or scope[1] != case_id or scope[11] != 1:
                errors.append(f"allocation {ad_id}/{scope_id} uses an ineligible or wrong-case scope")
            if not ad or ad[1] != req["campaign_id"] or ad[5] != "campaign":
                errors.append(f"allocation {ad_id} is not a client ad for this campaign")
            metric = metric_by_pair.get((ad_id, scope_id))
            if not metric:
                errors.append(f"allocation {ad_id}/{scope_id} has no matching decision metrics")
            else:
                primary = metric.get("primary") or {}
                secondary = metric.get("secondary") or {}
                if primary.get("value") is None or primary.get("status") != "confirmed":
                    errors.append(f"allocation {ad_id}/{scope_id} lacks a settled primary result")
                if secondary.get("meets_limit") is not True:
                    errors.append(f"allocation {ad_id}/{scope_id} does not have a confirmed secondary-limit pass")
            if scope_id not in evidence_ids:
                errors.append(f"allocation {ad_id}/{scope_id} has no cited scope")
        for scope_id, amount in scope_spend.items():
            scope = scopes.get(scope_id)
            if scope and scope[12] is not None and amount > float(scope[12]) + .01:
                errors.append(f"combined allocation to {scope_id} exceeds its scope cap")
        for pair, amount in ad_scope_spend.items():
            limit = all_scope_limits.get(pair)
            if limit and limit[5] <= req["as_of"] and limit[6] <= req["as_of"] and limit[3] is not None and amount > float(limit[3]) + .01:
                errors.append(f"combined allocation to {pair[1]}/{pair[0]} exceeds its ad limit")
        for metric in decoded.get("decision_metrics_json", []):
            if metric.get("ad_variant_id") not in ads:
                errors.append("decision metric references unknown ad")
            scope_id = (metric.get("scope") or {}).get("scope_id")
            for src in evidence_ids:
                if isinstance(src, str) and src.startswith("outcome-report-"):
                    report = outcome_by_id.get(src)
                    if not report:
                        errors.append(f"unknown outcome citation {src}")
                    elif report[5] > req["as_of"]:
                        errors.append(f"future outcome evidence {src}")
                if isinstance(src, str) and src.startswith("secondary-report-"):
                    report = secondary_by_id.get(src)
                    if not report:
                        errors.append(f"unknown secondary citation {src}")
                    elif report[6] > req["as_of"]:
                        errors.append(f"future secondary evidence {src}")
        if not row["rationale"].strip():
            errors.append("empty rationale")
        status = "PASS" if not errors else "REVIEW"
        totals[status] += 1
        verdicts.append((case_id, status, used, row["rationale"].strip(), errors))

    # Use the published worked plans as a strategy calibration set, separate from scored cases.
    sample_requests = list(csv.DictReader((DATA / "sample_marketing_requests.csv").open(encoding="utf-8-sig")))
    sample_expected = {r["case_id"]: r for r in csv.DictReader((DATA / "sample_output.csv").open(encoding="utf-8-sig"))}
    import sys
    sys.path.insert(0, str(ROOT / "code"))
    from main import plan_requests
    sample_actual = {r["case_id"]: r for r in plan_requests(sample_requests)}
    sample_exact = 0
    for case_id, expected in sample_expected.items():
        actual = sample_actual.get(case_id)
        if actual is None:
            continue
        wanted = {(x["ad_variant_id"], x["scope"]["scope_id"]): round(float(x["allocation_usd"]), 2)
                  for x in json.loads(expected["allocations_json"])}
        produced = {(x["ad_variant_id"], x["scope"]["scope_id"]): round(float(x["allocation_usd"]), 2)
                    for x in json.loads(actual["allocations_json"])}
        sample_exact += wanted == produced

    out_path = Path(__file__).resolve().parent / "evaluation.md"
    with out_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write("# Full-run evaluator verdicts\n\n")
        f.write("Checks: exact output schema and case coverage; JSON arrays; budget arithmetic; eligible case scopes; client campaign ads; combined scope/ad caps; funded metrics with a settled primary result and a confirmed secondary-limit pass; valid report citations; reporting cutoffs; and nonempty rationale. `PASS` means no automated invariant failed; it does not assert that the strategy is optimal.\n\n")
        f.write(f"- Scored cases: {len(verdicts)}\n- PASS: {totals['PASS']}\n- REVIEW: {totals['REVIEW']}\n- Allocated USD: {sum(x[2] for x in verdicts):.2f}\n- Worked sample allocation matches: {sample_exact}/{len(sample_expected)}\n\n")
        f.write("| case_id | verdict | allocated_usd | reason |\n|---|---|---:|---|\n")
        for case_id, status, used, rationale, errors in verdicts:
            reason = "; ".join(errors) if errors else rationale.replace("|", "\\|")
            f.write(f"| {case_id} | {status} | {used:.2f} | {reason} |\n")
    print(f"Evaluated {len(verdicts)} cases: {totals['PASS']} PASS, {totals['REVIEW']} REVIEW; wrote {out_path}")


if __name__ == "__main__":
    main()
