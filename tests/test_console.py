"""Console output must survive arbitrary caller-controlled text.

Every method here is called somewhere with content magoo does not control:
branch names, PR titles, config values from ``.magoo.yml``, CLI flags echoed
back by ``explain``. None of that is expected to contain real Rich markup, so
none of it should ever be *parsed* as markup — a stray ``[/]`` used to crash
the run at the very last step, after all the expensive work was done.
"""

from __future__ import annotations

import pytest

from magoo.ui.console import Console

# A single string exercising several ways markup parsing can misfire:
# an unmatched closing tag, a plausible-looking style name, and nested brackets.
HOSTILE = "feat/foo[/]bar [bold]evil[/bold] [not-a-real-style] [[double]]"


@pytest.fixture
def c() -> Console:
    return Console()


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.success(HOSTILE),
        lambda c: c.error(HOSTILE),
        lambda c: c.warn(HOSTILE),
        lambda c: c.info(HOSTILE),
        lambda c: c.step(HOSTILE),
        lambda c: c.hint(HOSTILE),
        lambda c: c.detail(HOSTILE),
        lambda c: c.kv("target", "untrusted [/] value"),
        lambda c: c.kv(HOSTILE, "value"),
        lambda c: c.rule(HOSTILE),
    ],
)
def test_hostile_content_never_crashes(c: Console, call) -> None:
    call(c)  # must not raise MarkupError


def test_content_is_shown_literally_not_interpreted(capsys: pytest.CaptureFixture[str]) -> None:
    plain_console = Console()
    plain_console.out.width = 200  # avoid line-wrap splitting the assertion string
    plain_console.warn("a [red]colored[/] warning")
    captured = capsys.readouterr()
    assert "[red]colored[/]" in captured.err, "markup must render as literal text, not color"


def test_untrusted_still_bypasses_escaping_for_multi_paragraph_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`untrusted()` intentionally differs: reviewer output shouldn't show backslash-escapes."""
    plain_console = Console()
    plain_console.untrusted("some `code` and a [not-markup] bracket")
    captured = capsys.readouterr()
    assert "\\[not-markup]" not in captured.out
