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
import sys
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


@pytest.fixture(scope="module")
def signer_scripts(tmp_path_factory):
    """Exercise the actual pinned resolver and filter with an offline GraphQL response."""
    if "CLA_ACTION_DIR" not in os.environ:
        pytest.skip("Set CLA_ACTION_DIR to the pinned action checkout (CI supplies it)")
    root = tmp_path_factory.mktemp("cla")
    bundle = root / "cla-assistant/dist/index.js"
    bundle.parent.mkdir(parents=True)
    source = (Path(os.environ["CLA_ACTION_DIR"]) / "dist/index.js").read_text()
    bundle.write_text(source)
    steps = yaml.safe_load(_WORKFLOW.read_text())["jobs"]["CLAssistant"]["steps"]
    patch = next(step for step in steps if step.get("name") == "Apply conditional Claude exemption")
    assert patch["if"] == "github.event.action != 'closed'"
    assert steps[-1]["uses"] == "./cla-assistant"
    assert steps[-1]["with"]["allowlist"] == "${{ inputs.allowlist }}"
    subprocess.run([sys.executable, "-c", patch["run"]], cwd=root, check=True)
    patched = bundle.read_text()
    # Extract the two compiled functions and supply their external dependencies.
    resolver = patched[patched.index("var __awaiter", patched.index("/***/ 5157:")):
                       patched.index("commit.committer;", patched.index("const extractUserFromCommit")) + len("commit.committer;")]
    harness = """
const [edges, allowlist] = JSON.parse(process.argv[2]);
const input = { getAllowListItem: () => allowlist };
const _ = { escapeRegExp: s => s.replaceAll('*', '\\\\*') };
const context = { repo: {}, issue: { number: 1 } };
const octokit = { graphql: async () => ({ repository: { pullRequest: { commits: { edges } } } }) };
function __nccwpck_require__(id) { return { context, octokit }; }
""" + resolver
    invoke = """
getCommitters().then(people => console.log(JSON.stringify(checkAllowList(people).map(p => [p.name, p.id]))));
"""
    scripts = []
    for name, code in [("base", source), ("head", patched)]:
        signer_filter = code[code.index("function isUserNotInAllowList"):
                             code.index("exports.checkAllowList = checkAllowList")]
        script = root / f"{name}.cjs"
        script.write_text(harness + "\n" + signer_filter + invoke)
        scripts.append(script)
    return scripts


@pytest.fixture
def signer_script(signer_scripts):
    return signer_scripts[1]


def required_signers(script, commits, allowlist):
    """(name, id) of each committer the action asks to sign; it matches signatures by id."""
    output = subprocess.check_output(["node", script, json.dumps([commits, allowlist])])
    return [tuple(person) for person in json.loads(output)]


# A Git author anyone can create: no linked account, so no ID and no way to sign.
UNLINKED_CLAUDE = commit_identity(author_name="claude")


@pytest.mark.parametrize(("commits", "signers"), [
    ([commit_identity(CLAUDE)], ["claude"]),
    ([commit_identity(CLAUDE), commit_identity(HUMAN)], ["contributor"]),
    ([commit_identity(CLAUDE, HUMAN)], ["claude"]),
    ([commit_identity(None, CLAUDE)], ["claude"]),
    ([commit_identity(CLAUDE), commit_identity(None, HUMAN)], ["contributor"]),
    ([commit_identity(CLAUDE), commit_identity(author_name="contributor")], ["contributor"]),
    ([commit_identity(CLAUDE), commit_identity(ACTIONS_BOT)], ["claude"]),
    ([commit_identity(CLAUDE), commit_identity(author_name="snyk-bot")], ["claude"]),
    ([commit_identity(CLAUDE), commit_identity(ACTIONS_BOT),
      commit_identity(author_name=ACTIONS_BOT["login"])], ["claude"]),
    ([commit_identity(CLAUDE), commit_identity(author_name=ACTIONS_BOT["login"]),
      commit_identity(ACTIONS_BOT)], [ACTIONS_BOT["login"]]),
    ([], []),
])
def test_required_signers(signer_script, commits, signers):
    assert [name for name, _ in required_signers(signer_script, commits, allowlist_default())] == signers


@pytest.mark.parametrize(("commits", "signers"), [
    ([UNLINKED_CLAUDE, commit_identity(HUMAN)], [("claude", ""), ("contributor", 12345)]),
    ([commit_identity(CLAUDE), UNLINKED_CLAUDE, commit_identity(HUMAN)],
     [("claude", ""), ("contributor", 12345)]),
    ([UNLINKED_CLAUDE, commit_identity(CLAUDE), commit_identity(HUMAN)],
     [("claude", ""), ("contributor", 12345)]),
    ([commit_identity(CLAUDE), UNLINKED_CLAUDE], [("claude", "")]),
    ([UNLINKED_CLAUDE, commit_identity(CLAUDE)], [("claude", "")]),
])
def test_unlinked_claude_namesake_must_sign(signer_script, commits, signers):
    """Only account 81847 is exempt; a same-name Git author survives deduplication and must sign."""
    assert required_signers(signer_script, commits, allowlist_default()) == signers


@pytest.mark.parametrize(("allowlist", "signers"), [
    ("", ["claude", "contributor"]),
    (" claude , contributor ", ["claude"]),
    (" claude , snyk-bot ", ["contributor"]),
])
def test_caller_allowlist(signer_script, allowlist, signers):
    commits = [commit_identity(CLAUDE), commit_identity(HUMAN)]
    assert [name for name, _ in required_signers(signer_script, commits, allowlist)] == signers


def test_wildcard_fails_closed(signer_script):
    result = subprocess.run(["node", signer_script, json.dumps([[commit_identity(CLAUDE)], "cl*"])],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert "Allowlist entries must be exact logins" in result.stderr


@pytest.mark.parametrize(("commits", "signed", "before", "after"), [
    ([commit_identity(CLAUDE)], [], False, False),
    ([commit_identity(CLAUDE), commit_identity(HUMAN)], [], False, False),
    ([commit_identity(CLAUDE), commit_identity(HUMAN)], [HUMAN["databaseId"]], False, True),
    ([commit_identity(HUMAN)], [HUMAN["databaseId"]], True, True),
    ([UNLINKED_CLAUDE, commit_identity(HUMAN)], [HUMAN["databaseId"]], False, False),
    ([commit_identity(CLAUDE), UNLINKED_CLAUDE, commit_identity(HUMAN)], [HUMAN["databaseId"]], False, False),
    ([UNLINKED_CLAUDE, commit_identity(CLAUDE), commit_identity(HUMAN)], [HUMAN["databaseId"]], False, False),
])
def test_base_and_head_signature_decisions(signer_scripts, commits, signed, before, after):
    """Signed means every required ID is on file, as the action compares `committer.id === cla.id`."""
    base_allowlist = ",".join(entry for entry in entries() if entry != "claude")
    for script, allowlist, expected in zip(signer_scripts, [base_allowlist, allowlist_default()], [before, after]):
        ids = {person_id for _, person_id in required_signers(script, commits, allowlist)}
        assert ids.issubset(signed) == expected
