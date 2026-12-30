"""Daily backport eligibility: history bounds the branches, the model narrows them."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.backport import eligibility, mark_done
from scripts.backport.eligibility import (
    Candidate,
    LineOrigin,
    MergedSourcePR,
)
from scripts.backport.registry import load_registry
from scripts.backport.source_plan import prepare_source_change
from scripts.release_notes import code_age
from scripts.release_notes.models import MergedPR


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo: Path, path: str, text: str, subject: str) -> str:
    (repo / path).write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", subject)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path: Path) -> dict[str, Any]:
    """unstable with two release forks.

    Both branches fork after ``old.c``. ``feat.c`` arrives on unstable later and
    is cherry-picked to 9.1 only. The fix to ``old.c`` is already on 9.0.
    """
    repo = tmp_path / "upstream"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "unstable")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _commit(repo, "old.c", "int a;\nint b;\nint c;\n", "base (#1)")
    _git(repo, "branch", "9.0")
    _git(repo, "branch", "9.1")

    feature = _commit(repo, "feat.c", "int f(void) { return 0; }\n", "add feature (#100)")
    fix_feature = _commit(repo, "feat.c", "int f(void) { return 1; }\n", "fix feature (#101)")
    fix_old = _commit(repo, "old.c", "int a;\nint B;\nint c;\n", "fix old (#102)")
    additive = _commit(repo, "more.c", "int m;\n", "add more (#103)")

    _git(repo, "checkout", "-q", "9.1")
    _git(repo, "cherry-pick", feature)
    _git(repo, "checkout", "-q", "9.0")
    _git(repo, "cherry-pick", fix_old)
    _git(repo, "checkout", "-q", "unstable")
    return {
        "path": repo,
        "shas": {101: fix_feature, 102: fix_old, 103: additive},
    }


@pytest.fixture
def clone(upstream: dict[str, Any], tmp_path: Path) -> str:
    dest = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--no-checkout", str(upstream["path"]), str(dest)],
        check=True, capture_output=True,
    )
    return str(dest)


def _pr(number: int, sha: str) -> MergedSourcePR:
    return MergedSourcePR(
        pr=MergedPR(number=number, title=f"PR {number}", author="dev",
                    url=f"https://x/{number}", merge_commit_sha=sha),
        merged_at="2000-01-01T00:00:00Z",
        source_commit_shas=(sha,),
    )


class TestTraceOrigins:
    def test_fix_to_code_on_every_branch_offers_every_branch(self, clone, upstream):
        # base (#1) predates both forks, but 9.0 already carries #102.
        origins = eligibility.trace_origins(
            clone, _pr(102, upstream["shas"][102]), ["9.1", "9.0"],
        )
        assert origins == (LineOrigin("base (#1)", origins[0].committed_at, ("9.1",)),)

    def test_fix_to_cherry_picked_feature_follows_the_cherry_pick(self, clone, upstream):
        # feat.c never reached 9.0. On 9.1 it has another SHA, found by PR number.
        origins = eligibility.trace_origins(
            clone, _pr(101, upstream["shas"][101]), ["9.1", "9.0"],
        )
        assert [(o.subject, o.branches) for o in origins] == [("add feature (#100)", ("9.1",))]

    def test_pr_already_on_every_branch_offers_none(self, clone, upstream):
        origins = eligibility.trace_origins(clone, _pr(102, upstream["shas"][102]), ["9.0"])
        assert origins is not None
        assert Candidate(_pr(102, upstream["shas"][102]), origins).branches == set()

    def test_branch_cut_after_the_merge_already_has_the_pr(self, clone, upstream):
        # A branch forked from unstable after #101 merged carries its commit
        # under the same SHA, even if mergedAt is later than the commit time.
        repo = upstream["path"]
        _git(repo, "branch", "9.2", upstream["shas"][101])
        dest = Path(clone).parent / "clone-92"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo), str(dest)],
                       check=True, capture_output=True)
        source = MergedSourcePR(
            pr=MergedPR(number=101, title="t", author="a", url="u",
                        merge_commit_sha=upstream["shas"][101]),
            merged_at="2999-01-01T00:00:00Z",
            source_commit_shas=(upstream["shas"][101],),
        )
        origins = eligibility.trace_origins(str(dest), source, ["9.2", "9.1"])
        assert origins is not None
        assert Candidate(source, origins).branches == {"9.1"}

    def test_unreadable_branch_raises_instead_of_offering_nothing(self, clone, upstream):
        # A branch whose history cannot be read must not pass for one that
        # lacks the code.
        with pytest.raises(subprocess.CalledProcessError):
            eligibility.trace_origins(clone, _pr(101, upstream["shas"][101]), ["9.9"])

    def test_unreadable_ancestry_raises(self, clone, upstream, monkeypatch):
        def broken(self, sha):
            raise subprocess.CalledProcessError(129, ["git", "for-each-ref"])

        monkeypatch.setattr(eligibility.BranchHistory, "containing", broken)
        with pytest.raises(subprocess.CalledProcessError):
            eligibility.trace_origins(clone, _pr(101, upstream["shas"][101]), ["9.1"])

    def test_pr_adding_only_new_files_has_no_origins(self, clone, upstream):
        assert eligibility.trace_origins(clone, _pr(103, upstream["shas"][103]), ["9.1"]) == ()

    def test_too_large_to_blame_is_unknown(self, clone, upstream, monkeypatch):
        monkeypatch.setattr(eligibility, "_MAX_TRACED_FILES", 0)
        with pytest.raises(eligibility.OriginsUnknown):
            eligibility.trace_origins(clone, _pr(101, upstream["shas"][101]), ["9.1"])

    @pytest.mark.parametrize(
        ("after", "expected"),
        [
            ("int a;\nif (!a) return;\nint b;\nint c;\n", "middle"),
            ("/* guard */\nint a;\nint b;\nint c;\n", "top"),
            ("int a;\nint b;\nint c;\nfree(a);\n", "end"),
        ],
    )
    def test_insertion_only_fix_is_traced_to_the_code_around_it(
        self, tmp_path, after, expected,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "unstable")
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "T")
        _commit(repo, "old.c", "int a;\nint b;\nint c;\n", "base (#1)")
        _git(repo, "branch", "9.0")
        fix = _commit(repo, "old.c", after, f"add a check at the {expected} (#2)")
        clone = tmp_path / "clone"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo), str(clone)],
                       check=True, capture_output=True)

        origins = eligibility.trace_origins(str(clone), _pr(2, fix), ["9.0"])
        assert [(o.subject, o.branches) for o in origins] == [("base (#1)", ("9.0",))]

    def test_blame_looks_through_ignored_reformats(self, tmp_path):
        # 9.0 forks before a reformat it never receives. Blame must reach the
        # commit that wrote the line, which 9.0 carries.
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "unstable")
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "T")
        _commit(repo, "old.c", "int  a;\nint  b;\n", "write code (#1)")
        _git(repo, "branch", "9.0")
        reformat = _commit(repo, "old.c", "int a;\nint b;\n", "reformat (#2)")
        _commit(repo, ".git-blame-ignore-revs", f"# formatting\n{reformat}\n", "ignore it (#3)")
        fix = _commit(repo, "old.c", "int a;\nint B;\n", "fix b (#4)")
        clone = tmp_path / "clone"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo), str(clone)],
                       check=True, capture_output=True)

        origins = eligibility.trace_origins(str(clone), _pr(4, fix), ["9.0"])
        assert [(o.subject, o.branches) for o in origins] == [("write code (#1)", ("9.0",))]

    def test_unreadable_merge_commit_is_a_source_change_error(self, clone):
        source = _pr(999, "0" * 40)
        with pytest.raises(eligibility.SourceChangeError):
            eligibility.trace_origins(clone, source, ["9.1"])

    def test_multi_commit_squash_traces_the_complete_change(self, tmp_path):
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        _git(upstream, "init", "-q", "-b", "main")
        _git(upstream, "config", "user.email", "t@example.com")
        _git(upstream, "config", "user.name", "T")
        _commit(upstream, "value.txt", "one\n", "introduce one (#1)")
        _commit(upstream, "value.txt", "one\ntwo\n", "introduce two (#2)")
        _git(upstream, "branch", "9.0")
        _git(upstream, "checkout", "-q", "-b", "source")
        first = _commit(upstream, "value.txt", "ONE\ntwo\n", "change one")
        second = _commit(upstream, "value.txt", "ONE\nTWO\n", "change two")
        _git(upstream, "checkout", "-q", "main")
        _git(upstream, "merge", "-q", "--squash", "source")
        _git(upstream, "commit", "-q", "-m", "squash change (#10)")
        squash = _git(upstream, "rev-parse", "HEAD")

        clone = tmp_path / "clone"
        subprocess.run(
            ["git", "clone", "-q", "--no-checkout", str(upstream), str(clone)],
            check=True,
            capture_output=True,
        )
        source = MergedSourcePR(
            pr=MergedPR(number=10, title="t", author="a", url="u",
                        merge_commit_sha=squash),
            merged_at="2000-01-01T00:00:00Z",
            source_commit_shas=(first, second),
        )

        origins = eligibility.trace_origins(str(clone), source, ["9.0"])
        assert origins is not None
        assert {(origin.subject, origin.branches) for origin in origins} == {
            ("introduce one (#1)", ("9.0",)),
            ("introduce two (#2)", ("9.0",)),
        }

    def _squash_after_syncing_the_base(self, tmp_path: Path, subject: str) -> tuple[str, MergedSourcePR]:
        """The PR branch merges the base in, then the base moves
        over a line the PR also changes before the PR is squashed."""
        repo = tmp_path / "upstream"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "unstable")
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "T")
        _commit(repo, "old.c", "a\nb\nc\nd\ne\n", "base (#1)")
        _git(repo, "branch", "9.0")
        _git(repo, "checkout", "-q", "-b", "source")
        first = _commit(repo, "old.c", "A\nb\nc\nd\ne\n", "fix a")
        _git(repo, "checkout", "-q", "unstable")
        _commit(repo, "other.c", "x\n", "unrelated (#2)")
        _git(repo, "checkout", "-q", "source")
        _git(repo, "merge", "-q", "--no-edit", "unstable")
        sync = _git(repo, "rev-parse", "HEAD")
        second = _commit(repo, "old.c", "A\nb\nc\nd\nE\n", "fix e")
        _git(repo, "checkout", "-q", "unstable")
        _commit(repo, "old.c", "A\nb\nc\nd\ne\n", "same fix to a (#3)")
        _git(repo, "merge", "-q", "--squash", "source")
        _git(repo, "commit", "-q", "-m", subject)
        squash = _git(repo, "rev-parse", "HEAD")
        clone = tmp_path / "clone"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo), str(clone)],
                       check=True, capture_output=True)
        source = MergedSourcePR(
            pr=MergedPR(number=10, title="t", author="a", url="u", merge_commit_sha=squash),
            merged_at="2000-01-01T00:00:00Z",
            source_commit_shas=(first, sync, second),
        )
        # The apply path's exact patch check rejects this squash.
        with pytest.raises(eligibility.SourceChangeError):
            prepare_source_change(str(clone), 10, squash, source.source_commit_shas)
        return str(clone), source

    def test_squash_of_a_branch_that_merged_the_base_is_traced(self, tmp_path):
        clone, source = self._squash_after_syncing_the_base(tmp_path, "fix a and e (#10)")
        origins = eligibility.trace_origins(clone, source, ["9.0"])
        assert [(o.subject, o.branches) for o in origins] == [("base (#1)", ("9.0",))]

    def test_one_parent_merge_sha_that_is_neither_squash_nor_rebase_is_undecided(self, tmp_path):
        # Without GitHub's "(#10)" squash subject, nothing shows the SHA is the whole change.
        clone, source = self._squash_after_syncing_the_base(tmp_path, "fix a and e")
        with pytest.raises(eligibility.SourceChangeError):
            eligibility.trace_origins(clone, source, ["9.0"])


class TestParseVerdicts:
    def _parse(self, verdicts: Any) -> Any:
        return eligibility._parse_verdicts(
            json.dumps({"verdicts": verdicts}), {1: {"9.1", "9.0"}, 2: {"9.0"}},
        )

    def test_keeps_only_offered_branches_newest_first(self):
        parsed = self._parse([
            {"pr": 1, "backport": True, "branches": ["9.0", "8.0", "9.1"], "reason": " r "},
        ])
        assert parsed == {1: eligibility.Verdict(True, ("9.1", "9.0"), "r", "low")}

    def test_reads_confidence_and_branches_given_with_a_reason(self):
        parsed = self._parse([
            {"pr": 1, "backport": True, "confidence": "high", "reason": "r",
             "branches": [{"branch": "9.0", "why": " has f() "}, {"branch": "8.0", "why": "x"}, 7]},
        ])
        assert parsed == {1: eligibility.Verdict(True, ("9.0",), "r", "high")}

    def test_unknown_confidence_is_low(self):
        parsed = self._parse([{"pr": 1, "backport": True, "confidence": "certain", "branches": ["9.0"]}])
        assert parsed is not None and parsed[1].confidence == "low"

    def test_positive_verdict_without_an_offered_branch_is_undecided(self):
        assert self._parse([{"pr": 2, "backport": True, "branches": ["9.1"]}]) == {}
        assert self._parse([{"pr": 2, "backport": True}]) == {}

    def test_negative_verdict_carries_no_branches(self):
        parsed = self._parse([{"pr": 2, "backport": False, "branches": ["9.0"], "reason": "feature"}])
        assert parsed == {2: eligibility.Verdict(False, (), "feature")}

    def test_drops_unknown_duplicate_and_malformed_entries(self):
        parsed = self._parse([
            {"pr": 3, "backport": True, "branches": ["9.0"]},
            {"pr": True, "backport": True, "branches": ["9.0"]},
            {"pr": 1, "backport": "yes", "branches": ["9.0"]},
            {"pr": 2, "backport": False},
            {"pr": 2, "backport": True, "branches": ["9.0"]},
            "junk",
        ])
        assert parsed == {2: eligibility.Verdict(False, (), "")}

    def test_unparseable_output_is_none(self):
        assert eligibility._parse_verdicts("no json here", {1: {"9.0"}}) is None


class TestPrFromNode:
    def _node(self, **overrides: Any) -> dict[str, Any]:
        node: dict[str, Any] = {
            "number": 7, "title": "t", "body": None, "url": "u",
            "mergedAt": "2026-01-01T00:00:00Z", "author": None,
            "mergeCommit": {"oid": "abc"},
            "commits": {
                "nodes": [{"commit": {"oid": "abc"}}],
                "pageInfo": {"hasNextPage": False},
            },
            "projectItems": {"nodes": [
                {"project": {"number": 2, "owner": {"login": "Org"}}},
                {"project": {"number": 3, "owner": {"login": "someone-else"}}},
            ]},
        }
        node.update(overrides)
        return node

    def test_reads_projects_of_the_registry_owner_only(self):
        pr = eligibility._pr_from_node(self._node(), "org")
        assert pr is not None
        assert pr.project_numbers == frozenset({2})
        assert (pr.pr.body, pr.pr.author, pr.node_id) == ("", "", "")
        assert eligibility._pr_from_node(self._node(id="PR_7"), "org").node_id == "PR_7"

    def test_unreadable_project_item_leaves_projects_unknown(self):
        pr = eligibility._pr_from_node(self._node(projectItems={"nodes": [None]}), "org")
        assert pr is not None and pr.project_numbers is None

    def test_unlisted_project_page_leaves_projects_unknown(self):
        node = self._node()
        node["projectItems"]["pageInfo"] = {"hasNextPage": True}
        pr = eligibility._pr_from_node(node, "org")
        assert pr is not None and pr.project_numbers is None

    def test_skips_a_node_without_merge_commit(self):
        assert eligibility._pr_from_node(self._node(mergeCommit=None), "org") is None
        assert eligibility._pr_from_node({}, "org") is None

    def test_reads_source_commit_listing_completeness(self):
        node = self._node(commits={
            "nodes": [{"commit": {"oid": "one"}}, {"commit": {"oid": "two"}}],
            "pageInfo": {"hasNextPage": True},
        })
        pr = eligibility._pr_from_node(node, "org")
        assert pr is not None
        assert pr.source_commit_shas == ("one", "two")
        assert pr.source_commits_complete is False

    def test_source_commits_do_not_replace_the_merge_commit(self):
        # Reading a squash-merged PR's branch commits must keep the merge SHA,
        # or the squash looks like a rebase merge and blame reads the wrong diff.
        node = self._node(commits={
            "nodes": [{"commit": {"oid": "one"}}, {"commit": {"oid": "two"}}],
            "pageInfo": {"hasNextPage": False},
        })
        pr = eligibility._pr_from_node(node, "org")
        assert pr is not None
        assert pr.pr.merge_commit_sha == node["mergeCommit"]["oid"]


def test_discover_pages_and_queries_one_utc_day():
    calls: list[dict[str, Any]] = []
    pages = [
        {"search": {"nodes": [{"number": 9, "mergedAt": "x", "mergeCommit": {"oid": "a"}}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}},
        {"search": {"nodes": [{"number": 4, "mergedAt": "x", "mergeCommit": {"oid": "b"}}],
                    "pageInfo": {"hasNextPage": False}}},
    ]

    class Gql:
        def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            calls.append(variables)
            return pages[len(calls) - 1]

    prs = eligibility.discover_merged_prs(
        Gql(), repo="org/core", base_branch="unstable", date="2026-10-12", project_owner="org",
    )
    assert [pr.number for pr in prs] == [4, 9]
    assert calls[0]["q"] == (
        "repo:org/core is:pr is:merged base:unstable "
        "merged:2026-10-12T00:00:00Z..2026-10-12T23:59:59Z"
    )
    assert calls[1]["cursor"] == "c1"


def test_discover_covers_a_window_of_days():
    calls: list[dict[str, Any]] = []

    class Gql:
        def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            calls.append(variables)
            return {"search": {"nodes": [], "pageInfo": {"hasNextPage": False}}}

    eligibility.discover_merged_prs(
        Gql(), repo="org/core", base_branch="unstable", date="2026-03-01",
        project_owner="org", days=3,
    )
    assert calls[0]["q"].endswith("merged:2026-02-27T00:00:00Z..2026-03-01T23:59:59Z")


_REGISTRY = """
repos:
  - repo: org/core
    project_owner: org
    language: c
    branches:
      - branch: "9.0"
        project_number: 10
      - branch: "9.1"
        project_number: 11
