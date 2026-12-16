"""What a review target is.

A target answers four questions, and nothing else:

1. **What changed?** — a unified diff, for the blind baseline pass.
2. **Where do I stand to look at it?** — a git ref the sandbox checks out.
3. **What does the author claim it does?** — title/body/commits, the intent to
   test the diff against.
4. **Which repository tree may configure it?** — an immutable trusted revision.

Keeping targets this thin is what lets ``pr``, ``local``, ``branch`` and
``stash`` share one review pipeline: each resolves differently, but downstream
code only ever sees a :class:`ReviewTarget`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from magoo.targets.ci import CISnapshot


@dataclass(frozen=True, slots=True)
class TrustedSource:
    """Immutable repository tree allowed to configure a review.

    The candidate checkout is deliberately absent from this contract.  A
    target resolves moving refs once, then names the exact commit whose
    repository-owned configuration and review context may be trusted.
    """

    revision: str
    description: str


@dataclass(slots=True)
class UntrackedSnapshot:
    """Immutable contents of one untracked file captured for a local review.

    A path back into the user's working tree is not a snapshot: it can change
    between target resolution and sandbox materialization. Keeping bytes here
    makes the rendered diff and the file the reviewer opens the same version.
    """

    relative_path: Path
    data: bytes
    mode: int


@dataclass(slots=True)
class TargetOmission:
    """A relevant input deliberately not materialized into the sandbox."""

    relative_path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class PullRequestIdentity:
    """Immutable identity required to deliver one reviewed PR snapshot.

    A PR number belongs to one base repository on one GitHub host, while its
    branch and commit may live in a fork. Keeping these values together prevents
    delivery from accidentally combining the fork's repository with the base
    repository's PR number, querying the wrong GitHub host, or posting against
    a head/base comparison that was not reviewed.
    """

    number: int
    base_nwo: str
    reviewed_head_sha: str
    reviewed_base_sha: str
    hostname: str = "github.com"
    comparison_base_sha: str | None = None


@dataclass(slots=True)
class ReviewTarget:
    """A resolved, reviewable set of changes."""

    kind: str
    """``pr`` | ``local`` | ``branch`` | ``stash`` — used for labelling and slugs."""

    label: str
    """Human-facing name, e.g. ``#2469`` or ``feat/retry-backoff``."""

    slug: str
    """Filesystem-safe identifier for the run directory."""

    diff: str
    """Unified diff of the change. May be empty — callers must check."""

    checkout_ref: str
    """Ref the sandbox checks out. The diff is *applied on top* when
    :attr:`patch` is set (local/stash), and already present otherwise."""

    trusted_source: TrustedSource
    """Pinned tree from which project configuration and context may be read."""

    patch: bytes | None = None
    """Raw patch to apply inside the sandbox, for targets whose changes are not yet
    committed anywhere. ``None`` means the checkout already contains them."""

    untracked: list[UntrackedSnapshot] = field(default_factory=list)
    """Immutable untracked files to materialize into the sandbox. A diff never
    contains these, and brand-new files are often the riskiest part of a change.
    """

    omissions: list[TargetOmission] = field(default_factory=list)
    """Relevant target inputs excluded under an explicit safety/resource policy.
    They are never silent: the prompt, saved diff and result metadata disclose
    them so an incomplete review cannot look complete."""

    base: str = ""
    """Base ref the change is measured against."""

    intent: str = ""
    """What the author says this does — PR body, commit messages, or both."""

    files: list[str] = field(default_factory=list)
    """Paths touched, for the run summary."""

    cross_repository: bool = False
    """The PR has a different repository identity from the launch checkout."""

    pull_request: PullRequestIdentity | None = None
    """Typed delivery identity for PR targets. Other target kinds leave it unset."""

    ci_snapshot: CISnapshot | None = None
    """Commit-pinned existing CI results captured read-only for the reviewed revision."""

    metadata: dict[str, str] = field(default_factory=dict)
    """Non-delivery target details used for diagnostics and tests."""

    def is_empty(self) -> bool:
        """True when there is nothing to review."""
        return not self.diff.strip() and not self.untracked and not self.omissions
