"""Shared text processing utilities."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator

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
#
# _LINK_RE also takes what only opens as a link, with no third group, so that a line is read once however many of
# them it holds: no other ``[`` before the same ``]`` opens a link either, nor anything after a ``](`` with no ``)``
# behind it on the line.
_LINK_RE = re.compile(r"!?\[([^\]\n]*)(?:\]\(([^)\s]+)[^)\n]*(\))?)?")
_ACTIVE_RE = re.compile(
    # From the start of a run of a scheme's characters, so that a long run is read once.
    r"(?P<scheme>(?<![a-z0-9+.-])[a-z0-9+.-]+:)(?=//)"
    # Not by a word's boundary, here and below: the underscore of ``_emphasis_`` is a word's character.
    r"|(?P<www>(?<![A-Za-z0-9])www)(?=\.)"
    r"|(?<![A-Za-z0-9])(?P<at>@)(?=[A-Za-z0-9])"
    r"|(?P<tag><)(?=[A-Za-z/!?])"
    # A numeric entity breaks after its ``#`` (``&#<break>64;``): broken after the ``&``, its ``#64`` would link issue 64.
    r"|(?P<entity>&#?)(?=[A-Za-z0-9])"
    # A link _LINK_RE does not read as one: a space before its destination, brackets in its text, or a
    # reference with its definition somewhere else.
    r"|(?P<text>\])(?=[(\[:])"
    r"|(?P<closes>(?<![A-Za-z0-9])(?:clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing)):?\s+(?:(?:[\w.-]+/[\w.-]+)?#|GH-))(?=\d)",
    re.IGNORECASE,
)
_SITE_RE = re.compile(r"^www(?=\.)", re.IGNORECASE)
# Invisible, and enough to keep GitHub from reading what follows as part of the same token.
_BREAK = "\u200b"

# A pointer to Redis's sources: a reference to one of its repositories (``redis/redis#123``), or a URL into
# them or its sites. Valkey forked from Redis, and those who work on Valkey do not read what Redis has
# published since: nothing the bot writes points there, whatever the text it was handed did. The commit a
# change came from is named by its hash in Valkey's own history.
_REDIS_OWNER = r"(?:redis(?:labs[a-z0-9]*|json|bloom|timeseries|graph|ai|gears|-stack)?|redisearch)"
# Where a name ends, whether or not the underscore of ``_emphasis_`` is behind it.
_NAME_ENDS = r"(?!_*[a-z0-9-]|\.\w)"
# A path's name goes on where a repository's ends: ``redis/redis.conf``, ``redis/redis_6379.conf``, ``redis/redis*.conf``,
# ``redis/redis/src``. The ``*`` or ``_`` that closes emphasis has none of these behind it.
_NO_PATH = r"(?![*_]*(?:[a-z0-9/-]|\.\w))"
# A reference is complete in itself: it alone is replaced, whatever it is glued to.
_REDIS_REFERENCE_RE = re.compile(
    r"(?<![a-z0-9/.-])(?:"
    # A repository of its organisations, or where the project used to live, with what it refers to.
    rf"(?:{_REDIS_OWNER}/[\w.-]+|antirez/redis)(?:#{_BREAK}?\d[a-z0-9]*|@{_BREAK}?(?:sha\d+:)?[\w.-]*[a-z0-9])"
    # Its main repository, with a path of GitHub's under it.
    r"|(?:redis|antirez)/redis/(?:pulls?|issues|commits?|compare|blob|tree|raw|releases|tags|actions|discussions|security|wiki)"
    rf"{_NAME_ENDS}(?:[/#][\w./#-]*[a-z0-9])?"
    # Or by its bare name, both halves in the same case: "redis/Redis" is two ways to write the word.
    rf"|(?:(?:redis|antirez)/redis\.git|(?-i:redis/redis|Redis/Redis|REDIS/REDIS)|antirez/redis){_NO_PATH}"
    r")",
    re.IGNORECASE,
)
# A URL is replaced whole, to where it ends.
_REDIS_URL_RE = re.compile(
    rf"github(?:usercontent)?{_BREAK}?\.com[:/](?:(?:repos|orgs)/)?(?:{_REDIS_OWNER}|antirez/redis)(?!_*[a-z0-9-])"
    # Any other host with the main repository in its path: one after a scheme, or a name that ends as those of hosts
    # do. Not Valkey's own, nor a file's path: ``x.tcl/redis/redis``, ``~/.config/redis/redis.conf``.
    rf"|(?::{_BREAK}?//[\w.@-]+|(?<![\w./@-])(?://)?[\w.@-]+\.(?:com|org|net|io|dev|co|cn|aws))(?<!valkey\.io)(?::\d+)?/"
    rf"(?:[\w.@-]+/)*(?:redis|antirez)/redis(?:\.git)?{_NAME_ENDS}"
    # Its sites, under any name of theirs, and not an address at one of them.
    rf"|(?:(?<![\w.-])(?<!www{_BREAK})(?<![a-z0-9]@)|(?<=www{_BREAK}\.)(?<![a-z0-9]@www{_BREAK}\.)|//[^/@]*@)[._]*(?:[a-z0-9-][\w-]*\.)*"
    rf"(?:redis\.(?:io|com)|redislabs\.com|{_REDIS_OWNER}\.github\.io){_NAME_ENDS}",
    re.IGNORECASE,
)
_REDIS_SOURCE_REMOVED = "(reference removed)"
# What a URL is read from: a run of text with no space, bracket, quote, pipe or comma in it.
_TOKEN = r"[^\s()\[\]<>\"'`|,;]"
_TOKEN_RE = re.compile(f"{_TOKEN}+")
# One left in brackets of its own, after a word: "0123abc (redis/redis#123)" reads "0123abc", and so does
# "0123abc (redis/redis#123 (https://github.com/redis/redis/pull/123))". Not with more glued on behind them, which
# would then join the word before them, into another pointer it may be.
_ALONE = rf"[ \t]\([ \t]*{re.escape(_REDIS_SOURCE_REMOVED)}"
_REDIS_SOURCE_ALONE_RE = re.compile(rf"(?<=[^\s(]){_ALONE}(?:{_ALONE}[ \t]*\))*[ \t]*\)(?!{_TOKEN}*\w)")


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

    A pointer to Redis's sources is taken out (:func:`without_redis_sources`).
    """
    text = without_redis_sources(text)
    if rewrite_links:
        # The mark a pointer left is no destination, though it reads as one right behind a ``]``.
        text = _LINK_RE.sub(
            lambda link: f"{link[1]} ({link[2]})" if link[3] and not link[0].endswith(_REDIS_SOURCE_REMOVED) else link[0],
            text,
        )
    # A scheme's characters are a site's too: ``www.evil.example://`` links as one.
    return _ACTIVE_RE.sub(lambda match: _SITE_RE.sub(rf"\g<0>{_BREAK}", match[0]) + _BREAK, text)


