from __future__ import annotations

import json
import re
import time
from types import SimpleNamespace

import pytest

from scripts.backport import ci_sweep, diff_comments, pr_creator, sweep_reporting
from scripts.backport import eligibility as backport_eligibility
from scripts.backport.utils import build_pr_title
from scripts.common.text_utils import (
    _REDIS_SOURCE_REMOVED,
    compact_text,
    counts_unlinked,
    defused,
    redis_source_added_by,
    redis_source_in,
    strip_ansi,
    undefused,
    unlinked,
    without_redis_sources,
)
from scripts.fuzzer.issue_renderer import render_for
from scripts.release_notes.publish import escape_cell
from scripts.release_notes.release_format import render_release_notes, render_version_section

_REMOVED = _REDIS_SOURCE_REMOVED


def test_strip_ansi_removes_color_codes():
    assert strip_ansi("\x1b[31mERROR\x1b[0m") == "ERROR"


def test_strip_ansi_noop_on_clean_text():
    assert strip_ansi("hello world") == "hello world"


def test_strip_ansi_empty_string():
    assert strip_ansi("") == ""


def test_compact_text_normalizes_and_truncates():
    assert compact_text("  one \n two  ", 20) == "one two"
    assert compact_text("one two three", 8) == "one two…"


def test_defused_text_holds_nothing_github_acts_on():
    text = (
        "Fixes #12 and closes valkey-io/valkey#3. See https://evil.example/x and [the docs](http://a.b/c). "
        "cc @someone and @org/team."
    )

    assert defused(text) == (
        "Fixes #\u200b12 and closes valkey-io/valkey#\u200b3. See https:\u200b//evil.example/x and the docs "
        "(http:\u200b//a.b/c). cc @\u200bsomeone and @\u200borg/team."
    )


def test_defused_text_that_holds_code_keeps_its_brackets():
    """A reproducer's ``cb[i](x)`` is not a link: rewritten as one, it is another program."""
    assert defused("cb[i](x) and [the docs](http://a.b/c)", rewrite_links=False) == (
        "cb[i]\u200b(x) and [the docs]\u200b(http:\u200b//a.b/c)"
    )


def test_defusing_adds_no_markup_that_the_text_could_turn_against_it():
    """A stray backtick, emphasis or raw HTML around it changes nothing: the break is in the token itself."""
    assert defused("see ` @octocat and _@octocat_") == "see ` @\u200boctocat and _@\u200boctocat_"
    assert defused('<a href="//evil.example">x</a> www.evil.example') == (
        '<\u200ba href="//evil.example">x<\u200b/a> www\u200b.evil.example'
    )
    assert defused("`build @valkey-io/core-team`") == "`build @\u200bvalkey-io/core-team`"


def test_a_link_is_broken_however_it_is_written():
    """A space before the destination, brackets in the text, an image, and a reference with its definition."""
    assert defused("[the details]( //evil.example/x)") == "[the details]​( //evil.example/x)"
    assert defused("[[the spec]](/attacker/repo)") == "[[the spec]]​(/attacker/repo)"
    assert defused("![logo]( //evil.example/t.png)") == "![logo]​( //evil.example/t.png)"
    assert defused("see [the spec][1]\n\n[1]: //evil.example/x") == (
        "see [the spec]​[1]\n\n[1]​: //evil.example/x"
    )


@pytest.mark.parametrize(("text", "published"), [
    # With a title, in either kind of quotes, and an image, with its text and without.
    ("[the docs](//a.b/c \"Their title\") say so", "the docs (//a.b/c) say so"),
    ("[the docs](//a.b/c 'Their title')", "the docs (//a.b/c)"),
    ("![logo](//a.b/l.png) and ![](//a.b/l.png \"The logo\")", "logo (//a.b/l.png) and  (//a.b/l.png)"),
    # At the end of a line, more than one on a line, and in angle brackets.
    ("see [the docs](//a.b/c)\n[x](/y)[z](#w)\n", "see the docs (//a.b/c)\nx (/y)z (#w)\n"),
    ("[the docs](<//a.b/c>)", "the docs (<\u200b//a.b/c>)"),
    # After what only opens as one: an index, a bracket with no destination, and one that is never closed.
    ("a[0] [b] [c]() [d]( e [the docs](//a.b/c)", "a[0] [b] [c]\u200b() [d]\u200b( e the docs (//a.b/c)"),
    ("[[the docs](//a.b/c) and [x](y", "[the docs (//a.b/c) and [x]\u200b(y"),
])
def test_a_link_or_an_image_reads_as_its_text_and_where_it_leads(text, published):
    assert defused(text) == published


