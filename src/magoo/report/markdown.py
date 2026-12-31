"""Render review Markdown for the browser without executing HTML or loading images."""

from __future__ import annotations

import re
from collections.abc import Sequence
from html import escape

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.rules_block import StateBlock
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

from magoo.report.badges import confidence_badge, reviewer_badge
from magoo.report.highlight import highlight_code

_EVIDENCE = {
    "Evidence": "blue",
    "Code evidence": "teal",
    "CI evidence": "violet",
    "Quote": "gold",
    "Missing snapshot": "red",
}

_FIELD = re.compile(
    r"^(Priority|Severity|Confidence|Introduced|File|Reviewer|Evidence|Code evidence|CI evidence|"
    r"Quote|Why|Impact|Action|Verdict|Challenge|Plausibility|Dominance|Specificity|"
    r"Status|Missing snapshot):"
)
_VERDICT = re.compile(r"^([A-Z]+[0-9]+) — (confirmed|refuted|unconfirmed)(?: \((P[0-3])\))?:")
_TAGS = {
    "confirmed": "decision",
    "refuted": "ok",
    "unresolved": "warn",
    "introduced": "warn",
    "worsened": "warn",
    "pre-existing": "neutral",
    "resolved": "ok",
    "open": "warn",
    "unconfirmed": "warn",
    "Blocker": "p0",
    "Major": "p1",
    "Minor": "p2",
    "Nit": "p3",
    **{f"P{i}": f"p{i}" for i in range(4)},
}


def _tag(value: str) -> str:
    if tone := _TAGS.get(value):
        return f"<span class='chip {tone}'>{escape(value)}</span>"
    return escape(value)


def _confidence(value: str) -> str:
    if match := re.fullmatch(r"\s*(100|[1-9]?[0-9])%?\s*", value):
        return " " + confidence_badge(int(match[1]))
    return escape(value)


def _line_start(tokens: Sequence[Token], idx: int) -> bool:
    return idx == 0 or tokens[idx - 1].type in ("softbreak", "hardbreak")


def _bold_field(tokens: Sequence[Token], idx: int) -> str:
    """Recognize a generated **Label:** at the beginning of a line."""
    if (
        2 <= idx < len(tokens) - 1
        and tokens[idx + 1].type == "strong_close"
        and tokens[idx - 1].type == "strong_open"
        and tokens[idx - 2].type == "text"
        and not tokens[idx - 2].content
        and _line_start(tokens, idx - 2)
    ):
        return tokens[idx].content
    return ""


_REFERENCE = re.compile(r"`([^`\n]+:\d+-\d+)` \(`([^`]*)`\)")


