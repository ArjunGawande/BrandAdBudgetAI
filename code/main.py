"""Campaign budget agent for HackerRank Orchestrate (December 2026).

Flow per request:
  1. LLM reads the question + brief and returns structured constraints (understand step).
  2. Code tools retrieve scopes, deliveries, outcome/secondary reports, ad limits, A/B tests
     and video segments, using only evidence available by `as_of`.
  3. Code computes metrics, filters on eligibility / settlement / secondary limit, ranks by the
     objective and allocates greedily within scope and ad caps.
  4. LLM writes creative recommendations, proposed tests and the rationale from that evidence.
  5. One row per request is written to output.csv.

Usage:
  python code/main.py                          # scored run -> output.csv at repo root
  python code/main.py --sample                 # sample run -> code/evaluation/sample_predictions.csv
  python code/main.py --limit 20 --workers 8   # quick partial run
"""
import argparse
import csv
import json
import math
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from llm import LLM  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"
TRACE_DIR = Path(__file__).resolve().parent / "evaluation" / "traces"
OUT_COLS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
            "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


# ----------------------------------------------------------------------------- data tools
def _table(name):
    con = sqlite3.connect(DATA / f"{name}.sqlite")
    df = pd.read_sql(f"select * from {name}", con)
    con.close()
    return df


class Store:
    def __init__(self):
        self.scopes = _table("case_scopes")
        self.limits = _table("ad_limits")
        self.ads = _table("ads").set_index("ad_id")
        self.deliv = _table("delivery_report")
        self.outc = _table("outcome_reports")
        self.sec = _table("secondary_reports")
        self.ab = _table("ab_tests")
        self.video = _table("video_segment_metrics")
        self.briefs = {}
        for p in (DATA / "campaign_briefs").glob("*.md"):
            txt = p.read_text(encoding="utf-8")
            m = re.search(r"campaign_\d+", txt)
            if m:
                self.briefs[m.group(0)] = txt

    def get_brief(self, campaign_id):
        return self.briefs.get(campaign_id, "")

    def get_scopes(self, case_id):
        return self.scopes[self.scopes.case_id == case_id]

    def get_deliveries(self, scope_ids, as_of):
        d = self.deliv[self.deliv.scope_id.isin(scope_ids)]
        return d[d.delivery_date <= as_of]

    def latest_outcome(self, delivery_id, event, as_of):
        o = self.outc[(self.outc.delivery_id == delivery_id) & (self.outc.reported_on <= as_of)]
        oo = o[o.event == event]
        if oo.empty:
            oo = o[o.stage == "outcome"]
        if oo.empty:
            return None
        r = oo.sort_values("reported_on").iloc[-1]
        settled = (r.settles_on is None or (isinstance(r.settles_on, float) and math.isnan(r.settles_on))
                   or str(r.settles_on) <= as_of)
        return {"report_id": r.report_id, "count": None if pd.isna(r["count"]) else float(r["count"]),
                "status": "confirmed" if settled and not pd.isna(r["count"]) else "pending",
                "settles_on": None if pd.isna(r.settles_on) else r.settles_on}

    def latest_secondary(self, delivery_id, metric, as_of):
        s = self.sec[(self.sec.delivery_id == delivery_id) & (self.sec.reported_on <= as_of)]
        ss = s[s.metric == metric]
        if ss.empty:
            ss = s
        if ss.empty:
            return None
        r = ss.sort_values("reported_on").iloc[-1]
        pending = pd.isna(r.numerator) or (not pd.isna(r.settles_on) and str(r.settles_on) > as_of)
        return {"report_id": r.report_id, "num": None if pd.isna(r.numerator) else float(r.numerator),
                "den": None if pd.isna(r.denominator) else float(r.denominator),
                "status": "pending" if pending else "confirmed",
                "settles_on": None if pd.isna(r.settles_on) else r.settles_on}

    def ad_limit(self, scope_id, ad_id, as_of):
        """Pick the ad limit in force at as_of: latest effective, preferring signed/current over provisional."""
        lim = self.limits[(self.limits.scope_id == scope_id) & (self.limits.ad_id == ad_id)]
        lim = lim[(lim.reported_on.fillna("0000") <= as_of) & (lim.effective_on.fillna("0000") <= as_of)]
        if lim.empty:
            return None
        weak = lim.reason.fillna("").str.contains(
            r"Earlier|[Pp]rovisional|superseded|Next allocation window|after the next", regex=True)
        strong = lim[~weak]
        pick = (strong if not strong.empty else lim).sort_values(["effective_on", "reported_on"]).iloc[-1]
        return {"limit_id": pick.limit_id, "max_spend_usd": float(pick.max_spend_usd)
                if not pd.isna(pick.max_spend_usd) else None, "reason": pick.reason}

    def ab_tests_for(self, delivery_ids, as_of):
        a = self.ab[self.ab.delivery_id.isin(delivery_ids) & (self.ab.reported_on.fillna("0000") <= as_of)]
        return self.ab[self.ab.comparison_id.isin(a.comparison_id.unique())]

    def video_segments(self, delivery_ids, as_of):
        v = self.video[self.video.delivery_id.isin(delivery_ids)]
        return v[v.reported_on.fillna("0000") <= as_of]


