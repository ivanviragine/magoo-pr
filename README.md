# Magoo PR

**The code review that tries to prove itself wrong before it reaches you.**

https://github.com/user-attachments/assets/aaade501-44c7-437c-8c7a-f57777cac5f5

<p align="center"><sub>The real app and commands on a sample project. The AI answers are scripted, and waiting time and output are shortened.</sub></p>

Ask an AI to review your code and you often get one real bug mixed in with several false alarms. Then you're the one checking every comment.

Magoo does that checking first. Several reviewers read your change, then a fresh one tries to disprove each finding. You see what holds up, with the evidence and a suggested action.

Claude Code · Codex CLI · Cursor · Grok Build · GitHub Copilot CLI · OpenCode · Antigravity CLI

## How a review works

1. **Review.** Reviewers read the change at the same time, each looking for different problems. One works blind, without Magoo's checklists or the other answers.
2. **Challenge.** A fresh reviewer tries to disprove each finding. What's left goes into a report, and that report is challenged again.
3. **Decide.** You see what to fix before merging. Post the comments you agree with, in your own words, or keep the review to yourself.

If a required step fails, Magoo tells you the review is incomplete. It won't pass it off as clean. Like any review, a complete one can still miss something. [What Magoo checks](https://github.com/ivanviragine/magoo-pr/blob/main/docs/trust-and-isolation.md#what-the-receipts-verify)

## Install

