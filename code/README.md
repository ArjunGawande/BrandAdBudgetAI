# Campaign budget agent

## Setup
Python 3.10+ and pandas (`pip install pandas`). No other packages: the LLM client uses plain HTTPS.

Set ONE API key (PowerShell example):
```
$env:ANTHROPIC_API_KEY="..."      # or OPENAI_API_KEY / GEMINI_API_KEY
$env:LLM_MODEL="claude-haiku-5-5" # optional override
```

## Run (from the repository root)
```
python code/main.py --sample        # 37 sample requests -> code/evaluation/sample_predictions.csv
python code/main.py                 # 500 scored requests -> output.csv
python code/evaluation/main.py      # writes code/evaluation/evaluation.md and usage_report.md
```

## How it works
| Step | Done by | What |
|---|---|---|
| Understand request | LLM | Question + brief -> JSON constraints (minimum outcomes, excluded ads, single choice, values, test prices) |
| Retrieve evidence | Code tools | Scopes, deliveries, outcome and secondary reports, ad limits, A/B tests, video segments, filtered to `as_of` |
| Metrics | Code | Cost per outcome, secondary rate, settlement status per ad and scope |
| Allocate | Code | Drop ineligible, unsettled, limit-failing options; rank by objective; fill greedily within scope and ad caps; leave the rest unallocated |
| A/B analysis | Code | Both arms' primary and secondary results for completed comparisons |
| Write plan | LLM | Creative recommendations (timestamps from video segments, copy lines), proposed tests with decision rules, rationale |
| Evaluate | Code + LLM judge | Sample match vs worked plans; per-case evidence, reasoning and decision checks |

Traces per case are written to `code/evaluation/traces/`. LLM responses are cached in `code/.cache/` (exclude it from the zip).
Without an API key the agent still runs with a simple offline fallback, but the real submission should use an LLM.