"""


def _repo_entry(tmp_path: Path):
    path = tmp_path / "repos.yml"
    path.write_text(_REGISTRY)
    return load_registry(str(path)).get_repo("org/core")


_AGENT, _MAINTAINER, _RULE = (("Bot", "valkeyrie-ops"), ("User", "maintainer"), ("Bot", "github-project-automation"))


def _item(project: int, by: tuple[str, str] = _MAINTAINER, status: str = "", *, first_by: tuple[str, str] = _RULE,
          changed: bool | str = False, archived: bool = False) -> dict[str, Any]:
    """An item of *project*, as GitHub gives it: who made it, and its status, which *first_by* set at first."""
    item: dict[str, Any] = {
        "project": {"number": project, "owner": {"login": "org"}},
        "creator": dict(zip(("__typename", "login"), by)),
        "isArchived": archived,
        "fieldValues": {"nodes": [{}, {"name": "High", "createdAt": "1", "updatedAt": "2", "field": {"name": "Priority"},
                                       "creator": {"__typename": "User"}}]},
    }
    if status:
        item["fieldValues"]["nodes"].append({
            "name": status, "createdAt": "2000-01-01T00:00:00Z", "field": {"name": "Status"},
            "updatedAt": changed if isinstance(changed, str) else f"2000-01-01T00:{'09' if changed else '00'}:00Z",
            "creator": {"__typename": first_by[0]},
        })
    return item


class _GitHub:
    """GitHub behind the GraphQL API: the merged PRs, and the registry owner's backport projects."""

    def __init__(self, nodes: list[dict[str, Any]]) -> None:
        self.nodes = nodes
        # (PR, project) of each item that has the status "To be backported", in the order they got it.
        self.queued: list[tuple[int, int]] = []
        # Projects whose status has no such option.
        self.without_option: set[int] = set()
        # (step, project) of each step of queueing a PR that fails: "read" (the PR, before the project is
        # written to), "add", "answer" (the PR is added, and the answer is lost), "wait" (for the project's own
        # rule) and "status".
        self.failing: set[tuple[str, int]] = set()
        self.queries: list[str] = []

    def holding(self, number: int) -> list[int]:
        """The projects that hold PR *number*, whoever put it there."""
        node = next(n for n in self.nodes if n["number"] == number)
        return [item["project"]["number"] for item in node.get("projectItems", {}).get("nodes", [])]

    def _reach(self, step: str, project: int) -> None:
        if (step, project) in self.failing:
            raise RuntimeError("GraphQL failed: 502")

    def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.queries.append(query)
        if "addProjectV2ItemById" in query:
            project = int(variables["projectId"].removeprefix("project-"))
            self._reach("add", project)
            node = next(n for n in self.nodes if n.get("id") == variables["contentId"])
            if project not in self.holding(node["number"]):
                node.setdefault("projectItems", {"nodes": []})["nodes"].append(_item(project, _AGENT))
            self._reach("answer", project)
            return {"addProjectV2ItemById": {"item": {"id": f"item-{project}-{node['number']}"}}}
        assert "deleteProjectV2Item" not in query
        if "itemId" in variables or "item" in variables:
            project, number = map(int, (variables.get("itemId") or variables["item"]).split("-")[1:])
            items = next(n for n in self.nodes if n["number"] == number)["projectItems"]["nodes"]
            at = next(at for at, item in enumerate(items) if item["project"]["number"] == project)
            maker = tuple(items[at]["creator"].values())
            if "fieldValueByName" in query:
                status = next((v["name"] for v in items[at]["fieldValues"]["nodes"] if v and v["field"]["name"] == "Status"), "")
                if not status:
                    # The project's own rule has run by now.
                    items[at], status = _item(project, maker, "Todo"), "Todo"
                self._reach("wait", project)
                return {"node": {"fieldValueByName": {"name": status}}}
            assert (variables["fieldId"], variables["optionId"]) == ("status", "to-be-backported")
            self._reach("status", project)
            items[at] = _item(project, maker, "To be backported", changed=True)
            if (number, project) not in self.queued:
                self.queued.append((number, project))
            return {}
        if "projectV2(number: $number)" in query:
            options = [{"id": "todo", "name": "Todo"}, {"id": "to-be-backported", "name": "To be backported"}]
            return {"organization": {"projectV2": {
                "id": f"project-{variables['number']}",
                "fields": {"nodes": [{
                    "__typename": "ProjectV2SingleSelectField", "id": "status", "name": "Status",
                    "options": options[:1] if variables["number"] in self.without_option else options,
                }]},
                "workflows": {"nodes": [{"name": "Item added to project", "enabled": True}]},
            }}}
        if "search(" in query:
            return {"search": {"nodes": self.nodes, "pageInfo": {"hasNextPage": False}}}
        named = {int(number) for number in re.findall(r"pullRequest\(number: (\d+)\)", query)}
        for number in named & {node["number"] for node in self.nodes}:
            # The projects are written to newest branch first: 11, and once it holds the PR, 10.
            self._reach("read", 10 if 11 in self.holding(number) else 11)
        return {"repository": {
            f"p{node['number']}": {**node, "baseRefName": "unstable"}
            for node in self.nodes if node["number"] in named
        }}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    """The stand-in's project rules have run by the time they are asked for."""
    monkeypatch.setattr(mark_done.time, "sleep", lambda _: None)