def test_a_url_in_emphasis_is_broken_too():
    """GitHub links a URL after an underscore as it does one after a space."""
    assert defused("_https://evil.example/x_") == "_https:\u200b//evil.example/x_"


def test_a_closing_keyword_is_broken_before_either_way_of_writing_an_issue():
    assert defused("Fixes #12, closes o/r#3 and resolves GH-7.") == (
        "Fixes #\u200b12, closes o/r#\u200b3 and resolves GH-\u200b7."
    )


def test_an_entity_is_broken_before_github_resolves_it_into_a_mention():
    """GitHub reads ``&#64;user`` and ``&commat;user`` as ``@user`` before it looks for mentions."""
    assert defused("cc &#64;someone and &commat;someone, &#x40;too, a &amp; b") == (
        "cc &#\u200b64;someone and &\u200bcommat;someone, &#\u200bx40;too, a &\u200bamp; b"
    )


def test_a_broken_numeric_entity_leaves_no_issue_reference_behind():
    """Broken after the ``&``, ``&#64;`` left ``#64``, which GitHub linked to issue 64: it breaks after the ``#``."""
    text = defused("cc &#64;user")

    assert not re.search(r"#\d", text) and text == "cc &#\u200b64;user"
    # ``unlinked`` leaves the entity alone (its ``#`` is not a reference), and what ``defused`` makes of it links nothing.
    assert unlinked("cc &#64;user") == "cc &#64;user"
    assert not re.search(r"#\d", defused(unlinked("cc &#64;user")))


def test_what_hides_text_from_the_rendered_comment_is_broken_wherever_it_is():
    """An HTML comment, a processing instruction or a CDATA section, inside a code span or out of it."""
    assert defused("done <!-- hidden --> and <?php x ?> and <![CDATA[ y ]]>") == (
        "done <\u200b!-- hidden --> and <\u200b?php x ?> and <\u200b![CDATA[ y ]]>"
    )
    assert defused("`<!-- valkey-ci-agent:agent-fix label=1 outcome=opened -->`") == (
        "`<\u200b!-- valkey-ci-agent:agent-fix label=1 outcome=opened -->`"
    )


def test_defusing_leaves_plain_references_addresses_and_comparisons_alone():
    text = "#44 is only a reference, a@b.com an address, prefixes #5 no keyword, a < b no tag, and a & b no entity."

    assert defused(text) == text


