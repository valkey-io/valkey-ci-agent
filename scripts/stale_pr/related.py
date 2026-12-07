"""Find what the base branch already has of what a pull request adds, with git alone.

* Files the PR creates that the base branch now has.
* Related changes: base-branch commits since the PR branched off that touch
  the same files, or mention the PR by number, ranked by how many of the
  PR's files they share. These are the possible replacements the AI reads
  first; they are not conclusions.
"""

from __future__ import annotations

from scripts.backport.utils import pr_numbers_from_commit_subjects
from scripts.common.proc import git_output
from scripts.stale_pr.models import CodeEvidence, RelatedChange

MAX_RELATED = 15


def code_evidence(repo_dir: str, merge_base: str, head_sha: str, base_sha: str, *, pr_number: int) -> CodeEvidence:
    """Report what *base_sha* has of the files ``merge_base..head_sha`` adds, and the related changes."""
    added_files = _lines(git_output(
        repo_dir, "diff", "--name-only", "--no-renames", "--diff-filter=A", merge_base, head_sha, "--",
    ))
    present = set(_lines(git_output(repo_dir, "ls-tree", "-r", "--name-only", base_sha, "--", *added_files))) if added_files else set()

    return CodeEvidence(
        added_files_on_base=tuple(path for path in added_files if path in present),
        related_changes=related_changes(repo_dir, merge_base, head_sha, base_sha, pr_number=pr_number),
    )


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


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line]
