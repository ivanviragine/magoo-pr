# Trust, isolation, and known limits

Magoo captures the target and materializes it in a disposable Git worktree. Your
working tree, index, current branch, and stashes stay in place. Untracked local
files are captured separately from the Git patch. Files over 2 MiB and symbolic
links among those untracked inputs are omitted and listed in the review context
and diff.

Model turns run through Crossby with file edits and shell writes required to be
blocked. Magoo checks the backend before the run and requires those protections
for the actual turn. Search access is opt-in per seat and requires a backend
that can keep shell writes blocked. Magoo's review method does not run the
repository's test suite. For GitHub PRs, Magoo can consume existing read-only CI
check runs and commit statuses pinned to the exact reviewed commit SHA as
untrusted review evidence alongside static inspection, distinguishing `passing`,
`failing`, `missing`, and `stale` results and recording CI provenance whenever a
verdict cites a check. A general passing check alone does not refute a blocking
finding unless it exercises the finding's triggering path on the reviewed commit.

## Trusted configuration boundary

Each target pins a Git tree for project configuration, named repository recipes,
and discovered review context.

| Target | Trusted tree |
| --- | --- |
| `branch` | Resolved comparison-base commit |
| `pr` | PR base commit, or the pinned commit selected by `--base` |
| `local` | `HEAD` captured with the local snapshot |
| `stash` | Stash parent commit |

Diffs, candidate files, PR metadata, and tool output are untrusted review
material. This boundary governs which inputs can instruct the reviewer. Reviewers
assess the change on its merits. Challengers test proposed findings against the
code. The pinned project configuration can guide review focus and reporting.
User authorization governs automatic posting, MCP access, and additional
repository snapshots. [Configuration and recipes](configuration.md)

## Workspace and provider access

Each repository-reading seat starts in a separate Magoo-owned directory and
reads the pinned checkout through Crossby. Magoo provisions the seat's
explicit recipe instructions, skills, and MCP servers there. Checkout hooks
and project startup configuration stay outside the launch directory. Use
personal CLI configuration for provider settings that would otherwise come
from the checkout. Tool-native hook blocking still applies where Crossby
verifies it. User-level hooks follow the tool's own restrictions.

CLI and browser preview check this layout before approving a run. Plans
saved before owned workspaces can still be opened and inspected. Starting
or resuming an incomplete review with one of those plans requires a fresh
preview and review.

`--repo` takes the root of a related Git repository and pins its `HEAD`. Magoo
exports committed Git blobs into a temporary read-only snapshot and supplies
that path to Crossby through `readable_dirs`. Snapshots honor the committed
contents even for files marked for export filtering or substitution. Omission
warnings identify entries such as submodules and links with absolute or
parent-directory targets. `readable_dirs` grants access to those snapshots.
Repository-reading stages use the pinned checkout and registered snapshots as
their evidence sources. Cite a related file as `snapshot:<id>/<path>`, using
the snapshot ID from the plan. Crossby currently supports blocking outside
reads for isolated baselines on verified backends. Repository-reading turns
use read grants, which Crossby currently treats as incompatible with that
isolation mode. Magoo checks citation scope independently of backend access.

When the PR belongs to a different repository from the launch checkout, the
workspace and CLI previews include the launch checkout's committed `HEAD`
as read-only context. The normal review approval covers that snapshot and
the target. Direct CLI runs without a preview can include it explicitly with
`--repo <launch-repository-root>`. Resuming uses the original snapshots.

`magoo check` lists the resolved provider companies, tool versions, and
restrictions for each seat, including the final challenger. Use
`--providers openai,anthropic` or a recipe allowlist to refuse any route outside
those companies. Provider routing and restrictions are recorded in `plan.json`.

## Ask Magoo

Ask Magoo uses a fresh temporary directory per answer. It requests the same
read-only protections as the baseline, with no checkout or additional
readable directories granted. Outside reads depend on the selected adapter's
isolation support. The saved plan or the lightweight target's resolved default
configuration supplies the provider limits and baseline isolation requirement.
Comparisons must satisfy every attached plan. Run questions use a selection of
saved review fields, which can include code excerpts and dismissal reasons.
The workspace also supplies active phases when available.

For PR runs and PR skill follow-ups, the UI and CLI default to including
live GitHub discussion. Magoo queries the linked base repository and PR via
the signed-in GitHub CLI. The selected AI tool receives comment text,
authors, timestamps, links, thread locations and resolution status as
untrusted evidence. Magoo reads up to 50 conversation comments, 50 reviews
and 50 threads with up to 20 comments each. It limits each comment to 2,400
characters and shares a content budget of up to 40 KB across attached PRs.
Check the coverage notice before concluding that a finding has no prior
discussion. Disable **Include live GitHub discussion** or use
`--no-github` to omit this data. Chat cannot post replies or resolve threads.

A lightweight review sends the diff and the bundled skill with Magoo's lens
checklists and classification rules. The agent has one turn to assess and
challenge its own findings. These answers are advisory. They create no
review receipts, report, posting approval or changes to a saved run.
Crossby records usage separately under `magoo.review.ask` and
`magoo.review.light`. Chat history stays out of review journals.

## What the receipts verify

| Phase | Check |
| --- | --- |
| 0 | A separate, diff-only baseline completes and its output is sealed with SHA-256. |
| 1 | The review context is prepared and hashed. |
| 2–4 | Every planned reviewer completes a separate turn and accounts for all assigned lenses. |
| 5–6 | The draft challenge checks citations against approved snapshots. Unverifiable citations and named missing sources stay in scope for Phase 9. A valid citation with a speculative trigger belongs in the audit history or in release checks. |
| 7–8 | The reconciler accounts for both witnesses and classifies the proposed findings. The baseline seal is checked. |
| 9 | A fresh turn checks the proposed report, including baseline promotions. Every open candidate gets a confirmed, refuted, or unconfirmed verdict. Blocking P0/P1 decisions that depend on code outside the diff require structured `code_evidence` verified against the pinned snapshot. Incomplete review or an unresolved P0/P1 blocks publication. |

The baseline firewall is `confirmed` when the seal matches and the backend
verifies outside-workspace read isolation. With backends where Magoo cannot
verify that isolation, the baseline runs before the reviewers and reports
`unverified` (while still checking the SHA-256 seal). A broken seal always fails
the gate.

Enable `--require-baseline-isolation` (or `require_baseline_isolation: true` in
a recipe, `.magoo.yml`, or `~/.magoo/config.yml`) when reviews must refuse any
baseline backend that cannot enforce `reads_outside_workspace`. `magoo check`
displays the effective restriction and refuses unverified baselines; execution
and `magoo resume` recheck enforcement and fail the gate if verification drops.

Receipts verify completion, schema, and evidence accounting. A completed review
can still miss a regression or misjudge its evidence. Warnings such as zero
recorded tool steps (for reviewers, draft challengers, or Phase 9 final
challenge when candidates exist and telemetry reports zero) help you decide
when to inspect a finding more closely.
[Artifacts and exit codes](artifacts-and-exit-codes.md)
