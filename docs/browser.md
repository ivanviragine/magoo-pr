# Review in the browser

```bash
magoo ui
```

## Review requests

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
PR URL. GitHub labels stay unchanged. Select **Set up review** to fill the review
form or **Refresh** to update the list.

## Start and follow a review

Paste a PR link or enter its number, choose a recipe and select **Start review**.
The optional **Preview plan** shows planned sessions and estimates duration
and cost from comparable local reviews when data is available.
Use **New review** to run another PR in its own tab. Each running tab shows its
current phase and can be stopped independently. Select a reviewer on the
**Execution map** to see its model, lenses, elapsed time and retry details.
**Follow active stage** resumes tracking the work in progress.

## Read the report

The browser report opens the highest-priority blocking finding and keeps the
rest collapsible. Search by finding ID, title, or file, then inspect the reviewed
lines and the final challenge. Copy a finding, code suggestion, or draft comment
to use in your editor or coding agent.

In phase documents and reports, colored labels identify reviewers, evidence
types and changes since the previous review. Confidence labels show the exact
score alongside Low (0–69%), Medium (70–84%) or High (85–100%). Your recipe
still controls the reporting threshold. Code highlighting runs locally, including
in offline HTML reports. Use a language on a fenced code block, such as `python`,
`ts` or `diff`. Inline suggestions use the reviewed file extension. Copy and
source controls keep the original text.

Open the report to trace a finding from its authors and source turns through
the challenge notes, reported status and final verdict. To share findings,
choose **Edit comments**. Use **Ask Magoo** on a draft to check a claim or
rewrite the comment against the reviewed commit. You can undo the rewrite.
Include or skip drafts, then select **Preview review** and confirm the GitHub review. A run with no open
findings defaults to **Approve**. The approval includes Magoo's review summary,
with the verdict, bottom line, and review stages, or you can post a bare
approval.
If a review fails, stops, or is interrupted, choose **Resume review** to rerun
only the stages that didn't finish. If the final challenge rejected the report,
resuming corrects the report with that objection and challenges it again. When the PR gets new commits, Magoo pauses
posting for the older run. Choose **Follow-up review** to review the current head
and check whether each earlier finding was resolved or still applies.
After fixing findings from a review of local changes or a branch, choose
**Check my fixes**. It reviews the current code, including unstaged changes, and
checks each earlier finding. You can preview the plan before it starts.

## Find earlier runs

**Runs** shows the last 30 runs in this checkout. Search by PR or run ID,
switch to running reviews, blockers or resumable runs, and filter by
status, recipe, target, findings, GitHub posting status and start date.
Open **•••** for additional actions such as posting or resuming a review.

## Recipes

Open **Recipes** and choose **Compare recipes** to see how two recipes
divide coverage and set effort and reporting thresholds. To build your own,
choose **Use as template** on `deep`.
Select a reviewer in **Flow** to customize its model and checklists. Use
**Coverage** to move lenses between reviewers, then **Review changes** to
inspect the YAML diff and save a local draft. **Check recipe** validates the
current fields and lenses. **Check against a PR** checks the resolved plan in
the editor. Both checks work with unsaved edits.
[Configuration and recipes](configuration.md)

## Open a specific review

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

## Ask Magoo

Open **Ask Magoo** with **⌘K** or **Ctrl+K** in `magoo ui` on macOS or Linux,
or run `magoo ask` in your terminal. Choose Claude Code or Codex. Both run
interactively in your checkout with the tool's usual access, project instructions,
MCP servers and hooks. Leave the question blank to open an idle session.

The page shows the checkout, branch and dirty state, plus any selected run,
finding, reviewed SHA and artifact paths. Pick a different checkout or remove
context fields before starting. Switching tabs or hiding the panel keeps the
terminal open. Use **End session** or stop the local UI server to close it.

```bash
magoo ask --tool codex
magoo ask --run 7 --run 8 --tool claude "Which blockers remain?"
magoo ask --pr 123 --tool codex
magoo ask --staged --tool claude "Check the retry logic"
magoo ask --local --tool codex
```

The CLI honors the current directory or `-C`. With no target it includes
the latest run when available. Repeat `--run` to compare reviews. The PR,
local and staged options select starting context. Ask can read related files,
inspect live threads, edit code or start a full review when requested.
[More about access](trust-and-isolation.md)
