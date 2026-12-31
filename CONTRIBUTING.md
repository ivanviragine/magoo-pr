# Contributing to Magoo PR

## Development setup

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), and Git. PR-target
tests use local Git remotes.

```bash
git clone https://github.com/ivanviragine/magoo-pr.git
cd magoo
uv sync --all-extras --locked
```

## Checks

| Command | Purpose |
| --- | --- |
| `./scripts/test.sh` | Full test suite |
| `./scripts/check.sh` | Ruff lint/format check and mypy |
| `./scripts/check.sh --lint` | Ruff lint/format check only |
| `./scripts/check.sh --types` | Mypy only |
| `./scripts/fmt.sh` | Apply Ruff fixes and formatting |
| `./scripts/check-package.sh` | Build, inspect, and clean-install wheel and sdist |
| `./scripts/check-all.sh` | Full tests and static checks |

The full suite uses up to four pytest workers. Run `./scripts/test.sh tests/`
for a serial run, or pass a single file for a focused check. Test repositories
are private copies of a committed Git history prepared once per worker.

To exercise the recipe builder in Chromium, run these optional checks.
They use an isolated Git repository, a simulated PR and simulated providers.

```bash
uv run --with playwright playwright install chromium
uv run --with playwright python -m pytest tests/browser_recipes.py -q
```

Install the optional local hook with `uv run pre-commit install`. It runs Ruff,
basic file checks, and mypy before a commit.

## Pull requests

Use Conventional Commit titles: `fix:` produces a patch release, `feat:` a
minor release, and `!` or a `BREAKING CHANGE:` footer a major release, including
below 1.0. Documentation, tests and maintenance can accumulate until the next
release-worthy change.

Keep the CLI layer thin: command modules parse Typer input and delegate to
targets, session orchestration, delivery, or reporting modules. Preserve the
review contract—source working trees must remain untouched, and any target
snapshot or safety relaxation must be explicit and test-covered. Use checkout
settings for local work and the viewer’s own PRs. Pin settings to the base
for other authors. Related repository snapshots stay read-only.

## Releases

Normal main merges maintain one pending release PR. Review its changelog and
version changes, wait for required CI and review to be clear, then merge it to
approve shipping. The dedicated release App tags that exact merge; the publisher
tests and clean-installs both distributions, uploads via PyPI Trusted Publishing,
verifies public hashes and a fresh installation, then publishes GitHub notes.

The registered publisher stays `ivanviragine/magoo-pr`, `publish.yml`, environment
`pypi`, restricted to version tags. Local manual version/tag scripts and the old
opt-in per-merge bump workflow are retired. Follow [Releases](docs/releases.md)
for App setup, strict SemVer, version overrides, cost controls and recovery.