@pytest.fixture
def wired(monkeypatch, upstream, tmp_path):
    """run() against the fixture repo with GitHub and the model stubbed."""
    shas = upstream["shas"]
    nodes = [
        # #101 fixes the feature that only 9.1 carries.
        {"id": "PR_101", "number": 101, "mergedAt": "2000-01-01T00:00:00Z",
         "mergeCommit": {"oid": shas[101]},
         "commits": {"nodes": [{"commit": {"oid": shas[101]}}]}},
        # #102 is on the 9.1 project already and has landed on 9.0.
        {"id": "PR_102", "number": 102, "mergedAt": "2000-01-01T00:00:00Z", "mergeCommit": {"oid": shas[102]},
         "commits": {"nodes": [{"commit": {"oid": shas[102]}}]},
         "projectItems": {"nodes": [{"project": {"number": 11, "owner": {"login": "org"}}}]}},
        # #103 adds code only.
        {"id": "PR_103", "number": 103, "mergedAt": "2000-01-01T00:00:00Z",
         "mergeCommit": {"oid": shas[103]},
         "commits": {"nodes": [{"commit": {"oid": shas[103]}}]}},
    ]
    github = _GitHub(nodes)
    repo = SimpleNamespace(default_branch="unstable")
    monkeypatch.setattr(eligibility, "Github", lambda **_: SimpleNamespace(get_repo=lambda _: repo))
    monkeypatch.setattr(eligibility, "GitHubGraphQLClient", lambda token: github)
    cloned: list[str] = []

    def clone(repo_name: str, branch: str, dest: str, env: dict[str, str]) -> None:
        cloned.append(branch)
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(upstream["path"]), dest],
                       check=True)

    monkeypatch.setattr(eligibility, "clone_target_branch", clone)
    # Every branch is GA, but went GA after these PRs merged, so landing on
    # one is not a maintainer's triage decision.
    after = datetime(2001, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(eligibility, "ga_dates", lambda _, branches: {b: after for b in branches})
    return SimpleNamespace(entry=_repo_entry(tmp_path), github=github, queued=github.queued, cloned=cloned,
                           nodes=nodes, repo=repo)


def _model(verdicts: list[dict[str, Any]], prompts: list[str] | None = None):
    # Verdicts in these tests are confident unless they say otherwise, and
    # cite a failure site every fixture branch has.
    verdicts = [
        {"confidence": "high", **v, "branches": [
            {"branch": b, "failure_site": {"file": "", "symbol": "int a;"}} if isinstance(b, str) else b
            for b in v.get("branches", [])
        ]}
        for v in verdicts
    ]

    def run_fn(prompt: str, **kwargs: Any) -> tuple[str, str, int]:
        assert kwargs["allowed_tools"] == ""
        if prompts is not None:
            prompts.append(prompt)
        return json.dumps({"verdicts": verdicts}), "", 0
    return run_fn


def test_run_queues_only_eligible_prs(wired):
    prompts: list[str] = []
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}],
                      prompts),
    )
    assert result["errors"] == []
    assert wired.cloned == ["unstable"]
    assert result["prs"] == {
        "101": {"action": "queued", "branches": ["9.1"], "reason": "Fixes f."},
        "102": {"action": "not-eligible", "detail": "no release branch still needs the change"},
        "103": {"action": "not-eligible", "detail": "only adds new files"},
    }
    # Only #101 reaches the model, with the origin and its branch.
    payload = json.loads(prompts[0].split("## Pull requests (JSON)\n", 1)[1].split("\n## Output", 1)[0])
    assert [entry["number"] for entry in payload] == [101]
    assert payload[0]["line_origins"][0]["commit"] == "add feature (#100)"
    assert payload[0]["line_origins"][0]["candidate_branches"] == ["9.1"]
    # It goes on the project of 9.1 as "To be backported", and nowhere else.
    assert wired.queued == [(101, 11)]


def test_run_dry_run_queues_nothing(wired):
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t", dry_run=True,
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "r"}]),
    )
    assert result["prs"]["101"]["action"] == "would-queue"
    assert wired.queued == [] and not any("mutation" in query for query in wired.github.queries)


def test_run_negative_verdict_queues_nothing(wired):
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": False, "reason": "Refactor."}]),
    )
    assert result["prs"]["101"] == {"action": "not-eligible", "detail": "Refactor."}
    assert result["errors"] == [] and wired.queued == []


def test_run_missing_verdict_is_an_error_and_queues_nothing(wired):
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model([]),
    )
    assert result["prs"]["101"] == {"action": "undecided"}
    assert result["errors"] == ["#101: no verdict"]
    assert wired.queued == []


def test_run_unreadable_projects_fail_only_that_pr(wired):
    wired.nodes.append({
        "number": 105, "mergedAt": "2000-01-01T00:00:00Z",
        "mergeCommit": {"oid": wired.nodes[0]["mergeCommit"]["oid"]},
        "projectItems": {"nodes": [None]},
    })
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "r"}]),
    )
    assert result["prs"]["105"] == {"action": "undecided"}
    assert result["prs"]["101"]["action"] == "queued"
    assert result["errors"] == ["#105: project items unreadable"]
    assert wired.queued == [(101, 11)]


def test_run_skips_history_when_every_branch_is_already_queued(wired, monkeypatch):
    wired.nodes[1]["projectItems"]["nodes"].append(
        {"project": {"number": 10, "owner": {"login": "org"}}}
    )
    real_trace_origins = eligibility.trace_origins
    traced: list[int] = []

    def trace(repo_dir, source, branches, **kwargs):
        assert branches
        traced.append(source.number)
        return real_trace_origins(repo_dir, source, branches, **kwargs)

    monkeypatch.setattr(eligibility, "trace_origins", trace)
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": False, "reason": "r"}]),
    )

    assert 102 not in traced
    assert result["prs"]["102"] == {
        "action": "not-eligible",
        "detail": "no release branch still needs the change",
    }


def test_run_source_change_failure_needs_review_without_failing(wired, monkeypatch):
    real_resolve = eligibility.resolve_change_base

    def resolve(repo_dir, source, **kwargs):
        if source.number == 101:
            raise eligibility.SourceChangeError("unreadable merge history")
        return real_resolve(repo_dir, source, **kwargs)

    monkeypatch.setattr(eligibility, "resolve_change_base", resolve)
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model([]),
    )

    assert result["prs"]["101"] == {
        "action": "needs-review",
        "detail": "complete merged change unknown: unreadable merge history",
    }
    assert result["errors"] == []


def test_run_origin_cap_preserves_evidence_for_every_branch(wired, monkeypatch):
    monkeypatch.setattr(eligibility, "_MAX_ORIGINS", 1)
    monkeypatch.setattr(eligibility, "trace_origins", lambda *_, **__: (
        LineOrigin("old (#1)", "2000-01-01T00:00:00+00:00", ("9.0",)),
        LineOrigin("new (#2)", "2001-01-01T00:00:00+00:00", ("9.1",)),
    ))
    prompts: list[str] = []
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1", "9.0"]}], prompts),
    )
    assert "new (#2)" in prompts[0] and "old (#1)" in prompts[0]
    assert result["prs"]["101"]["action"] == "queued"
    assert result["prs"]["101"]["branches"] == ["9.1", "9.0"]
    # Newest first, each on its own project.
    assert wired.queued == [(101, 11), (101, 10)]


def test_parse_git_timestamp_accepts_utc_z_on_python_39():
    assert eligibility._parse_git_timestamp("2026-10-14T20:09:22Z").isoformat() == (
        "2026-10-14T20:09:22+00:00"
    )


