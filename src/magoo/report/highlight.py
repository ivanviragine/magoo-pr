"""Local syntax colors for code blocks, without running code or emitting inline styles."""

from __future__ import annotations

import re
from html import escape

from pygments.lexers import get_lexer_by_name
from pygments.token import Comment, Generic, Keyword, Name, Number, Operator, String

# Only select known built-in lexers. Never guess from the body of a review or
# pass user-provided options, filenames or arbitrary plugin names to Pygments.
_LANGUAGES = {
    "python": "py python3 py3 pyi",
    "javascript": "js mjs cjs",
    "typescript": "ts mts cts",
    "jsx": "",
    "tsx": "",
    "json": "jsonl",
    "yaml": "yml",
    "toml": "",
    "ini": "cfg",
    "html": "htm",
    "css": "",
    "xml": "svg",
    "bash": "shell sh zsh",
    "powershell": "ps1 pwsh",
    "docker": "dockerfile",
    "sql": "",
    "go": "golang",
    "rust": "rs",
    "java": "",
    "kotlin": "kt kts",
    "swift": "",
    "ruby": "rb",
    "php": "",
    "c": "h",
    "cpp": "c++ cc cxx hpp",
    "csharp": "cs c#",
    "scala": "",
    "lua": "",
    "dart": "",
    "diff": "patch",
}
_ALIASES = {key: lang for lang, names in _LANGUAGES.items() for key in [lang, *names.split()]}
_COLORS = {
    Keyword: "keyword",
    Name.Builtin: "builtin",
    Name.Class: "type",
    Name.Decorator: "type",
    Name.Function: "function",
    Name.Tag: "keyword",
    Name.Attribute: "attribute",
    Name.Constant: "literal",
    Name.Variable: "variable",
    Number: "literal",
    String: "string",
    String.Escape: "literal",
    Comment: "comment",
    Operator: "operator",
    Generic.Inserted: "inserted",
    Generic.Deleted: "deleted",
    Generic.Subheading: "function",
}


def highlight_code(source: str, language: str, location: str = "") -> str | None:
    """Return an escaped block, or leave unsupported and oversized fences to Markdown."""
    if not source or len(source) > 16_384 or any(len(s) > 1_024 for s in source.splitlines()):
        return None
    suggestion = language == "suggestion"
    if suggestion or language == "excerpt":
        filename = re.sub(r":\d+(?:-\d+)?$", "", location).rsplit("/", 1)[-1]
        language = filename.rsplit(".", 1)[-1].lower()
    canonical = _ALIASES.get(language)
    if canonical is None:
        return None
    parts = []
    offset = 0
    try:
        lexer = get_lexer_by_name(canonical)
        for _, kind, value in lexer.get_tokens_unprocessed(source):
            # A display aid must never silently rewrite the snippet.
            if not source.startswith(value, offset):
                return None
            offset += len(value)
            tone = next((_COLORS[t] for t in reversed(kind.split()) if t in _COLORS), None)
            text = escape(value, quote=False)
            parts.append(
                f'<span class="syn-{tone}">{text}</span>' if tone and value.strip() else text
            )
    except Exception:
        # Invalid/incomplete snippets must not stop report generation.
        return None
    if offset != len(source):
        return None
    label = ("Suggestion · " if suggestion else "") + lexer.name
    css = "suggestion" if suggestion else canonical
    return (
        f'<pre class="syntax" tabindex="0" aria-label="{escape(label)}" '
        f'data-language="{escape(label)}"><code class="language-{css}">'
        f"{''.join(parts)}</code></pre>\n"
    )
