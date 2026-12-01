"""Guards on ``cla-assistant.yml``'s allowlist default.

The allowlist decides who is exempt from signing the contributor agreement, so a
wrong entry is a legal gap rather than a broken build, and nothing else fails
when it drifts. Three real defects sat in it across fifteen repos before anyone
looked, and each one is pinned below.

The matching logic these tests encode lives in the action, not here:
``checkAllowList.ts`` compiles an entry containing ``*`` to
``new RegExp(escaped).test(committer)`` and compares every other entry with
``pattern === committer``. Both halves matter, and both are quoted in the tests
that depend on them.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

_WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github" / "workflows" / "cla-assistant.yml"
)

# github-actions[bot] never reaches the allowlist: the action drops user id
# 41898282 in graphql.ts before the check runs, so an entry for it is dead
# weight that reads like a decision.
FILTERED_UPSTREAM = "github-actions[bot]"

# `dependabot[bot]` and `mindsdb-release-train[bot]` are GitHub App identities,
# where `[bot]` is part of the login and GitHub reserves it. Snyk instead opens
# its upgrade PRs from an ordinary account it owns, which GitHub reports as type
# "User" (`snyk-bot`, snyk-bot@snyk.io), so that login carries no suffix.
#
# The suffix therefore proves an entry is a bot, but its absence does not prove
# the entry is a person. Every such machine account is named here so the check
# below still fails on a human login that nobody named.
# Claude Code commits as claude (GitHub user ID 81847).
MACHINE_USERS = frozenset({"snyk-bot", "claude"})


def allowlist_default() -> str:
    spec = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    # PyYAML resolves the bare `on:` key to True, so accept either spelling.
    triggers = spec.get("on", spec.get(True))
    return triggers["workflow_call"]["inputs"]["allowlist"]["default"]


def entries() -> list[str]:
    return [e.strip() for e in allowlist_default().split(",") if e.strip()]


def test_the_default_exists_so_no_caller_has_to_pass_one():
    """A caller passing its own list is how six copies drifted apart."""
    assert allowlist_default()


def test_no_wildcards():
    """`bot*` becomes an UNANCHORED `bot.*`, so it also exempts `robotnik`.

    `checkAllowList.ts` builds `new RegExp(pattern.replace('*', '.*'))` and calls
    `.test()`, which searches anywhere in the string. Anyone could opt out of the
    CLA by picking a username containing the pattern.
    """
    assert [e for e in entries() if "*" in e] == []


def test_every_entry_is_a_bot():
    """People sign. A list of people is an access-control list nobody prunes.

    Eleven of the twenty-five names in the old per-repo lists had already left
    the org and were still exempt.

    An entry clears this either by carrying the reserved `[bot]` suffix or by
    being named in `MACHINE_USERS`. Adding a person still means editing that
    constant in front of a reviewer, rather than passing a suffix check.
    """
    assert [
        e for e in entries() if not e.endswith("[bot]") and e not in MACHINE_USERS
    ] == []


def test_github_actions_bot_is_not_listed():
    assert FILTERED_UPSTREAM not in entries()


def test_no_duplicates():
    assert len(entries()) == len(set(entries()))


@pytest.mark.parametrize(
    "impostor", ["robotnik", "sabotage", "elliotbotson", "dependabot-impostor", "claude-contributor"]
)
def test_the_default_does_not_exempt_a_lookalike(impostor):
    """Replays the action's own matcher against logins a wildcard would have let through."""

    def action_matches(pattern: str, committer: str) -> bool:
        pattern = pattern.strip()
        if "*" in pattern:
            return re.search(re.escape(pattern).replace(r"\*", ".*"), committer) is not None
        return pattern == committer

    assert not any(action_matches(e, impostor) for e in entries())


@pytest.mark.parametrize(
    "bot", ["dependabot[bot]", "mindsdb-release-train[bot]", "snyk-bot", "claude"]
)
def test_the_bots_that_actually_open_pull_requests_stay_exempt(bot):
    """A bot cannot post the agreement sentence, so dropping it means a permanent red check.

    The exact login is the assertion. `snyk-bot` was listed as `snyk-bot[bot]`
    for a while and exempted nobody, because the action compares
    `pattern === committer` and the real committer login has no suffix.
    """
    assert bot in entries()


def commit_identity(author=None, committer=None, author_name="Claude", committer_name="Claude"):
    return {
        "node": {
            "commit": {
                "author": {"name": author_name, "user": author},
                "committer": {"name": committer_name, "user": committer},
            }
        }
    }