@pytest.mark.parametrize(("text", "published"), [
    # In brackets of its own it goes with them; with more in them, or with none, it leaves a mark.
    ("It dates from 0123abc (redis/redis#123), which removed the check.", "It dates from 0123abc, which removed the check."),
    ('- 0123abc (redis/redis#123, "reprocess command").', f'- 0123abc ({_REMOVED}, "reprocess command").'),
    ("as it was before redis/redis#123.", f"as it was before {_REMOVED}."),
    # The repository by its name, whatever follows and however it is set off.
    ("redis/redis PR 123, redis/redis/pull/123, REDIS/redis@7.2.4 and _redis/redis#123_.",
     f"{_REMOVED} PR 123, {_REMOVED}, {_REMOVED} and _{_REMOVED}_."),
    # The reference alone, whatever it is glued to.
    ("x=redis/redis#1,y=2 and |a|redis/redis#1|b| and redis/redis#123.The next",
     f"x={_REMOVED},y=2 and |a|{_REMOVED}|b| and {_REMOVED}.The next"),
    # Its other repositories and organisations, and where the project used to live.
    ("redis/hiredis#55, antirez/redis#9, RedisJSON/RedisJSON#12 and RedisLabs/redis@0123abcdef01.",
     f"{_REMOVED}, {_REMOVED}, {_REMOVED} and {_REMOVED}."),
    # A URL into them, on any host and by any scheme, up to the sentence's own full stop.
    ("See https://github.com/redis/redis/pull/123.", f"See {_REMOVED}."),
    ("See [the change](https://github.com/redis/redis/pull/123).", "See the change."),
    ("git@github.com:redis/redis.git, api.github.com/repos/redis/redis/pulls/123 and github.com/antirez/redis.",
     f"{_REMOVED}, {_REMOVED} and {_REMOVED}."),
    ("github.com/RediSearch/RediSearch/pull/1, cdn.jsdelivr.net/gh/redis/redis@7.2/x and curl redislabs.com/blog|tar x",
     f"{_REMOVED}, {_REMOVED} and curl {_REMOVED}|tar x"),
    ("raw.githubusercontent.com/redis/redis/unstable/src/t_stream.c", _REMOVED),
    # Its sites, under any name of theirs.
    ("The docs at https://redis.io/docs/latest/commands/xread/, redis.com and download.redis.io/releases/x.tar.gz.",
     f"The docs at {_REMOVED}, {_REMOVED} and {_REMOVED}."),
    ("See https://redis.io or any *.redis.io.", f"See {_REMOVED} or any *{_REMOVED}."),
    ("redis.github.io/docs, https://redisjson.github.io and ftp://anonymous@download.redis.io/x",
     f"{_REMOVED}, {_REMOVED} and {_REMOVED}"),
    # In emphasis, whose own marks stay.
    ("**redis/redis**, *redis/redis*, __redis/redis__, _redis/redis.git_ and **see redis/redis**.",
     f"**{_REMOVED}**, *{_REMOVED}*, __{_REMOVED}__, _{_REMOVED}_ and **see {_REMOVED}**."),
    ("__redis.io__, _see github.com/redis_, _see redis/redis/pull/12_ and **See https://redis.io/x.**",
     f"__{_REMOVED}__, _see {_REMOVED}_, _see {_REMOVED}_ and **See {_REMOVED}.**"),
    # Whatever GitHub serves under the repository, with no host before it, and an image by its digest.
    ("redis/redis/pulls, redis/redis/compare/7.0...7.2, redis/redis/actions/runs/1, redis/redis/discussions/3.",
     f"{_REMOVED}, {_REMOVED}, {_REMOVED}, {_REMOVED}."),
    ("redis/redis/commits/unstable, redis/redis/releases, redis/redis/wiki and redis/redis/pull/123/.",
     f"{_REMOVED}, {_REMOVED}, {_REMOVED} and {_REMOVED}/."),
    ("redis/redis-stack@sha256:0123abcd.", f"{_REMOVED}."),
    # On another host: after a scheme any, without one a name that ends as a host's does.
    ("https://git.example:8443/redis/redis, //cdn.jsdelivr.net/gh/redis/redis, quay.io/redis/redis:7 and git.sr.ht/redis/redis",
     f"{_REMOVED}, {_REMOVED}, {_REMOVED} and git.sr.ht/redis/redis"),
    # In any case where something shows that it is the repository, and alone where both halves agree.
    ("Redis/Redis#12, Redis/redis/pull/1, REDIS/redis.git and Redis/Redis", f"{_REMOVED}, {_REMOVED}, {_REMOVED} and {_REMOVED}"),
])
def test_nothing_published_points_to_redis_sources(text, published):
    """Valkey forked from Redis, and those who work on Valkey do not read what Redis has published since."""
    assert undefused(defused(text)) == published
    assert redis_source_in(text)
    # Defused already, by the session that wrote it or by an earlier step: the same, and nothing of it left.
    assert undefused(defused(defused(text))) == published


