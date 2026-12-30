# Magoo PR

**Review local changes and pull requests with headless Claude Code, Codex, Cursor, Grok Build, and Antigravity CLI.**

Magoo runs your installed coding-agent CLIs through Crossby. In a single review,
you can use Codex for correctness, Claude Code for security, and a separate
session to challenge the findings. Pick a built-in recipe or assign a review
lens, tool, model, and supported reasoning effort to each reviewer.

<p align="center">
  <img src="https://raw.githubusercontent.com/ivanviragine/magoo-pr/main/docs/images/magoo-pr.jpeg"
     width="400" alt="Magoo PR mascot inspecting code with a magnifying glass">
</p>

## Quick start

You’ll need Python 3.11+, Git, and at least one supported AI CLI signed in to
its provider. Use `gh auth login` for GitHub PRs and posting comments.
Run these commands from your Git checkout.

```bash
uv tool install magoo-pr
magoo tools
magoo local --staged
```

Use `magoo tools` to see available CLIs, models, and effort levels. Run
`magoo setup --review-defaults` to customize the built-in recipes, including
the tool, model, and effort for each stage.

## Choose reviewers for your changes

With Codex and Claude Code installed, you can review the same staged diff
through two lenses at different effort levels.

```bash
magoo local --staged \
  --seat correctness:codex::medium \
  --seat security:claude::high
```

