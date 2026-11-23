"""Find what the base branch already has of the things a pull request adds.

Two checks, both with git alone:

* Names. The identifiers in the PR's added lines that did not exist where the
  PR branched off are the names it introduces: new functions, configs,
  command names, module API. Each one is searched for on today's base branch,
  as a whole word. A name found only in headers is flagged, because a
  declaration with no use is not an implementation.
* Related changes. Base-branch commits since the PR branched off that touch
  the same files, or mention the PR by number, ranked by how many of the
  PR's files they share. These are the possible replacements the AI reads
  first; they are not conclusions.

Both are leads for the AI step, which decides what they mean.
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Sequence

from scripts.backport.utils import pr_numbers_from_commit_subjects
from scripts.common.proc import git_output
from scripts.stale_pr.models import CodeEvidence, NameUse, RelatedChange

# Long enough to skip loop counters and common words, and shaped like code:
# it has an underscore, or a lower-case letter followed by a capital.
_IDENTIFIER_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{5,}\b")
_CODE_SHAPED_RE = re.compile(r"_|[a-z][A-Z]")
_HEADER_SUFFIXES = (".h", ".hpp")
MAX_NAMES = 60
MAX_FILES_PER_NAME = 5
MAX_RELATED = 15


def code_evidence(repo_dir: str, merge_base: str, head_sha: str, base_sha: str, *, pr_number: int) -> CodeEvidence:
    """Report what *base_sha* has of the names and files ``merge_base..head_sha`` adds."""
    diff = git_output(repo_dir, "diff", "--no-color", "--no-ext-diff", "--unified=0", merge_base, head_sha, "--")
    candidates = added_identifiers(diff)
    existing_before = set(_occurrences(repo_dir, merge_base, candidates))
    new_names = [name for name in candidates if name not in existing_before][:MAX_NAMES]

    on_base = _occurrences(repo_dir, base_sha, new_names)
    names_on_base = tuple(
        NameUse(
            name=name,
            occurrences=sum(on_base[name].values()),
            files=tuple(sorted(on_base[name], key=lambda f: (-on_base[name][f], f))[:MAX_FILES_PER_NAME]),
            headers_only=all(path.endswith(_HEADER_SUFFIXES) for path in on_base[name]),
        )
        for name in new_names if name in on_base
    )

    added_files = _lines(git_output(
        repo_dir, "diff", "--name-only", "--no-renames", "--diff-filter=A", merge_base, head_sha, "--",
    ))
    present = set(_lines(git_output(repo_dir, "ls-tree", "-r", "--name-only", base_sha, "--", *added_files))) if added_files else set()

    return CodeEvidence(
        names_on_base=names_on_base,
        names_checked=len(new_names),
        names_missing=tuple(name for name in new_names if name not in on_base),
        added_files_on_base=tuple(path for path in added_files if path in present),
        related_changes=related_changes(repo_dir, merge_base, head_sha, base_sha, pr_number=pr_number),
    )


def added_identifiers(diff: str) -> list[str]:
    """Code-shaped identifiers on the diff's added lines, in first-seen order."""
    seen: dict[str, None] = {}
    for line in diff.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for token in _IDENTIFIER_RE.findall(line[1:]):
            if _CODE_SHAPED_RE.search(token):
                seen.setdefault(token, None)
    return list(seen)


def related_changes(
    repo_dir: str, merge_base: str, head_sha: str, base_sha: str, *, pr_number: int,
) -> tuple[RelatedChange, ...]:
    """Base commits since *merge_base* that touch the PR's files or mention the PR."""
    pr_files = set(_lines(git_output(repo_dir, "diff", "--name-only", "--no-renames", merge_base, head_sha, "--")))
    found: dict[str, RelatedChange] = {}
    if pr_files:
        for sha, subject, files in _log(repo_dir, f"{merge_base}..{base_sha}", "--", *sorted(pr_files)):
            found[sha] = _change(sha, subject, files & pr_files, mentions=False)
    mention = f"#{pr_number}([^0-9]|$)"
    for sha, subject, files in _log(repo_dir, "-E", f"--grep={mention}", f"{merge_base}..{base_sha}"):
        found[sha] = _change(sha, subject, files & pr_files, mentions=True)
    ranked = sorted(found.values(), key=lambda c: (not c.mentions_pr, -len(c.files)))
    return tuple(ranked[:MAX_RELATED])


def _change(sha: str, subject: str, files: set[str], *, mentions: bool) -> RelatedChange:
    numbers = pr_numbers_from_commit_subjects([subject])
    return RelatedChange(
        sha=sha, subject=subject, pr_number=min(numbers) if numbers else None,
        files=tuple(sorted(files)), mentions_pr=mentions,
    )


def _log(repo_dir: str, *args: str) -> list[tuple[str, str, set[str]]]:
    """(sha, subject, files) for each non-merge commit ``git log *args`` lists, newest first."""
    out = git_output(
        repo_dir, "log", "--no-merges", "--no-color", "--no-renames", "--name-only",
        "--format=%x01%H%x00%s", *args,
    )
    commits = []
    for block in out.split("\x01")[1:]:
        head, _, rest = block.partition("\n")
        sha, _, subject = head.partition("\x00")
        commits.append((sha, subject, set(_lines(rest))))
    return commits


def _occurrences(repo_dir: str, rev: str, names: Sequence[str]) -> dict[str, Counter[str]]:
    """For each of *names* found in *rev*'s tree as a whole word, its count per file."""
    if not names:
        return {}
    args = [arg for name in names for arg in ("-e", name)]
    try:
        out = git_output(repo_dir, "grep", "-I", "-F", "-w", "-o", *args, rev, "--")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return {}  # git grep exits 1 when nothing matches
        raise
    wanted = set(names)
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    prefix = f"{rev}:"
    for line in out.splitlines():
        if not line.startswith(prefix):
            continue
        path, _, match = line[len(prefix):].rpartition(":")
        if match in wanted:
            counts[match][path] += 1
    return dict(counts)


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line]