@pytest.mark.parametrize(("text", "published"), [
    ("See [the upstream PR](https://github.com/redis/redis/pull/1) for the cause.", "See the upstream PR for the cause."),
    ("See [redis/redis#123](https://github.com/redis/redis/pull/123).", f"See {_REMOVED}."),
    ("![](https://redis.io/logo.png) beside [the docs](https://example.com/x).",
     f"{_REMOVED} beside [the docs](https://example.com/x)."),
    ("Cloned from gitlab.com/redis/redis.git.", f"Cloned from {_REMOVED}."),
])
def test_a_link_to_redis_sources_keeps_its_text_whichever_step_reads_it_first(text, published):
    """What a session wrote is read by this rule alone, and again as it is published."""
    assert without_redis_sources(text) == published
    assert undefused(defused(without_redis_sources(text))) == undefused(defused(text))


@pytest.mark.parametrize(("text", "published"), [
    ("redis/redis#12(https://x.example/y)", f"{_REMOVED}(https://x.example/y)"),
    ("https://redis.io/docs/foo_(bar)", f"{_REMOVED}_(bar)"),
    ("[see redis/redis#12](https://valkey.io/x)", f"see {_REMOVED} (https://valkey.io/x)"),
    # Behind square brackets it is no destination, and it stays whole in a link's title.
    ("[1]https://redis.io/x", f"[1]{_REMOVED}"),
    ('[the docs](https://valkey.io/x "not redis.io")', f'[the docs](https://valkey.io/x "not {_REMOVED}")'),
])
def test_what_a_pointer_leaves_is_no_markup(text, published):
    """In square brackets it became the text of a link to what followed it, and kept the link it was in from being read."""
    assert undefused(defused(text)) == published


@pytest.mark.parametrize(("text", "published"), [
    # Taken out, the brackets would leave "redis/redis#2" and "redis.io": they stay when more is glued on behind.
    ("redis (redis/redis#1)/redis#2", f"redis ({_REMOVED})/redis#2"),
    ("redis (redis/redis#1).io", f"redis ({_REMOVED}).io"),
    # Punctuation is no more of a word: the brackets go.
    ("0123abc (redis/redis#1): see (redis/redis#2).", "0123abc: see."),
    # One pointer after another, in brackets of its own, in the same ones.
    ("0123abc (redis/redis#1 (https://github.com/redis/redis/pull/1)), redis/redis#2 (redis/redis#3)", f"0123abc, {_REMOVED}"),
])
def test_taking_a_pointer_out_leaves_no_other_one_behind(text, published):
    assert without_redis_sources(text) == published and redis_source_in(published) == ""
    assert without_redis_sources(published) == published


def test_the_word_redis_and_what_only_looks_like_its_sources_are_left():
    text = (
        "Redis OSS compatibility, redis-cli and /etc/redis/redis.conf; src/redis/foo#12, deps/redis/redis-cli, "
        "github.com/antirez/linenoise, github.com/redis-rs/x, notredis.io, jo@redis.com, org/repo#12 and 0123abc; "
        "/etc/redis/redis_6379.conf, /var/lib/redis/redis/, /etc/redis/redis*.conf and redis/redis/src/x.c; "
        "~/.config/redis/redis.conf and /home/u/.local/redis/redis; redis/redis_*.conf, redis/redis*.conf, "
        "redis/redis.git/hooks, redis/redis/releases.md, x.tcl/redis/redis, vendor/gitlab.com/redis/redis and "
        "file:///home/u/redis/redis; valkey.io/redis/redis and https://docs.valkey.io/redis/redis; jo@mail.redis.com, "
        "x_redis.io, redis-rs.github.io and github.com/antirez/redis_tools; the remaining redis/Redis and REDIS/redis."
    )

    assert without_redis_sources(text) == text and redis_source_in(text) == ""