Empty model slots use the recipe defaults. For a standard review, the
Claude Code seat uses Sonnet 5.6. To request Opus 5.6, pass
`--seat security:claude:claude-opus-5.6:high`. Use
`--seat LENSES:TOOL:MODEL:EFFORT` to select a model for a reviewer. You can
also set `--tool`, `--model`, and `--effort` across a run or save your choices
in a recipe.
[Configuration and recipes](https://github.com/ivanviragine/magoo-pr/blob/main/docs/configuration.md)

## Review a pull request

To review a PR from the terminal, pass its URL.

```bash
magoo pr https://github.com/OWNER/REPO/pull/123 --post draft
```

`magoo pr` runs the review and prints a findings summary. `--post draft` keeps
the report and draft comments local. Open the full report after the run.

```bash
magoo report last --open
```

The browser report opens the highest-priority blocking finding and keeps the
rest collapsible. Search by finding ID, title, or file, then inspect the reviewed
lines and the final challenge. Copy a finding, code suggestion, or draft comment
to use in your editor or coding agent.

When you’re ready to share findings, run `magoo post last --walk` to keep, edit,
or skip each draft comment and approve the final GitHub review.
[GitHub comment delivery](https://github.com/ivanviragine/magoo-pr/blob/main/docs/comment-delivery.md)

Use `magoo pr 123 --post draft` if the PR is in the current repository. Pass
`-C path/to/repo` to point Magoo at a checkout from another directory.

For a guided setup, run `magoo start`, select **Pull request**, and paste the
link. After choosing a recipe, use **Change global tool / model / effort**
to customize the run before you confirm it.

## Preview a review

`magoo check` shows the recipe, lenses, tools, models, effort levels, and
providers Magoo will use for a local change or PR. It also shows what
repository access each reviewer gets and flags configuration problems before
any AI review sessions start.

```bash
magoo check pr https://github.com/OWNER/REPO/pull/123 --post draft
```

Use the `magoo pr ... --plan ...` command it prints to require the review
inputs and settings to match the preview.

To opt into quota-aware selection for a recipe with one reviewer, give
`magoo check` one or more explicit candidates:

```bash
magoo check branch feature -r quick \
  --capacity-candidate grok:composer-2.5 \
  --capacity-candidate antigravity-cli:gemini-4-neon
```

Magoo applies the recipe's provider policy and native preflight, then shows
the limiting quota window and any run consumption estimate. It prefers
candidates with an estimated fit, then considers fresh known headroom. Use
the printed `--plan` command to approve the binding. If eligibility changes
before launch, preview and approve a new plan.

Use a provider allowlist when the code may go only to particular companies.
Review reports and drafts are stored locally and can include code excerpts.
[Trust and isolation](https://github.com/ivanviragine/magoo-pr/blob/main/docs/trust-and-isolation.md)

## Report usage across projects

```bash
magoo stats
magoo stats --project . --since 2026-12-01 --json
```

Magoo summarizes local review journals by project, tool, model, effort, and
role. It reports latency and provider-reported usage with per-metric
coverage. New provider attempts also contribute usage metadata to
`crossby stats --all-projects`.

## Review in the browser

```bash
magoo ui
```

**Review requests** lists open PRs across repositories for your signed-in
GitHub CLI account. Switch between **All**, **For me** and **My teams**.
A PR requested both ways appears once with both badges. **Follow-ups**
shows requests where you already commented or submitted a review. The
**Possible follow-up** indicator links to your latest activity among the
last 100 conversation comments and 100 reviews, including inline reviews.
It does not imply that the author has pushed changes since your review. Search by title,
number or author, filter by repository, team, state, label or update date,
and sort within repositories or across the whole list. **+ Tag** saves
personal tags locally under `MAGOO_HOME/review-tags` for your account and
PR URL. GitHub labels stay unchanged. Select **Use PR** to fill the review
form or **Refresh** to update the list.

**Runs** shows the last 30 runs in this checkout. Search by PR or run ID,
switch to running reviews, blockers or resumable runs, and filter by
status, recipe, target, findings, GitHub posting status and start date.
Open **•••** for additional actions such as posting or resuming a review.

Paste a PR link or enter its number, choose a recipe, preview the plan, and
start the review. The preview shows planned sessions and estimates duration
and cost from comparable local reviews when data is available.
Use **New review** to run another PR in its own tab. Each running tab shows its
current phase and can be stopped independently. Select a reviewer on the
**Execution map** to see its model, lenses, elapsed time and retry details.
**Follow active stage** resumes tracking the work in progress.

Open the report to trace a finding from its authors and source turns through
the challenge notes, reported status and final verdict. To share findings,
choose **Post to GitHub**. Keep, edit, or
copy drafts, then preview and confirm one GitHub review. A run with no open
findings defaults to **Approve**. The approval includes Magoo's review summary,
with the verdict, bottom line, and review stages, or you can post a bare
approval.
If a review fails, stops, or is interrupted, choose **Resume review** to rerun
only the stages that didn't finish. When the PR gets new commits, Magoo pauses
posting for the older run. Choose **Follow-up review** to review the current head
and check whether each earlier finding was resolved or still applies.

Open **Recipes** and choose **Compare recipes** to see how two recipes
divide coverage and set effort and reporting thresholds. To build your own,
choose **Use as template** on `deep`.
Select a reviewer in **Flow** to customize its model and checklists. Use
**Coverage** to move lenses between reviewers, then **Review changes** to
inspect the YAML diff and save a local draft. **Check recipe** validates the
current fields and lenses. **Check against a PR** checks the resolved plan in
the editor. Both checks work with unsaved edits.

## Ask Magoo

Open **Ask Magoo** in `magoo ui` with **⌘K** or **Ctrl+K**. Choose an installed
AI tool and optionally a model and reasoning effort. The chat header and each
reply show the tool’s icon. Opening the drawer
starts no model. Close with **Esc** and reopen to continue. **Stop** cancels a
reply. **New chat** clears this conversation and lets you change scope.
Replies render Markdown, including code, tables and links. On desktop,
select **Expand chat** to fill the window. Drag the left edge or focus it
and use the arrow keys, Home or End to adjust the width.

- **Discuss runs** opens with the current review or a recent run. Attach up to
  three runs from this checkout. Ask which blockers remain, why a finding
  survived the challenge, or what changed between revisions. Each turn reads
  current run status and reviewer details. Only completed reviews with passing
  receipts supply findings. Chat cannot revise findings or post to GitHub.
- **Skill review** sends a PR, staged or local diff to one agent using
  `magoo-light`. Open it directly from **Review requests**, or enter a target
  in the drawer. The skill checks nine lenses, challenges possible regressions
  and prioritizes supported findings. Each answer uses one call. A changed diff
  requires a new chat. Use a managed review for independent challenges,
  repository inspection, a saved report or posting.

For PR runs, try “Do any comments already cover F1? Link the threads.”
With **Include live GitHub discussion** enabled (the default), Magoo uses
`gh` to read conversation comments, reviews and inline threads on each
turn, including resolved and outdated threads. Skill reviews of PRs
include discussion starting with the first follow-up. Each reply shows
the counts supplied to the tool and flags partial or unavailable results.
Turn this off before starting a chat or pass `--no-github` to skip reading
discussion. A PR skill review still needs GitHub to resolve the diff.

The CLI uses the same assistant. With no target it opens the last run.
Pass a question for one answer or add `-i` to continue. Use `/exit` to finish.
If several tools are installed, choose one at the terminal or pass `--tool`.

```bash
magoo ask --tool codex
magoo ask --run 7 --run 8 --tool claude "Which blockers remain?"
magoo ask --pr 123 --tool codex -i
magoo ask --staged --tool claude "Check the retry logic"
magoo ask --local --tool codex
```

The selected tool receives your question, up to six recent exchanges and
the selected evidence. Local changes include untracked files. Use `--staged`
to restrict the diff. Lightweight reviews accept text diffs up to 80 KB.
Magoo keeps the conversation in memory until reload or exit. Provider and
tool retention policies still apply. [Access and limits](docs/trust-and-isolation.md)

## Optional coding-agent skills

Install the bundled skills to start a Magoo review or configure a recipe
from an existing coding-agent session.

```bash
magoo setup --skills-only
```

Open or reload the project in your coding agent and ask it to review your
staged changes with the Magoo skill and show the reviewer plan before running.
The skill runs the same Magoo commands and reports the findings in your
session. Ask it to recheck your fixes or preview comments before posting to
GitHub.

Use `$magoo` in Codex, `/magoo` in Claude Code or Antigravity CLI, or name the
skill in your prompt. Use `magoo-light` with a supplied diff for a single-agent
assessment in your existing session. `magoo-recipe` helps you customize reviewer roles, models,
and provider limits. To install for one host, add `--tool codex` (or
`claude`, `antigravity`, `cursor`, `grok`, or `copilot`). Add `--global` to install
into your account’s skill directories or `--force` to replace installed skill
files after an upgrade.

## How Magoo reviews

Select `grok` for Grok Build and `cursor` for legacy Cursor. `magoo tools`
lists each tool with its own models and effort options. Crossby also supports
GitHub Copilot CLI and OpenCode as Magoo review backends.
[Crossby](https://github.com/ivanviragine/crossby)

Every managed review starts with a blind, diff-only baseline and a lens-focused pass.
A fresh challenger tries to refute draft findings, then a second challenge
checks the proposed final report. Magoo reports findings only after receipts
verify that the required stages completed and every candidate was accounted for.
Findings include the location, trigger, impact, and suggested action.
[Trust, isolation, and known limits](https://github.com/ivanviragine/magoo-pr/blob/main/docs/trust-and-isolation.md)

## More ways to use Magoo

**Provider** marks reported invocation costs. **Calculated · history** marks an
estimate from comparable reviews. To allocate subscription fees separately,
use `crossby stats --all-projects --insights --plans ~/plans.json`. Subscription
estimates stay outside review receipts and approval decisions.

Review reports show provider-reported input, output, cache, and total token counts
by tool. Each metric shows how many turns reported it, including failed attempts.
Missing counts are unavailable and reported zeros stay zero. Cache counts retain
the tool's accounting semantics. `report.json` includes these values under
`usage.tokens_by_tool`.

- **Tune a review.** Use `-r quick` for medium-effort turns and concise findings,
  or set `--tool`, `--model`, and `--effort` on the command line.
  [Configuration and recipes](https://github.com/ivanviragine/magoo-pr/blob/main/docs/configuration.md)
- **Review changes before opening a PR.** Run `magoo local` for uncommitted
  changes, `magoo branch <ref>` for a branch, or `magoo stash 'stash@{0}'` for a stash.
- **Follow up on a revision.** Pass `--prior last` to carry findings forward
  and check which fixes are supported by the new code.
  [Artifacts and exit codes](https://github.com/ivanviragine/magoo-pr/blob/main/docs/artifacts-and-exit-codes.md)

## Contributing

Run the tests, Ruff, mypy, and package checks before opening a PR.
[Contribution guide](https://github.com/ivanviragine/magoo-pr/blob/main/CONTRIBUTING.md)

Release preparation keeps one reviewed release PR. Merging it approves automatic
verified PyPI publication and GitHub release notes. See the
[release guide](https://github.com/ivanviragine/magoo-pr/blob/main/docs/releases.md).

Magoo is MIT licensed.

### What did a review cost?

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

### Open a specific review

Use `magoo ui --pr https://github.com/OWNER/REPO/pull/123` to fill the form without
starting a review. Use `magoo ui --run 7` to read a report in its checkout.
The managed form also previews local changes (including untracked files),
staged changes, a branch against a base, or a stash. These reviews stay local.

Run `magoo runs --worktrees` to find completed reports recorded by this version
in linked worktrees. Use the printed `magoo report N --store KEY` to read one
after checkout removal. A draft indicates open comments without a recorded
delivery. Resume, prior reviews and posting still use the original checkout.
Older runs without a recorded association stay local to their checkout.

`magoo runs --json` keeps its full checkout-local history, including
unfinished runs. The separate `magoo runs --worktrees --json` index returns
only `store`, `run` and `status` under `runs`. Use the store and run together.
A `draft` is an unposted PR review with open findings. `done` includes
non-posting reviews. Neither status authorizes publication.

`magoo tools` lists installed tools first. Use `--all` for every model or
`--json` for the complete catalog. For plans and group decisions, see
[Comitia](https://github.com/ivanviragine/comitia).
