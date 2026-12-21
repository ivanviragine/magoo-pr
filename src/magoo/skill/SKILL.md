---
name: magoo
license: MIT
description: >
  Run a repeatable, multi-tool code review with independent challenges to proposed findings using Magoo on local changes,
  a branch, a pull request, or a stash. Magoo itself orchestrates blind baseline,
  parallel lens reviewers, claim challenge, reconciliation, P0–P3 classification,
  and a final challenge of the report. It checks phase receipts before returning findings. Use when
  the user asks to set up Magoo, review changes, run a deep/multi-model review, re-check
  fixes against an earlier review, or post verified PR review comments.
---

# Magoo Code Review Skill

`magoo` runs a structured, read-only code review in a disposable Git worktree and
verifies completed turns, the baseline seal, lens coverage, and candidate
accounting through Phase 9. The final challenge checks the proposed report,
including baseline promotions, and can suppress findings or block the report.
Reviewers raise claims. The claim challenger tests each one against the code.
The reconciler compares surviving claims with the sealed baseline and proposes
findings. The final challenger checks those findings in a fresh session.
Use “draft” for unpublished comments or local recipe edits.
The live working tree, index, branch, and stash stay in place.
If the host cannot find `magoo`, tell the user to install it with
`uv tool install magoo-pr`, put the executable on the host's PATH, and reload
the session.

## Set up review defaults

`magoo setup` installs both skills and opens the built-in recipe configurator in a
terminal. The editor can assign one backend to all seats in a recipe or edit
individual stages and reviewers. For agent-assisted setup, run
`magoo setup --preview` to see installed tools, available model IDs, proposed
seats, and provider routes. Check the selected
recipe's source with `magoo explain`. When it says `built-in recipe`, start by
helping the user choose personal defaults for future reviews.

Ask what matters for the recommendation, such as which providers may receive code
or whether to favor speed or independent model families. Present the proposed
choices and use `magoo-recipe` to edit and validate them if needed. Save accepted
choices with `magoo setup --defaults-file <file>` using the preview's `defaults`
object. Treat setup and approval of a specific review plan as separate decisions.

## Recipes (Profiles)

Run `magoo recipe list` to see available recipes. Use the displayed YAML path
with `-r` to select a local project draft.

- `quick` — Full review sequence with medium effort and concise reporting.
- `standard` *(default)* — Full review-skill method: blind baseline ‖ 9-lens reviewer →
  claim challenge → reconciliation/classification → final challenge.
- `deep` — Blind baseline ‖ 4 parallel lens specialists (`correctness`,
  `security`, `design`, `operations`), followed by both challenges and reconciliation.
- `paranoid` — Maximum-depth `deep` with strict refutation and P3s included.
- `ci` — Unattended strict refutation, P0/P1 blocking focus, high confidence floor.
- Custom YAML recipes live in `.magoo/recipes/` (project) or `~/.magoo/recipes/` (personal).
  Use `magoo tools` to inspect installed CLIs/models, `magoo recipe new <name> --interactive`
  to build a recipe interactively, or the companion `magoo-recipe` skill to author custom
  multi-tool YAML recipes.

## Workflow (follow in order)

1. **Pick target & recipe.**
   - Local uncommitted changes: `local` (or `local --staged`)
   - Branch: `branch <name> [--base <ref>]`
   - Pull request: `pr <number-or-url> [--base <ref>]`
   - Stash: `stash [stash@{0}]`
   - Ad-hoc overrides work on any recipe without writing YAML: `--tool`, `--model`,
     `--effort`, `--baseline-tool/model/effort`,
     `--reviewer LENSES:TOOL[:MODEL[:EFFORT]]` (repeatable per-lens tool/model binding),
     `--claim-challenger-tool/model/effort`, `--reconciler-tool/model/effort`,
     `--final-challenger-tool/model/effort`, `--rigor`, `--providers`, `--lens`,
     `--weight`, `--instruction`, `--context`, and `--no-auto-context`.
     Use `--seat-options 'SEAT=JSON'` to set instructions, skills, MCP, or search access.
     Run `magoo <target> --help` for the full option list.

2. **Preview the plan first (`magoo check`).**
   Run `magoo check <target> ... [-r <recipe>]` and show the user the full plan:
   seats, tools/models/efforts, companies on route, max sessions, and `plan_id`.
   If the plan is refused, explain why and stop or adjust the recipe/flags.
   Stop here if the user asked only for a preview.

3. **Wait for user approval, then run Magoo.**
   Once the user approves, run the exact command `check` printed (adding `--json` if you
   want structured output):
   `magoo <target> ... -r <recipe> --plan <plan_id> --json`
   Magoo runs the full review sequence through the final challenge. `--json`
   skips comment delivery. If the user wants local PR drafts, include
   `--post draft` in the preview and run, and omit `--json` from the run.

4. **Present the verified results.**
   - Show receipt status (`overall_passed`, `firewall_status`, and warnings such as
     `tool_steps=0`). Report `unverified` baseline isolation as a backend limit.
   - If the gate fails, show its reasons and use `magoo resume <run_id>` if the run can resume.
   - Lead with the bottom line and P0/P1/P2 counts.
   - List each open finding with its ID (`F1`, `F2`, ...), priority, `path:line`, evidence,
     impact, action, and attribution (`raised_by` / model families).
   - Include `release_checks`, open `disagreements`, and the `report.html` path.
   - If a run was partial/interrupted (e.g. rate limit), offer `magoo resume <run_id>`.

5. **Iterate & verify fixes.**
   - When asked to fix findings, edit code finding by finding and log what you changed:
     `magoo note F1 --text "added null guard in auth.py:42"`
   - Re-verify the fix with:
     `magoo check <target> ... --prior last` → approve → `magoo <target> ... --prior last --plan <id>`
   - Magoo checks proposed resolutions against saved and current code evidence.

6. **Dismissals & PR posting require explicit user approval.**
   - Never dismiss a finding on your own. Only after the user explicitly asks:
     `magoo dismiss F3 --note "<user's reason>"`
   - Never post to GitHub without showing the exact preview and receiving the user's go:
     1. Preview: `magoo post <run_id> [--include-p2] [--event comment|approve|request-changes] [--finding F1 ...]` (defaults to P0/P1 and `comment`; non-TTY prints preview + digest).
     2. Only after user confirms: `magoo post <run_id> --confirm <digest>`.
     3. Never post review comments via `gh` directly when Magoo drafted them.