def test_a_patch_adds_a_pointer_only_when_a_file_comes_out_with_more_of_them():
    """The repository's own code holds a few such lines: moved, indented again or edited, they are not the patch's."""
    def patch(path, *lines):
        return "\n".join((f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}", "@@ -1,2 +1,2 @@", *lines, ""))

    moved = patch("t.lua", "--- see https://redis.io/x", " return 1", "+    -- see https://redis.io/x")
    edited = patch("ci.yml", "-wget https://download.redis.io/r-7.0.15.tar.gz", "+wget https://download.redis.io/r-7.0.16.tar.gz")
    added = patch("src/x.c", " int x;", "+/* As before redis/redis#123. */")

    assert redis_source_added_by(moved) == redis_source_added_by(edited) == ""
    assert redis_source_added_by(added) == "redis/redis#123"
    # File by file: one file's line taken out does not pay for another's put in.
    assert redis_source_added_by(patch("a.c", "-/* redis/redis#1 */") + added) == "redis/redis#123"
    # One more on a line that had one is the patch's, and is the one that is named.
    assert redis_source_added_by(patch("a.c", "-/* redis/redis#1 */", "+/* redis/redis#1, redis/redis#2 */")) == "redis/redis#2"
    assert redis_source_added_by(patch("a.c", "-/* redis/redis#1 redis/redis#2 */", "+/* redis/redis#1 */", "+/* redis/redis#2 */")) == ""
    # A patch written without its headers is read too, file by file.
    assert redis_source_added_by("+++ b/src/x.c\n+/* As before redis/redis#123. */\n") == "redis/redis#123"
    bare = [text.partition("\n")[2] for text in (patch("a.c", "-/* redis/redis#1 */"), added, moved)]
    assert redis_source_added_by("".join(bare)) == "redis/redis#123" and redis_source_added_by(bare[0] + bare[2]) == ""


@pytest.mark.parametrize("shape", [
    # What opens as a link and leads nowhere, and what could be the start of a URL's scheme.
    "[x](y", "[x](y ", "[](", "[", "![", "a.",
    # Brackets with nothing but spaces in them, or a word.
    " ", " (", " x (",
    # What could be a pointer to Redis's sources: a host, a path under one, an organisation, a repository's path.
    "a.com/", "https://a.com/", "redis/a_", "docs.redis.", "docs\u200b.", "a@redis.", "redislabs_", "github.com/redis-",
    "redis/redis/pull/_", "redis/redis*_", "redis/a@._", "redis/redis#1", " (redis/redis#1",
])
@pytest.mark.parametrize("published", [defused, lambda text: defused(text, rewrite_links=False), without_redis_sources])
def test_a_line_of_any_length_is_read_in_one_pass(published, shape):
    """A report holds logs and dumps: a rule that reads on to the line's end from every start it finds takes minutes."""
    start = time.monotonic()

    published((shape * 100_000)[:100_000] + "*")

    assert time.monotonic() - start < 2


@pytest.mark.parametrize("published", [
    lambda text: backport_eligibility._parse_verdicts(
        json.dumps({"verdicts": [{"pr": 1, "backport": False, "reason": text}]}), {1: {"9.1"}},
    )[1].reason,
    lambda text: diff_comments._safe_text(text),
    lambda text: diff_comments._summary_block([SimpleNamespace(llm_summary=text)]),
    lambda text: sweep_reporting._esc(text),
    lambda text: build_pr_title(text, "9.0"),
    lambda text: pr_creator._escape_table_cell(text),
    lambda text: ci_sweep.dropped_comment((("0123abc", "Fix it", "unit", text),)),
    lambda text: escape_cell(text),
    lambda text: render_version_section(
        "9.0.1", "GA", "LOW", "2026-01-01", {"Bug Fixes": [text]}, display_name="Valkey", categories=("Bug Fixes",),
    ),
    lambda text: "\n".join(_fuzzer_issue(text)),
])
def test_what_each_part_of_the_bot_publishes_has_no_pointer_to_redis_sources(published):
    """A model's words over a pull request, a copied title, a run's analysis: none is the bot's own text to vouch for."""
    text = published("Ported from redis/redis#123, see https://github.com/redis/redis/pull/123 for why")

    assert _REMOVED in text and not redis_source_in(text)


def test_a_releases_earlier_notes_are_carried_as_they_were_published():
    """They are the project's own published text, and one of them names the site in telling of its removal."""
    earlier = "Valkey 9.0.0\n============\n\n* Remove references of redis.io from the docs\n"

    notes = render_release_notes(
        {"Bug Fixes": ["Fix it, see redis/redis#123"]}, version="9.0.1", stage="GA", urgency="LOW", date="2026-01-01",
        prior_text=earlier, display_name="Valkey", categories=("Bug Fixes",),
    )

    assert f"* Fix it, see {_REMOVED}" in notes and "* Remove references of redis.io from the docs" in notes


def _fuzzer_issue(text):
    analysis = SimpleNamespace(
        overall_status="anomalous", scenario_id=text, run_url="", conclusion="failure", seed="1", tested_valkey_sha="",
        summary=text, anomalies=[SimpleNamespace(severity="high", title=text, evidence=text)], reproduction_hint="",
        suggested_labels=(), triage_verdict="", run_id=1, analyzer_incomplete=False, root_cause_category="",
    )
    issue = render_for(analysis)("<!-- marker -->", 2)
    return issue.title, issue.body, issue.comment


def test_an_unlinked_reference_reads_the_same_and_links_nothing():
    """A private report's number repeated in public: it would link an unrelated issue of the same number."""
    text = "Same as #12, see step #3 and array[#3]; color #ff0000, o/r#5 and &#64;x stay; Fixes #7."

    assert unlinked(text) == (
        "Same as #\u200b12, see step #\u200b3 and array[#\u200b3]; color #ff0000, o/r#5 and &#64;x stay; Fixes #\u200b7."
    )
    assert unlinked("#\u200b12 twice") == "#\u200b12 twice"


def test_a_small_number_after_a_hash_sign_is_a_count_unless_the_task_is_about_it():
    """"Node #1 (1d1c70ab, primary)" from the job's log, in 16 commit messages and 35 comments."""
    text = "Node #1 lost its epoch to replica #5, as #4092 and #12 show; see o/r#3 and &#39;."

    assert counts_unlinked(text, frozenset({12})) == (
        "Node #\u200b1 lost its epoch to replica #\u200b5, as #4092 and #12 show; see o/r#3 and &#39;."
    )
    assert counts_unlinked(text) == text.replace("#1 ", "#\u200b1 ").replace("#5,", "#\u200b5,").replace("#12", "#\u200b12")
    # Three digits and more may be an issue the agent means, and are left as they are.
    assert counts_unlinked("See #100 and #99.") == "See #100 and #\u200b99."
    # A format's flag and a colour are not counts, and a count unlinked once stays as it is.
    assert counts_unlinked("printf(\"%#04x\") in #1a2b3c") == "printf(\"%#04x\") in #1a2b3c"
    assert counts_unlinked(counts_unlinked("node #1")) == "node #\u200b1"


@pytest.mark.parametrize(("text", "published"), [
    # The underscore of emphasis is a word's character to a pattern, and none to GitHub.
    ("_www.evil.example_", "_www\u200b.evil.example_"),
    ("_fixes #12_ and __closes o/r#3__", "_fixes #\u200b12_ and __closes o/r#\u200b3__"),
    ("www.evil.example://x", "www\u200b.evil.example:\u200b//x"),
    ("See WWW.evil.example, awww.no", "See WWW\u200b.evil.example, awww.no"),
    ("It prefixes #12.", "It prefixes #12."),
])
def test_nothing_github_acts_on_is_left_inside_emphasis(text, published):
    assert defused(text) == published
    assert defused(published) == published


def test_an_address_at_a_site_is_no_pointer_to_it_however_often_it_is_read():
    """A published text may be read again, with the break behind its ``www``: the site is then still found."""
    address = "Ask git@www.redis.io about it."

    assert defused(defused(address)) == defused(address) and "redis.io" in defused(address)
    assert without_redis_sources("See \u200bredis.io/docs there.") == f"See {_REMOVED} there."
    assert without_redis_sources("See www\u200b.redis.io/docs there.") == f"See {_REMOVED} there."
