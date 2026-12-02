from __future__ import annotations

from scripts.common.text_utils import compact_text, defused, strip_ansi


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


def test_a_closing_keyword_is_broken_before_either_way_of_writing_an_issue():
    assert defused("Fixes #12, closes o/r#3 and resolves GH-7.") == (
        "Fixes #\u200b12, closes o/r#\u200b3 and resolves GH-\u200b7."
    )


def test_an_entity_is_broken_before_github_resolves_it_into_a_mention():
    """GitHub reads ``&#64;user`` and ``&commat;user`` as ``@user`` before it looks for mentions."""
    assert defused("cc &#64;someone and &commat;someone, &#x40;too") == (
        "cc &\u200b#64;someone and &\u200bcommat;someone, &\u200b#x40;too"
    )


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
