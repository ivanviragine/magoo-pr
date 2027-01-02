# Magoo PR review interface

**Design proposal.** A developer opening a review should be able to answer three questions on the first screen. What needs fixing? Where is the evidence? What happened when another reviewer tried to disprove it?

Start with the report people already open through `magoo report last --open`. Make the finding the unit of navigation, inspection, and copying. A later local web app can add launch, progress, and delivery around the same report.

## What to borrow from Crossby

Crossby has a compact left panel, one main work area, and tool controls driven by adapter capabilities. Its tabs make it easy to return to an active session. Those choices suit Magoo too. Give the left panel the review context, give the main pane to code and findings, and carry the same tool → model → effort interaction into the future launcher. A Magoo run can use several tools through Crossby, so the rail names the recipe and the evidence identifies the actual tool and model for each seat. A full terminal would bury that relationship. [Crossby browser UI](https://github.com/ivanviragine/crossby/blob/f42589cbd3f7e94c730ffa2220892f13a477d64b/docs/ui.md) · [Crossby layout](https://github.com/ivanviragine/crossby/blob/f42589cbd3f7e94c730ffa2220892f13a477d64b/src/crossby/data/ui/index.html)

Magoo’s HTML already groups each finding in a native disclosure and can expand individual source turns. Keep that accessible foundation. Move findings ahead of the receipts table and let the reader inspect the relevant receipt from the finding that depends on it. [Current report renderer](../src/magoo/report/html.py)

## First screen

Illustrative desktop view of a completed PR review. The values below are sample data.

```text
Magoo PR  /  acme/widgets                    PR #218 ↗   Run 42 · 9b43e10
────────────────────────────────────────────────────────────────────────
Run 42                 1 finding to fix before merge
PR #218                1 open P1 · 2 open P2        Review complete
Recipe  standard
                       [Open 3]  [History]   [Search findings…] [Filter]
Findings        3
Review evidence        ▾ P1  F7  Retry can charge the order twice
Artifacts              src/billing.py:84–89
Draft comments         A timeout after capture schedules a second charge.
                       Reviewed hunk · new lines 84–89       [Copy location]
                       +  schedule_retry(order.id)
                       Suggested action
                       Persist the capture ID before scheduling a retry.
                       Final challenge · Confirmed
                       The retry path reuses the order, but generates a
                       fresh payment key.                    [Show evidence]
                       ─────────────────────────────────────────────────
                       ▸ P2  F9   Empty page hides the next result
                       ▸ P2  F12  Timeout loses the original error
```

Use a narrow rail and one reading column. Reserve monospace for paths, code, IDs, and refs. Follow the system light/dark preference, use Crossby’s restrained borders and visible focus rings, and label priorities with text as well as color. On a phone the rail becomes a section menu above the list. Long paths wrap and only code scrolls horizontally. Keep the mascot out of the reading column.

## Triage one finding

1. **Scan.** Default to reported open findings, sorted P0 through P3, then by numeric finding ID. Open the first blocking finding on entry. Otherwise start collapsed. Each summary shows priority, ID, title, path and line when known. Its disclosure and copy button are separate keyboard targets. Opening a second finding keeps the first open so the developer can compare them.
2. **Locate.** Expand into trigger, impact, and suggested action. Name the lens or lenses the finding came from just above the trigger, as the reviewer tagged them and resolved to lens ids, so a project lens is traceable. Show nothing for a finding no reviewer lens produced, such as a baseline-only promotion, and for a run saved before lenses were recorded. Put a few lines from the saved reviewed diff beside the claim, with the affected range marked. Resolve the path, side, and range against that diff. A deleted line belongs to the old side. When an anchor is ambiguous or outside the hunk, show the recorded location and any saved quote, labelled as a quote. The PR link and displayed commit identify what was reviewed even after the branch moves.
3. **Challenge.** Put the final verdict and its evidence directly under the proposed action. **Show evidence** opens the draft challenge summary, objections, participants, and linked turns when recorded. Separate the two challenge stages. The final verdict comes from the current run’s final-challenge receipt matched to the canonical finding ID. Draft candidate IDs can change at classification or across runs. Use explicit provenance for those links and offer the run-level challenge artifact when a precise link is unavailable. A carried-forward finding with no current verdict gets that label. Confidence belongs in the detail view.
4. **Find the next item.** Search ID, title, and path. Filter by priority or file, show the visible and total counts, and offer **Clear filters** on an empty result. Use a run-scoped fragment such as `#finding-F7` to reveal and focus that finding even if it was hidden. Browser Back restores the previous position. Keyboard users can Tab to the next summary and press Enter or Space to toggle it.
5. **Revisit a fix.** History shows the earlier run, status changes, author notes, and verified resolution evidence when available. A developer’s dismissal includes their reason. Keep refuted candidates, held-back findings, and release checks inspectable in Review evidence, outside the open-finding count. They answer different questions about what Magoo considered and what still needs manual verification.

## Copy at the point of use

Make **Copy finding** visible on every row, including a collapsed row. Put narrower actions beside the content they copy. Give each button an accessible name that includes the finding ID.

| Control | Exact clipboard contents and intended use |
| --- | --- |
| Copy finding | A self-contained Markdown block with ID, priority, title, reviewed commit when available, location, trigger/evidence, impact, action, and recorded final verdict with its rationale. Paste into an issue or give to a coding agent. |
| Copy location | The recorded repo-relative path and line range, e.g. `src/billing.py:84-89`. Useful in an editor or chat. |
| Copy suggestion | The exact stored suggestion, preserving indentation and newlines. Show only when a suggestion exists. |
| Copy draft | The saved human-facing draft body, including any code fences. Preview that exact text beside the button. |
| Copy walk command | A command for the displayed run, e.g. `magoo post 42 --walk --finding F7`, labelled “Run in acme/widgets”. Offer it for an eligible PR draft. The terminal walk handles confirmation. |

Copy acts on the chosen item even with filters active. Leave transcripts, absolute checkout paths, and other findings out of the default Markdown block. Use plain text on the clipboard. Show **Copied** on success and announce it in a polite live region without moving focus. If clipboard access fails on a local file, reveal a selected, read-only text field with the same payload and a native copy hint. No action fires on paste or page load.

## Review evidence and draft comments

**Review evidence** opens with a short fact table: the run’s gate result, the first answer’s seal, and existing CI evidence, plus model usage in the workspace. Gate reasons and warnings follow as callouts, so a reason is never hidden in a collapsed block. The review pipeline lists baseline, reviewers, draft challenge, reconciliation/classification, and final challenge in execution order, one row each with its status, tool, model, and duration in view. A row expands to its result, its source artifact, and for a reviewer which assigned lenses were covered and which were missed. A stage that failed or has not finished starts open. Preserve a skipped or unavailable stage in older runs as its own row. Show the first answer’s seal warning independently of a passed gate. Allow inspecting policy exclusions and disagreements even when the open list is empty. The Artifacts tab lists the saved Markdown by phase, role and filename. Each row opens the rendered document and offers a copy of its Markdown source. [Stage receipts](../src/magoo/engine/receipts.py) · [Run artifacts](artifacts-and-exit-codes.md)

**Draft comments** previews the saved PR drafts. Distinguish an inline candidate from an observation destined for the review body. The offline report can offer copying and the terminal walk. GitHub may have moved or already received an equivalent comment since the snapshot. Describe delivery as known only when a recorded result exists, with the time it was observed. Hide this section for local, branch, and stash reviews. [Comment delivery](comment-delivery.md)

## Entry, progress, and exceptional states

| Situation | What the developer sees or can do |
| --- | --- |
| Completed review | Open directly to Findings. In the workspace, Findings, Review evidence, Artifacts, and Draft comments are tabs that show one section at a time, with the tab bar pinned while a long section scrolls. A run without a section has no tab for it. Findings shows the open counts and review completion separately. Usage details follow the findings. An incomplete run has no Findings tab, so it keeps its summary. The saved report page keeps the sections on one page with a section menu. Show open counts from the canonical outcome. A passed gate with zero reportable open findings reads “No open findings reported”. Link any exclusions and release checks. |
| Empty target | “No changes to review.” Show the target and comparison. A review of zero changed lines gets no passed-challenge badge. |
| Filters match nothing | “No findings match these filters” and **Clear filters**. Preserve the run’s actual totals. |
| Final challenge completed with an unconfirmed P0/P1 | Show “Review finished · posting blocked” for a PR. Make **Inspect run** the primary action and show the blocking findings and their evidence at the top. |
| Final challenge rejected the report without naming a blocking finding | Show “Final challenge rejected this report”, say that this is not a decision about the code, and make **Resume review** the primary action. Resume corrects the report with that objection and challenges it again. |
| Final challenge evidence failed verification | Show “Final challenge evidence could not be verified” and put the failed checks at the top of **Inspect run**. |
| Other gate failures, stopped execution, or missing evidence | Show the run status, failed or unknown stage, and recorded reason. Suppress merge guidance and posting. Older reports identify which evidence is unavailable. |
| PR advanced or delivery uncertain | Preserve the reviewed evidence and commit. In the connected view, explain the stale base/head and offer a fresh review. For an unconfirmed submission link to the PR so the developer can check before retrying. |

**Launch from a local browser.** `magoo ui` opens the current repository and its recent runs. **Review a PR** takes a full PR URL or same-repo number and a recipe. Customize global tool, model, and effort through Crossby’s capability data. **Preview plan** performs the same preflight as `magoo check pr`. **Start review** runs the pinned plan and saves drafts locally.

**Build a recipe.** **Recipes** lists starters, personal recipes, committed recipes and local drafts. The stage map and coverage matrix edit the same reviewer assignments. The YAML view uses Magoo’s recipe schema. Review the diff before saving a project draft, then optionally preview the saved version against a PR in a separate review tab.

**New review** opens another tab with its own settings, preview, and running review, or returns to the one that is still empty. Switch tabs to follow progress or stop a specific review. Reloading reconnects to the same tabs while the local workspace is running. Closing a finished tab keeps the report in **Runs**. **Resume review** continues a failed, partial, stopped, or interrupted run from its completed stages, in the tab already showing it or in a new tab. **Follow-up review** previews a review of the PR's current head that checks a completed run's findings. A completed review of local changes or a branch offers **Check my fixes**, which does the same for the current code. Posting and the report flag a PR that moved since its review. Read findings, receipts, and evidence in the workspace, then choose **Edit comments** to keep, edit, skip, or copy drafts. The confirmation preview identifies the destination PR and reviewed commit and shows the inline comments and body notes. An approval includes Magoo's review summary unless the developer clears that option. Delivery reuses Magoo’s base/head checks, deduplication, and one confirmed GitHub comment review. [Existing walk and delivery logic](../src/magoo/report/walk.py)

## Reading a saved review

In the workspace, use **J** and **K** to move between visible findings.
Resolving a finding keeps the active filters and advances to the next match.
**Hide sidebar** makes room for wide diffs on desktop. **Copy fix instructions**
prepares a prompt with the evidence for an open finding. **VS Code** and
**Cursor** open the corresponding line in the local checkout when the reviewed
hunk identifies a file that still exists. The local content can differ from
the reviewed commit.

A follow-up report offers **Compare runs** using the IDs carried forward from
its prior review. Unchanged means priority, title and location match. Recurring
means the finding has been open in at least three distinct runs. Manual
resolutions remain separate from verified fixes.

Under **Artifacts**, search across saved Markdown, press Enter to open the first
match, jump to a heading and switch between **Source** and **Rendered**.
Previous and next phase buttons follow the filtered list. In the workspace,
select text and choose **Ask about selection** to prepare a question. Refreshing
the same browser tab restores the report, open documents and reading position
while the workspace is running.

## Delivery order and acceptance

**1. Ship the portable report.** Extend the existing renderer with a small view model built from the saved report, receipts, pinned diff, and optional draft artifacts. Keep one self-contained HTML file that opens offline. Escape review text and code, allow only validated navigation targets, and keep the initial reading path functional with JavaScript disabled. Native disclosures and selectable text still work. Load long turn bodies only on expansion. Keep filtering, expansion, and copying local to the page.

Accept this slice when a developer can open a saved run, find its highest-priority issue, read the exact final-challenge evidence, and paste one usable finding without opening a transcript. Exercise a deleted line, an unanchored finding, two findings in one file, a carried-forward ID, a legacy report, a long transcript, an empty filtered list, and denied clipboard access. Verify keyboard-only use, a 360 px viewport, light/dark contrast, and that copying a code suggestion round-trips whitespace. Compare counts and dispositions with the CLI for the same run.

**2. Add the connected workspace.** The launcher, live progress, cross-run navigation, failed-run inspection, annotations, and GitHub delivery need a local process. Share the report components and call the existing Python plan, runner, store, and delivery functions. Use Crossby’s loopback, token, origin, and repository-root restrictions as the server reference. An exported HTML report stays a snapshot. Some failed or empty runs never produce a report, so their status belongs in the run list even when there is nothing to open.

Accept this slice when refreshing during a review reattaches to the same run, a failed final challenge exposes its reason, and advancing either PR ref prevents submission from an already open draft preview. A preview followed by cancel sends nothing. Confirming the same batch twice must preserve Magoo’s duplicate checks.
