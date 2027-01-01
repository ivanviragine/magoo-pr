# Magoo PR

**Review local changes and pull requests with Claude Code, Codex, Cursor, Grok Build, Antigravity CLI, GitHub Copilot CLI or OpenCode.**

Magoo runs your installed coding-agent CLIs through Crossby. In a single review,
you can use Codex for correctness, Claude Code for security, and a separate
session to challenge the findings. Pick a built-in recipe or assign a review
lens, tool, model, and supported reasoning effort to each reviewer.

<p align="center">
  <img src="https://raw.githubusercontent.com/ivanviragine/magoo-pr/main/docs/images/magoo-pr.jpeg"
     width="400" alt="Magoo PR mascot inspecting code with a magnifying glass">
</p>

## Quick start

[Copy the suite install prompt](https://github.com/ivanviragine/crossby/blob/main/docs/install.md#install-with-an-assistant) · [AI CLI downloads and sign-in commands](https://github.com/ivanviragine/crossby/blob/main/docs/install.md#choose-an-ai-cli)

<details>
<summary>Ask a coding assistant to install Magoo</summary>

```text
Set up Magoo for this project. Check my platform, existing tools and PATH.
If missing, show the plan and ask before running this command.
uv tool install magoo-pr
Verify magoo --version and check its help for available setup checks.
If my workflow needs AI, help me choose one supported CLI and show its
official install command. Let me sign in privately. Ask before changing
project files, enabling hooks, querying accounts or making model calls.
```

</details>

For a single AI agent, [Codex CLI](https://github.com/openai/codex#installing-and-running-codex-cli)
and [Claude Code](https://code.claude.com/docs/en/quickstart) are two options.
Use an account with access to the model you choose.

Magoo requires Python 3.11+. This example uses [uv](https://docs.astral.sh/uv/)
to install Magoo and its Crossby dependency. For AI reviews, install your coding-agent CLI
separately and make sure both commands are on your `PATH`.

```bash
uv tool install magoo-pr
magoo --version
```

Setup checks are available from Magoo 0.36.0 with Crossby 0.99.0 or later.

`magoo setup --check` uses the Crossby installed alongside Magoo to report
platform limits, Git and GitHub prerequisites, and CLI versions by feature.
It leaves skills and recipe defaults untouched. Add `--json` for automation.
A successful check means the report ran. Read the individual feature states
before starting a review. An older Crossby without these checks needs
updating **in Magoo’s environment**. For published versions installed with
uv, run `uv tool upgrade magoo-pr`. For a development checkout, use the
matching suite builds.

```bash
magoo setup --check --accounts
```

Routine setup checks for executables on `PATH`. The explicit check also
runs `--version` on AI clients, which can initialize their local caches.

Use `--accounts` to request sign-in signals from supported tools and GitHub.
This can contact providers. A check never sends a model prompt. An unchecked
or unsupported account still needs manual verification. Plain `magoo setup`
shows the checks before installing skills and configuring recipes.
`magoo setup --preview` includes the report in its `prerequisites` JSON field
and can also run CLI model discovery.

For a first review, sign in to **one** supported CLI or configure its
provider credentials. Check that the CLI can answer a small prompt with
your chosen model from the same shell. This can consume paid quota.
A single CLI can cover every stage.
If a recipe uses several tools, each must be available and authorized.

In a [Git 2.41+](https://git-scm.com/docs/git-diff/2.41.0) checkout with
at least one commit and a staged change, preview the review before sending
code to a provider.

```bash
git diff --cached --name-only
magoo check local --staged
```

Inspect the tools, models and destinations. To start the review, run
`magoo local --staged` or use the command printed by the preview.
`magoo tools` reports detected executables. `magoo check` checks CLI versions,
model settings and read-only restrictions without starting a review.
Neither proves that your account can use a model or has quota left.

## Requirements by feature

| Feature | What you need |
| --- | --- |
| Local, branch, stash or PR review | Git with `diff --default-prefix` and permission to create linked worktrees. Allow writes to `~/.magoo` (or `MAGOO_HOME`) and a temporary directory outside Git checkouts. |
| Review backends | Claude Code (`claude`), Codex (`codex`), Antigravity CLI (`antigravity-cli`, executable `agy`), legacy Cursor (`cursor`, e.g. `cursor-agent`), Grok Build (`grok`), GitHub Copilot CLI (`copilot`) or OpenCode (`opencode`). |
| GitHub PRs, review requests and posting | Install `gh`, run `gh auth status` and use `gh auth login` if needed. Even a draft PR review needs repository access and may fetch commits. Posting requires permission to submit the review. Local reviews need no GitHub login. |
| Browser workspace | Run `magoo ui` in a Git checkout with a browser that can reach the local server. Use `--no-open` to print the URL. You can browse saved runs and recipes without an AI CLI or `gh`. Starting a review adds the requirements above. |
| Interactive Ask | `magoo ask` and the browser terminal use Claude Code or Codex in a Git checkout. Other review backends do not power the terminal. |

Use `magoo setup --review-defaults` to choose the tool, model and effort
for each built-in recipe. OpenCode needs an explicit `provider/model`.
For Grok Build, specify `--model` if model discovery returns no choices.
Automatic selection prefers Claude, then Codex, then Antigravity CLI,
Cursor, Grok, Copilot and OpenCode. A signed-out CLI can still be selected.
Use `magoo check local --staged --tool codex` to preview an explicit choice.

### Platform limits

- **macOS and Linux** support the browser terminal for Ask. CI runs on
  Ubuntu with Python 3.11–3.13. Check your chosen CLI on your own system.
- **Native Windows** lacks the browser terminal and the
  [directory-relative file operations](https://docs.python.org/3/library/os.html#os.supports_dir_fd)
  Magoo uses to copy untracked files and verify code citations. Even a
  staged review can lose evidence checks. The general UI and skill installer
  are separate from the terminal and are unverified on native Windows.
  To try the Linux path under WSL, install Git, Magoo, your AI CLI and any
  required credentials inside WSL. WSL is outside the CI matrix.

## Choose reviewers for your changes

With Codex and Claude Code installed and signed in, you can review the same
staged diff through two lenses at different effort levels.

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

In phase documents and reports, colored labels identify reviewers, evidence
types and changes since the previous review. Confidence labels show the exact
score alongside Low (0–69%), Medium (70–84%) or High (85–100%). Your recipe
still controls the reporting threshold. Code highlighting runs locally, including
in offline HTML reports. Use a language on a fenced code block, such as `python`,
`ts` or `diff`. Inline suggestions use the reviewed file extension. Copy and
source controls keep the original text.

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

Start directly or use the printed command to compare against this preview.
When inputs change, Magoo shows what changed and runs the current plan.
For local work and your own PRs, project settings and named recipes come
from your checkout, including uncommitted changes. Other PRs use the base commit.

For automatic reviewer selection, give a one-reviewer recipe your candidates.

```bash
magoo branch feature -r quick \
  --capacity-candidate grok:composer-2.5 \
  --capacity-candidate antigravity-cli:gemini-4-neon
```

Magoo prefers candidates with an estimated fit, then those with known
headroom. A candidate without a quota reading ranks above one with
insufficient quota.
A missing quota reading at launch produces a warning.

Check the destinations in the preview. Unknown routes do not stop a review.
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

Paste a PR link or enter its number, choose a recipe and select **Start review**.
The optional **Preview plan** shows planned sessions and estimates duration
and cost from comparable local reviews when data is available.
Use **New review** to run another PR in its own tab. Each running tab shows its
current phase and can be stopped independently. Select a reviewer on the
**Execution map** to see its model, lenses, elapsed time and retry details.
**Follow active stage** resumes tracking the work in progress.

Open the report to trace a finding from its authors and source turns through
the challenge notes, reported status and final verdict. To share findings,
choose **Edit comments**. Use **Ask Magoo** on a draft to check a claim or
rewrite the comment against the reviewed commit. You can undo the rewrite.
Include or skip drafts, then select **Preview review** and confirm the GitHub review. A run with no open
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
[More about access](docs/trust-and-isolation.md)

## Optional coding-agent skills

Install the bundled skills to start a Magoo review or configure a recipe
from an existing coding-agent session. With Git available, project setup
uses the checkout root. Outside a checkout or without Git it writes directly
to the current directory or the directory supplied with `-C`.
Installing skills requires no AI login. The host must be able to run `magoo`
on its own `PATH`. A review launched by a skill has the same requirements as
a terminal review and works independently of `magoo ui`.

```bash
magoo setup --skills-only
```

Open or reload the project in your coding agent and ask it to review your
staged changes with the Magoo skill. You can also ask to preview the plan first.
The skill runs the same Magoo commands and reports the findings in your
session. Ask it to recheck your fixes or preview comments before posting to
GitHub.

Use `$magoo` in Codex, `/magoo` in Claude Code or Antigravity CLI, or name the
skill in your prompt. `magoo-ask` helps you navigate previous reviews. `magoo-recipe` helps you customize reviewer roles, models,
and effort levels. To install for one host, add `--tool codex` (or
`claude`, `antigravity`, `cursor`, `grok`, or `copilot`). Add `--global` to install
into your account’s skill directories or `--force` to replace installed skill
files after an upgrade. OpenCode is a review backend without a dedicated
`setup --tool opencode` option. `--tool` here selects the skill host.
Choose review backends separately in your recipe or review command.

With the [Crossby suite](https://github.com/ivanviragine/crossby#set-up-all-four-tools)
installed, preview shared setup from your checkout root with
`crossby setup --suite --tool codex --check`. Replace `--check` with `--yes`
to install project skills. Magoo preserves existing skills and leaves
your review defaults alone. Add `--register-wade` to request WADE personal
registration with its usual consent steps.

## How Magoo reviews

Select `grok` for Grok Build and `cursor` for legacy Cursor. `magoo tools`
lists each tool with its own models and effort options from
[Crossby](https://github.com/ivanviragine/crossby).

Every managed review starts a plain project review alongside the lens reviewers.
They can read the same pinned code. The first answer stays separate until comparison.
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
