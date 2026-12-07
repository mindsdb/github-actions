"""Unit tests for the release notes size cut (``scripts/release_notes.py``).

GitHub refuses a release body over 125,000 characters. The release workflow
passed GitHub's generated notes straight through, so a release with a long
enough pull request list pushed its tag and then failed to create the release.
"""

import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "release_notes.py"
_spec = importlib.util.spec_from_file_location("release_notes", _PATH)
release_notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_notes)

GITHUB_LIMIT = 125_000
CHANGELOG = "**Full Changelog**: https://github.com/o/r/compare/v1...v2"


def notes(pull_requests: int) -> str:
    lines = ["## What's Changed"]
    lines += [f"* Change number {n} by @someone in https://github.com/o/r/pull/{n}" for n in range(pull_requests)]
    lines += ["", CHANGELOG]
    return "\n".join(lines)


def test_short_notes_pass_through_unchanged():
    body = notes(10)
    assert release_notes.fit(body) == body


def test_long_notes_fit_under_githubs_limit():
    body = notes(3000)
    assert len(body) > GITHUB_LIMIT
    assert len(release_notes.fit(body)) <= GITHUB_LIMIT


def test_long_notes_keep_the_top_and_the_changelog_link():
    out = release_notes.fit(notes(3000)).split("\n")
    assert out[0] == "## What's Changed"
    assert out[1].endswith("/pull/0")
    assert out[-1] == CHANGELOG


def test_cut_lines_are_whole_and_counted():
    body = notes(3000)
    out = release_notes.fit(body).split("\n")
    kept = out[:-4]
    assert kept == body.split("\n")[: len(kept)]
    assert f"_{len(body.split(chr(10))) - len(kept)} more lines left out" in out[-3]


def test_notes_without_a_changelog_link_still_fit():
    body = "\n".join(f"* line {n}" for n in range(30000))
    out = release_notes.fit(body)
    assert len(out) <= GITHUB_LIMIT
    assert "more lines left out" in out