def _rebase_merged(tmp_path: Path, reword_tip: bool = False) -> tuple[str, MergedSourcePR]:
    """A two-commit PR replayed onto an advanced main, one commit at a time."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _commit(repo, "value.txt", "base\n", "base")
    _git(repo, "branch", "9.0")
    _git(repo, "checkout", "-q", "-b", "source")
    first = _commit(repo, "value.txt", "first\n", "first source commit")
    second = _commit(repo, "other.txt", "second\n", "second source commit")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "main.txt", "advance\n", "advance main")
    _git(repo, "checkout", "-q", "source")
    _git(repo, "rebase", "-q", "main")
    if reword_tip:
        _git(repo, "commit", "-q", "--amend", "-m", "reworded on merge")
    rebased_tip = _git(repo, "rev-parse", "HEAD")
    assert rebased_tip != second
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo), str(clone)],
                   check=True, capture_output=True)
    source = MergedSourcePR(
        pr=MergedPR(number=10, title="t", author="a", url="u",
                    merge_commit_sha=rebased_tip),
        merged_at="2026-01-01T00:00:00Z",
        source_commit_shas=(first, second),
    )
    return str(clone), source


def test_multi_commit_rebase_traces_the_whole_series(tmp_path):
    # The merge SHA alone only adds other.txt; the series also rewrites value.txt.
    clone, source = _rebase_merged(tmp_path)
    origins = eligibility.trace_origins(clone, source, ["9.0"])
    assert [(o.subject, o.branches) for o in origins] == [("base", ("9.0",))]


def test_rebase_that_does_not_match_the_pr_commits_is_undecided(tmp_path):
    clone, source = _rebase_merged(tmp_path, reword_tip=True)
    with pytest.raises(eligibility.SourceChangeError, match="rebase-merged"):
        eligibility.trace_origins(clone, source, ["9.0"])


def test_run_any_tracing_failure_is_contained_to_that_pr(wired, monkeypatch):
    real_trace_origins = eligibility.trace_origins

    def trace(repo_dir, source, branches, **kwargs):
        if source.number == 103:
            raise subprocess.CalledProcessError(128, ["git", "log"])
        return real_trace_origins(repo_dir, source, branches, **kwargs)

    monkeypatch.setattr(eligibility, "trace_origins", trace)
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "r"}]),
    )
    assert result["prs"]["103"] == {"action": "undecided", "detail": "tracing failed"}
    assert len(result["errors"]) == 1 and result["errors"][0].startswith("#103: tracing failed")
    assert wired.queued == [(101, 11)]


def test_run_untraceable_pr_needs_review_without_failing(wired, monkeypatch):
    def trace(repo_dir, source, branches, **kwargs):
        raise eligibility.OriginsUnknown("touches more than 40 files")

    monkeypatch.setattr(eligibility, "trace_origins", trace)
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model([]),
    )
    assert result["prs"]["101"] == {
        "action": "needs-review", "detail": "could not trace: touches more than 40 files",
    }
    assert result["errors"] == []


def test_run_queues_after_each_batch(wired, monkeypatch):
    monkeypatch.setattr(eligibility, "_BATCH_SIZE", 1)
    monkeypatch.setattr(eligibility, "trace_origins", lambda *_, **__: (
        LineOrigin("old (#1)", "2000-01-01T00:00:00+00:00", ("9.1", "9.0")),
    ))
    calls: list[int] = []

    def run_fn(prompt: str, **kwargs: Any) -> tuple[str, str, int]:
        calls.append(len(wired.queued))
        if '"number": 101' in prompt:
            return json.dumps({"verdicts": [
                {"pr": 101, "backport": True, "confidence": "high", "reason": "r",
                 "branches": [{"branch": b, "failure_site": {"file": "old.c", "symbol": "int a;"}}
                              for b in ("9.1", "9.0")]},
            ]}), "", 0
        return "", "timeout after 900s", 1

    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=run_fn)
    # #101 is judged, then queued for both branches, before the next batch.
    assert calls[:2] == [0, 2]
    assert result["prs"]["101"]["action"] == "queued"
    assert result["prs"]["103"] == {"action": "undecided"}


def test_run_ignores_a_registered_branch_that_does_not_exist(wired, upstream):
    _git(upstream["path"], "branch", "-D", "9.0")
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "r"}]),
    )
    assert result["errors"] == []
    assert result["released_branches"] == ["9.1"]
    assert result["prs"]["101"]["action"] == "queued"


@pytest.mark.parametrize(("errors", "exits"), [([], False), (["#2: no verdict"], True)])
def test_main_warns_on_needs_review_and_fails_only_on_errors(monkeypatch, caplog, errors, exits):
    monkeypatch.setattr(eligibility, "load_registry", lambda _: SimpleNamespace(get_repo=lambda _: None))
    monkeypatch.setattr(eligibility, "emit_job_summary", lambda _: None)
    monkeypatch.setattr(eligibility, "run", lambda **_: {
        "repo": "org/core", "since": "2026-10-12", "date": "2026-10-12", "dry_run": False,
        "prs": {"1": {"action": "needs-review", "detail": "could not trace: x"}},
        "errors": errors,
    })
    monkeypatch.setattr("sys.argv", ["eligibility", "--date", "2026-10-12", "--target-token", "t"])
    if exits:
        with pytest.raises(SystemExit):
            eligibility.main()
    else:
        eligibility.main()
    assert any(
        r.levelname == "WARNING" and "1 PR(s) need manual review: #1: could not trace: x" in r.getMessage()
        for r in caplog.records
    )


def test_run_queues_only_on_high_confidence(wired):
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "confidence": "medium",
                        "branches": ["9.1"], "reason": "Maybe fixes f."}]),
    )
    assert result["prs"]["101"] == {
        "action": "not-queued", "confidence": "medium",
        "branches": ["9.1"], "reason": "Maybe fixes f.",
    }
    assert result["errors"] == [] and wired.queued == []
    assert "| #101 | not-queued (medium confidence) | 9.1 |" in eligibility._summary(result)


def _on_both_branches(monkeypatch):
    """History puts the code every PR changes on both release branches, of those it is asked for."""
    monkeypatch.setattr(eligibility, "trace_origins", lambda _repo_dir, _source, branches, **_: (
        LineOrigin("old (#1)", "2000-01-01T00:00:00+00:00", tuple(b for b in ("9.1", "9.0") if b in branches)),
    ))


def _for_both(number: int = 101) -> list[dict[str, Any]]:
    """PR *number* is a fix for both branches, and the others are no fix."""
    return [
        {"pr": pr, "backport": True, "branches": ["9.1", "9.0"], "reason": "Fixes f."} if pr == number
        else {"pr": pr, "backport": False, "reason": "Refactor."}
        for pr in (101, 102, 103)
    ]


def test_run_does_not_queue_a_verdict_that_skips_a_branch(wired, monkeypatch):
    """9.1 was cut after 9.0 and lacks the fix too: an answer for 9.0 alone is one for a maintainer."""
    _on_both_branches(monkeypatch)
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.0"], "reason": "Fixes f."}]),
    )
    assert result["prs"]["101"] == {
        "action": "not-queued", "confidence": "medium", "skipped": ["9.1"],
        "branches": ["9.0"], "reason": "Fixes f.",
    }
    assert wired.queued == []
    assert "| #101 | not-queued (medium confidence) | 9.0 | Fixes f. (skips 9.1) |" in eligibility._summary(result)


def test_run_queues_a_verdict_that_stops_at_a_newer_branch(wired, monkeypatch):
    """Leaving out the oldest branch skips nothing: the defect may have come in after it was cut."""
    _on_both_branches(monkeypatch)
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}]),
    )
    assert result["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11)]


def test_run_does_not_count_a_newer_branch_that_has_the_change_as_skipped(wired, monkeypatch, upstream):
    """9.1 got the fix by a backport of its own: an answer for 9.0 alone leaves no branch without it."""
    _on_both_branches(monkeypatch)
    _git(upstream["path"], "checkout", "-q", "9.1")
    _commit(upstream["path"], "feat.c", "int f(void) { return 1; }\n", "fix feature (#101)")
    _git(upstream["path"], "checkout", "-q", "unstable")
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.0"], "reason": "Fixes f."}]),
    )
    assert result["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 10)]


def test_run_does_not_count_a_newer_branch_whose_project_holds_the_pr_as_skipped(wired, monkeypatch):
    """Queued for 9.1 by hand before that branch was released, which settles nothing for 9.0."""
    _on_both_branches(monkeypatch)
    wired.nodes[0]["projectItems"] = {"nodes": [{"project": {"number": 11, "owner": {"login": "org"}}}]}
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.0"], "reason": "Fixes f."}]),
    )
    assert result["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 10)]


def _ga_before_the_merge(monkeypatch):
    """Both branches were GA when the PRs merged: a project of theirs that holds a PR is a maintainer's decision."""
    before = datetime(1999, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(eligibility, "ga_dates", lambda _, branches: {b: before for b in branches})


def _taken_while_judged(wired, project: int):
    """A model that answers for both branches, while a maintainer puts #101 on *project*."""
    model = _model(_for_both())

    def run_fn(prompt: str, **kwargs: Any) -> tuple[str, str, int]:
        wired.nodes[0]["projectItems"] = {"nodes": [{"project": {"number": project, "owner": {"login": "org"}}}]}
        return model(prompt, **kwargs)
    return run_fn


def test_run_leaves_a_pr_maintainers_took_to_a_ga_branch_while_it_was_judged(wired, monkeypatch):
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t",
                             run_fn=_taken_while_judged(wired, 10))
    assert result["prs"]["101"] == {"action": "triaged", "triaged_on": ["9.0"]}
    assert result["errors"] == [] and wired.queued == []


def test_run_queues_beside_a_pre_ga_branch_that_took_the_pr_while_it_was_judged(wired, monkeypatch):
    """It decides nothing for the others, as before judging, and its project is not written to."""
    _on_both_branches(monkeypatch)
    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t",
                             run_fn=_taken_while_judged(wired, 10))
    assert result["prs"]["101"]["action"] == "queued" and result["errors"] == []
    assert wired.queued == [(101, 11)]


def test_run_queues_on_no_project_when_one_cannot_take_the_pr(wired, monkeypatch):
    _on_both_branches(monkeypatch)
    wired.github.without_option.add(10)
    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    failure = "Project status field 'Status' has no 'To be backported' option"
    assert result["prs"]["101"] == {"action": "error", "branches": ["9.1", "9.0"], "detail": failure}
    assert result["errors"] == [f"#101: {failure}"]
    assert wired.queued == [] and not any("mutation" in query for query in wired.github.queries)
    # The run's page shows what failed, and not why the PR should be backported.
    assert f"| #101 | error | 9.1, 9.0 | {failure} |" in eligibility._summary(result)
    assert eligibility.workflow_annotations(result) == [
        f"::warning title=Backport eligibility #101::error: {failure}",
    ]


@pytest.mark.parametrize(("item", "state"), [
    # The run that added it ended before it set the status: before the project's own rule had set one, or after.
    (_item(11, _AGENT), "begun"),
    (_item(11, _AGENT, "Todo"), "begun"),
    # A second rule of the project's wrote over the first's, seconds later.
    (_item(11, _AGENT, "Done", changed="2000-01-01T00:00:03Z"), "begun"),
    (_item(11, _AGENT, "To be backported", changed=True), "settled"),
    (_item(11, _AGENT, "To Be Backported", first_by=_AGENT), "settled"),
    # A project whose own rule gives a new item that status.
    (_item(11, _AGENT, "To be backported"), "settled"),
    # The backport is on the branch by now, or a maintainer has answered: over the rule's status or the agent's, as
    # the first to set one, or by archiving it.
    (_item(11, _AGENT, "Done", changed=True), "settled"),
    (_item(11, _AGENT, "Don't backport yet", changed=True), "settled"),
    (_item(11, _AGENT, "Todo", changed=True), "settled"),
    (_item(11, _AGENT, "Don't backport yet", first_by=_MAINTAINER), "settled"),
    (_item(11, _AGENT, archived=True), "settled"),
    # Somebody else's item, whatever its status, and a user who took the App's name.
    (_item(11, _MAINTAINER), "theirs"),
    (_item(11, _MAINTAINER, "To be backported"), "theirs"),
    (_item(11, _RULE, "Todo"), "theirs"),
    (_item(11, ("User", "valkeyrie-ops"), "To be backported"), "theirs"),
    ({"project": {"number": 11, "owner": {"login": "org"}}, "creator": None}, "theirs"),
])
def test_an_item_the_agent_made_is_begun_until_it_has_a_status_that_somebody_gave_it(item, state):
    """GitHub names who set a status first, also once somebody else has changed it."""
    pr = eligibility._pr_from_node({**_merged(), "projectItems": {"nodes": [item]}}, "org")
    assert pr is not None and eligibility._item_state(item) == state
    # One only begun is as good as none: the PR is added again, which returns the item.
    assert pr.project_numbers == (frozenset({11}) if state == "theirs" else frozenset())
    assert pr.queued_project_numbers == (frozenset({11}) if state == "settled" else frozenset())