def _code_evidence(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """Preserve indentation in generated path/excerpt pairs before inline code folds it."""
    prefix = "Code evidence: "
    pos = state.bMarks[start]
    if not state.env.get("artifact") or not state.src.startswith(prefix, pos):
        return False
    pos += len(prefix)
    refs = []
    limit = state.eMarks[end - 1]
    while match := _REFERENCE.match(state.src, pos, limit):
        refs.append(match.groups())
        pos = match.end()
        if pos == limit or state.src[pos] == "\n":
            if not silent:
                state.push("code_evidence", "", 0).meta["refs"] = refs
                state.line = start + 1 + state.src.count("\n", state.bMarks[start], pos)
            return True
        if not state.src.startswith("; ", pos):
            break
        pos += 2
    return False


class _ReviewRenderer(RendererHTML):
    def code_evidence(
        self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
    ) -> str:
        parts = ["<strong class='field-name evidence tone-teal'>Code evidence:</strong>"]
        for location, source in tokens[idx].meta["refs"]:
            parts.append(f"<p><code>{escape(location)}</code></p>")
            parts.append(
                highlight_code(source, "excerpt", location)
                or f"<pre><code>{escape(source)}</code></pre>"
            )
        return "".join(parts)

    def fence(self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType) -> str:
        info = tokens[idx].info.split(maxsplit=1)
        if info:
            block = highlight_code(tokens[idx].content, info[0].casefold(), env.get("location", ""))
            if block:
                return block
        return super().fence(tokens, idx, options, env)

    def code_inline(
        self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
    ) -> str:
        if env.get("artifact") and idx:
            previous = tokens[idx - 1].content
            if _line_start(tokens, idx - 1) and previous in ("Reviewer: ", "Seat: "):
                return reviewer_badge(tokens[idx].content)
            if previous == " " and _bold_field(tokens, idx - 3) == "Anchor:":
                env["location"] = tokens[idx].content
        return super().code_inline(tokens, idx, options, env)

    def heading_open(
        self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
    ) -> str:
        if env.get("artifact"):
            env.pop("location", None)
        return self.renderToken(tokens, idx, options, env)

    def text(self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType) -> str:
        # Annotate generated fields only at line boundaries. Leave code, URLs,
        # inline formatting and the stored Markdown completely intact.
        text = tokens[idx].content
        line_end = idx + 1 == len(tokens) or tokens[idx + 1].type in ("softbreak", "hardbreak")
        if env.get("artifact") and line_end and _bold_field(tokens, idx - 2) == "Confidence:":
            return _confidence(text)
        if (
            env.get("deep_review")
            and _bold_field(tokens, idx) == text
            and re.fullmatch(r"[\w.-]+:", text)
        ):
            return reviewer_badge(text[:-1]) + ":"
        if env.get("artifact") and _line_start(tokens, idx):
            if match := _FIELD.match(text):
                name = "Origin:" if match[1] == "Introduced" else match[0]
                tone = _EVIDENCE.get(match[1])
                css = f"field-name evidence tone-{tone}" if tone else "field-name"
                label = f"<strong class='{css}'>{name}</strong>"
                value = text[match.end() :]
                if match[1] == "Confidence" and line_end:
                    return label + _confidence(value)
                if match[1] in ("Priority", "Severity", "Verdict", "Introduced", "Status"):
                    return label + " " + _tag(value.strip())
                return label + escape(value)
            if match := _VERDICT.match(text):
                priority = f" ({_tag(match[3])})" if match[3] else ""
                return f"<strong>{match[1]}</strong> — {_tag(match[2])}{priority}:" + escape(
                    text[match.end() :]
                )
        return super().text(tokens, idx, options, env)

    def softbreak(
        self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
    ) -> str:
        if env.get("artifact") and idx + 1 < len(tokens):
            following = tokens[idx + 1]
            if following.type == "text" and _FIELD.match(following.content):
                return "<span class='field-break'></span>"
        return super().softbreak(tokens, idx, options, env)

    def link_open(
        self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
    ) -> str:
        token = tokens[idx]
        href = str(token.attrGet("href") or "")
        if href.lower().startswith(("https://", "http://")):
            token.attrSet("target", "_blank")
            token.attrSet("rel", "noopener noreferrer")
        elif not href.startswith("#"):
            token.attrs.pop("href", None)
        return self.renderToken(tokens, idx, options, env)

    def image(self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType) -> str:
        return escape(self.renderInlineAsText(tokens[idx].children, options, env))

    def td_open(self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType) -> str:
        # The table rule emits inline styles, which the report's CSP blocks.
        token = tokens[idx]
        align = token.attrs.pop("style", None)
        if align in ("text-align:left", "text-align:center", "text-align:right"):
            token.attrSet("class", f"align-{str(align).removeprefix('text-align:')}")
        return self.renderToken(tokens, idx, options, env)

    th_open = td_open


_PARSER = MarkdownIt(
    "commonmark", {"html": False, "breaks": True}, renderer_cls=_ReviewRenderer
).enable(("table", "strikethrough"))


_PARSER.block.ruler.before("fence", "code_evidence", _code_evidence, {"alt": ["paragraph"]})


def render_markdown(source: str, *, artifact: bool = False, location: str = "") -> str:
    env = dict(
        artifact=artifact,
        location=location,
        deep_review=artifact and source.startswith("# Deep Review\n"),
    )
    return f"<div class='markdown'>{_PARSER.render(source, env)}</div>"