# ----------------------------------------------------------------------------- helpers
def fmt_ms(ms):
    s = int(ms) // 1000
    return f"{s // 60:02d}:{s % 60:02d}"


def money(x):
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


def passes(value, op, limit):
    if value is None:
        return None
    return value >= limit if op == ">=" else value <= limit


UNDERSTAND_SYS = (
    "You are a media-planning analyst. Read a client request and campaign brief and return ONLY JSON "
    "describing constraints the allocation code must apply. Do not invent numbers that are not stated."
)
UNDERSTAND_TMPL = """Request: {question}
Objective: {objective}; success event: {success_event}; budget ${budget}; as_of {as_of}.
Ads in scope: {ads}

Brief (excerpt):
{brief}

Return JSON with keys:
  "min_confirmed_outcomes": integer or null  (minimum confirmed outcomes before funding an option),
  "max_cost_per_outcome": number or null,
  "exclude_ad_ids": [ad ids the request says must not be funded],
  "only_ad_ids": [ad ids the request restricts funding to, or []],
  "single_choice": true if the request says to fund at most one option / alternatives,
  "value_per_outcome_by_ad": {{"ad_xx": USD}} contribution per qualifying outcome if stated, else {{}},
  "incentive_per_outcome_usd": number or null,
  "reservation_price_by_ad": {{"ad_xx": USD}} fixed full-budget reservation prices if stated, else {{}},
  "wants_test": true if the request asks to propose/plan a test or what to test next,
  "wants_creative": true if it asks for a creative edit, new creative, timestamp or brief,
  "test_cost_items_usd": [list of stated per-arm test prices and one-time fees, numbers only],
  "test_result_needed_by": "YYYY-MM-DD" or null,
  "notes": "one sentence on anything else that matters"
}}"""

WRITE_SYS = (
    "You are a senior performance-marketing strategist. Using ONLY the evidence given, write concise, "
    "specific recommendations. Cite record IDs exactly as given. Return ONLY JSON."
)
WRITE_TMPL = """Client request: {question}
Primary objective: {objective} for "{success_event}". Secondary limit: {secondary_metric} {op} {limit}%.
Budget ${budget}; decision date {as_of}.

Computed evidence (by the code, trust these numbers):
{evidence}

Allocation decided by the code: {alloc} ; unallocated ${unalloc}.
Rejected or pending options: {rejected}
Completed A/B comparisons: {ab}
Video segment engagement (best CTA window first): {video}
Ad copy: {copy}

Return JSON:
{{
 "creative_recommendations": [ {{"ad_variant_id": "ad_xx or null", "element": "...", "proposed_change": "...",
                                 "reference": "timestamp / image detail / exact copy line or null", "source_id": "record id"}} ],
 "proposed_tests": [ {{"arms": ["...","..."], "varied": ["..."], "held_fixed": ["..."],
                      "decision_rule": "Switch if ... primary ... and secondary stays {op} {limit}% ..."}} ],
 "rationale": "2-4 sentences: how the plan fits the goal, budget and secondary limit, and what would change it."
}}
Include creative_recommendations only if the request asks for creative work or a creative detail changes the
decision ({wants_creative}). Include proposed_tests only if the request asks for a test or more evidence would
change the decision ({wants_test}). Use [] otherwise."""


