# Are the Campaigns Working? — Campaign Budget Agent

An AI agent that tells a marketing agency **where each client's next dollar should go**.
Built for **HackerRank Orchestrate, December 2026 edition** (24-hour AI-agent hackathon).

For each of 500 client requests across 30 campaigns (IKEA, Target, Starbucks, Apple, Nike, Stripe, GitHub and more),
the agent decides **which ads to fund, where to run them and how much to spend**, while respecting the client's
budget, eligibility rules, spend caps and a limit on a second "safety" metric (returns, uninstalls, cancellations…).
It also analyses completed A/B tests, suggests creative edits backed by evidence, proposes future tests,
and explains every decision.

---

## Table of contents

1. [The problem in one minute](#the-problem-in-one-minute)
2. [Results](#results)
3. [How the agent works](#how-the-agent-works)
4. [Where AI is used and where code is used](#where-ai-is-used-and-where-code-is-used)
5. [The allocation algorithm](#the-allocation-algorithm)
6. [Worked example (Starbucks)](#worked-example-starbucks)
7. [A/B tests: analysed vs proposed](#ab-tests-analysed-vs-proposed)
8. [The evaluator](#the-evaluator)
9. [Dataset](#dataset)
10. [Output format](#output-format)
11. [Setup and run](#setup-and-run)
12. [Project structure](#project-structure)
13. [Design decisions](#design-decisions)
14. [Limitations and next steps](#limitations-and-next-steps)

---

## The problem in one minute

It's budget review day at a marketing agency. One ad gets the most clicks, another brings in cheaper orders,
and a third market's results are still coming in. Each client request gives:

| Input | Example |
|---|---|
| Budget to spend | `$180` |
| Decision date (`as_of`) | Only evidence available by this date may be used |
| Primary objective | Lowest cost per outcome · highest net value · most confirmed outcomes |
| Secondary limit | e.g. seven-day uninstall rate **≤ 10%** |
| Free-text question | "Divide the $180 using the completed Boston comparison… propose an opening-shot test with a timestamp." |

The agent must return a plan: allocations, unallocated budget, the metrics behind the decision,
creative recommendations, A/B comparisons, evidence references and a rationale.
**Spending that the evidence doesn't support stays unallocated.**

| Objective | Requests |
|---|---|
| Lowest cost per outcome | 418 |
| Highest net value | 52 |
| Most confirmed outcomes | 30 |

---

## Results

Measured on the 37 sample requests that come with worked plans:

| Check | Matched |
|---|---|
| Funded ad + placement pairs | **37 / 37** |
| Allocation amounts (USD) | **37 / 37** |
| Unallocated budget | **37 / 37** |

On the 500 scored requests the evaluator's evidence, reasoning and decision checks pass for **500 / 500** cases
(see `code/evaluation/evaluation.md` after a run).

---

## How the agent works

```mermaid
flowchart TD
    A[Load data<br/>requests, briefs, 8 SQLite tables, media] --> B
    subgraph PER_REQUEST[For each of the 500 requests]
        B[1. Understand the request<br/><b>LLM</b>] --> C[2. Gather evidence<br/><b>code tools</b>]
        C --> D[3. Compute metrics<br/><b>code</b>]
        D --> E[4. Filter and rank options<br/><b>code</b>]
        E --> F[5. Allocate within caps<br/><b>code</b>]
        F --> G[6. Analyse completed A/B tests<br/><b>code</b>]
        G --> H[7. Write creative ideas, test plans, rationale<br/><b>LLM</b>]
        H --> I[8. Save one row to output.csv]
    end
    I --> J[Evaluator<br/>code checks + LLM judge]
    J --> K[evaluation.md + usage_report.md]
```

### Step by step

| # | Step | What happens |
|---|---|---|
| 1 | **Understand** | The LLM reads the question and the campaign brief and returns structured constraints as JSON: minimum confirmed outcomes before funding an unproven option, a maximum cost per outcome, ads to exclude or restrict to, "fund at most one option", contribution values per outcome, test prices and deadlines, and whether a test or creative idea is requested. |
| 2 | **Gather evidence** | Tools follow the IDs: `case_id → case_scopes → scope_id → delivery_report → delivery_id → outcome / secondary reports, A/B tests, video segments`, and `ad_id → ads + media`. Only records reported on or before `as_of` are used. |
| 3 | **Compute metrics** | Per ad and placement: total spend, confirmed outcomes, cost per outcome, secondary rate (numerator / denominator), and whether each value is `confirmed`, `pending` or `unavailable` at the cutoff. |
| 4 | **Filter and rank** | Drop options that are ineligible, have no settled outcomes, fail or haven't settled the secondary limit, or break a constraint from step 1. Rank the rest by the client's objective. |
| 5 | **Allocate** | Fund the best option up to the smallest of: money left, the placement's cap, and the ad's current spend limit. Repeat. Whatever is left stays unallocated. |
| 6 | **A/B analysis** | For each completed comparison touching this case, compute both arms' primary and secondary results from their own delivery records. |
| 7 | **Write** | The LLM turns the evidence into creative recommendations (citing timestamps, image details or copy lines), proposed tests with a decision rule, and a short rationale. |
| 8 | **Save** | One row per request with the 8 required columns; a full trace per case goes to `code/evaluation/traces/`. |

---

## Where AI is used and where code is used

The split is deliberate: **AI for reading and judgment, code for anything with numbers.**
Arithmetic, caps and limits must be exact, so they are never left to the model.

| Task | Done by | Why |
|---|---|---|
| Reading free-text questions and briefs | LLM | 500 differently worded questions with request-specific rules |
| Interpreting messy text fields (limit reasons, test notes) | LLM + code | Wording like "Earlier provisional quote… superseded" |
| Joining IDs, filtering by date, summing spend and outcomes | Code | Must be exact and reproducible |
| Cost per outcome, secondary rates, limit checks | Code | Must be exact |
| Ranking and allocating the budget | Code | Deterministic, auditable, never over budget |
| Creative recommendations and proposed tests | LLM | Needs judgment over copy, video engagement and results |
| Rationale | LLM | Plain-English explanation for the client |
| Auditing the plan | Code + LLM judge | Hard checks plus a "does the reasoning match the evidence?" review |

---

## The allocation algorithm

A greedy, best-first fill within caps:

```text
candidates = every (ad, placement) pair that ran before as_of
remove pairs that are:
    - in an ineligible placement
    - without confirmed outcomes at the cutoff
    - failing (or not yet settled on) the secondary limit
    - breaking a request rule (minimum outcomes, max cost, excluded ads, …)
score the rest:
    cost_per_outcome        -> spend / outcomes            (lower is better)
    net_value               -> (value - incentive) / cost_per_outcome - 1   (higher is better, must be > 0)
    max_confirmed_outcomes  -> outcomes / spend            (higher is better)
for each pair, best first:
    amount = min(money left, placement cap left, ad spend limit in force at as_of)
    fund it, subtract from money left and placement cap
unallocated = money left
```

**Ad spend limits:** when several limits exist for the same ad and placement, the agent uses the latest one in
force at `as_of`, preferring signed/current clearances over provisional, earlier or future-window entries.

---

## Worked example (Starbucks)

> *"Divide the $180 using the completed Boston comparison and the Seattle reports visible at cutoff…"*
> Decision date 2026-06-05 · goal: lowest cost per first app order · seven-day uninstalls ≤ 10%

| Placement | Ad | Spend | Orders | Cost / order | Uninstalls | Decision |
|---|---|---|---|---|---|---|
| Boston (cap $70) | Video `ad_13` | $72 | 12 | **$6** | 3/25 = **12%** | ❌ fails the 10% limit |
| Boston | Text `ad_12` | $72 | 8 | $9 | 1/25 = 4% | ✅ funded, **$55** (ad limit) |
| Seattle (cap $110) | Video `ad_13` | $90 | 15 | **$6** | 1/30 = 3% | ✅ funded, **$110** (placement cap) |
| Seattle | Text `ad_12` | $90 | 9 | $10 | report settles 06-08 | ⏳ pending at cutoff |

**Plan:** Boston text $55 + Seattle video $110, **$15 unallocated**.
Video segment data shows the phone shot at **00:03–00:04** gets the most CTA clicks, so the agent proposes
testing a cut that opens with it. This matches the official worked plan exactly.

---

## A/B tests: analysed vs proposed

The agent never runs experiments; the data is historical and synthetic. A/B tests appear in two ways:

| Type | Source | What the agent does |
|---|---|---|
| **Analysed** | 98 completed comparisons in `ab_tests.sqlite` | Reports both arms' primary and secondary results, which arm met the limit, and what was held fixed. Credits a single element only when the test isolated it. |
| **Proposed** | Written by the agent | A plan for the client to run later: arms, what varies, what is held fixed, and the decision rule. If prices are given, it adds the estimated cost and whether it fits the budget left after rollout. It never changes today's allocation. |

---

## The evaluator

`code/evaluation/main.py` checks every case from evidence retrieval to the final decision:

| Area | Checks |
|---|---|
| **Sample accuracy** | Funded pairs, amounts and unallocated budget vs the 37 worked plans |
| **Evidence** | Funded pairs exist in the case's scopes and delivered before `as_of`; evidence refs are present |
| **Reasoning** | `meets_limit` flags recomputed from values; analysed comparisons reference real comparison IDs; optional LLM judge checks the rationale against the metrics |
| **Decision** | Allocations + unallocated = budget; nothing over budget; eligible placements only; placement caps and ad limits respected; every funded pair passes the secondary limit on settled data |

It writes one verdict per scored `case_id` (PASS / WARN / FAIL) to `code/evaluation/evaluation.md`
and the token and cost report to `code/evaluation/usage_report.md`.

---

## Dataset

The dataset is provided by HackerRank in the
[starter repository](https://github.com/interviewstreet/hackerrank-orchestrate-december26) and is not
included here. Copy its `dataset/` folder into the repository root before running.

| File | Rows | Contents |
|---|---|---|
| `marketing_requests.csv` | 500 | Scored requests |
| `sample_marketing_requests.csv` / `sample_output.csv` | 37 / 37 | Sample requests and worked plans |
| `campaign_briefs/` | 30 | Goal, audience, qualifying outcome, budget, deadline |
| `case_scopes.sqlite` | 1,239 | Markets, audiences, placements, eligibility, caps |
| `ad_limits.sqlite` | 792 | Ad-specific spend limits |
| `ads.sqlite` + `media/` | 221 ads, 88 files | Copy, CTA, images and videos (client + peer) |
| `delivery_report.sqlite` | 2,155 | Impressions, clicks, spend per delivery |
| `outcome_reports.sqlite` | 4,571 | Funnel and outcome counts with settlement dates |
| `secondary_reports.sqlite` | 2,193 | Secondary metric counts and review windows |
| `ab_tests.sqlite` | 210 | 98 completed comparisons and their arms |
| `video_segment_metrics.sqlite` | 594 | Playback and CTA clicks per video timestamp range |

---

## Output format

`output.csv` has one row per request:

| Column | Contents |
|---|---|
| `case_id` | Request ID |
| `allocations_json` | `[{"ad_variant_id","scope":{"scope_id"},"allocation_usd"}]` |
| `unallocated_budget_usd` | Budget left after rollout allocations |
| `decision_metrics_json` | Primary and secondary metric per option, with status, operator, limit and `meets_limit` |
| `creative_recommendations_json` | Keep / edit / new creative, element, change, reference (timestamp, image detail, copy line) |
| `comparisons_json` | Analysed tests (`status: analyzed`) and proposed tests (`status: proposed`, `decision_rule`, cost fields) |
| `evidence_refs_json` | Source IDs and what each supports |
| `rationale` | How the plan fits the goal, budget and secondary limit |

---

## Setup and run

**Requirements:** Python 3.10+ and `pandas`. The LLM client uses plain HTTPS, so no SDKs are needed.

```bash
pip install pandas
```

Set **one** API key. The provider is picked automatically.

```powershell
# PowerShell
$env:ANTHROPIC_API_KEY = "..."      # or OPENAI_API_KEY / GEMINI_API_KEY
$env:LLM_MODEL = "claude-haiku-5-5" # optional model override
```

```bash
# bash
export ANTHROPIC_API_KEY=...
```

Run from the repository root:

```bash
python code/main.py --sample        # 37 sample requests -> code/evaluation/sample_predictions.csv
python code/main.py                 # 500 scored requests -> output.csv
python code/evaluation/main.py      # -> code/evaluation/evaluation.md, usage_report.md
```

Useful flags: `--limit 20` for a quick partial run, `--workers 8` for parallel requests.

Without an API key the pipeline still runs end to end using a simple offline fallback for the language steps,
which is useful for testing the maths. Use an LLM for real runs.

---

## Project structure

```text
.
├── code/
│   ├── main.py               # agent: tools, metrics, allocation, plan writing, CLI
│   ├── llm.py                # Anthropic / OpenAI / Gemini client with caching and token tracking
│   ├── README.md             # short run guide
│   └── evaluation/
│       ├── main.py           # evaluator
│       ├── evaluation.md     # generated: one verdict per case
│       ├── usage_report.md   # generated: tokens and cost
│       └── traces/           # generated: per-case agent traces
├── dataset/                  # from the HackerRank starter repo (not committed)
└── output.csv                # generated submission file (not committed)
```

---

## Design decisions

- **Code owns the numbers.** Cost per outcome, rate checks, caps and the split are deterministic, so the plan is
  never over budget or over a cap, and every number traces back to a record ID.
- **Settled evidence only.** A result counts only if it was reported and settled by `as_of`. Anything later is
  reported as `pending` and never funded.
- **Safety limit beats price.** The cheapest option is rejected if it breaks the secondary limit.
- **Unspent is a valid answer.** If nothing safe and proven remains, money stays unallocated, and the rationale
  says what would change that.
- **Proven ads get the money; new ideas get a test plan.** Allocations go only to ad + placement pairs with
  results; creative ideas become proposed tests for later.
- **Cheap and fast.** One small model, two calls per request, response caching and parallel workers.

---

## Limitations and next steps

- Images and videos are currently described to the LLM through ad copy, media paths and video segment metrics;
  adding a vision model to inspect frames and images directly would strengthen creative recommendations.
- Ad-limit selection uses the latest limit in force with a preference for signed clearances; some edge-case
  wording may need the LLM to arbitrate.
- Peer benchmarks are excluded from funding and used only as context; a stricter comparability check (goal,
  audience, measurement window) would make peer-based ideas more reliable.
- Proposed test feasibility (sample size, delivery plus reporting time) could be computed rather than described.

---

*Performance figures in the dataset are synthetic and provided by HackerRank for the challenge.*