[Install all four tools](https://github.com/ivanviragine/crossby/blob/main/docs/install.md#install-the-four-commands-together) · [Copy the suite install prompt](https://github.com/ivanviragine/crossby/blob/main/docs/install.md#install-with-an-assistant) · [AI CLI downloads and sign-in](https://github.com/ivanviragine/crossby/blob/main/docs/install.md#choose-an-ai-cli)

For Magoo alone, use **Python 3.11+** and [uv](https://docs.astral.sh/uv/getting-started/installation/). Run the check in your project to see which features are ready.

```bash
uv tool install magoo-pr
magoo setup --check
```

**Before signing in**, you can [install project skills](#use-it-inside-your-coding-agent) or run `magoo ui` in a Git checkout to browse saved reports and recipes.

**For a local review**, use Git 2.41+ in a checkout with at least one commit. Sign in to the AI CLI each reviewer uses. One CLI can cover the whole review. Stage a change and preview which tools will receive your code.

```bash
magoo check local --staged    # preview without calling a model
magoo local --staged          # start the review using your quota
```

With only Codex, add `--tool codex` to both commands. **For pull requests**, also install the [GitHub CLI](https://cli.github.com/) and run `gh auth login` if needed. [Requirements by feature and platform](https://github.com/ivanviragine/magoo-pr/blob/main/docs/setup.md#requirements-by-feature)

<details>
<summary>Ask a coding assistant to install Magoo</summary>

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

</details>

## What you can do with it

| You want to | Run |
| --- | --- |
| Review before you commit | `magoo local --staged` |
| Review a pull request | `magoo pr https://github.com/OWNER/REPO/pull/123` |
| Review a branch or a stash | `magoo branch feature` or `magoo stash 'stash@{0}'` |
| Do all of it in the browser | `magoo ui` |
| Read the last report | `magoo report last --open` |
| Edit the comments and post them | `magoo post last --walk` |
| Check that the fixes worked | `magoo pr 123 --prior last` |
| See who will review, before using any quota | `magoo check pr 123` |
| Ask about earlier reviews | `magoo ask --run 7 "Which blockers remain?"` |
| See usage across projects | `magoo stats` |

## Start from your review requests

<p align="center">
  <img src="https://raw.githubusercontent.com/ivanviragine/magoo-pr/main/docs/images/magoo-requests.png" alt="Magoo's review requests list with three sample pull requests from two repositories, split into For me, My teams and Follow-ups" width="720" />
</p>

`magoo ui` lists the open pull requests waiting for you or your teams, across repositories. Pick one, press **Start review** and watch each step on the map. You can run several reviews side by side, and if one is interrupted, **Resume review** reruns only what didn't finish. [Browser guide](https://github.com/ivanviragine/magoo-pr/blob/main/docs/browser.md)

## Act on what's left

Each finding shows what triggers the problem, what it affects, the code and a suggested action. You can also see who raised it, how it was challenged and how confident the review is.

Choose **Edit comments** to reword, skip or question each one. Magoo looks for the same point in the PR's existing discussions, then shows you the exact review before it goes out. Nothing is posted unless you ask for it. [Comments and posting](https://github.com/ivanviragine/magoo-pr/blob/main/docs/comment-delivery.md)

When new commits arrive, a **follow-up review** checks whether each earlier finding was fixed, and looks for new ones.

## Choose who reviews what

```bash
magoo local --staged --recipe deep
magoo local --staged --seat correctness:codex::medium --seat security:claude::high
```

A **recipe** says who reviews, with which tool and effort, and what's worth reporting. Only have one tool? Add `--tool claude` to use it for every step.

| Recipe | Good for |
| --- | --- |
| `quick` | A fast pass, up to five findings |
| `standard` | Everyday reviews, and the default |
| `deep` | Four specialists across Codex, Claude Code and Antigravity CLI |
| `paranoid` | Risky changes, with more effort on security and lower-priority findings included |
| `ci` | Unattended runs, blocking problems only |

Nine **lenses** cover correctness, error handling, concurrency, security, data, interfaces, performance, tests and rollout. Add your own for the rules only your project has. Build a recipe visually in the browser, or keep it as YAML in your repository. [Recipes, lenses and options](https://github.com/ivanviragine/magoo-pr/blob/main/docs/configuration.md)

## Ask Magoo

Press **⌘K** or **Ctrl+K** in the browser on macOS or Linux, or run `magoo ask`. A Claude Code or Codex session opens in your checkout, already pointed at the review you're reading. Ask why something matters, or have it write the fix. [About Ask Magoo](https://github.com/ivanviragine/magoo-pr/blob/main/docs/browser.md#ask-magoo)

## Use it inside your coding agent

```bash
magoo setup --skills-only
```

Then ask for a review where you're already working. Type `/magoo review my changes` in Claude Code or Antigravity CLI, `$magoo review my changes` in Codex, or ask for a Magoo review in your own words. Your agent shows you the findings. Ask it to fix one, and it can check the fix with Magoo. Skills are available for Claude Code, Codex, Cursor, Grok Build, GitHub Copilot CLI and Antigravity CLI. [Skill options](https://github.com/ivanviragine/magoo-pr/blob/main/docs/setup.md#optional-coding-agent-skills)

For scripts and CI, add `--json` and read the [exit codes](https://github.com/ivanviragine/magoo-pr/blob/main/docs/artifacts-and-exit-codes.md#exit-codes).

## Your code

Magoo reviews a separate copy, so your files, branch and staged changes stay as they are. Reviewers can't edit files. Ask Magoo opens a normal session, which can. Your code does go to the AI providers you choose, and `magoo check` lists them before anything starts. Reports stay on your computer. [Trust, isolation and known limits](https://github.com/ivanviragine/magoo-pr/blob/main/docs/trust-and-isolation.md)

## Platforms

Magoo runs on macOS and Linux. Native Windows can lose some evidence checks and has no browser terminal. [Platform details](https://github.com/ivanviragine/magoo-pr/blob/main/docs/setup.md#platform-limits)

## Docs

- [Set up Magoo](https://github.com/ivanviragine/magoo-pr/blob/main/docs/setup.md)
- [Review in the browser](https://github.com/ivanviragine/magoo-pr/blob/main/docs/browser.md)
- [Configuration and recipes](https://github.com/ivanviragine/magoo-pr/blob/main/docs/configuration.md)
- [Comments and posting](https://github.com/ivanviragine/magoo-pr/blob/main/docs/comment-delivery.md)
- [Usage and costs](https://github.com/ivanviragine/magoo-pr/blob/main/docs/usage-and-costs.md)
- [Artifacts and exit codes](https://github.com/ivanviragine/magoo-pr/blob/main/docs/artifacts-and-exit-codes.md)
- [Trust, isolation and known limits](https://github.com/ivanviragine/magoo-pr/blob/main/docs/trust-and-isolation.md)

## Works well with

- [Crossby](https://github.com/ivanviragine/crossby) runs the AI tools behind Magoo, and shows how much of each limit is left.
- [Comitia](https://github.com/ivanviragine/comitia) has your AI tools discuss a plan or decision.
- [WADE](https://github.com/ivanviragine/wade) takes a task to a reviewed pull request.

[Set up all four together](https://github.com/ivanviragine/crossby#set-up-all-four-tools)

## Contributing

Run the tests, Ruff, mypy, and package checks before opening a PR. [Contribution guide](https://github.com/ivanviragine/magoo-pr/blob/main/CONTRIBUTING.md) · [Releases](https://github.com/ivanviragine/magoo-pr/blob/main/docs/releases.md)

Magoo is MIT licensed.