def _queue(github: _GitHub, tmp_path: Path, triaged: Any = lambda *_: [], on: set[str] | None = None) -> list[str]:
    """Queue #101 for the branches it is not on by *on*, which no maintainer has taken it to."""
    source = eligibility._pr_from_node(github.nodes[0], "org")
    assert source is not None
    on = set() if on is None else on
    _queued, taken = eligibility._queue(
        github, source, [b for b in ("9.1", "9.0") if b not in on], repo_entry=_repo_entry(tmp_path),
        base_branch="unstable", triaged=triaged, on=on,
    )
    return taken


def _merged(*projects: int) -> dict[str, Any]:
    """#101 as GitHub gives it, put on *projects* by a maintainer."""
    return {"id": "PR_101", "number": 101, "mergedAt": "2000-01-01T00:00:00Z", "mergeCommit": {"oid": "a" * 40},
            "projectItems": {"nodes": [_item(p) for p in projects]}}


@pytest.mark.parametrize("project", [11, 10])
@pytest.mark.parametrize("step", ["read", "add", "answer", "wait", "status"])
def test_whatever_step_of_queueing_a_pr_fails_the_next_try_finishes_it(tmp_path, step, project):
    github = _GitHub([_merged()])
    github.failing.add((step, project))
    on: set[str] = set()
    with pytest.raises(RuntimeError, match="^failed for 9.1: " if project == 11 else "^failed for 9.0: "):
        _queue(github, tmp_path, on=on)
    assert github.queued == ([] if project == 11 else [(101, 11)]) and on == (set() if project == 11 else {"9.1"})
    github.failing.clear()
    assert _queue(github, tmp_path, on=on) == [] and on == {"9.1", "9.0"}
    assert github.queued == [(101, 11), (101, 10)]


def test_a_project_a_maintainer_put_the_pr_on_is_not_written_to(tmp_path):
    github = _GitHub([_merged(11)])
    assert _queue(github, tmp_path) == []
    assert github.queued == [(101, 10)] and github.nodes[0]["projectItems"]["nodes"][0] == _item(11)
    # Nor is anything where they put it on each one: the result says where the PR is, and not that it was queued.
    github = _GitHub([_merged(11, 10)])
    assert _queue(github, tmp_path) == ["9.1", "9.0"] and github.queued == []


def test_a_project_that_took_the_pr_while_another_was_written_to_is_left_alone(tmp_path):
    """Waiting for one project's own rule can take a minute. The PR is on the first by then: it is no longer asked
    whether a maintainer had decided where it goes, and what they put it on is as they left it."""
    class ByHand(_GitHub):
        def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            answer = super().execute(query, variables)
            if "fieldValueByName" in query and 10 not in self.holding(101):
                self.nodes[0]["projectItems"]["nodes"].append(_item(10))
            return answer

    github = ByHand([_merged()])
    assert _queue(github, tmp_path, lambda _source, held: sorted(held)) == []
    assert github.holding(101) == [11, 10] and github.queued == [(101, 11)]


def _next_run(wired, tmp_path: Path, first: dict[str, Any] | None, **kwargs: Any) -> dict[str, Any]:
    """The run after *first*, or after one whose result cannot be read, with GitHub well again."""
    wired.github.failing.clear()
    prior = eligibility.load_prior_results([_prior_file(tmp_path, first)], "org/core") if first else {}
    return eligibility.run(repo_entry=wired.entry, date="2026-10-13", token="t", prior=prior,
                           **{"run_fn": _model(_for_both()), **kwargs})


@pytest.mark.parametrize("named", [(), (101,)])
@pytest.mark.parametrize("read", [True, False])
@pytest.mark.parametrize("failing", [("status", 11), ("answer", 11), ("add", 10), ("status", 10)])
def test_the_run_after_one_that_could_not_queue_a_pr_goes_on(wired, monkeypatch, tmp_path, failing, read, named):
    """What the failed run left on a project would read as a maintainer's decision, and the PR be queued nowhere
    else. The project says that it is not, also where the failed run's result cannot be read, as when it is re-run."""
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    wired.github.failing.add(failing)
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    on_first = failing[1] == 10
    assert first["prs"]["101"]["action"] == "error" and len(first["errors"]) == 1
    assert first["errors"][0].endswith("; queued for 9.1") is on_first is (first["prs"]["101"].get("queued_on") == ["9.1"])
    second = _next_run(wired, tmp_path, first if read else None, pr_numbers=named)
    assert second["prs"]["101"] == {"action": "queued", "reason": "Fixes f.", **(
        {"branches": ["9.0"], "queued_on": ["9.1"]} if on_first else {"branches": ["9.1", "9.0"]}
    )}
    assert second["errors"] == [] and wired.queued == [(101, 11), (101, 10)]


def test_what_a_maintainer_puts_on_a_project_after_a_failed_run_stands(wired, monkeypatch, tmp_path):
    """The failed run had not reached that project, and its item is theirs, with where they say the PR goes."""
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    wired.github.failing.add(("add", 11))
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    item = _item(11, status="In progress", first_by=_MAINTAINER)
    wired.nodes[0]["projectItems"] = {"nodes": [item]}
    second = _next_run(wired, tmp_path, first, run_fn=_model([]))
    assert second["prs"]["101"] == {"action": "triaged", "triaged_on": ["9.1"]}
    assert wired.queued == [] and wired.nodes[0]["projectItems"] == {"nodes": [item]}


@pytest.mark.parametrize(("item", "read"), [
    # They disagree the way the documents tell them to.
    (_item(11, _AGENT, "Don't backport yet", changed=True), True),
    (_item(11, _AGENT, "Don't backport yet", changed=True), False),
    (_item(11, _AGENT, "Done", changed=True), False),
    # Or they take the item off, which only the result of the run that queued it still says.
    (None, True),
])
def test_what_a_failed_run_queued_is_not_queued_again_whatever_became_of_it(wired, monkeypatch, tmp_path, item, read):
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    wired.github.failing.add(("add", 10))
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    wired.nodes[0]["projectItems"] = {"nodes": [item] if item else []}
    second = _next_run(wired, tmp_path, first if read else None)
    assert second["prs"]["101"] == {
        "action": "queued", "branches": ["9.0"], "reason": "Fixes f.", "queued_on": ["9.1"],
    }
    assert wired.queued == [(101, 11), (101, 10)]
    assert wired.nodes[0]["projectItems"]["nodes"][:-1] == ([item] if item else [])


@pytest.mark.parametrize("item", [
    _item(11, _AGENT, "Don't backport yet", changed=True), _item(11, _AGENT, "Todo", archived=True),
])
def test_an_item_a_maintainer_answers_while_the_pr_is_judged_is_left_as_they_left_it(wired, monkeypatch, tmp_path, item):
    """The run before had only begun it, so the PR was judged for that branch again."""
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    wired.github.failing.add(("status", 11))
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    model = _model(_for_both())

    def answered(prompt: str, **kwargs: Any) -> tuple[str, str, int]:
        wired.nodes[0]["projectItems"] = {"nodes": [item]}
        return model(prompt, **kwargs)

    second = _next_run(wired, tmp_path, first, run_fn=answered)
    assert second["prs"]["101"] == {
        "action": "queued", "branches": ["9.0"], "reason": "Fixes f.", "queued_on": ["9.1"],
    }
    assert wired.queued == [(101, 10)] and wired.nodes[0]["projectItems"]["nodes"][0] == item


def test_what_a_run_queued_is_remembered_through_one_that_could_not_decide(wired, monkeypatch, tmp_path):
    """The newest result is the one the next run reads: with nothing in it of the first run's, the PR went back on the
    project a maintainer had taken it off."""
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    wired.github.failing.add(("add", 10))
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    wired.nodes[0]["projectItems"] = {"nodes": [None]}
    second = _next_run(wired, tmp_path, first)
    assert second["prs"]["101"] == {"action": "undecided", "queued_on": ["9.1"]}
    wired.nodes[0]["projectItems"] = {"nodes": []}
    third = _next_run(wired, tmp_path, second)
    assert third["prs"]["101"]["branches"] == ["9.0"] and wired.queued == [(101, 11), (101, 10)]


@pytest.mark.parametrize(("verdict", "outcome"), [
    ({"confidence": "medium", "branches": ["9.0"], "reason": "maybe"}, "not-queued (medium confidence)"),
    ({"backport": False, "reason": "maybe"}, "not-eligible"),
])
def test_a_run_that_does_not_queue_a_pr_says_where_an_earlier_one_did(wired, monkeypatch, tmp_path, verdict, outcome):
    """The sweep backports it to one branch, and nothing said that the others would not get it."""
    _on_both_branches(monkeypatch)
    wired.github.failing.add(("add", 10))
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    second = _next_run(wired, tmp_path, first, run_fn=_model([{"pr": 101, "backport": True, **verdict}]))
    assert second["prs"]["101"]["queued_on"] == ["9.1"]
    (row,) = [line for line in eligibility._summary(second).splitlines() if line.startswith("| #101 ")]
    assert f"| {outcome} |" in row and row.endswith("| maybe (an earlier run put it on the project of 9.1) |")
    assert [line for line in eligibility.workflow_annotations(second) if "#101" in line] == [
        f"::warning title=Backport eligibility #101::{outcome.split()[0]}: maybe (an earlier run put it on the project of 9.1)",
    ]


def test_a_pr_the_agent_queued_everywhere_is_settled_without_the_result_of_that_run(wired, monkeypatch, tmp_path):
    """It is not judged again, and what a maintainer then takes off a project stays off by the new result."""
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    prompts: list[str] = []
    second = _next_run(wired, tmp_path, None, run_fn=_model(_for_both(), prompts))
    assert second["prs"]["101"] == {"action": "queued", "branches": ["9.1", "9.0"], "reason": "an earlier run put it there"}
    assert prompts and not any('"number": 101' in prompt for prompt in prompts)
    del wired.nodes[0]["projectItems"]
    third = _next_run(wired, tmp_path, second, run_fn=_never_called)
    assert third["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11), (101, 10)]


def test_a_sweep_that_picked_up_what_a_run_queued_decides_nothing(wired, monkeypatch, tmp_path, upstream):
    """9.1's project had the PR when 9.0's failed, and the sweep picked it up before the next run."""
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    wired.github.failing.add(("add", 10))
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()))
    assert wired.queued == [(101, 11)]
    _git(upstream["path"], "checkout", "-q", "-b", "agent/backport/sweep/9.1", "9.1")
    _commit(upstream["path"], "feat.c", "int f(void) { return 1; }\n", "fix feature (#101)")
    _git(upstream["path"], "checkout", "-q", "unstable")
    second = _next_run(wired, tmp_path, first, run_fn=_model([
        {"pr": 101, "backport": True, "branches": ["9.0"], "reason": "Fixes f."}]))
    assert second["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11), (101, 10)]


@pytest.mark.parametrize("at", [("wait", 11), ("read", 10)])
def test_the_run_after_one_cut_short_while_it_queued_a_pr_finishes_it(wired, monkeypatch, tmp_path, at):
    _on_both_branches(monkeypatch)
    _ga_before_the_merge(monkeypatch)
    out = tmp_path / "result.json"
    reach = wired.github._reach

    def stopped(step: str, project: int) -> None:
        if (step, project) == at:
            raise KeyboardInterrupt
        reach(step, project)

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(wired.github, "_reach", stopped)
        eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model(_for_both()),
                        output=str(out))
    assert wired.github.holding(101) == [11] and not out.exists()
    second = _next_run(wired, tmp_path, None)
    assert second["prs"]["101"]["action"] == "queued" and second["prs"]["101"]["branches"][-1] == "9.0"
    assert wired.queued == [(101, 11), (101, 10)]


