# Configuration and recipes

Recipes assign review work to tools and models and define how confirmed findings
are reported. Use `magoo tools` for installed model and effort options,
`magoo explain -r deep` for resolved settings, and `magoo check pr 2469 -r deep`
for the exact plan for a target.

## Built-in recipes

Run `magoo setup` to install the skills and configure the built-in recipes.
Setup proposes assignments from your installed AI CLIs. It uses model lists
from Cursor, Grok Build, and OpenCode when available and offers concrete Magoo defaults and
catalog suggestions. It preflights the local CLI and reasoning
effort, then shows which providers each recipe would use. In a terminal,
save the proposal, edit any seat, or use one tool, model, and compatible
effort on all seats in a recipe. The recipe keeps its review stages and lenses.
In a non-interactive shell, setup displays
the proposal. Use `magoo setup --review-defaults` to configure just the recipes
or `magoo setup --skills-only` to install just the skills.

For agent-assisted setup, use `magoo setup --preview` to get a JSON proposal.
Copy its `defaults` object into a temporary JSON file, edit the seat choices,
and recheck with `magoo setup --preview --defaults-file <file>`. Save the
verified `defaults` object from that preview with
`magoo setup --defaults-file <file>` after reviewing its providers.

Choices live in `~/.magoo/starter-defaults.json` or the directory set by
`MAGOO_HOME`. The saved choices apply to bundled recipes and keep their lens
assignments and reporting policies. Personal and project recipe files use
their own settings. Replacing a tool or model can change where code goes.
Legacy `providers` lists and `--providers` are ignored. The CLI and browser plan
preview show which providers the run would use. Use `magoo check` to verify
the routes and read-only requirements for a specific target.

New plans resolve a concrete model for each seat. An explicit per-run model
takes precedence over a compatible saved or recipe model, then an applicable
user model. A seat still missing a model uses Magoo's default for its tool and
review profile. An older setup choice with an empty model uses that same
default. OpenCode requires an explicit provider/model choice. Plan previews
and `magoo explain` show each model's source. You can pass a native alias like
`--tool claude --model opus --effort high` even when `magoo tools` does not list it.
The event journal records the model the tool observed when available.
Resume uses the model settings saved in the original plan.

