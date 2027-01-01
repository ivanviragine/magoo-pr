# Set up Magoo

[Copy the suite install prompt](https://github.com/ivanviragine/crossby/blob/main/docs/install.md#install-with-an-assistant) · [AI CLI downloads and sign-in commands](https://github.com/ivanviragine/crossby/blob/main/docs/install.md#choose-an-ai-cli)

## Ask a coding assistant to install Magoo

```text
Set up Magoo for this project. Check my OS, uv, Git, PATH and existing
installs. Show the plan and ask before changing anything. If missing,
install Magoo with uv tool install magoo-pr after approval.
Run magoo --version and magoo setup --check. Explain what works now.
If I want project skills, confirm the host and ask before running
magoo setup --skills-only --tool codex (replace codex with my host).
For a review, check for a commit and staged changes. Show the official
install and sign-in steps for any missing CLI. Let me sign in privately.
Preview with magoo check local --staged. Ask separately before account
queries, changes to defaults, model calls or posting to GitHub.
```

## Install and check your setup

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

Select `grok` for Grok Build and `cursor` for legacy Cursor. `magoo tools`
lists each tool with its own models and effort options from
[Crossby](https://github.com/ivanviragine/crossby).

## Platform limits

- **macOS and Linux** support the browser terminal for Ask. CI runs on
  Ubuntu with Python 3.11–3.13. Check your chosen CLI on your own system.
- **Native Windows** lacks the browser terminal and the
  [directory-relative file operations](https://docs.python.org/3/library/os.html#os.supports_dir_fd)
  Magoo uses to copy untracked files and verify code citations. Even a
  staged review can lose evidence checks. The general UI and skill installer
  are separate from the terminal and are unverified on native Windows.
  To try the Linux path under WSL, install Git, Magoo, your AI CLI and any
  required credentials inside WSL. WSL is outside the CI matrix.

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
