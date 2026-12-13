# Campaign allocation agent

## Run

From the repository root, using Python 3.10 or newer:

```powershell
python code/main.py
python code/evaluation/main.py
```

The planner reads the scored CSV, each campaign brief, all applicable SQLite evidence and the supplied creative file for the selected ad. It writes the required root `output.csv`. It uses only the Python standard library; there are no model API calls or external services.

The run also writes `evaluation/agent_traces.jsonl`, one compact record per scored request with the selected plan, decision metrics, comparisons, creative notes, and evidence references.

## Decision workflow

For each request, the planner limits delivery and report evidence to eligible scopes for that case and dates no later than `as_of`. It joins reports to delivery IDs and ad IDs, uses the qualifying event and requested secondary metric, and ranks candidate ads by the request's primary objective. A candidate is fundable only with a complete primary result and a confirmed pass on the secondary limit. Allocations follow that ranking while sharing each scope's cap across ad variants and honoring ad-specific limits. Any unsupported remainder stays unallocated. Completed tests are grouped by comparison and arm and summarized with spend, outcomes and secondary counts. Creative notes cite copy, CTA, local asset identity, or timestamped video segment evidence; they do not claim visual details that the code cannot verify.

## Evaluation

`evaluation/main.py` checks output schema, JSON shape, request coverage, budget arithmetic, case and campaign eligibility, combined placement and ad caps, citations and report dates, and that each funded placement has a confirmed primary result and secondary-limit pass. It writes one verdict per request to `evaluation/evaluation.md` and compares allocations against all published worked plans. `PASS` represents automated invariants only. It cannot establish that the selected strategy is optimal or that the creative asset's visual content was interpreted correctly.

## Reproducibility and costs

The run is deterministic. It makes zero model calls, so the token count and estimated model cost are zero. Results depend on the supplied kickoff data and the planner version. The evaluator should be run after regenerating `output.csv`.
