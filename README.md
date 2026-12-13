# BrandAdBudgetAI

An AI agent that decides **where a brand's next ad dollars should go, and when not to spend them at all.**

It reads campaign data, filters out anything it isn't allowed or able to trust, splits the budget across ads and markets, and backs every decision with record IDs. A separate evaluator re-checks every answer against the raw data.

> Built on a **simulated** challenge dataset. Brand names (Nike, Apple, IKEA…) are fictional examples, not real campaign data.
>
> **Core idea:** deterministic Python for everything that must be exact, an LLM only where judgment or language is needed, and an evaluator to check both.

---

## The problem

30 brands send **500 budget requests** like *"We have $10,000 for sign-ups. Where should it go?"* For each one the agent returns:

| Output | Meaning |
|---|---|
| `allocations_json` | Ad + market slot + dollars |
| `unallocated_budget_usd` | Money deliberately not spent (often the right answer) |
| `decision_metrics_json` | Main metric + protected "guardrail" metric, with status and pass/fail |
| `creative_recommendations_json` | Optional creative edit tied to a video timestamp or copy line |
| `comparisons_json` | Analysed A/B test, or a proposed test with cost and `fits_budget` |
| `evidence_refs_json` | Every record ID used |
| `rationale` | 2–4 sentence explanation |

## Results

| Check | Matched |
|---|---|
| 37 worked examples: funded ad + slot pairs / amounts / unallocated budget | **37/37** each |
| 500 requests: evaluator evidence, reasoning and decision checks | **500/500** |

**Worked example:** *Split $180 for the lowest cost per first app order, seven-day uninstalls ≤ 10%, decision date 2026-06-05.*

| Slot | Ad | Cost / order | Uninstalls | Decision |
|---|---|---|---|---|
| Boston (cap $70) | Video | **$6** | 12% | ❌ fails the 10% limit, even though it's cheapest |
| Boston | Text | $9 | 4% | ✅ **$55** (ad limit) |
| Seattle (cap $110) | Video | **$6** | 3% | ✅ **$110** (slot cap) |
| Seattle | Text | $10 | settles 06-08 | ⏳ pending at cutoff |

**Plan:** $55 + $110, **$15 unallocated**. Video segments show 00:03–00:04 gets the most CTA clicks, so the agent proposes a test cut that opens with it. This matches the worked plan exactly.

## The data

| Table | Rows | Holds |
|---|---:|---|
| marketing requests (+ 37 worked samples) | 500 | Budget, objective, guardrail limit, `as_of` date |
| campaign briefs | 30 | Goal, audience, constraints per brand |
| ads / media | 221 / 88 | Own + rival ads; images and videos |
| case scopes | 1,239 | Market slots (country, platform, OS, language, age), eligibility, spend cap |
| ad limits | 792 | Spend caps per ad (some outdated or provisional) |
| delivery report | 2,155 | Impressions, clicks, spend |
| outcome reports | 4,571 | Conversions, each with a `settles_on` date |
| secondary reports | 2,193 | Guardrail metric numerator/denominator |
| A/B tests | 210 | 98 completed tests, what changed vs held fixed |
| video segments | 594 | Retention and CTA clicks per segment |

The dataset isn't included. Place it in `dataset/` to run.

## The traps and how they're handled

| Trap | Handling (in code) |
|---|---|
| Results not final by the decision date | Only reports up to `as_of`. Later `settles_on` means **pending**, so there's no look-ahead leakage |
| Ineligible market slot | Rejected |
| Outdated or provisional spend limit | Latest limit in force at `as_of`, skipping *provisional / superseded* rows |
| Guardrail fails or isn't settled | Not funded, even if it's the cheapest |
| Weak evidence | Needs confirmed outcomes + any minimum in the request, otherwise left unallocated |
| A/B test changed several things | Compare whole arms. Report what varied vs held fixed |
| Rival (peer) ads | Never funded |
| Test with prices | Arms + fees checked against unallocated budget |

## Architecture