CLAUDE = {"login": "claude", "databaseId": 81847}
HUMAN = {"login": "contributor", "databaseId": 12345}
ACTIONS_BOT = {"login": "github-actions[bot]", "databaseId": 41898282}


def run_allowlist_step(tmp_path, commits, allowlist=None, api_status=0, payload=None):
    spec = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    steps = spec["jobs"]["CLAssistant"]["steps"]
    step = next(step for step in steps if step.get("id") == "allowlist")
    action = next(step for step in steps if step.get("name") == "CLA Assistant")
    assert action["with"]["allowlist"] == "${{ steps.allowlist.outputs.list }}"
    assert steps.index(step) < steps.index(action)
    assert step["env"]["PR"] == "${{ github.event.pull_request.number || github.event.issue.number }}"
    assert step["env"]["ALLOWLIST"] == "${{ inputs.allowlist }}"
    assert "commits(first: 100)" in step["env"]["QUERY"]
    fake_gh = tmp_path / "gh"
    fake_gh.write_text('#!/bin/bash\nprintf "%s" "$API_RESPONSE"\nexit "$API_STATUS"\n')
    fake_gh.chmod(0o755)
    output = tmp_path / "output"
    response = payload if payload is not None else {
        "data": {"repository": {"pullRequest": {"commits": {"edges": commits}}}}
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "API_RESPONSE": json.dumps(response),
            "API_STATUS": str(api_status),
            "ALLOWLIST": allowlist_default() if allowlist is None else allowlist,
            "GITHUB_OUTPUT": str(output),
            "PR": "870",
            "REPO": "mindsdb/anton",
            "QUERY": step["env"]["QUERY"],
        },
        capture_output=True,
        text=True,
    )
    return result, output.read_text() if output.exists() else ""


@pytest.mark.parametrize(
    ("commits", "exempt_claude"),
    [
        ([commit_identity(CLAUDE)], False),
        ([commit_identity(CLAUDE), commit_identity(HUMAN)], True),
        ([commit_identity(CLAUDE, HUMAN)], False),
        ([commit_identity(None, CLAUDE, author_name="contributor")], False),
        ([commit_identity(CLAUDE), commit_identity(None, HUMAN)], True),
        ([commit_identity(CLAUDE), commit_identity(author_name="contributor")], True),
        ([commit_identity(CLAUDE), commit_identity(ACTIONS_BOT)], False),
        ([commit_identity(CLAUDE), commit_identity(None, ACTIONS_BOT)], False),
        ([commit_identity(CLAUDE), commit_identity(HUMAN, ACTIONS_BOT)], True),
        ([commit_identity(CLAUDE), commit_identity(author_name="snyk-bot")], False),
        ([commit_identity(CLAUDE), commit_identity(author_name="claude-contributor")], True),
        ([commit_identity(CLAUDE), commit_identity(author_name="")], False),
        ([], False),
    ],
)
def test_conditional_exemption_uses_resolved_identity(tmp_path, commits, exempt_claude):
    result, output = run_allowlist_step(tmp_path, commits)
    assert result.returncode == 0, result.stderr
    expected = [entry for entry in entries() if entry != "claude" or exempt_claude]
    assert output == f"list={','.join(expected)}\n"


@pytest.mark.parametrize(
    ("allowlist", "expected"),
    [
        ("", ""),
        ("snyk-bot", "snyk-bot"),
        (" claude , contributor , snyk-bot ", "contributor,snyk-bot"),
        (" claude , , snyk-bot ", "claude,snyk-bot"),
    ],
)
def test_custom_allowlist_does_not_count_exempt_committers(tmp_path, allowlist, expected):
    result, output = run_allowlist_step(
        tmp_path, [commit_identity(CLAUDE), commit_identity(HUMAN)], allowlist=allowlist
    )
    assert result.returncode == 0, result.stderr
    assert output == f"list={expected}\n"


@pytest.mark.parametrize(
    "options",
    [
        {"api_status": 1},
        {"payload": {"data": {"repository": {"pullRequest": None}}}},
        {"allowlist": "claude, contrib*"},
    ],
)
def test_lookup_errors_and_wildcards_fail_closed(tmp_path, options):
    result, output = run_allowlist_step(
        tmp_path, [commit_identity(CLAUDE), commit_identity(HUMAN)], **options
    )
    assert result.returncode != 0
    assert output == ""
