"""Cut generated release notes to the size GitHub accepts for a release body.

GitHub refuses a release body over 125,000 characters, and the notes it
generates itself can pass that: a release that reaches main as a merge commit
after a run of squashed releases puts every staging commit since the squashes
into the range. cowork's v2.26.12.7.2 notes listed 957 pull requests.

Notes within the budget pass through unchanged. Longer notes keep whole lines
from the top, then say how many lines were left out, then the "Full Changelog"
compare link GitHub put at the bottom.

Reads the notes on stdin and prints the result.
"""

from __future__ import annotations

import argparse
import sys

# GitHub's limit is 125,000. The margin covers the lines added after a cut and
# any difference in how GitHub counts characters.
DEFAULT_MAX_CHARS = 120_000

CHANGELOG_PREFIX = "**Full Changelog**"


def fit(notes: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Return `notes`, cut to whole lines if it is longer than `max_chars`."""
    if len(notes) <= max_chars:
        return notes

    lines = notes.split("\n")
    changelog = next((line for line in reversed(lines) if line.startswith(CHANGELOG_PREFIX)), "")

    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > max_chars:
            break
        kept.append(line)
        used += len(line) + 1

    omitted = len(lines) - len(kept)
    tail = ["", f"_{omitted} more lines left out: the full notes are over GitHub's size limit._"]
    if changelog:
        tail += ["", changelog]
    return "\n".join(kept + tail)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    args = parser.parse_args()
    sys.stdout.write(fit(sys.stdin.read(), args.max_chars))
    return 0


if __name__ == "__main__":
    sys.exit(main())