def test_a_result_is_written_whole_or_not_at_all(monkeypatch, tmp_path):
    """The step that uploads it may read it, and the run may be stopped, while the next one is written."""
    out = tmp_path / "result.json"
    eligibility._write_result(str(out), {"batch": 1})
    monkeypatch.setattr(eligibility.os, "replace", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        eligibility._write_result(str(out), {"batch": 2})
    assert json.loads(out.read_text()) == {"batch": 1}


def test_run_cut_short_in_a_batch_leaves_the_prs_it_queued_to_the_next_run(wired, monkeypatch, tmp_path):
    """One batch is all of most runs, and queueing one PR can take minutes."""
    _on_both_branches(monkeypatch)
    out = tmp_path / "result.json"
    both = _model([v for pr in (101, 103) for v in _for_both(pr) if v["pr"] == pr])
    queue = eligibility._queue

    def stopped(gql: Any, source: MergedSourcePR, *args: Any, **kwargs: Any) -> tuple[list[str], list[str]]:
        if source.number == 103:
            raise KeyboardInterrupt
        return queue(gql, source, *args, **kwargs)

    monkeypatch.setattr(eligibility, "precheck", lambda *_args, **_kwargs: "HEAD")
    monkeypatch.setattr(eligibility, "_queue", stopped)
    with pytest.raises(KeyboardInterrupt):
        eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=both, output=str(out))
    assert json.loads(out.read_text())["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11), (101, 10)]


def test_run_cut_short_leaves_the_batches_it_queued_to_the_next_run(wired, monkeypatch, tmp_path):
    monkeypatch.setattr(eligibility, "_BATCH_SIZE", 1)
    _on_both_branches(monkeypatch)
    out = tmp_path / "result.json"
    model = _model(_for_both())

    def run_fn(prompt: str, **kwargs: Any) -> tuple[str, str, int]:
        if '"number": 101' in prompt:
            return model(prompt, **kwargs)
        # The job is stopped while the next batch is judged.
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=run_fn, output=str(out))
    assert wired.queued == [(101, 11), (101, 10)]
    # A maintainer takes #101 off its projects. The next run judges what was not reached, and not #101 again.
    del wired.nodes[0]["projectItems"]
    prompts: list[str] = []
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-13", token="t", run_fn=_model(_for_both(), prompts),
        prior=eligibility.load_prior_results([out], "org/core"),
    )
    assert result["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11), (101, 10)]
    assert prompts and not any('"number": 101' in prompt for prompt in prompts)


def test_run_gives_the_model_branch_evidence_and_linked_issues(wired):
    wired.nodes[0]["closingIssuesReferences"] = {"nodes": [{"number": 9, "title": "f breaks", "body": "b"}]}
    prompts: list[str] = []
    eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t", dry_run=True,
        run_fn=_model([{"pr": 101, "backport": False, "reason": "r"}], prompts),
    )
    payload = json.loads(prompts[0].split("## Pull requests (JSON)\n", 1)[1].split("\n## Output", 1)[0])
    assert payload[0]["linked_issues"] == ["#9 f breaks\nb"]
    assert payload[0]["branch_evidence"]["9.1"]["modified_files_present"] == ["feat.c"]
    assert payload[0]["branch_evidence"]["9.1"]["patch_applies_cleanly"] is True


def test_prompt_asks_for_precision():
    prompt = eligibility._PROMPT_TEMPLATE
    assert "when the evidence is thin, answer true" not in prompt.lower()
    assert "confidence" in prompt and "a fix for a flaky test" in prompt.lower()


@pytest.mark.parametrize(("value", "expected"), [
    ("4849,4880", [4849, 4880]), (" #4644 , 4849 ", [4644, 4849]), ("4849 4880", [4849, 4880]),
])
def test_parse_pr_numbers(value, expected):
    assert eligibility.parse_pr_numbers(value) == expected


@pytest.mark.parametrize("value", ["", "4849,abc", "0", "4849;rm -rf /"])
def test_parse_pr_numbers_rejects_anything_else(value):
    with pytest.raises(ValueError):
        eligibility.parse_pr_numbers(value)


def test_fetch_merged_prs_reports_a_number_that_is_not_a_pr():
    # GitHub fails the whole query for one number that is not a pull request.
    class Gql:
        def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            if "p99999999:" in query:
                raise RuntimeError(
                    "GraphQL errors: Could not resolve to a PullRequest with the number of 99999999."
                )
            return {"repository": {
                "p7": {"number": 7, "mergedAt": "x", "mergeCommit": {"oid": "a"}, "baseRefName": "unstable"},
            }}

    prs, problems = eligibility.fetch_merged_prs(
        Gql(), repo="org/core", base_branch="unstable", numbers=[7, 99999999], project_owner="org",
    )
    assert [pr.number for pr in prs] == [7]
    assert problems == ["#99999999: not a merged pull request"]


def test_fetch_merged_prs_other_graphql_errors_still_raise():
    class Gql:
        def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("GraphQL errors: rate limited")

    with pytest.raises(RuntimeError, match="rate limited"):
        eligibility.fetch_merged_prs(
            Gql(), repo="org/core", base_branch="unstable", numbers=[7], project_owner="org",
        )


def test_fetch_merged_prs_reports_unusable_numbers():
    calls: list[tuple[str, dict[str, Any]]] = []

    class Gql:
        def execute(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            calls.append((query, variables))
            return {"repository": {
                "p7": {"number": 7, "mergedAt": "x", "mergeCommit": {"oid": "a"}, "baseRefName": "unstable"},
                "p8": {"number": 8, "mergedAt": None, "mergeCommit": None, "baseRefName": "unstable"},
                "p9": {"number": 9, "mergedAt": "x", "mergeCommit": {"oid": "b"}, "baseRefName": "9.0"},
                "p10": None,
            }}

    prs, problems = eligibility.fetch_merged_prs(
        Gql(), repo="org/core", base_branch="unstable", numbers=[10, 9, 8, 7, 7], project_owner="org",
    )
    assert [pr.number for pr in prs] == [7]
    assert problems == [
        "#8: not a merged pull request",
        "#9: merged into 9.0, not unstable",
        "#10: not a merged pull request",
    ]
    query, variables = calls[0]
    assert variables == {"owner": "org", "name": "core"}
    assert "p7: pullRequest(number: 7) { ...PrFields }" in query and "fragment PrFields" in query


def test_run_evaluates_named_prs_instead_of_a_date_window(wired):
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t", pr_numbers=[103, 101],
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}]),
    )
    assert not any("search(" in query for query in wired.github.queries)
    assert result["requested_prs"] == [101, 103]
    assert result["prs"] == {
        "101": {"action": "queued", "branches": ["9.1"], "reason": "Fixes f."},
        "103": {"action": "not-eligible", "detail": "only adds new files"},
    }
    assert wired.queued == [(101, 11)]
    assert eligibility._summary(result).startswith("## Backport eligibility for org/core, PRs #101, #103")


def test_main_passes_named_prs(monkeypatch):
    seen: dict[str, Any] = {}
    monkeypatch.setattr(eligibility, "load_registry", lambda _: SimpleNamespace(get_repo=lambda _: None))
    monkeypatch.setattr(eligibility, "emit_job_summary", lambda _: None)

    def fake_run(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"repo": "org/core", "since": "x", "date": "x", "requested_prs": [4849],
                "dry_run": True, "prs": {}, "errors": []}

    monkeypatch.setattr(eligibility, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["eligibility", "--prs", "4849", "--target-token", "t", "--dry-run"])
    eligibility.main()
    assert seen["pr_numbers"] == [4849] and seen["dry_run"] is True


def test_pr_on_the_open_backport_sweep_counts_as_landed(clone, upstream):
    # #101's fix is cherry-picked to the 9.1 sweep branch, not yet merged to 9.1.
    repo = upstream["path"]
    _git(repo, "checkout", "-q", "-b", "agent/backport/sweep/9.1", "9.1")
    _git(repo, "cherry-pick", upstream["shas"][101])
    _git(repo, "commit", "-q", "--amend", "-m", "fix feature (#101)")
    _git(repo, "checkout", "-q", "unstable")
    dest = Path(clone).parent / "clone-sweep"
    subprocess.run(["git", "clone", "-q", "--no-checkout", str(repo), str(dest)],
                   check=True, capture_output=True)
    history = eligibility.BranchHistory(str(dest))
    assert history.present("9.1", {101: "2000-01-01T00:00:00Z"}) == {101}
    assert history.present("9.0", {101: "2000-01-01T00:00:00Z"}) == set()
    origins = eligibility.trace_origins(str(dest), _pr(101, upstream["shas"][101]), ["9.1"])
    assert Candidate(_pr(101, upstream["shas"][101]), origins).branches == set()


def test_parse_reads_failure_sites():
    parsed = eligibility._parse_verdicts(json.dumps({"verdicts": [
        {"pr": 1, "backport": True, "confidence": "high", "branches": [
            {"branch": "9.1", "why": "w", "failure_site": {"file": "src/expire.c", "symbol": "serverAssert(t >= 0)"}},
            {"branch": "9.0", "failure_site": "not an object"},
        ]},
    ]}), {1: {"9.1", "9.0"}})
    assert parsed is not None
    assert parsed[1].sites == (("9.1", "src/expire.c", "serverAssert(t >= 0)"),)


def _verdict(*sites: tuple[str, str, str]) -> eligibility.Verdict:
    branches = tuple(dict.fromkeys(b for b, _, _ in sites)) or ("9.1", "9.0")
    return eligibility.Verdict(True, branches, "r", "high", sites)


def test_verify_sites_drops_a_branch_without_the_failure_site(clone):
    # feat.c (and f) reached 9.1 by cherry-pick; 9.0 never had it.
    verdict = eligibility.verify_sites(clone, _verdict(
        ("9.1", "feat.c", "int f(void)"), ("9.0", "feat.c", "int f(void)"),
    ))
    assert verdict.branches == ("9.1",) and verdict.dropped == ("9.0",)
    assert verdict.confidence == "high"


def test_verify_sites_with_no_site_left_is_never_commented(clone):
    verdict = eligibility.verify_sites(clone, _verdict(("9.0", "old.c", "serverAssert(t >= 0)")))
    assert verdict.branches == () and verdict.confidence == "low"


def test_verify_sites_unchecked_site_downgrades_to_medium(clone):
    verdict = eligibility.verify_sites(clone, _verdict(("9.1", "feat.c", ""), ("9.0", "old.c", "int a;")))
    assert verdict.branches == ("9.1", "9.0") and verdict.confidence == "medium"


