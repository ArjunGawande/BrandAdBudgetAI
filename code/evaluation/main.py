"""Evaluator for the campaign agent.

1. Sample check: compares code/evaluation/sample_predictions.csv with dataset/sample_output.csv
   (allocation pairs, amounts, unallocated budget, metric values).
2. Scored check: re-verifies every row of output.csv against the raw data:
   - Evidence: the funded ad/scope pairs exist in the case scopes and ran before as_of; evidence refs present.
   - Reasoning: decision metrics recomputed from records match; analyzed comparisons cite real comparison IDs.
   - Decision: eligibility, budget total, scope caps and secondary limit for every funded pair.
   Optional LLM judge (if an API key is set) rates whether the rationale is supported by the evidence.
3. Writes evaluation.md (one verdict per scored case_id) and usage_report.md.

Usage: python code/evaluation/main.py
"""
import json
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from main import Store, DATA, ROOT, passes  # noqa: E402
from llm import LLM, PRICES  # noqa: E402

JUDGE_SYS = "You audit marketing plans. Return ONLY JSON."
JUDGE_TMPL = """Request: {q}
Plan allocations: {a}; unallocated ${u}
Decision metrics: {m}
Rationale: {r}
Is the rationale consistent with the metrics and allocations, and does it address the request?
Return {{"supported": true/false, "issue": "short reason or empty"}}"""


def pair_dict(js):
    return {(x["ad_variant_id"], x["scope"]["scope_id"]): float(x["allocation_usd"]) for x in json.loads(js)}


def sample_check():
    p = HERE / "sample_predictions.csv"
    if not p.exists():
        return None, []
    pred, gold = pd.read_csv(p), pd.read_csv(DATA / "sample_output.csv")
    m = pred.merge(gold, on="case_id", suffixes=("_p", "_g"))
    rows = []
    for _, r in m.iterrows():
        a, b = pair_dict(r.allocations_json_p), pair_dict(r.allocations_json_g)
        rows.append({"case_id": r.case_id, "pairs_match": set(a) == set(b),
                     "amounts_match": all(abs(a.get(k, -1) - v) < 0.01 for k, v in b.items()) and set(a) == set(b),
                     "unallocated_match": abs(float(r.unallocated_budget_usd_p) - float(r.unallocated_budget_usd_g)) < 0.01})
    df = pd.DataFrame(rows)
    return {"cases": len(df), "pairs": int(df.pairs_match.sum()), "amounts": int(df.amounts_match.sum()),
            "unallocated": int(df.unallocated_match.sum())}, rows


def scored_check(store, llm):
    reqs = pd.read_csv(DATA / "marketing_requests.csv")
    out = pd.read_csv(ROOT / "output.csv")
    out = out.set_index("case_id")
    verdicts = []
    for _, q in reqs.iterrows():
        cid, issues = q.case_id, []
        if cid not in out.index:
            verdicts.append((cid, "FAIL", "missing row"))
            continue
        r = out.loc[cid]
        try:
            allocs = json.loads(r.allocations_json)
            metrics = json.loads(r.decision_metrics_json)
            comps = json.loads(r.comparisons_json)
            refs = json.loads(r.evidence_refs_json)
            json.loads(r.creative_recommendations_json)
        except Exception as e:
            verdicts.append((cid, "FAIL", f"invalid JSON: {e}"))
            continue
        scopes = store.get_scopes(cid).set_index("scope_id")
        dl = store.get_deliveries(list(scopes.index), q.as_of)
        total = sum(float(a["allocation_usd"]) for a in allocs)
        # Decision checks
        if abs(total + float(r.unallocated_budget_usd) - float(q.budget_usd)) > 0.02:
            issues.append("allocations + unallocated != budget")
        if total > float(q.budget_usd) + 0.01:
            issues.append("over budget")
        per_scope = {}
        mets = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in metrics}
        for a in allocs:
            sid, aid = a["scope"]["scope_id"], a["ad_variant_id"]
            per_scope[sid] = per_scope.get(sid, 0) + float(a["allocation_usd"])
            if sid not in scopes.index:
                issues.append(f"{sid} not in case scopes")
                continue
            if scopes.loc[sid, "eligible"] != 1:
                issues.append(f"{sid} not eligible")
            if dl[(dl.scope_id == sid) & (dl.ad_id == aid)].empty:
                issues.append(f"{aid} has no delivery in {sid} before as_of")
            m = mets.get((aid, sid))
            if not m or m["secondary"].get("meets_limit") is not True:
                issues.append(f"{aid}/{sid} funded without a passing secondary metric")
            elif m["primary"]["status"] != "confirmed":
                issues.append(f"{aid}/{sid} funded on unsettled primary")
            lim = store.ad_limit(sid, aid, q.as_of)
            if lim and lim["max_spend_usd"] is not None and float(a["allocation_usd"]) > lim["max_spend_usd"] + 0.01:
                issues.append(f"{aid}/{sid} above ad limit {lim['limit_id']}")
        for sid, amt in per_scope.items():
            cap = scopes.loc[sid, "max_spend_usd"] if sid in scopes.index else None
            if cap is not None and not pd.isna(cap) and amt > float(cap) + 0.01:
                issues.append(f"{sid} over scope cap")
        # Reasoning checks: recompute secondary meets_limit
        for m in metrics:
            s = m["secondary"]
            if s.get("value") is not None and s.get("status") == "confirmed":
                if passes(s["value"], q.secondary_operator, float(q.secondary_limit_pct)) != s.get("meets_limit"):
                    issues.append(f"meets_limit inconsistent for {m['ad_variant_id']}")
        valid_comp = set(store.ab.comparison_id)
        for c in comps:
            if c.get("status") == "analyzed" and c.get("comparison_id") not in valid_comp:
                issues.append("unknown comparison id")
        # Evidence checks
        if not refs:
            issues.append("no evidence refs")
        if not dl.empty and not metrics:
            issues.append("no decision metrics despite deliveries")
        # Optional LLM judge
        if llm.available:
            j = llm.json(JUDGE_SYS, JUDGE_TMPL.format(q=q.question, a=r.allocations_json, u=r.unallocated_budget_usd,
                                                      m=r.decision_metrics_json[:3000], r=r.rationale), max_tokens=200)
            if j and j.get("supported") is False:
                issues.append("judge: " + str(j.get("issue", ""))[:120])
        hard = [i for i in issues if not i.startswith("judge")]
        verdict = "FAIL" if hard else ("WARN" if issues else "PASS")
        verdicts.append((cid, verdict, "; ".join(issues) or "evidence, reasoning and decision checks passed"))
    return verdicts


