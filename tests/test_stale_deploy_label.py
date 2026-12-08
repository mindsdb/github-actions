"""Tests for `.github/workflows/stale-deploy-label.yml`.

GitHub starts no workflow run for a label event that a workflow's own token
causes. The workflow therefore removes the `deploy` label with the release-train
App token when the caller passes RELEASE_APP_PRIVATE_KEY, and that removal starts
the calling repository's `unlabeled` run. A caller that passes no key keeps
working: the job removes the label with its own token and says that no run
follows. The idle comment always uses the job's own token, so it starts no
`issue_comment` run.

The contract tests read the workflow file. The behavior tests run the strip
step's own shell under bash, with `gh` and `date` stubbed on PATH, and read
which token each GitHub call carried.
"""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "stale-deploy-label.yml"
WORKFLOW = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
# PyYAML reads the bare key `on` as the boolean True.
TRIGGERS = WORKFLOW[True]
JOB = WORKFLOW["jobs"]["prune"]
STEPS = {step["name"]: step for step in JOB["steps"]}
MINT = STEPS["Mint an App token, so the removal starts the unlabeled run"]
STRIP = STEPS["Strip `deploy` from idle PRs"]

# The step runs under the runner's bash 5. macOS's /bin/bash 3.2 has no
# `mapfile`, so the tests that run the step need bash 4 or later.
BASH_MAJOR = int(
    subprocess.run(["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True, check=True).stdout
)
NEEDS_RUNNER_BASH = pytest.mark.skipif(BASH_MAJOR < 4, reason="the strip step needs bash 4+, as on the runner")


class TestTokenWiring:
    def test_the_app_key_is_an_optional_secret(self):
        secret = TRIGGERS["workflow_call"]["secrets"]["RELEASE_APP_PRIVATE_KEY"]
        assert secret["required"] is False

    def test_the_job_knows_whether_a_key_was_passed_without_holding_it(self):
        assert JOB["env"]["HAS_APP_KEY"] == "${{ secrets.RELEASE_APP_PRIVATE_KEY != '' }}"
        envs = [JOB["env"], *(step.get("env", {}) for step in JOB["steps"])]
        assert all(value != "${{ secrets.RELEASE_APP_PRIVATE_KEY }}" for env in envs for value in env.values())
        assert "GH_TOKEN" not in JOB["env"]

    def test_the_app_token_is_minted_only_when_a_key_was_passed(self):
        assert MINT["if"] == "env.HAS_APP_KEY == 'true'"
        assert re.fullmatch(r"actions/create-github-app-token@[0-9a-f]{40}", MINT["uses"])
        # No owner or repositories: the token covers the calling repository only.
        assert MINT["with"] == {
            "client-id": "${{ vars.RELEASE_APP_CLIENT_ID }}",
            "private-key": "${{ secrets.RELEASE_APP_PRIVATE_KEY }}",
            "permission-pull-requests": "write",
        }
        assert MINT["id"] == "token"
        assert JOB["steps"].index(MINT) < JOB["steps"].index(STRIP)

    def test_the_removal_falls_back_to_the_jobs_own_token(self):
        assert STRIP["env"] == {
            "GH_TOKEN": "${{ github.token }}",
            "LABEL_TOKEN": "${{ steps.token.outputs.token || github.token }}",
        }


@dataclass(frozen=True)
class Strip:
    """How the strip step ended, and each `gh` call as `<token> <args>`."""

    returncode: int
    stdout: str
    calls: list[str]


def strip(tmp_path: Path, *, has_app_key: str, label_token: str, stale_prs: str) -> Strip:
    """Run the strip step with stubbed `gh` and `date`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        '#!/bin/sh\nprintf \'%s %s\\n\' "$GH_TOKEN" "$*" >> "$GH_LOG"\n'
        'if [ "$1 $2" = "pr list" ]; then printf \'%s\' "$STALE_PRS"; fi\n',
        encoding="utf-8",
    )
    date = bin_dir / "date"
    date.write_text("#!/bin/sh\necho 2026-12-04T00:00:00Z\n", encoding="utf-8")
    gh.chmod(0o755)
    date.chmod(0o755)
    log = tmp_path / "gh.log"
    log.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GH_LOG": str(log),
        "STALE_PRS": stale_prs,
        "TARGET_REPO": "mindsdb/repo",
        "STALE_DAYS": "3",
        "HAS_APP_KEY": has_app_key,
        "GH_TOKEN": "job-token",
        "LABEL_TOKEN": label_token,
    }
    run = subprocess.run(["bash", "-c", STRIP["run"]], env=env, capture_output=True, text=True)
    return Strip(run.returncode, run.stdout + run.stderr, log.read_text(encoding="utf-8").splitlines())


@NEEDS_RUNNER_BASH
class TestStrippingTheLabel:
    def test_the_app_token_removes_the_label_and_the_jobs_token_comments(self, tmp_path):
        result = strip(tmp_path, has_app_key="true", label_token="app-token", stale_prs="12\n34\n")
        assert result.returncode == 0, result.stdout
        assert result.calls[0].startswith("job-token pr list --repo mindsdb/repo --label deploy --state open")
        assert result.calls[1:] == [
            "app-token api --method DELETE repos/mindsdb/repo/issues/12/labels/deploy",
            "job-token api --method POST repos/mindsdb/repo/issues/12/comments -f body=PR has been idle for 3+ days. "
            "Removed the `deploy` label and tore down the per-PR env. Re-add the label to redeploy.",
            "app-token api --method DELETE repos/mindsdb/repo/issues/34/labels/deploy",
            "job-token api --method POST repos/mindsdb/repo/issues/34/comments -f body=PR has been idle for 3+ days. "
            "Removed the `deploy` label and tore down the per-PR env. Re-add the label to redeploy.",
        ]
        assert "::notice::" not in result.stdout

    def test_without_a_key_the_jobs_own_token_removes_the_label(self, tmp_path):
        # The mint step skipped, so LABEL_TOKEN's expression falls back to github.token.
        result = strip(tmp_path, has_app_key="false", label_token="job-token", stale_prs="12\n")
        assert result.returncode == 0, result.stdout
        assert result.calls[1] == "job-token api --method DELETE repos/mindsdb/repo/issues/12/labels/deploy"
        assert (
            "::notice::The caller passed no RELEASE_APP_PRIVATE_KEY, so the job removes labels with its own token "
            "and GitHub starts no unlabeled run for the removal."
        ) in result.stdout

    def test_no_stale_pr_removes_nothing(self, tmp_path):
        result = strip(tmp_path, has_app_key="true", label_token="app-token", stale_prs="")
        assert result.returncode == 0, result.stdout
        assert len(result.calls) == 1
        assert "No stale deploy-labeled PRs in mindsdb/repo." in result.stdout