def test_verify_sites_falls_back_to_the_tree_for_a_moved_file(clone):
    # The model may name the development branch's path for a file a release
    # branch keeps elsewhere; the site is then searched for in the whole tree.
    verdict = eligibility.verify_sites(clone, _verdict(("9.0", "src/renamed.c", "int c;")))
    assert verdict.branches == ("9.0",)


def test_verify_sites_ignores_whitespace(clone):
    # 7.2 predates the clang-format reformat, so a site quoted from current
    # code is spaced differently there; it is still the same code.
    for path in ("feat.c", ""):
        verdict = eligibility.verify_sites(clone, _verdict(("9.1", path, "int f( void ){return 0;}")))
        assert verdict.branches == ("9.1",), path
    assert eligibility.verify_sites(clone, _verdict(("9.1", "feat.c", "int f(int)"))).branches == ()


@pytest.mark.parametrize("symbol", ["}", "0", "->", "int", "  ;  ", "a b", ".*"])
def test_verify_sites_a_trivial_site_proves_nothing(clone, symbol):
    # A site that matches nearly any tree is unchecked: kept, but never commented.
    verdict = eligibility.verify_sites(clone, _verdict(("9.0", "old.c", symbol)))
    assert verdict.branches == ("9.0",) and verdict.confidence == "medium"


def test_verify_sites_patterns_are_fixed_strings(clone):
    # A regex or option-looking site matches only itself, literally.
    for symbol in ("--all-match", "int [a-c];"):
        assert eligibility.verify_sites(clone, _verdict(("9.0", "", symbol))).branches == ()


def test_run_does_not_queue_when_the_failure_site_is_missing(wired):
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "reason": "crash", "branches": [
            {"branch": "9.1", "failure_site": {"file": "feat.c", "symbol": "serverAssert(t >= 0)"}},
        ]}]),
    )
    assert result["prs"]["101"]["action"] == "not-queued"
    assert result["prs"]["101"]["failure_site_missing_on"] == ["9.1"]
    assert wired.queued == []


def test_run_pr_maintainers_queued_on_a_ga_branch_is_triaged(wired, monkeypatch):
    # Queued for every GA branch but one (here 9.0). The branch
    # maintainers left out (9.1) is their decision too, so the PR is settled
    # before the model and never sent to it.
    wired.nodes[0]["projectItems"] = {"nodes": [{"project": {"number": 10, "owner": {"login": "org"}}}]}
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(eligibility, "ga_dates", lambda *_: {"9.0": epoch, "9.1": epoch})
    prompts: list[str] = []
    model = _model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}])

    def run_fn(prompt, **kwargs):
        prompts.append(prompt)
        return model(prompt, **kwargs)

    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=run_fn)
    assert result["prs"]["101"] == {"action": "triaged", "triaged_on": ["9.0"]}
    assert result["errors"] == [] and wired.queued == []
    assert not any('"number": 101' in prompt for prompt in prompts)
    assert "already taken to 9.0" in eligibility._summary(result)


def test_run_queue_on_a_pre_ga_branch_is_not_triage(wired, monkeypatch):
    # Every PR lands on a pre-GA branch (here 9.0); that says nothing about
    # backports, so the PR is still queued for the GA branch 9.1.
    wired.nodes[0]["projectItems"] = {"nodes": [{"project": {"number": 10, "owner": {"login": "org"}}}]}
    monkeypatch.setattr(eligibility, "ga_dates", lambda *_: {"9.1": datetime(2001, 1, 1, tzinfo=timezone.utc)})
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}]),
    )
    assert result["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11)]


def test_run_queues_for_a_pre_ga_branch(wired, monkeypatch):
    # A registered branch with only an RC is still a release branch that can
    # miss a fix merged to the development branch after it was cut.
    monkeypatch.setattr(eligibility, "ga_dates", lambda *_: {})
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}]),
    )
    assert result["released_branches"] == ["9.1", "9.0"]
    assert result["prs"]["101"] == {
        "action": "queued", "branches": ["9.1"], "reason": "Fixes f.",
    }
    assert wired.queued == [(101, 11)]


def test_run_pr_landed_on_a_ga_branch_is_triaged(wired, monkeypatch, upstream):
    # #102 already landed on 9.0; with 9.0 GA that is a maintainer decision.
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(eligibility, "ga_dates", lambda *_: {"9.0": epoch, "9.1": epoch})
    wired.nodes[1]["projectItems"] = {"nodes": []}
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": False, "reason": "r"},
                       {"pr": 102, "backport": True, "branches": ["9.1"], "reason": "Fixes old."}]),
    )
    assert result["prs"]["102"]["action"] == "triaged"
    assert result["prs"]["102"]["triaged_on"] == ["9.0"]
    assert wired.queued == []


def test_prompt_asks_for_failure_sites_on_the_named_branches():
    prompt = eligibility._PROMPT_TEMPLATE
    assert "failure_site" in prompt and "not on the development branch" in prompt


def test_run_merge_commit_not_on_the_development_branch_is_not_on_base(wired, upstream, monkeypatch):
    # GitHub says merged, but unstable was reset past the commit.
    repo = upstream["path"]
    _git(repo, "checkout", "-q", "-b", "abandoned")
    orphan = _commit(repo, "old.c", "int a;\nint b;\nint x;\n", "lost change (#106)")
    _git(repo, "checkout", "-q", "unstable")

    def no_triage(*args: Any, **kwargs: Any) -> list[str]:
        raise AssertionError("history must not be asked about a commit off the branch")

    monkeypatch.setattr(eligibility, "triaged_branches", no_triage)
    wired.nodes[:] = [
        {"number": 106, "mergedAt": "2000-01-01T00:00:00Z", "mergeCommit": {"oid": orphan},
         "commits": {"nodes": [{"commit": {"oid": orphan}}]}},
        {"number": 107, "mergedAt": "2000-01-01T00:00:00Z", "mergeCommit": {"oid": "f" * 40},
         "commits": {"nodes": [{"commit": {"oid": "f" * 40}}]}},
    ]
    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model([]))
    assert result["prs"]["106"]["action"] == "not-on-base"
    assert result["prs"]["107"]["action"] == "not-on-base"
    assert result["errors"] == []


def _test_only_pr(wired, upstream) -> None:
    """Replace the PRs with #108, a deflake of a test 9.1 carries."""
    repo = upstream["path"]
    (repo / "tests").mkdir()
    added = _commit(repo, "tests/t.tcl", "test {x} {\n    after 10\n}\n", "add test (#107)")
    _git(repo, "checkout", "-q", "9.1")
    _git(repo, "cherry-pick", added)
    _git(repo, "checkout", "-q", "unstable")
    deflake = _commit(repo, "tests/t.tcl", "test {x} {\n    wait_for_ok\n}\n", "deflake (#108)")
    wired.nodes[:] = [{"number": 108, "mergedAt": "2000-01-01T00:00:00Z",
                       "mergeCommit": {"oid": deflake},
                       "commits": {"nodes": [{"commit": {"oid": deflake}}]}}]


def test_run_judges_a_test_only_pr_but_never_queues_it(wired, upstream):
    _test_only_pr(wired, upstream)
    prompts: list[str] = []
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 108, "backport": True, "branches": ["9.1"],
                        "reason": "The test flakes on 9.1."}], prompts),
    )
    assert any('"number": 108' in prompt for prompt in prompts)
    entry = result["prs"]["108"]
    assert entry["action"] == "not-queued"
    assert entry["confidence"] == "medium" and entry["branches"] == ["9.1"]
    assert result["errors"] == [] and wired.queued == []


def test_run_test_only_pr_maintainers_queued_is_triaged(wired, upstream, monkeypatch):
    _test_only_pr(wired, upstream)
    wired.nodes[0]["projectItems"] = {"nodes": [{"project": {"number": 11, "owner": {"login": "org"}}}]}
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(eligibility, "ga_dates", lambda *_: {"9.0": epoch, "9.1": epoch})
    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_never_called)
    assert result["prs"]["108"] == {"action": "triaged", "triaged_on": ["9.1"]}


def test_run_docs_only_pr_is_not_eligible_without_the_model(wired, upstream):
    docs = _commit(upstream["path"], "README.md", "# Valkey\n", "docs (#109)")
    wired.nodes[:] = [{"number": 109, "mergedAt": "2000-01-01T00:00:00Z",
                       "mergeCommit": {"oid": docs},
                       "commits": {"nodes": [{"commit": {"oid": docs}}]}}]
    result = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_never_called)
    assert result["prs"]["109"] == {"action": "not-eligible", "detail": "changes only docs"}


def test_reads_labels_of_the_pr_and_its_linked_issues():
    node = TestPrFromNode()._node(
        labels={"nodes": [{"name": "bug"}]},
        closingIssuesReferences={"nodes": [
            {"number": 4764, "title": "t", "body": "b",
             "labels": {"nodes": [{"name": "bug"}, {"name": "performance"}]}},
        ]},
    )
    pr = eligibility._pr_from_node(node, "org")
    assert pr is not None and pr.labels == ("bug", "performance")


def test_the_model_reads_what_committers_wrote_on_the_pr(wired):
    """One was suggested for two branches a day before its maintainer wrote that it could not go there as it was."""
    def said(at: str, who: str, text: str, kind: str = "User") -> dict[str, Any]:
        return {"createdAt": f"2026-01-0{at}T00:00:00Z", "body": text, "author": {"__typename": kind, "login": who}}

    looked_up: list[str] = []
    wired.repo.get_collaborator_permission = lambda login: looked_up.append(login) or (
        "read" if login == "a-contributor" else "write"
    )

    wired.nodes[0].update(
        comments={"nodes": [
            said("4", "a-committer", "I don't think we can take it as is.\n"),
            said("3", "a-contributor", "Do not backport this."),
            said("2", "a-bot", "Coverage went up.", kind="Bot"),
            {**said("2", "gone", "An account that is gone."), "author": None},
        ]},
        reviews={"nodes": [said("1", "another", "x" * 5_000), said("5", "a-committer", "  ")]},
    )
    asked: list[str] = []
    answer = _model([
        {"pr": 101, "backport": True, "confidence": "medium", "branches": ["9.1"], "reason": "A maintainer has doubts."},
    ])

    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=lambda prompt, **options: asked.append(prompt) or answer(prompt, **options),
    )

    [prompt] = asked
    payload = json.loads(prompt.split("## Pull requests (JSON)\n")[1].split("\n\n## Output")[0])
    assert payload[0]["committer_comments"] == [
        "another: " + "x" * eligibility._MAX_COMMENT_CHARS, "a-committer: I don't think we can take it as is.",
    ]
    # Each is asked about once, by what they can do here: what GitHub calls them depends on who asks.
    assert sorted(looked_up) == ["a-committer", "a-contributor", "another"]
    # Left to the maintainers, and listed with the reason.
    assert result["prs"]["101"]["action"] == "not-queued" and wired.queued == []


@pytest.mark.parametrize(("labels", "body"), [
    ({"nodes": [{"name": "performance"}]}, "Fixes a stall."),
    ({"nodes": []}, "A throughput-under-saturation trade-off: fewer stalls, more latency."),
])
def test_run_caps_performance_or_tradeoff_fixes_at_medium(wired, labels, body):
    wired.nodes[0]["labels"] = labels
    wired.nodes[0]["body"] = body
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}]),
    )
    assert result["prs"]["101"]["action"] == "not-queued"
    assert result["prs"]["101"]["confidence"] == "medium"
    assert wired.queued == []




