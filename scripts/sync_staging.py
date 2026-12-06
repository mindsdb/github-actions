"""Merge main into the checked-out staging branch, landing hotfixes staging already holds.

A hotfix lands on staging first and is then cherry-picked onto main, so by the
time main's push fires the sync, staging usually holds the same change already.
`git merge` still conflicts when staging has since edited a neighboring line,
which is what stopped cowork's sync on 17 Nov: both sides add the same import,
and the line under it differs. Nobody can land that merge by hand on a
squash-only staging, so the train stays red until someone works around it.

So on a conflict this records main as merged and keeps staging's content
(`merge -s ours`), but only when two checks show staging holds every change
main brings:

1. Every commit main gained since the merge base has an equal patch among the
   staging commits made since main last came in. A patch counts as equal when
   `git rev-list --cherry-mark` matches it, or when its patch id from a diff
   with no context lines matches a staging commit's. The second test catches a
   hotfix that staging holds beside other lines main lacks: the changed lines
   are the same, but the three context lines `--cherry-mark` hashes differ.
   That match ignores where the lines sit, so when it holds a commit, staging's
   side of each conflict must also carry every line change main's side makes.
   Releases squash staging into main, so older staging commits never join
   main's history. Comparing with them would let a commit from releases ago
   vouch for a change staging has since undone.
2. Main's changes that merge cleanly change nothing: with each conflict
   resolved to staging's side, the merge gives staging's own tree. This catches
   a change staging applied and then reverted, which still has its equal patch.

If main holds a change staging lacks, a merge commit with no patch to compare,
or a clean change staging's tree doesn't have, it fails as before, and names the
conflicting files, the commits staging lacks and the files that differ.

Run it inside the staging checkout, with the merge identity configured and git
2.43 or later (`merge-tree -X`). Exit 0 means HEAD is a new merge commit ready
to push; exit 1 means a person must merge.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol, Sequence


class Runner(Protocol):
    def __call__(self, argv: Sequence[str], *, stdin: str | None = None) -> "subprocess.CompletedProcess[str]": ...


class Outcome(Enum):
    MERGED = "merged"  # an ordinary merge, no conflict
    MERGED_AS_HELD = "merged-as-held"  # a conflict on changes staging already holds; staging's content kept
    NEEDS_A_PERSON = "needs-a-person"  # a conflict on a change staging lacks


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str

    def __str__(self) -> str:
        return f"{self.sha[:12]} {self.subject}"


@dataclass(frozen=True)
class SyncResult:
    outcome: Outcome
    conflicts: tuple[str, ...] = ()  # files the plain merge conflicted on
    held: tuple[Commit, ...] = ()  # main commits with an equal patch (check 1) among staging's commits since the last sync
    lacking: tuple[Commit, ...] = ()  # main commits with none
    merges: tuple[Commit, ...] = ()  # merge commits on main, which have no patch to compare
    differs: tuple[str, ...] = ()  # files main's side would still change with every conflict resolved to staging's


def _run(argv: Sequence[str], *, stdin: str | None = None) -> "subprocess.CompletedProcess[str]":
    # surrogateescape carries a diff's non-UTF-8 bytes through to `git patch-id` unchanged.
    return subprocess.run(list(argv), input=stdin, capture_output=True, text=True, errors="surrogateescape", check=False)


def _git(runner: Runner, *args: str, stdin: str | None = None) -> str:
    result = runner(["git", *args], stdin=stdin)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


def _commit(runner: Runner, sha: str) -> Commit:
    return Commit(sha, _git(runner, "log", "-1", "--format=%s", sha).strip())


def _zero_context_patch_ids(runner: Runner, *revs: str) -> dict[str, str]:
    """Map each non-merge commit in `revs` to the patch id of its diff with no context lines.

    Only the changed lines and their paths feed the id, so the same change made
    beside different neighboring lines gets the same id. `--full-index` makes a
    binary change hash by its full blob ids. A commit with an empty diff gets no id.
    """
    patches = _git(runner, "log", "--no-merges", "--no-renames", "--full-index", "-p", "-U0", "--format=commit %H", *revs)
    ids = _git(runner, "patch-id", "--stable", stdin=patches)
    return {commit: patch_id for patch_id, commit in (line.split() for line in ids.splitlines())}


def _files_main_would_change(runner: Runner, base_ref: str) -> tuple[str, ...]:
    """Files whose content changes when main merges in with every conflict resolved to staging's side.

    `-s ours` drops all of main's side, its clean hunks included, so only an
    empty answer lets it keep staging's content without losing anything.
    """
    merged = runner(["git", "merge-tree", "--write-tree", "--name-only", "-X", "ours", "HEAD", base_ref])
    if merged.returncode not in (0, 1):
        raise RuntimeError(f"git merge-tree HEAD {base_ref} failed: {merged.stderr.strip() or merged.stdout.strip()}")
    tree, _, rest = merged.stdout.partition("\n")
    if merged.returncode == 1:
        # Conflicts `-X ours` can't settle, such as modify/delete: staging's side is not a whole answer.
        return tuple(rest.split("\n\n", 1)[0].splitlines())
    return tuple(_git(runner, "diff", "--name-only", "HEAD", tree.strip()).splitlines())


def _conflicts_staging_does_not_hold(runner: Runner, base_ref: str, conflicts: Sequence[str]) -> tuple[str, ...]:
    """Conflicted files where staging's side of a conflict lacks a line change main's side makes.

    A patch id with no context lines says nothing about where the lines sit, so a
    change staging made at another spot in the file matches too. Here each
    conflict is read in diff3 form. For every line main's side adds, staging's
    side must hold it at least as often; for every line main's side removes,
    staging's side must hold it no more often than main's. A file whose
    conflict has no text markers, such as a binary file, fails too.
    """
    merged = runner(["git", "-c", "merge.conflictStyle=diff3", "merge-tree", "--write-tree", "HEAD", base_ref])
    if merged.returncode not in (0, 1):
        raise RuntimeError(f"git merge-tree HEAD {base_ref} failed: {merged.stderr.strip() or merged.stdout.strip()}")
    tree = merged.stdout.partition("\n")[0].strip()
    lacking = []
    for path in conflicts:
        # A modify/delete conflict leaves no blob at the path: staging's side is not a whole answer there.
        blob = runner(["git", "cat-file", "blob", f"{tree}:{path}"])
        if blob.returncode != 0 or not _staging_holds_main_side(blob.stdout):
            lacking.append(path)
    return tuple(lacking)


@dataclass
class _ConflictHunk:
    ours: list[str] = field(default_factory=list)  # staging's side
    base: list[str] = field(default_factory=list)
    theirs: list[str] = field(default_factory=list)  # main's side


def _staging_holds_main_side(text: str) -> bool:
    hunks: list[_ConflictHunk] = []
    side: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("<<<<<<< "):
            hunks.append(_ConflictHunk())
            side = hunks[-1].ours
        elif side is not None and line.startswith("||||||| "):
            side = hunks[-1].base
        elif side is not None and line == "=======":
            side = hunks[-1].theirs
        elif side is not None and line.startswith(">>>>>>> "):
            side = None
        elif side is not None:
            side.append(line)
    if not hunks or side is not None:
        return False
    for hunk in hunks:
        for line in set(hunk.base) | set(hunk.theirs):
            added = hunk.theirs.count(line) > hunk.base.count(line)
            removed = hunk.theirs.count(line) < hunk.base.count(line)
            if added and hunk.ours.count(line) < hunk.theirs.count(line):
                return False
            if removed and hunk.ours.count(line) > hunk.theirs.count(line):
                return False
    return True


def sync(runner: Runner, base_ref: str, message: str) -> SyncResult:
    merge = runner(["git", "merge", "--no-ff", base_ref, "-m", message])
    if merge.returncode == 0:
        return SyncResult(Outcome.MERGED)

    conflicts = tuple(_git(runner, "diff", "--name-only", "--diff-filter=U").splitlines())
    runner(["git", "merge", "--abort"])
    if not conflicts:
        # The merge failed for some other reason (a dirty tree, a missing ref): not ours to judge.
        raise RuntimeError(f"git merge {base_ref} failed: {merge.stderr.strip() or merge.stdout.strip()}")

    merge_base = _git(runner, "merge-base", "HEAD", base_ref).strip()
    merges = tuple(_commit(runner, sha) for sha in _git(runner, "rev-list", "--merges", f"{merge_base}..{base_ref}").split())
    # Compare only with staging commits made since main last came in: those after the oldest merge
    # on staging's first-parent line that contains the merge base, or after the merge base itself
    # when staging has never merged main.
    synced = _git(runner, "rev-list", "--first-parent", "--ancestry-path", "--merges", f"{merge_base}..HEAD").split()
    since = synced[-1] if synced else merge_base
    held_by_lines: set[str] = set()
    # `=<sha>`: a main commit with an equal patch on staging; `+<sha>`: one without.
    marks = _git(runner, "rev-list", "--cherry-mark", "--right-only", "--no-merges", f"HEAD...{base_ref}", f"^{since}").split()
    held_shas = {mark[1:] for mark in marks if mark[0] == "="}
    unmatched = [mark[1:] for mark in marks if mark[0] == "+"]
    if unmatched:
        # `--cherry-mark` hashes three context lines, so a change staging made beside other lines
        # misses its twin there. Match the changed lines alone in the same window.
        staging_ids = set(_zero_context_patch_ids(runner, f"{since}..HEAD").values())
        main_ids = _zero_context_patch_ids(runner, "--no-walk", *unmatched)
        held_by_lines = {sha for sha in unmatched if sha in main_ids and main_ids[sha] in staging_ids}
        held_shas |= held_by_lines
    held = tuple(_commit(runner, mark[1:]) for mark in marks if mark[1:] in held_shas)
    lacking = tuple(_commit(runner, mark[1:]) for mark in marks if mark[1:] not in held_shas)
    differs = _files_main_would_change(runner, base_ref)
    if held_by_lines:
        # A match on the changed lines alone holds only where staging's side of each conflict has them.
        differs = tuple(dict.fromkeys(differs + _conflicts_staging_does_not_hold(runner, base_ref, conflicts)))

    if lacking or merges or differs or not held:
        return SyncResult(
            Outcome.NEEDS_A_PERSON, conflicts=conflicts, held=held, lacking=lacking, merges=merges, differs=differs
        )

    kept = "Kept staging's content: staging already holds " + "; ".join(str(commit) for commit in held) + "."
    _git(runner, "merge", "--no-ff", "-s", "ours", base_ref, "-m", message, "-m", kept)
    return SyncResult(Outcome.MERGED_AS_HELD, conflicts=conflicts, held=held)


def main(argv: Sequence[str] | None = None, runner: Runner = _run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="the ref to merge in, e.g. origin/main")
    parser.add_argument("--message", required=True, help="the merge commit's message")
    args = parser.parse_args(argv)

    result = sync(runner, args.base, args.message)
    if result.outcome is Outcome.MERGED:
        print(f"Merged {args.base}.")
        return 0
    if result.outcome is Outcome.MERGED_AS_HELD:
        print(
            f"::notice::{args.base} conflicted on {', '.join(result.conflicts)}, but staging already holds "
            f"every change it brings ({'; '.join(map(str, result.held))}). Recorded the merge and kept staging's content."
        )
        return 0

    reasons = []
    if result.lacking:
        reasons.append(f"Staging lacks {'; '.join(map(str, result.lacking))}.")
    if result.merges:
        reasons.append(f"Main has merge commits, which have no patch to compare: {'; '.join(map(str, result.merges))}.")
    if result.differs:
        reasons.append(f"Main's side would still change staging's {', '.join(result.differs)}.")
    if not reasons:
        reasons.append("Staging has no patch equal to any of main's commits.")
    print(
        f"::error::{args.base} conflicts with staging on {', '.join(result.conflicts)}. {' '.join(reasons)} "
        "A person resolves it: see the README's sync section."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
