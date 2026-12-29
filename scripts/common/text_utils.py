"""Shared text processing utilities."""

from __future__ import annotations

import re

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    """Remove ANSI SGR color codes from text."""
    return _ANSI_ESCAPE_RE.sub("", text)


def compact_text(value: str, limit: int) -> str:
    """Collapse whitespace and truncate one human-facing text field."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


# What GitHub acts on in a comment, a pull request's description or a commit
# message: a Markdown link or image, a URL, a mention, an HTML tag, a comment,
# processing instruction or CDATA section (``<!--``, ``<?``, ``<![CDATA[``,
# which hide what follows from the rendered text), a character entity (which
# GitHub resolves before it looks for a mention: ``&#64;user``), and a
# closing keyword before an issue reference.
_LINK_RE = re.compile(r"!?\[([^\]\n]*)\]\(([^)\s]+)[^)\n]*\)")
_ACTIVE_RE = re.compile(
    r"(?P<scheme>\b[a-z][a-z0-9+.-]*:)(?=//)"
    r"|(?P<www>\bwww)(?=\.)"
    r"|(?<![A-Za-z0-9])(?P<at>@)(?=[A-Za-z0-9])"
    r"|(?P<tag><)(?=[A-Za-z/!?])"
    # A numeric entity breaks after its ``#`` (``&#<break>64;``): broken after the ``&``, its ``#64`` would link issue 64.
    r"|(?P<entity>&#?)(?=[A-Za-z0-9])"
    # A link _LINK_RE does not read as one: a space before its destination, brackets in its text, or a
    # reference with its definition somewhere else.
    r"|(?P<text>\])(?=[(\[:])"
    r"|(?P<closes>\b(?:clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing)):?\s+(?:(?:[\w.-]+/[\w.-]+)?#|GH-))(?=\d)",
    re.IGNORECASE,
)
# Invisible, and enough to keep GitHub from reading what follows as part of the same token.
_BREAK = "\u200b"


def defused(text: str, *, rewrite_links: bool = True) -> str:
    """``text`` with nothing in it that GitHub acts on.

    For text an agent wrote from input anyone can write, such as an issue.
    Published as it is, a mention notifies someone, a link leads anywhere,
    and "fixes #12" in a pull request's description or a commit message
    closes that issue on merge. A zero-width space after the ``@``, the
    URL's scheme, a tag's or a comment's ``<``, an entity's ``&`` (or ``&#``), a link
    text's ``]`` or the reference's ``#`` leaves the text reading the same
    and GitHub with nothing to act on. No markup is added, so none can be
    played against the text's own:
    this holds inside a code span and outside one, wherever GitHub thinks
    the span ends.

    A link is rewritten as its text and its destination, unless
    ``rewrite_links`` is off: for text that holds code someone will run,
    where ``cb[i](x)`` is a call. It then keeps its brackets and gets the
    space after its ``]``.
    """
    if rewrite_links:
        text = _LINK_RE.sub(r"\1 (\2)", text)
    return _ACTIVE_RE.sub(lambda match: match[0] + _BREAK, text)


# ``#12`` on its own, which GitHub links to issue 12. ``defused`` leaves it: the agent may mean that issue.
_REFERENCE_RE = re.compile(r"(?<![\w/#&])#(?=\d)")


def unlinked(text: str) -> str:
    """``text`` with no ``#12`` that links issue 12: a zero-width space after the ``#``, as :func:`defused` puts.

    For a report made in private and what is written about it in public.
    Its ``#12`` is another private report; in public it would link an
    unrelated issue of the same number, and tell that issue's readers that
    a private report 12 exists. Whether ``#12`` is a report or the twelfth
    step cannot be told, so it is left to read as it does.
    """
    return _REFERENCE_RE.sub(f"#{_BREAK}", text)


# ``#1`` to ``#99`` on its own: in a log, the first node or the ninety-ninth client far more often than an issue.
_COUNT_RE = re.compile(r"(?<![\w/#&%])#(?=(\d{1,2})(?!\w))")


def counts_unlinked(text: str, referred: frozenset[int] = frozenset()) -> str:
    """``text`` with no ``#1`` that links issue 1 where it only counts something, as "node #1" does.

    A test's log numbers its nodes, clients and replicas with a hash sign,
    and an agent that explains the failure repeats them: published, each
    links the issue of that number, and tells its readers of a change that
    has nothing to do with them. A number of one or two digits is left as a
    link only when it is in ``referred``, the numbers the task itself is
    about. Larger ones are left as they are: the agent may mean that issue
    (:func:`defused`).
    """
    return _COUNT_RE.sub(lambda match: "#" if int(match[1]) in referred else f"#{_BREAK}", text)


def undefused(text: str) -> str:
    """``text`` without the breaks :func:`defused` put in it, for where it is shown as code that nothing acts on.

    A link it rewrote stays rewritten, and what it took out is not put back.
    """
    return text.replace(_BREAK, "")