# -- Judging each PR once -------------------------------------------------


def _prior_file(tmp_path: Path, result: dict[str, Any], name: str = "r.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(result))
    return path


def _first_run(wired, tmp_path: Path, *, dry_run: bool, verdict: dict[str, Any]) -> Path:
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t", dry_run=dry_run,
        run_fn=_model([verdict]),
    )
    assert result["version"] == eligibility.RESULT_VERSION
    assert result["released_branches"] == ["9.1", "9.0"]
    return _prior_file(tmp_path, result)


def _never_called(prompt: str, **kwargs: Any) -> tuple[str, str, int]:
    raise AssertionError("the model was asked again")


def test_run_does_not_judge_a_pr_an_earlier_run_settled(wired, tmp_path):
    path = _first_run(wired, tmp_path, dry_run=False, verdict={
        "pr": 101, "backport": True, "confidence": "medium", "branches": ["9.1"], "reason": "maybe",
    })
    prior = eligibility.load_prior_results([path], "org/core")
    result = eligibility.run(
        repo_entry=wired.entry, date="2026-10-13", token="t", run_fn=_never_called, prior=prior,
    )
    entry = result["prs"]["101"]
    assert entry["action"] == "not-queued" and entry["confidence"] == "medium"
    assert entry["judged_on"] == json.loads(path.read_text())["judged_at"][:10]
    assert result["errors"] == [] and wired.queued == []
    # The copy is itself reusable by the run after.
    again = eligibility.load_prior_results([_prior_file(tmp_path, result, "s.json")], "org/core")
    assert again[101].result["action"] == "not-queued"


def test_run_judges_again_when_the_merge_commit_changed(wired, tmp_path):
    path = _first_run(wired, tmp_path, dry_run=False, verdict={
        "pr": 101, "backport": False, "reason": "Refactor."})
    data = json.loads(path.read_text())
    data["merge_shas"]["101"] = "0" * 40
    prior = eligibility.load_prior_results([_prior_file(tmp_path, data)], "org/core")
    prompts: list[str] = []
    eligibility.run(
        repo_entry=wired.entry, date="2026-10-13", token="t", prior=prior,
        run_fn=_model([{"pr": 101, "backport": False, "reason": "r"}], prompts),
    )
    assert len(prompts) == 1


def test_run_judges_again_when_the_released_branches_changed(wired, tmp_path):
    path = _first_run(wired, tmp_path, dry_run=False, verdict={
        "pr": 101, "backport": False, "reason": "Refactor."})
    data = json.loads(path.read_text())
    data["released_branches"] = ["9.0"]
    prior = eligibility.load_prior_results([_prior_file(tmp_path, data)], "org/core")
    prompts: list[str] = []
    eligibility.run(
        repo_entry=wired.entry, date="2026-10-13", token="t", prior=prior,
        run_fn=_model([{"pr": 101, "backport": False, "reason": "r"}], prompts),
    )
    assert len(prompts) == 1


def test_a_queued_pr_stays_settled_when_the_released_branches_changed(wired, tmp_path):
    """Judged again, it would go back on a project a maintainer has taken it off since."""
    path = _first_run(wired, tmp_path, dry_run=False, verdict={
        "pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."})
    assert wired.queued == [(101, 11)]
    del wired.nodes[0]["projectItems"]
    data = json.loads(path.read_text())
    data["released_branches"] = ["9.0"]
    prior = eligibility.load_prior_results([_prior_file(tmp_path, data)], "org/core")
    result = eligibility.run(repo_entry=wired.entry, date="2026-10-13", token="t",
                             run_fn=_never_called, prior=prior)
    assert result["prs"]["101"]["action"] == "queued" and "judged_on" in result["prs"]["101"]
    assert wired.queued == [(101, 11)]


def test_a_dry_run_verdict_is_queued_by_the_next_live_run(wired, tmp_path):
    path = _first_run(wired, tmp_path, dry_run=True, verdict={
        "pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."})
    prior = eligibility.load_prior_results([path], "org/core")
    # Another dry run reuses it.
    dry = eligibility.run(repo_entry=wired.entry, date="2026-10-13", token="t", dry_run=True,
                          run_fn=_never_called, prior=prior)
    assert dry["prs"]["101"]["action"] == "would-queue"
    # A live run judges it again, and queues it.
    live = eligibility.run(
        repo_entry=wired.entry, date="2026-10-13", token="t", prior=prior,
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}]),
    )
    assert live["prs"]["101"]["action"] == "queued"
    assert wired.queued == [(101, 11)]


def test_run_judges_an_undecided_pr_again(wired, tmp_path):
    first = eligibility.run(repo_entry=wired.entry, date="2026-10-12", token="t", run_fn=_model([]))
    assert first["prs"]["101"]["action"] == "undecided"
    prior = eligibility.load_prior_results([_prior_file(tmp_path, first)], "org/core")
    prompts: list[str] = []
    eligibility.run(
        repo_entry=wired.entry, date="2026-10-13", token="t", prior=prior,
        run_fn=_model([{"pr": 101, "backport": False, "reason": "r"}], prompts),
    )
    assert len(prompts) == 1


def test_named_prs_are_judged_afresh(wired, tmp_path, monkeypatch):
    path = _first_run(wired, tmp_path, dry_run=False, verdict={
        "pr": 101, "backport": False, "reason": "Refactor."})
    prior = eligibility.load_prior_results([path], "org/core")
    monkeypatch.setattr(eligibility, "fetch_merged_prs", lambda *_, **__: (
        [eligibility._pr_from_node(wired.nodes[0], "org")], []))
    prompts: list[str] = []
    eligibility.run(
        repo_entry=wired.entry, date="2026-10-13", token="t", prior=prior, pr_numbers=[101],
        run_fn=_model([{"pr": 101, "backport": False, "reason": "r"}], prompts),
    )
    assert len(prompts) == 1


def test_load_prior_results_skips_other_versions_repos_and_garbage(tmp_path):
    good = {"version": eligibility.RESULT_VERSION, "repo": "org/core", "judged_at": "2026-10-12T01:00:00+00:00",
            "dry_run": False, "released_branches": ["9.1"],
            "prs": {"7": {"action": "not-eligible"}}, "merge_shas": {"7": "a" * 40}}
    newer = {**good, "judged_at": "2026-10-13T01:00:00+00:00", "prs": {"7": {"action": "triaged"}}}
    paths = [
        _prior_file(tmp_path, newer, "newer.json"),
        _prior_file(tmp_path, good, "good.json"),
        _prior_file(tmp_path, {**good, "version": None, "prs": {"8": {"action": "not-eligible"}}}, "old.json"),
        _prior_file(tmp_path, {**good, "repo": "org/other", "prs": {"9": {"action": "x"}}}, "other.json"),
    ]
    (tmp_path / "broken.json").write_text("{not json")
    prior = eligibility.load_prior_results([*paths, tmp_path / "broken.json"], "org/core")
    assert set(prior) == {7}
    assert prior[7].result["action"] == "triaged" and prior[7].judged_on == "2026-10-13"


def test_annotations_escape_untrusted_text_and_skip_reused_prs():
    lines = eligibility.workflow_annotations({"prs": {
        "1": {"action": "queued", "branches": ["9.1"], "reason": "50% crash\n::error::x"},
        "2": {"action": "needs-review", "detail": "could not trace"},
        "3": {"action": "not-eligible", "detail": "refactor"},
        "4": {"action": "queued", "branches": ["9.0"], "reason": "r", "judged_on": "2026-10-12"},
    }})
    assert lines == [
        "::notice title=Backport of #1::queued for 9.1: 50%25 crash%0A::error::x",
        "::warning title=Backport eligibility #2::needs-review: could not trace",
    ]


def test_main_writes_output_and_reads_prior_results(monkeypatch, tmp_path, capsys):
    prior_dir = tmp_path / "prior" / "123"
    prior_dir.mkdir(parents=True)
    (prior_dir / "backport-eligibility-result.json").write_text(json.dumps({
        "version": eligibility.RESULT_VERSION, "repo": "valkey-io/valkey",
        "judged_at": "2026-10-12T01:00:00+00:00", "prs": {"5": {"action": "not-eligible"}},
        "merge_shas": {"5": "b" * 40},
    }))
    seen: dict[str, Any] = {}

    def fake_run(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"repo": "valkey-io/valkey", "since": "2026-10-06", "date": "2026-10-12",
                "dry_run": False, "prs": {"6": {"action": "queued", "branches": ["9.1"], "reason": "r"}},
                "errors": []}

    monkeypatch.setattr(eligibility, "load_registry", lambda _: SimpleNamespace(get_repo=lambda _: None))
    monkeypatch.setattr(eligibility, "emit_job_summary", lambda _: None)
    monkeypatch.setattr(eligibility, "run", fake_run)
    out = tmp_path / "result.json"
    monkeypatch.setattr("sys.argv", ["eligibility", "--date", "2026-10-12", "--target-token", "t",
                                     "--prior-results", str(tmp_path / "prior"), "--output", str(out)])
    eligibility.main()
    assert set(seen["prior"]) == {5} and seen["days"] == 7
    # The run writes there too, after every batch.
    assert seen["output"] == str(out)
    assert json.loads(out.read_text())["prs"]["6"]["action"] == "queued"
    assert "::notice title=Backport of #6::queued for 9.1: r" in capsys.readouterr().out


def test_a_pr_taken_off_its_project_is_not_queued_again(wired, tmp_path):
    first = eligibility.run(
        repo_entry=wired.entry, date="2026-10-12", token="t",
        run_fn=_model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}]),
    )
    assert first["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11)]
    # A maintainer takes it off the project: the result of the run that queued it still settles it.
    del wired.nodes[0]["projectItems"]
    prior = eligibility.load_prior_results([_prior_file(tmp_path, first, "1.json")], "org/core")
    second = eligibility.run(repo_entry=wired.entry, date="2026-10-13", token="t",
                             run_fn=_never_called, prior=prior)
    assert second["prs"]["101"]["action"] == "queued" and "judged_on" in second["prs"]["101"]
    assert wired.queued == [(101, 11)]
    # A dry run made by hand in between judges it afresh, and does not undo that for the live run after it.
    model = _model([{"pr": 101, "backport": True, "branches": ["9.1"], "reason": "Fixes f."}])
    dry = eligibility.run(repo_entry=wired.entry, date="2026-10-13", token="t", dry_run=True,
                          pr_numbers=[101], run_fn=model)
    assert dry["prs"]["101"]["action"] == "would-queue"
    prior = eligibility.load_prior_results(
        [_prior_file(tmp_path, first, "1.json"), _prior_file(tmp_path, dry, "2.json")], "org/core")
    third = eligibility.run(repo_entry=wired.entry, date="2026-10-14", token="t",
                            run_fn=_never_called, prior=prior)
    assert third["prs"]["101"]["action"] == "queued" and wired.queued == [(101, 11)]