def _redis_sources_in(text: str) -> Iterator[str]:
    """Every pointer to Redis's sources in ``text``, in order: a URL with what is glued to it, a reference by itself."""
    for token in _TOKEN_RE.findall(text):
        yield from [token] if _REDIS_URL_RE.search(token) else _REDIS_REFERENCE_RE.findall(token)


def redis_source_in(text: str) -> str:
    """The first pointer to Redis's sources in ``text``, or "": a URL with what is glued to it, a full stop say."""
    return next(_redis_sources_in(text), "")


def without_redis_sources(text: str) -> str:
    """``text`` with no pointer to Redis's sources: no reference to its repositories, no URL into them or its sites.

    Each is replaced by ``(reference removed)``, so that the sentence still
    reads and does not look as if nothing was there: a URL to where it ends,
    less the emphasis around it and the full stop of the sentence it ends,
    and a reference by itself, whatever it is glued to. One in brackets of
    its own after a word goes with them, and a Markdown link there keeps its
    text and loses where it led. The word Redis is left: it is what Valkey is
    compatible with.

    Missed: what names no repository (``redis#1234``, "Redis PR 1234"); an
    organisation ``_REDIS_OWNER`` does not list; a repository other than the
    main one by its bare name (``redis/hiredis``) or on another host than
    GitHub; the main one by its bare name in two cases ("Redis/redis"), which
    reads as the word written twice, and on a host that has no scheme before
    it and an ending the rule does not know.

    Replaced though it is none: a relative path that reads as the main
    repository's name (``cd redis/redis && make``, ``redis/redis*``), and an
    npm package with its version (``@redis/client@1.5``).
    """
    def named(link: re.Match[str]) -> str:
        return (link[1] or _REDIS_SOURCE_REMOVED) if link[3] and redis_source_in(link[2]) else link[0]

    def removed(token: re.Match[str]) -> str:
        if not _REDIS_URL_RE.search(token[0]):
            return token[0]
        emphasis = token[0][:-len(token[0].lstrip("*_"))]
        return emphasis + _REDIS_SOURCE_REMOVED + token[0][len(token[0].rstrip("*_.:!?")):]

    text = _REDIS_REFERENCE_RE.sub(_REDIS_SOURCE_REMOVED, _TOKEN_RE.sub(removed, _LINK_RE.sub(named, text)))
    return _REDIS_SOURCE_ALONE_RE.sub("", text)


def redis_source_added_by(patch: str) -> str:
    """The pointer to Redis's sources that ``patch`` adds to a file, or "".

    By how many it adds to each file and takes out of it: a file may come
    out with no more of them than it went in with. A line the repository
    had, moved, indented again or with its version changed, is then not the
    patch's.
    """
    def new(added: Counter[str], taken: Counter[str]) -> str:
        return next(iter(added - taken)) if added.total() > taken.total() else ""

    added, taken, in_hunk = Counter[str](), Counter[str](), False
    lines = patch.splitlines()
    for line, below in zip(lines, [*lines[1:], ""]):
        # The next file starts at its ``diff --git`` line or, in a patch written without them, at a ``---`` line with
        # its ``+++`` line right below it.
        if line.startswith("diff --git ") or (line.startswith("--- ") and below.startswith("+++ ")):
            in_hunk = False
        if line.startswith("diff --git ") or (not in_hunk and line.startswith(("+++ ", "--- "))):
            if new(added, taken):
                return new(added, taken)
            added, taken = Counter(), Counter()
        elif line.startswith("@@"):
            in_hunk = True
        elif line[:1] in ("+", "-"):
            (added if line[0] == "+" else taken).update(_redis_sources_in(line[1:]))
    return new(added, taken)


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