```mermaid
flowchart LR
    REQ(["500 requests<br/>8 threads"]) --> UND["Understand request<br/>LLM"]
    DATA[("dataset/<br/>SQLite, CSV")] --> MET
    UND --> MET["Metrics + filters<br/>Python"] --> ALLOC["Greedy allocator<br/>Python"] --> AB["A/B + video stats<br/>Python"] --> WR["Plan writer<br/>LLM"] --> OUT[/"output.csv"/]
    UND -.-> LLM["LLM client<br/>cache, retries, cost"]
    WR -.-> LLM
    OUT --> EV["Evaluator<br/>hard checks + LLM judge"] --> REP[/"evaluation.md<br/>usage_report.md"/]
    EV -.-> LLM
```

**Per request:**

```mermaid
flowchart TD
    A(["Request"]) --> B["Load scopes and deliveries up to as_of"]
    B --> C["LLM: question + brief to constraints JSON"]
    C --> D["Cost per outcome + guardrail rate from settled data"]
    D --> E{"Eligible, confirmed,<br/>guardrail passes,<br/>meets constraints?"}
    E -- No --> R["Reject with reason"]
    E -- Yes --> F["Rank by objective, fill greedily<br/>within scope cap + latest ad limit"]
    F --> G["Leftover to unallocated"]
    G --> H["A/B + video segment stats"]
    H --> I["LLM: creative ideas, tests, rationale"]
    I --> J[/"Row in output.csv + trace"/]
```

| Step | By | Why |
|---|---|---|
| Parse the free-text request | **LLM** | Every request is worded differently |
| Metrics, filters, spend limits, allocation, A/B stats | **Code** | Math and rules must be exact |
| Creative ideas, test proposals, rationale | **LLM** | Language and judgment, using only numbers the code computed |
| Checking answers | **Code + LLM judge** | Facts by code, reasoning by a model |

**Ranking:** `cost_per_outcome` (lowest first), `max_confirmed_outcomes` (most per dollar), or `net_value` (value per outcome minus incentive, per dollar; non-positive is dropped).

## Evaluator

`code/evaluation/main.py` runs after the agent:

- **Sample match:** pairs, amounts and unallocated budget vs the 37 worked plans.
- **Decision:** allocated + unallocated = budget. Every funded slot is eligible, under its caps, and has a settled, passing guardrail.
- **Evidence and reasoning:** funded ads really delivered before `as_of`. Refs present. Flags recomputed. Comparison IDs exist.
- **LLM judge** (optional): is the rationale supported by the metrics?

Verdict per request: **PASS**, **WARN** (judge only) or **FAIL** (a hard check failed). The token and cost report goes to `usage_report.md`.

## LLM client

`code/llm.py` uses the standard library only. It supports **Anthropic, OpenAI or Gemini** (whichever key is set), JSON-only responses, a disk cache keyed by SHA-256, 3 retries with back-off, thread-safe token and cost tracking, and an offline fallback when no key is set.

## Concepts in one table

| Concept | In one line |
|---|---|
| Look-ahead bias | Use only what was known at decision time |
| Guardrail metric | Optimise one number without breaking another |
| Confounding (A/B) | Change 3 things at once and you can't credit any single one |
| Abstention | With weak evidence, not spending is a valid decision (~23% unspent in the worked examples) |
| Grounding | Every claim cites a record ID, so it can be audited |
| LLM-as-a-judge | A second model checks the reasoning that code can't |

## Limitations and next steps

- Images and videos reach the LLM only as ad copy, media paths and segment metrics. A vision model could inspect frames directly.
- Spend-limit selection is rule-based. Unusual wording may need the LLM to arbitrate.
- Peer ads are context only. A stricter comparability check (goal, audience, window) would help.
- Test feasibility (sample size, delivery and reporting time) could be computed, not just described.

## Run

```bash
pip install pandas
export ANTHROPIC_API_KEY=...          # or OPENAI_API_KEY / GEMINI_API_KEY (PowerShell: $env:ANTHROPIC_API_KEY="...")

python code/main.py --sample          # 37 worked examples
python code/main.py                   # 500 requests -> output.csv
python code/evaluation/main.py        # -> evaluation.md, usage_report.md
```

```
code/
├── main.py              # agent: data store, Agent.plan(), CLI
├── llm.py               # LLM client: providers, cache, retries, cost
└── evaluation/main.py   # evaluator: sample check, hard checks, LLM judge
```
