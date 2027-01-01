# Usage and costs

## Report usage across projects

```bash
magoo stats
magoo stats --project . --since 2026-12-01 --json
```

Magoo summarizes local review journals by project, tool, model, effort, and
role. It reports latency and provider-reported usage with per-metric
coverage. New provider attempts also contribute usage metadata to
`crossby stats --all-projects`.

## Costs and token counts in a report

**Provider** marks reported invocation costs. **Calculated · history** marks an
estimate from comparable reviews. To allocate subscription fees separately,
use `crossby stats --all-projects --insights --plans ~/plans.json`. Subscription
estimates stay outside review receipts and approval decisions.

Review reports show provider-reported input, output, cache, and total token counts
by tool. Each metric shows how many turns reported it, including failed attempts.
Missing counts are unavailable and reported zeros stay zero. Cache counts retain
the tool's accounting semantics. `report.json` includes these values under
`usage.tokens_by_tool`.

## What did a review cost?

Run `magoo report 7 --usage-summary --json` to separate the original review
from later discussions. The first successful finish in the local journal fixes
the review boundary. Earlier failed attempts and retries count. Each measurement
has its own coverage over returned and uncertain calls. Confirmed refusals
are separate. Phase costs overlap the review total. Claims and findings can
share reviewers. Compare them by identity within a run and its prior revision.

The browser report includes a breakdown of costs and outcomes. Use
`--usage-members` for the local attempt IDs and amounts. Keep that output
private. The default report retains its whole-run totals. Use `magoo stats`
for grouped usage across projects, including warnings for unreadable journals
and calls whose start date had to be approximated.

Use `magoo report 7 --insights` or expand **Review costs and outcomes** in
the browser. The JSON usage projection adds `insights_v1`. It counts new open
findings separately from previously open findings revisited in this run,
and compares file counts and input digests when the prior plan is available.
A different scope can explain fewer findings. A resolution is a recorded
outcome, not proof that review caused the fix. Unsuccessful calls and retries
with a recorded attempt number are overlapping subsets of review spend.
Later discussion stays separate. Missing prices remain unknown.