# ----------------------------------------------------------------------------- agent
class Agent:
    def __init__(self, store, llm):
        self.s = store
        self.llm = llm

    def understand(self, req, ads):
        brief = self.s.get_brief(req["campaign_id"])[:2500]
        ad_list = "; ".join(f"{a} ({str(self.s.ads.loc[a, 'ad_copy'])[:80]})" for a in ads if a in self.s.ads.index)
        out = self.llm.json(UNDERSTAND_SYS, UNDERSTAND_TMPL.format(
            question=req["question"], objective=req["objective"], success_event=req["success_event"],
            budget=req["budget_usd"], as_of=req["as_of"], ads=ad_list, brief=brief), max_tokens=700)
        if not out:  # offline fallback so the pipeline still runs without an API key
            q = req["question"].lower()
            m = re.search(r"at least (\d+) confirmed", q)
            out = {"min_confirmed_outcomes": int(m.group(1)) if m else None,
                   "wants_test": "test" in q, "wants_creative": any(k in q for k in ["timestamp", "creative", "opening", "brief"]),
                   "single_choice": "at most one" in q or "alternatives" in q}
        return out

    def plan(self, req):
        as_of, cid = req["as_of"], req["case_id"]
        budget = float(req["budget_usd"])
        op, limit = req["secondary_operator"], float(req["secondary_limit_pct"])
        trace = {"case_id": cid, "steps": []}

        scopes = self.s.get_scopes(cid)
        scope_cap = {r.scope_id: (None if pd.isna(r.max_spend_usd) else float(r.max_spend_usd)) for r in scopes.itertuples()}
        eligible = {r.scope_id: bool(r.eligible == 1) for r in scopes.itertuples()}
        dl = self.s.get_deliveries(list(scopes.scope_id), as_of)
        trace["steps"].append({"tool": "get_scopes+get_deliveries", "scopes": list(scopes.scope_id),
                               "deliveries": list(dl.delivery_id)})
        cons = self.understand(req, sorted(dl.ad_id.unique())) or {}
        trace["steps"].append({"tool": "understand_request(LLM)", "constraints": cons})

        # --- per (scope, ad) metrics from settled evidence
        pairs = {}
        refs = [{"source_id": cid, "detail": f"${money(budget)} budget; {req['secondary_metric']} {op} {money(limit)}%"}]
        for d in dl.itertuples():
            if d.ad_id in self.s.ads.index and self.s.ads.loc[d.ad_id, "ad_source"] == "peer":
                continue
            p = pairs.setdefault((d.scope_id, d.ad_id), {"spend": 0.0, "out": 0.0, "num": 0.0, "den": 0.0,
                                                         "deliveries": [], "pending": [], "sec_pending": [],
                                                         "out_refs": [], "sec_refs": []})
            o = self.s.latest_outcome(d.delivery_id, req["success_event"], as_of)
            sc = self.s.latest_secondary(d.delivery_id, req["secondary_metric"], as_of)
            if o is None or o["status"] != "confirmed":
                p["pending"].append(d.delivery_id)
                if o:
                    refs.append({"source_id": o["report_id"], "detail": f"{d.delivery_id} outcome pending at cutoff"})
                continue
            p["spend"] += float(d.spend_usd or 0)
            p["out"] += o["count"]
            p["deliveries"].append(d.delivery_id)
            p["out_refs"].append(o["report_id"])
            refs.append({"source_id": o["report_id"],
                         "detail": f"{d.delivery_id} ({d.ad_id}, {d.scope_id}): {money(o['count'])} confirmed outcomes on ${money(d.spend_usd)} spend"})
            if sc and sc["status"] == "confirmed" and sc["den"]:
                p["num"] += sc["num"]
                p["den"] += sc["den"]
                p["sec_refs"].append(sc["report_id"])
                refs.append({"source_id": sc["report_id"],
                             "detail": f"{d.delivery_id}: {money(sc['num'])} of {money(sc['den'])} for {req['secondary_metric']}"})
            else:
                p["sec_pending"].append(d.delivery_id)
                if sc:
                    refs.append({"source_id": sc["report_id"],
                                 "detail": f"{d.delivery_id}: {req['secondary_metric']} not settled by {as_of}"
                                           + (f" (settles {sc['settles_on']})" if sc.get("settles_on") else "")})

        values = cons.get("value_per_outcome_by_ad") or {}
        incentive = cons.get("incentive_per_outcome_usd")
        if incentive is None and not pd.isna(req.get("incentive_cost_usd")):
            incentive = float(req["incentive_cost_usd"])
        default_value = None if pd.isna(req.get("outcome_value_usd")) else float(req["outcome_value_usd"])

        metrics, cands, rejected = [], [], []
        for (sid, aid), p in pairs.items():
            cpo = p["spend"] / p["out"] if p["out"] else None
            rate = 100 * p["num"] / p["den"] if p["den"] else None
            primary_status = "confirmed" if p["deliveries"] else ("pending" if p["pending"] else "unavailable")
            sec_status = "confirmed" if rate is not None and not p["sec_pending"] else (
                "partial_window" if rate is not None else ("pending" if p["sec_pending"] else "unavailable"))
            meets = passes(rate, op, limit) if sec_status == "confirmed" else None
            metrics.append({"ad_variant_id": aid, "scope": {"scope_id": sid},
                            "primary": {"name": "cost_per_outcome", "value": None if cpo is None else round(cpo, 2),
                                        "unit": "USD", "status": primary_status,
                                        "spend_usd": money(p["spend"]), "outcomes": money(p["out"])},
                            "secondary": {"name": req["secondary_metric"], "value": None if rate is None else round(rate, 2),
                                          "unit": "percent", "status": sec_status, "operator": op,
                                          "limit": money(limit), "meets_limit": meets}})
            reason = None
            if not eligible.get(sid, False):
                reason = "scope not eligible"
            elif primary_status != "confirmed" or not p["out"]:
                reason = "no confirmed outcomes by cutoff"
            elif meets is not True:
                reason = "secondary limit failed" if meets is False else "secondary not settled"
            elif cons.get("min_confirmed_outcomes") and p["out"] < cons["min_confirmed_outcomes"]:
                reason = f"fewer than {cons['min_confirmed_outcomes']} confirmed outcomes"
            elif cons.get("max_cost_per_outcome") and cpo > float(cons["max_cost_per_outcome"]):
                reason = "cost per outcome above stated maximum"
            elif aid in (cons.get("exclude_ad_ids") or []):
                reason = "excluded by request"
            elif cons.get("only_ad_ids") and aid not in cons["only_ad_ids"]:
                reason = "outside ads named in request"
            if reason:
                rejected.append({"ad": aid, "scope": sid, "reason": reason})
                continue
            # objective score: lower is better
            if req["objective"] == "net_value":
                val = values.get(aid, default_value)
                if val is None:
                    rejected.append({"ad": aid, "scope": sid, "reason": "no value per outcome"})
                    continue
                per_dollar = (val - (incentive or 0)) / cpo - 1  # net value per media dollar
                if per_dollar <= 0:
                    rejected.append({"ad": aid, "scope": sid, "reason": "non-positive net value"})
                    continue
                score = -per_dollar
            elif req["objective"] == "max_confirmed_outcomes":
                score = -(p["out"] / p["spend"]) if p["spend"] else 0
            else:
                score = cpo
            cands.append((score, sid, aid, cpo))

        # --- greedy allocation within scope and ad caps
        cands.sort()
        remaining, scope_left, allocs = budget, dict(scope_cap), []
        if cons.get("single_choice"):
            cands = cands[:1]
        for score, sid, aid, cpo in cands:
            if remaining <= 0.005:
                break
            cap = remaining
            if scope_left.get(sid) is not None:
                cap = min(cap, scope_left[sid])
            lim = self.s.ad_limit(sid, aid, as_of)
            if lim and lim["max_spend_usd"] is not None:
                cap = min(cap, lim["max_spend_usd"])
                refs.append({"source_id": lim["limit_id"], "detail": f"{aid} in {sid} capped at ${money(lim['max_spend_usd'])}"})
            if cap <= 0.005:
                rejected.append({"ad": aid, "scope": sid, "reason": "no remaining cap"})
                continue
            cap = math.floor(cap * 100) / 100
            allocs.append({"ad_variant_id": aid, "scope": {"scope_id": sid}, "allocation_usd": money(cap)})
            remaining -= cap
            if scope_left.get(sid) is not None:
                scope_left[sid] -= cap
        unalloc = money(max(remaining, 0))
        trace["steps"].append({"tool": "allocate(code)", "candidates": [c[1:] for c in cands],
                               "rejected": rejected, "allocations": allocs})

        # --- completed A/B comparisons (code computes both arms)
        comps = []
        abt = self.s.ab_tests_for(list(dl.delivery_id), as_of)
        for comp_id, g in abt.groupby("comparison_id"):
            arm_txt, arms = [], []
            for arm_id, ga in g.groupby("arm_id"):
                arms.append(arm_id)
                spend = out = num = den = 0.0
                pend = False
                for did in ga.delivery_id:
                    row = self.s.deliv[self.s.deliv.delivery_id == did]
                    o = self.s.latest_outcome(did, req["success_event"], as_of)
                    sc = self.s.latest_secondary(did, req["secondary_metric"], as_of)
                    if o is None or o["status"] != "confirmed":
                        pend = True
                        continue
                    spend += float(row.spend_usd.iloc[0]) if not row.empty else 0
                    out += o["count"]
                    if sc and sc["status"] == "confirmed" and sc["den"]:
                        num += sc["num"]
                        den += sc["den"]
                    else:
                        pend = True
                cpo = f"${spend / out:.2f} per outcome ({money(out)} on ${money(spend)})" if out else "no confirmed outcomes"
                rate = f"{100 * num / den:.1f}% {req['secondary_metric']} ({money(num)}/{money(den)})" if den else "secondary pending"
                ok = passes(100 * num / den, op, limit) if den else None
                arm_txt.append(f"{arm_id} [{', '.join(ga.delivery_id)}]: {cpo}, {rate}"
                               + ("" if ok is None else (" meets limit" if ok else " misses limit"))
                               + (" (some results pending)" if pend else ""))
            changed = str(g.changed_element.iloc[0])[:200]
            fixed = str(g.held_fixed.iloc[0])
            comps.append({"status": "analyzed", "comparison_id": comp_id, "arms": arms,
                          "varied": [changed], "held_fixed": [fixed[:200]],
                          "finding": "; ".join(arm_txt)})
            refs.append({"source_id": comp_id, "detail": f"Completed comparison of {', '.join(arms)}"})

        # --- video segment engagement
        vids = self.s.video_segments(list(dl.delivery_id), as_of)
        vid_txt = []
        if not vids.empty:
            v = vids.assign(rate=vids.cta_clicks / vids.playbacks_at_start.clip(lower=1)).sort_values("rate", ascending=False)
            for r in v.head(4).itertuples():
                vid_txt.append(f"{r.segment_report_id} {r.delivery_id} {fmt_ms(r.segment_start_ms)}-{fmt_ms(r.segment_end_ms)}: "
                               f"{r.playbacks_at_start}->{r.playbacks_at_end} playbacks, {r.cta_clicks} CTA clicks")

        # --- LLM writes the creative + test + rationale parts
        ads_used = sorted({a for _, a in pairs})
        copy = {a: str(self.s.ads.loc[a, "ad_copy"])[:300] + f" | CTA: {self.s.ads.loc[a, 'cta']} | media: {self.s.ads.loc[a, 'media_path']}"
                for a in ads_used if a in self.s.ads.index}
        w = self.llm.json(WRITE_SYS, WRITE_TMPL.format(
            question=req["question"], objective=req["objective"], success_event=req["success_event"],
            secondary_metric=req["secondary_metric"], op=op, limit=money(limit), budget=money(budget), as_of=as_of,
            evidence=json.dumps(metrics)[:6000], alloc=json.dumps(allocs), unalloc=unalloc,
            rejected=json.dumps(rejected), ab=json.dumps(comps)[:3000], video="; ".join(vid_txt) or "none",
            copy=json.dumps(copy)[:3000], wants_creative=bool(cons.get("wants_creative")),
            wants_test=bool(cons.get("wants_test"))), max_tokens=1200) or {}
        trace["steps"].append({"tool": "write_plan(LLM)", "output": w})

        creative = []
        for c in w.get("creative_recommendations") or []:
            creative.append({k: c.get(k) for k in ["ad_variant_id", "element", "proposed_change", "reference", "source_id"]})
            if c.get("source_id"):
                refs.append({"source_id": c["source_id"], "detail": f"Supports creative idea: {str(c.get('proposed_change'))[:120]}"})
        for t in w.get("proposed_tests") or []:
            entry = {"status": "proposed", "comparison_id": None, "arms": t.get("arms", []),
                     "varied": t.get("varied", []), "held_fixed": t.get("held_fixed", []),
                     "decision_rule": t.get("decision_rule", "")}
            items = [float(x) for x in (cons.get("test_cost_items_usd") or []) if isinstance(x, (int, float))]
            if items:
                entry["estimated_cost_usd"] = money(sum(items))
                entry["available_for_test_usd"] = unalloc
                entry["fits_budget"] = sum(items) <= float(unalloc) + 1e-9
            comps.append(entry)
        rationale = w.get("rationale") or self._fallback_rationale(allocs, rejected, unalloc, req)

        # dedupe evidence refs
        seen, refs_out = set(), []
        for r in refs:
            if r["source_id"] not in seen:
                seen.add(r["source_id"])
                refs_out.append(r)
        row = {"case_id": cid, "allocations_json": json.dumps(allocs), "unallocated_budget_usd": unalloc,
               "decision_metrics_json": json.dumps(metrics), "creative_recommendations_json": json.dumps(creative),
               "comparisons_json": json.dumps(comps), "evidence_refs_json": json.dumps(refs_out),
               "rationale": rationale}
        TRACE_DIR.mkdir(parents=True, exist_ok=True)
        (TRACE_DIR / f"{cid}.json").write_text(json.dumps(trace, default=str, indent=1), encoding="utf-8")
        return row

    @staticmethod
    def _fallback_rationale(allocs, rejected, unalloc, req):
        a = ", ".join(f"{x['ad_variant_id']} in {x['scope']['scope_id']} (${x['allocation_usd']})" for x in allocs) or "nothing"
        r = "; ".join(f"{x['ad']} in {x['scope']}: {x['reason']}" for x in rejected[:4])
        return (f"Fund {a} because these options have settled results that meet the {req['secondary_metric']} limit. "
                f"Rejected: {r or 'none'}. ${unalloc} stays unallocated until better-supported options settle.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true", help="run the 37 sample requests")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    src = DATA / ("sample_marketing_requests.csv" if args.sample else "marketing_requests.csv")
    out_path = (Path(__file__).resolve().parent / "evaluation" / "sample_predictions.csv") if args.sample else ROOT / "output.csv"
    reqs = pd.read_csv(src)
    if args.limit:
        reqs = reqs.head(args.limit)
    llm = LLM()
    print(f"LLM provider: {llm.provider or 'NONE (offline fallback - set an API key for the real run)'} {llm.model}")
    agent = Agent(Store(), llm)

    def run(r):
        try:
            return agent.plan(r.to_dict())
        except Exception as e:  # never drop a case
            print("error", r.case_id, e)
            return {"case_id": r.case_id, "allocations_json": "[]", "unallocated_budget_usd": money(r.budget_usd),
                    "decision_metrics_json": "[]", "creative_recommendations_json": "[]", "comparisons_json": "[]",
                    "evidence_refs_json": "[]", "rationale": f"Error while planning: {e}"}

    with ThreadPoolExecutor(args.workers) as ex:
        rows = list(ex.map(run, [r for _, r in reqs.iterrows()]))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OUT_COLS)
        w.writeheader()
        w.writerows(rows)
    usage = dict(llm.usage, provider=llm.provider, model=llm.model, requests=len(rows), est_cost_usd=round(llm.cost_usd(), 4))
    (Path(__file__).resolve().parent / "evaluation" / ("usage_sample.json" if args.sample else "usage.json")).write_text(
        json.dumps(usage, indent=1), encoding="utf-8")
    print(f"Wrote {len(rows)} rows to {out_path}")
    print(usage)


if __name__ == "__main__":
    main()
