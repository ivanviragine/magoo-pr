"""Render review Markdown for the browser without executing HTML or loading images."""

from __future__ import annotations

import re
from collections.abc import Sequence
from html import escape

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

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


class _ReviewRenderer(RendererHTML):
    def text(self, tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType) -> str:
        # Annotate generated fields only at line boundaries. Leave code, URLs,
        # inline formatting and the stored Markdown completely intact.
        if env.get("artifact") and (idx == 0 or tokens[idx - 1].type in ("softbreak", "hardbreak")):
            text = tokens[idx].content
            if match := _FIELD.match(text):
                name = "Origin:" if match[1] == "Introduced" else match[0]
                label = f"<strong class='field-name'>{name}</strong>"
                value = text[match.end() :]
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


def render_markdown(source: str, *, artifact: bool = False) -> str:
    return f"<div class='markdown'>{_PARSER.render(source, dict(artifact=artifact))}</div>"
