# Artifacts, receipts, and exit codes

Every run is stored sequentially per repository under
`$MAGOO_HOME/projects/<repo>-<hash>/runs/<N>/` (defaulting to
`~/.magoo/projects/...`). Runs can be listed with `magoo runs`, inspected with
`magoo report <N|last>`, resumed with `magoo resume <N>`, and referenced as
follow-up baselines via `--prior <N|last>`. If the worker exits before recording a
final state, run listings display `interrupted` and the resume command. Resume
reuses completed stages recorded in the journal. In `magoo ui`, failed, partial,
stopped, and interrupted runs offer **Resume review** in **Runs**, in the review
tab, and in the report. Runs saved before owned review workspaces can't resume;
start a new review instead.

## Run directory layout

| File | Purpose |
| --- | --- |
| `plan.json` | Deterministic execution plan, seat assignments, routes, and `plan_id` |
| `state.json` | Run status, timestamps, exit code, and failure reason |
| `target-meta.json` / `target.diff` | Target identity and material used to recreate the reviewed checkout |
| `inputs.json` / `context.md` | Captured plan inputs and prepared review context |
| `events.jsonl` | Append-only event stream (stage start/finish, tool steps, retries) enabling `magoo resume` |
| `receipts.json` | Machine-verifiable stage receipts: context hash, baseline seal, lens coverage, reconciliation, and final challenge decisions |
| `rejected-outputs/` | Raw output of each attempt Magoo rejected (unparseable JSON, schema errors, or failed receipt checks), with the errors, for diagnosing failed stages |
| `baseline-review.md` | Blind first-impressions pass, present when the baseline completes |
| `checkpoint.json` | Latest verified work for an incomplete run, replaced as each stage completes and removed on success |
| `findings-draft.md` | All candidate findings from every reviewer seat |
| `findings-final.md` | Candidates that passed the draft challenge, with its verdicts and refutation notes |
| `reconciliation.md` | Baseline vs. method witness-by-witness reconciliation |
| `classification.md` | Human-readable defects, release checks, and dropped items |
| `final-challenge.md` | Phase 9 evidence and verdicts for the proposed final report |
| `classification.json` | Versioned classification (`schema_version: 3`). The `status` and `findings` reflect reporting policy. `raw_findings` holds the pre-policy list that version 2 stored under `findings`. |
| `comments-draft.md` | Ready-to-post PR comment drafts (generated for PR targets) |
| `report.md` | Full self-contained Markdown report |
| `report.html` | Self-contained dark/light interactive HTML report (no server required) |
| `report.json` | Machine-readable run summary including usage and filtered and held-back findings |
| `posts.jsonl` | Audit trail of GitHub PR review submissions made by `magoo post` |

Open the browser report with `magoo report last --open`. The report is a
snapshot of the reviewed changes. It provides searchable, collapsible
findings, exact diff excerpts where the line can be located, the recorded
final-challenge verdict, and copy buttons for findings, suggestions and drafts.
The Review evidence section contains phase receipts, exclusions and release
checks. **Artifacts** lists each saved phase by number, role and filename.
Expand a row to read the formatted Markdown or choose **Copy Markdown** to
copy its source. A recheck can update the final challenge, classification and draft comments.

If the saved run failed or stopped before completion, `--open` can
open `report-incomplete.html` alongside the saved artifacts for diagnosis.
When a stage fails, `magoo report last --json` returns exit code 4 and
`trustworthy: false` with the failed phase, reasons and any verified findings.
The `unclassified` list holds confirmed evidence awaiting a priority. Only a
completed review with passing receipts can be posted or used for a follow-up.

## Validation and deterministic filtering

Every structured stage output is validated against strict Pydantic schemas (with
native `response_schema` where supported by CROSSBY, or JSON-from-text with
automatic repair retry). New plans require the full sequence.

1. Every review that starts the pipeline runs the baseline, lens review, draft challenge, reconciliation,
   classification, and final challenge, even when a candidate list is empty.
2. The final challenge tries to refute the proposed report, including baseline
   promotions. It gives one evidence-backed verdict per finding and checks the
   whole report against both witnesses. Missing receipts, an incomplete final
   challenge, or an unresolved P0/P1 fail the gate (exit code `4`). When it rejects the
   report itself, `magoo resume` corrects the report with that objection and
   challenges it again.
3. After Phase 9, Magoo applies `min_priority`, `confidence`, and `max_findings` to confirmed
   findings. P0 findings are exempt from `max_findings`. Refuted or unconfirmed
   candidates remain in the audit history with their disposition.
4. Terminal output, `report.md`, `report.html`, `--json`, and `magoo post`
   use the same gated findings. Inspect `final-challenge.md` and `receipts.json`
   for Phase 9 verdicts and gate failure reasons.

## Follow-up runs and annotations

- `--prior <N|last>` passes findings from an earlier run to the classifier.
  Magoo checks the classifier's proposed resolution evidence against the saved
  file snapshots before marking an earlier finding resolved. An earlier finding
  stays open if either snapshot is unavailable or predates snapshot verification.
- `magoo note <finding-id> --text <text> [--run <N|last>]` attaches a durable
  annotation.
- `magoo dismiss <finding-id> [--note <reason>] [--run <N|last>]` marks an open
  finding dismissed in subsequent reports while keeping full audit history.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Empty target, or completed review with no open P0/P1 findings |
| `1` | One or more open P1 findings and no P0 |
| `2` | One or more open P0 findings, or a refused plan or plan ID |
| `3` | Configuration, target, or execution harness error |
| `4` | Method gate failed, including missing or invalid stage output after retry |
| `5` | Unattended GitHub delivery failed or could not be confirmed |

An open P0 or P1 counts toward the verdict even if a reporting filter held
it back. `held_blockers` counts these entries. They remain in `held_back` only.
Upgrade WADE before Magoo if you use them together. WADE 2.5.0 only checks
visible findings and can miss a held blocker.

A completed, trustworthy review with open findings records its `--post auto`
or `--post walk` attempt in `state.json` under `delivery`. Read the original
review exit code from `state.json` and the findings from `magoo report`.
If GitHub accepted the post and the local audit write failed, the delivery
remains `posted` and includes an `audit_error`. Check the pull request
before retrying an `unconfirmed` submission. Magoo reports an error if it
cannot save the delivery state.

With `--json`, review results and run errors are printed as one JSON document.
Use `outcome`, `trustworthy`, and `gate_passed` alongside the exit code to
distinguish reported findings, plan refusals, and failed gates. CLI argument
errors can occur before JSON output is set up. Standalone commands such as
`magoo check` and `magoo post` have their own exit conventions.

## Author decisions

Run `magoo resolve F1 --run last` or choose **Mark resolved** in the report.
An optional `--note` records your reason. The author journal keeps this decision
through follow-ups, separately from a reviewer proving the fix in code.

In the workspace, use **Undo** after a manual resolution or open **History**
in the original run and choose **Reopen**. Magoo records both decisions and
discards any pending posting approval for that run. Fixes verified during a
follow-up retain their evidence and cannot be reopened this way.