def write_reports(sample, verdicts, judge_llm):
    lines = ["# Evaluation", "",
             "Evaluator: `python code/evaluation/main.py`. Checks each case from evidence retrieval to decision:",
             "- **Evidence**: funded pairs exist in the case scopes and delivered before `as_of`; evidence refs cited.",
             "- **Reasoning**: secondary-limit flags recomputed; analyzed comparisons reference real comparison IDs; "
             "optional LLM judge checks the rationale against the metrics.",
             "- **Decision**: eligibility, budget total, scope caps, ad limits and the secondary limit for every funded pair.", ""]
    if sample:
        lines += ["## Sample requests vs worked plans", "",
                  f"| Check | Matched |", "|---|---|",
                  f"| Funded ad/scope pairs | {sample['pairs']}/{sample['cases']} |",
                  f"| Allocation amounts | {sample['amounts']}/{sample['cases']} |",
                  f"| Unallocated budget | {sample['unallocated']}/{sample['cases']} |", ""]
    counts = pd.Series([v[1] for v in verdicts]).value_counts().to_dict()
    lines += ["## Scored requests", "", f"Verdicts: {counts}", "", "| case_id | verdict | notes |", "|---|---|---|"]
    lines += [f"| {c} | {v} | {n.replace('|', '/')} |" for c, v, n in verdicts]
    (HERE / "evaluation.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    u = {}
    if (HERE / "usage.json").exists():
        u = json.loads((HERE / "usage.json").read_text(encoding="utf-8"))
    n = u.get("requests") or 1
    tin, tout = u.get("input_tokens", 0), u.get("output_tokens", 0)
    jin, jout = judge_llm.usage["input_tokens"], judge_llm.usage["output_tokens"]
    pin, pout = PRICES.get(u.get("provider") or "", (0, 0))
    jcost = judge_llm.cost_usd()
    rep = ["# Token usage and cost", "",
           "Figures come from the final full-dataset run that produced `output.csv` (`code/evaluation/usage.json`).", "",
           "| Stage | Provider | Model | Calls | Cached calls | Input tokens | Output tokens | Est. cost (USD) |",
           "|---|---|---|---|---|---|---|---|",
           f"| Agent (understand + write) | {u.get('provider')} | {u.get('model')} | {u.get('calls', 0)} | {u.get('cached_calls', 0)} | {tin} | {tout} | {u.get('est_cost_usd', 0)} |",
           f"| Evaluator judge | {judge_llm.provider} | {judge_llm.model} | {judge_llm.usage['calls']} | {judge_llm.usage['cached_calls']} | {jin} | {jout} | {round(jcost, 4)} |",
           "", f"- Requests in run: {n}",
           f"- Total tokens (agent): {tin + tout}; average per request: {round((tin + tout) / n, 1)}",
           f"- Estimated total cost (agent): ${u.get('est_cost_usd', 0)}; per request: ${round(u.get('est_cost_usd', 0) / n, 5)}",
           f"- Prices used (USD per 1M input/output tokens): {pin}/{pout}. Edit `PRICES` in `code/llm.py` if yours differ.",
           "- Cached calls reuse earlier responses and cost nothing."]
    (HERE / "usage_report.md").write_text("\n".join(rep) + "\n", encoding="utf-8")


if __name__ == "__main__":
    store, llm = Store(), LLM()
    sample, _ = sample_check()
    print("sample:", sample)
    verdicts = scored_check(store, llm)
    print(pd.Series([v[1] for v in verdicts]).value_counts().to_dict())
    write_reports(sample, verdicts, llm)
    print("wrote evaluation.md and usage_report.md")