For [Claude Code 2.1.354 or later](https://code.claude.com/docs/en/model-config),
Magoo defaults to Sonnet 5.6 on `quick`, `standard`, `ci`, and custom recipes.
The `deep` and `paranoid` profiles default to Opus 5.6 for Claude seats and
assign Sonnet 5.6 to the operations reviewer.

| Recipe | Review strategy | Reporting policy |
| --- | --- | --- |
| `quick` | One all-lens reviewer and medium-effort model turns | P1 and above, confidence 80, up to 5 findings, concise |
| `standard` (default) | One all-lens reviewer and high-effort model turns | P2 and above, confidence 70, standard |
| `deep` | Blind baseline, four parallel lens specialists, strict draft challenge | P2 and above, confidence 70, standard |
| `paranoid` | Blind baseline, four parallel lens specialists, more effort for security and challenge when supported, strict draft challenge | P3 and above, confidence 50, detailed |
| `ci` | One all-lens reviewer, high effort, strict draft challenge | P1 and above, confidence 85, up to 8 findings, concise |

Every new review plan runs Phases 0–9, including model turns with empty
candidate lists. Phase 9 runs in a fresh session and inherits the draft
challenger's configuration unless you customize it. Older recipe files with
`baseline: null` inherit the challenger's tool, model, and effort for the
first review. It runs alongside the lens reviewers with read access to the
pinned project and native instructions. Magoo ignores older baseline extras
and `require_baseline_isolation`. Saved runs retain their original plans.

If you copied an earlier `deep` or `paranoid` starter with `model: gpt-6.2`,
update the baseline and correctness reviewer to `gpt-6.2-sol` or
`gpt-6.2-astra` in your copy. `magoo tools` lists the exact model IDs.

The `paranoid` starter's baseline and correctness reviewer use GPT-6.3 Astra
(`gpt-6.3-astra`). OpenAI is still rolling it out by plan: if Codex rejects it
for your account, set those two seats to `gpt-6.2-astra` in your copy.

Google shuts down Gemini 4 Argon on December 15, 2026 and routes its requests
to Gemini 4 Carbon. The `deep` and `paranoid` starters and the Antigravity CLI
default now use `gemini-4-carbon`. If a copied recipe or saved setup choice
names `gemini-4-argon`, change it to `gemini-4-carbon`, or to `gemini-4-neon`
for faster responses.

Use `--tool cursor --model composer-2.5` for Cursor Composer 2.5 or
`--tool cursor --model composer-2.5-fast` for its fast variant. Both use
Cursor as their provider and use model-default effort.

Use `--tool grok --model grok-4.7` for Grok Build with a model available to
your account. `magoo tools` shows the account's model list. A Grok Build seat
with no configured model uses Grok 4.7 when available, then the first model
in that list. With no account list, specify a model ID. An explicit effort
applies to the resolved model. If the unified CLI replaced legacy Cursor on
your machine, update
the affected choices with `magoo setup --review-defaults` or edit the recipe
to use `tool: grok` and a Grok Build model.

When the backend cannot use an inherited effort from the recipe or user defaults,
Magoo uses model-default effort and shows it in the plan. For an unsupported
effort set explicitly for a model, `magoo check` explains how to use native
effort and lists the available levels the adapter can verify.

When using `--capacity-candidate`, Magoo ranks candidates with known headroom
first. If none qualify, an unmeasured candidate takes precedence over one
with insufficient quota. Ties follow the configured order.
Quota and route changes at launch appear in progress messages. The event
journal records the current route for each attempt.

### Review timeouts

Bundled recipes size the per-turn timeout automatically, including when you
save tool choices with `magoo setup`. The baseline is 10 minutes for `quick`,
15 for `standard` and `ci`, 20 for `deep`, and 25 for `paranoid`. Magoo adds
12 seconds per KiB of the resolved UTF-8 diff, rounding the added time up to
whole seconds. The total is capped at 90 minutes. `magoo check` shows the
effective budget, which is saved in the plan and reused on resume.

A personal, project, or explicitly selected recipe file uses its fixed
`turn_timeout` (15 minutes if omitted). `--timeout SECONDS` sets a fixed
budget for any recipe and accepts up to 21,600 seconds.

## Inspection and reviewer tests

Magoo requests read-only Git and search on the checkout used for preview
and review. Crossby reports live access, a read-only helper, saved Git
output or a file inventory according to backend support. Older recipes
with `search_commands: true` use the same inspection tools.

To run specific tests, add shell commands to a reviewer's recipe entry.

```yaml
reviewers:
  - id: correctness
    lenses: all
    tests:
      - python -m pytest tests/test_parser.py
```

Each requesting reviewer gets a separate disposable checkout with the
reviewed changes. Commands run as your user with the selected timeout per
command. Only that reviewer gets the results and log paths. Logs remain
under `test-results/<reviewer>/` in the run directory. Other seats see the
original tree. The first pass runs without recipe tests. For external PRs,
project recipes come from the pinned base.

## Per-run CLI options

The same review options work on `pr`, `branch`, `local`, and `stash` and on their
`magoo check` subcommands. `magoo explain` resolves the configuration against
`HEAD` and can show the prompt for a specific stage. Use `check` for target
material, provider preflight, and the reproducible review command.

| Area | Options |
| --- | --- |
| Target | `-C` / `--repo-path`, `--staged` on `local`, `--base` on `branch` or `pr` |
| Recipe and default seat settings | `-r` / `--recipe` (alias `--preset`), `-t` / `--tool`, `-m` / `--model`, `-e` / `--effort` |
| Stage settings | `--baseline-tool`, `--baseline-model`, `--baseline-effort`. The same suffixes work with `--challenge-`, `--synthesizer-`, and `--final-challenge-`. Set draft challenge rigor with `--rigor standard` or `--rigor strict`. |
| Reviewers and seat resources | `--seat` (alias `--reviewer`), `--seat-options` |
| Scope and context | `--lens`, `-w` / `--weight`, `-i` / `--instruction`, `--context`, `--no-auto-context`, `--repo`, `--release-context` |
| Reporting and PR delivery | `--min-priority`, `--confidence`, `--max-findings`, `--verbosity`, `--post`, `--max-comments`, `--json` |
| Execution and follow-up | `--timeout` (seconds, up to 21600), `--keep-worktree`, `--prior`, `--plan` (review only) |

- Repeat `--seat LENSES:TOOL[:MODEL[:EFFORT]]` to replace the recipe's reviewer
  seats. `--seat security:claude::high` uses the configured Claude model or the profile default with high
  effort. Separate multiple lenses with commas.
- Repeat `--lens` to restrict coverage. Repeat `--weight` to emphasize lenses
  while keeping the configured coverage. The nine lenses are `correctness`,
  `error-handling`, `concurrency`, `security`, `data-contracts`, `interfaces`,
  `performance`, `tests`, and `config-rollout`. A committed project lens (see
  [Project lenses](#project-lenses)) works with both options too.
- `--context` accepts literal text or a file path. `--no-auto-context` skips
  automatic discovery of `REVIEW.md`, `.review.md`, and `.magoo/REVIEW.md`.
  Explicit context and context listed in trusted project configuration still
  apply. `--repo` adds a read-only snapshot of a related Git repository. When
  the PR targets a different repository, the preview automatically includes
  the launch checkout's pinned `HEAD`. The plan lists each snapshot and revision.
- `--release-context` takes `hotfix`, `routine`, or `low-stakes`. Reporting
  thresholds apply after Phase 9. `--max-findings 0` leaves the count uncapped,
  and the count limit always keeps eligible P0s.
- `--post` takes `never`, `draft`, `walk`, or `auto`. The plan pins the delivery
  mode, comment cap, and worktree retention. Get a fresh plan when changing
  those settings. Add `--json` to the generated review command to suppress
  delivery and get a machine-readable result.
  [GitHub comment delivery](comment-delivery.md)

### Per-seat resources

Use `--seat-options 'SEAT=JSON'` to set a seat's instructions, skills, MCP
servers, or search-command access. Use a reviewer ID as shown by `check` or
`explain`, or use `challenger`, `synthesizer`, or `final-challenge`. The blind
baseline takes only its diff and its tool/model/effort configuration.

```bash
magoo check local -r standard \
  --seat-options 'reviewer={"instructions":"Check migration rollback paths."}' \
  --seat-options 'final-challenge={"skills":[".magoo/skills/db-review"],"search_commands":true}'
```

A later `--seat-options` value replaces earlier values for the keys it names.
Use `null` to clear instructions, `[]` to clear a skill or server list, and
`false` to turn search commands off. `instructions` can also name a prompt file.
Skill paths point to folders containing `SKILL.md`. `mcp` names servers in the
invoking checkout's `.mcp.json`. For trusted repository recipes, relative
instruction and skill files resolve from the pinned trusted tree. A trusted
repository recipe cannot enable MCP on its own. Use an explicit seat option,
personal recipe, or explicit YAML path to authorize servers. Preflight still
requires the backend to enforce read-only turns with the requested resources.
[Trust and isolation](trust-and-isolation.md)

## Save a custom recipe

### In the browser

Run `magoo ui` and open **Recipes**. Choose **New recipe** to start from
`standard`, **Use as template** to copy another recipe, or **Edit draft**
to continue a local draft. Built-in, personal and committed recipes open
read-only. Copying a starter uses its bundled settings. Personal setup
overrides for built-in recipes do not carry over to a project file.

Choose **Compare recipes** to compare two saved files, including project
drafts. **Show only differences** hides matching settings. This view shows
recipe settings before per-run overrides. Preview a plan to see the tools
and models resolved for the selected PR.

1. In **Flow**, select a stage to edit its settings. Try copying `deep`,
   unchecking **Tests** on Operations and choosing **Add reviewer**. Magoo
   suggests the unassigned lenses for the new reviewer.
2. In **Coverage**, check the assignments across reviewers. You can share a
   lens between reviewers. Magoo flags gaps in the nine built-in lenses
   and identifies missing project lenses. Select project lenses individually.
3. Use **YAML** to edit the file directly or repair an invalid draft.
   Magoo validates the text before switching back to the visual editor.
   Editing in **Flow** or **Coverage** regenerates the YAML and may remove
   comments or change formatting.
4. Choose **Review changes** to inspect the diff and destination. **Save
   project draft** writes the file under `.magoo/recipes/`. To also preview
   a plan, enter a PR number or URL and choose **Save and check**. Magoo
   checks the saved version in a new review tab. Model runs require a
   separate **Start review**.

If the draft changes on disk during editing, Magoo keeps your edits in
the browser and refuses to overwrite the file. Copy your YAML before
reopening the draft to reconcile the changes. Commit the recipe on the
target's base branch to use it by name.

### Preview estimates

Magoo looks at the 40 most recent local runs for the repository and takes
up to 10 completed, uninterrupted reviews with the same target kind, follow-up
mode, challenge rigor, seat roles, tools, models, effort and assigned lenses.
The changed file counts must be within a factor of two. Duration is the median
wall time through review completion, including parallel work and retries.
Discussions after completion and resumed reviews are excluded.

Estimated cost uses only reviews with a provider-reported USD amount for
every attempt, including failed attempts. The two estimates show separate
sample counts. A missing estimate means there is no suitable history. Session
counts and time limits still come from the plan. Estimates do not set budgets
or change review approval.

### In the terminal

Clone a starter into `~/.magoo/recipes/` with
`magoo recipe new my-team --from deep --user`, commit a recipe under
`.magoo/recipes/` in your base branch, or pass a local YAML file via `-r`.
`magoo recipe new my-team --interactive --user` opens a terminal recipe builder.

Run `magoo recipe list` to see committed project recipes by name and new or
edited working-tree recipes under **project recipe drafts**. Use an explicit
path to try a draft immediately.

For a recipe picker such as WADE's, `magoo recipe list --details --json`
returns a versioned catalog of valid named recipes. Committed files at
`HEAD` take precedence over personal recipes and bundled starters. The
catalog includes seat settings, coverage and reporting thresholds. It omits
working-tree drafts and reviewer instructions. Delivery still checks the
selected recipe against the trusted base for the actual review.

```bash
magoo recipe new my-team --from standard
magoo local -r .magoo/recipes/my-team.yml
```

`magoo start` also lets you choose draft recipes by path. Use a bare recipe
name to load the version in the target's trusted Git revision.
`magoo start` prompts for your tool, model, and effort after you select a recipe.
Choose the recipe settings to keep its mix of tools and models. You can also
seed those options with `magoo start --tool codex --model gpt-6.2-sol --effort high`
and edit them on the confirmation screen.

Run from a Git checkout or point to one with `-C /path/to/repo`. The `pr`,
`check pr`, and `start` commands accept PR numbers and full HTTPS GitHub
pull request links.

```yaml
name: multi-model
description: Blind Codex baseline with a separate final challenge
baseline:
  tool: codex
  model: gpt-6.2-sol
  effort: high
reviewers:
  - id: reviewer
    tool: claude
    model: claude-opus-5.6
    lenses: all
challenger:
  tool: claude
  model: claude-opus-5.6
  effort: high
  rigor: strict
synthesizer:
  tool: claude
  model: claude-opus-5.6
  effort: high
final_challenge:
  tool: codex
  model: gpt-6.2-sol
  effort: high
turn_timeout: 20m
reporting:
  min_priority: P2
  confidence: 70
  max_findings: 0
  verbosity: standard
  max_comments: 10
```

### How settings resolve

- **Recipe selection** uses `--recipe`, then trusted project config, then the
  `recipe` setting in `~/.magoo/config.yml`, then `standard`.
- **Seat settings** use stage-specific CLI options or explicit reviewer seat
  fields, then global CLI options, then the recipe, then applicable user and
  detected tool defaults. A configured `final_challenge` can omit fields to
  inherit from the draft challenger. Without that block, Phase 9 inherits the
  resolved challenger before applying its own overrides.
- **Reporting** uses explicit flags over project reporting settings over the
  recipe. Raising the comment cap in trusted config requires explicit CLI
  authority.
- **Context** combines auto-discovered trusted files, trusted project context,
  and explicit CLI context. Set `MAGOO_HOME` to use another user config,
  recipe, and run-storage directory.

## Project lenses

A project lens is a checklist that every recipe in the repository can use, next to
the nine built-in lenses. Open **Lenses** in `magoo ui` to add, edit, and delete
them. Each lens is one file, `.magoo/lenses/<id>.yml`, and the filename is its id:

```yaml
# .magoo/lenses/billing.yml
heading: Billing
instructions: |
  - Charges match the invoice and the contract.
  - Refunds cannot exceed the original payment.
```

To start from an existing checklist, select any lens on the Lenses page and
choose **Use as template**. That opens an editable copy under a new id, such as
`security-project`, and leaves the original unchanged. The nine built-in lenses
cannot be edited in place, so `lenses: all` always means the same nine
checklists. A reviewer seat can replace any checklist for that seat only.

Assign a lens by id on a reviewer seat. `lenses: all` still means the nine
built-in lenses only, so a project lens always needs an explicit assignment.
A seat can replace the checklist of any assigned lens, built-in or project, with
`lens_instructions`. An empty replacement keeps the lens's own checklist.
Reviewer `instructions` stay separate from lens checklists.

```yaml
reviewers:
  - id: money
    lenses: [security, billing]
    lens_instructions:
      billing: |
        - Only check the refund path in this change.
```

Every assigned lens, including a project lens, needs its own note in the
reviewer's output. The plan saves the checklists it used, so a run stays
reproducible after a lens changes.

Project lenses follow the same trust rule as named project recipes. `magoo`
commands read lenses from the pinned trusted revision, the base branch for a pull
request, so a branch under review cannot rewrite its own checklist. Commit a lens
to the base branch to use it from the command line. `magoo ui` also reads lens
files you saved in your checkout, marked **draft** on the Lenses page, so you can
try a lens before you commit it. A built-in lens id such as `security` is not
allowed as a filename.

## Trusted project configuration

`.magoo.yml` or `.magoo.yaml` can set project focus, reporting defaults, and
context. Repository configuration and named repository recipes are read from
the pinned trusted Git revision.

```yaml
recipe: standard
min_priority: P1
confidence: 80
weight: [security, data-contracts]
context:
  - "Money is stored in integer cents."
  - file: docs/review-rules.md
```

Use `{file: path}` to load a regular UTF-8 file from the same revision. Context
strings are literal. Project config cannot authorize automatic posting, global
tool or model overrides, MCP access, or additional repository snapshots.
