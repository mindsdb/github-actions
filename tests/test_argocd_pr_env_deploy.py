"""Contract tests for `argocd-pr-env-deploy/action.yml`.

When a `Deploys:` link cannot be resolved, the action refuses the deploy and
comments on the PR. That comment is where the author learns how to retry, so
it has to name a retry that keeps the env: removing the `deploy` label deletes
the env and its database. The comment is rendered with the action's own
`printf` line, run through bash, so the test reads the text authors see. A
`Deploys: argocd-envs#N` line gets a comment naming the label that replaced it.

The staff console is opt-in: it is selected by a mindshub_stafftools anchor or
a `Deploys: mindshub_stafftools#...` line, and by nothing else. Those tests run
the action's own shell, from the anchor's parameters through the `Deploys:`
link loop, with GitHub stubbed, and read what the action hands the writer.

The wait for Argo CD's report reads the commit status with the status token,
not the pull-request token, and a refused read names its HTTP code. The wait
also ends early, with the `obsolete` output set to "true", when the PR closes,
loses its `deploy` label in any case, or Argo CD already reported the rollout
on any head the PR moved to during the wait. A failed read never ends it early.
Those tests run the action's wait loop against a stubbed `curl` that answers
per token, path, and poll.
"""

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ACTION_PATH = Path(__file__).resolve().parents[1] / "argocd-pr-env-deploy" / "action.yml"
ACTION = yaml.safe_load(ACTION_PATH.read_text(encoding="utf-8"))
RUN = "\n".join(step.get("run", "") for step in ACTION["runs"]["steps"])
UNRESOLVED_BRANCH = 'if [ "${#unresolved_links[@]}" -gt 0 ]; then'


def unresolved_links_comment(links: str) -> str:
    """Render the comment the action posts for unresolvable `Deploys:` links."""
    branch = RUN.split(UNRESOLVED_BRANCH, 1)[1]
    line = next(line.strip() for line in branch.splitlines() if line.strip().startswith('comment="$(printf'))
    script = f'links="$1"\n{line}\nprintf "%s" "$comment"'
    return subprocess.run(["bash", "-c", script, "_", links], capture_output=True, text=True, check=True).stdout


class TestUnresolvedLinkComment:
    def test_names_every_refused_link(self):
        comment = unresolved_links_comment("mindsdb/api#5, mindsdb/web#9")
        assert comment.startswith("**PR-env deploy blocked.**")
        assert "the deploy was refused: mindsdb/api#5, mindsdb/web#9\n" in comment

    def test_tells_the_author_how_to_fix_a_conflicted_link(self):
        comment = unresolved_links_comment("mindsdb/api#5")
        assert "in conflict with its base branch" in comment
        assert "\n1. Fix each link above. For a PR in conflict, merge or rebase its base branch into it" in comment

    def test_retries_by_re_running_the_failed_jobs(self):
        comment = unresolved_links_comment("mindsdb/api#5")
        assert "\n2. Re-run the failed jobs from the Checks tab of this PR." in comment

    def test_warns_against_retrying_with_the_deploy_label(self):
        comment = unresolved_links_comment("mindsdb/api#5")
        assert "toggling the `deploy` label" not in comment
        assert "Do not remove the `deploy` label to retry. Removing it deletes this env" in comment


# The action runs under the runner's bash 5. macOS's /bin/bash 3.2 misparses the
# `case` patterns inside the link loop's process substitution, so the tests that
# run that loop need bash 4 or later.
BASH_MAJOR = int(
    subprocess.run(["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True, check=True).stdout
)
NEEDS_RUNNER_BASH = pytest.mark.skipif(BASH_MAJOR < 4, reason="the action's link loop needs bash 4+, as on the runner")

STAFF_FUNCTIONS_START = "is_revision_only_repo() {"
LINKS_START = 'if is_revision_only_repo "$OWN_SHORT"; then'
LINKS_END = "\n\n# Post a comment on the anchor PR"
ENVS_BRANCH = 'if [ "${#envs_links[@]}" -gt 0 ]; then'
SETTINGS_START = "# What this run resolved, as tags.<repo>=<tag>"
SETTINGS_END = "\n\n# Write the environment's file in argocd-state."

# Every linked PR resolves, and an argocd-envs link resolves to a branch on
# argocd-envs itself, so the link loop runs without GitHub.
GH_API_STUB = (
    "gh_api() { printf '%s' '{\"merge_commit_sha\": \"m\", \"head\": {\"sha\": \"h\", \"ref\": \"b\", "
    "\"repo\": {\"full_name\": \"mindsdb/argocd-envs\"}}}'; }"
)


def run_slice(start: str, end: str) -> str:
    """The action's shell from the line starting with `start` up to `end`."""
    begin = RUN.index(start)
    return RUN[begin : RUN.index(end, begin)]


def deploy_script(*tail: str) -> str:
    """The action's own parameters and `Deploys:` link loop, then `tail`.

    GitHub is stubbed and the ECR checks are off, so `set_args` comes out of
    the action's own parser exactly as a deploy would build it.
    """
    return "\n".join(
        [
            "set -euo pipefail",
            GH_API_STUB,
            "ecr_tag_exists() { return 0; }",
            "ECR_CHECKS=off",
            run_slice(STAFF_FUNCTIONS_START, LINKS_START),
            run_slice(LINKS_START, LINKS_END),
            *tail,
        ]
    )


def deploy_env(own_short: str, body: str) -> dict[str, str]:
    return {
        **os.environ,
        "OWN_REPO": f"mindsdb/{own_short}",
        "OWN_SHORT": own_short,
        "OWN_MERGE_SHA": "merge",
        "OWN_HEAD_SHA": "head",
        "PR_BODY": body,
    }


def staff_console_selected(own_short: str, body: str) -> bool:
    # check=True, so a harness error fails the test rather than reading as "not selected".
    script = deploy_script("if staff_console_selected; then echo selected; else echo off; fi")
    run = subprocess.run(
        ["bash", "-c", script], env=deploy_env(own_short, body), capture_output=True, text=True, check=True
    )
    return run.stdout.splitlines()[-1] == "selected"


def settings(own_short: str, body: str) -> list[str]:
    """What the action hands the writer for this anchor and PR body: the lines after `Deploying <env> with:`."""
    script = deploy_script("post_blocking_comment() { :; }", run_slice(ENVS_BRANCH, SETTINGS_START), run_slice(SETTINGS_START, SETTINGS_END))
    env = {**deploy_env(own_short, body), "PARENT_APP": f"pr-{own_short.replace('_', '-')}-7"}
    run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    lines = run.stdout.splitlines()
    return [line.strip() for line in lines[lines.index(f"Deploying pr-{own_short.replace('_', '-')}-7 with:") + 1:]]


def envs_links_comment(links: str) -> str:
    """Render the comment the action posts for a `Deploys: argocd-envs#N` line."""
    branch = RUN.split(ENVS_BRANCH, 1)[1]
    line = next(line.strip() for line in branch.splitlines() if line.strip().startswith('comment="$(printf'))
    script = f'links="$1"\n{line}\nprintf "%s" "$comment"'
    return subprocess.run(["bash", "-c", script, "_", links], capture_output=True, text=True, check=True).stdout


class TestArgocdEnvsLinkComment:
    def test_names_the_label_that_replaced_the_line(self):
        comment = envs_links_comment("mindsdb/argocd-envs#40")
        assert comment.startswith("**PR-env deploy blocked.**")
        assert "is no longer read: mindsdb/argocd-envs#40\n" in comment
        assert "`argocd-envs:<branch>`" in comment
        assert "Removing the label puts the environment back on `main`." in comment


@NEEDS_RUNNER_BASH
class TestStaffConsoleSelection:
    def test_a_stafftools_anchor_selects_its_own_console(self):
        assert staff_console_selected("mindshub_stafftools", "")

    @pytest.mark.parametrize(
        "line",
        [
            "Deploys: mindshub_stafftools#staging",
            "Deploys: mindshub_stafftools#main",
            "Deploys: mindshub_stafftools#12",
            "Deploys: mindsdb/mindshub_stafftools#12",
        ],
    )
    def test_a_deploys_line_selects_it(self, line):
        assert staff_console_selected("mindshub_frontend", f"Some text\n{line}\nDeploys: auth#5")

    @pytest.mark.parametrize(
        "body",
        [
            "",
            "Deploys: auth#5",
            "Deploys: argocd-envs#5",
            "Follow-up to mindshub_stafftools#12",
            "Deploys: other_mindshub_stafftools#1",
            "Deploys: mindshub_stafftools_v2#1",
        ],
    )
    def test_nothing_else_selects_it(self, body):
        assert not staff_console_selected("mindshub_frontend", body)


@NEEDS_RUNNER_BASH
class TestWhatTheWriterGets:
    def test_the_anchors_own_image_and_chart_commit(self):
        assert settings("mindshub_frontend", "") == ["tags.mindshub_frontend=development-merge", "revisions.mindshub_frontend=head"]

    def test_every_kind_of_link(self):
        body = "Deploys: auth#5\nDeploys: cowork-server#staging\nDeploys: mindshub_services#9\nDeploys: mindshub_stafftools#main"
        assert settings("mindshub_frontend", body) == [
            "tags.mindshub_frontend=development-merge", "revisions.mindshub_frontend=head",
            "tags.auth=development-m", "revisions.auth=h",
            "tags.cowork-server=staging", "revisions.cowork-server=staging",
            "revisions.mindshub_services=h",
            "tags.mindshub_stafftools=production", "revisions.mindshub_stafftools=main",
        ]

    def test_a_services_anchor_has_a_revision_and_no_image(self):
        assert settings("mindshub_services", "") == ["revisions.mindshub_services=head"]

    def test_an_unselected_console_has_no_keys_to_keep(self):
        # The writer replaces the file's maps with these, so the console's keys go with its line.
        assert not any("mindshub_stafftools" in line for line in settings("mindshub_frontend", "Deploys: auth#5"))

    def test_an_argocd_envs_link_is_refused_before_anything_is_written(self):
        script = deploy_script("post_blocking_comment() { echo \"commented: $1\"; }", run_slice(ENVS_BRANCH, SETTINGS_START))
        env = {**deploy_env("mindshub_frontend", "Deploys: argocd-envs#40\nDeploys: auth#5"), "PARENT_APP": "pr-mindshub-frontend-7"}
        run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
        assert run.returncode == 1
        assert "commented: **PR-env deploy blocked.**" in run.stdout
        assert "::error::Refusing to deploy: Deploys: argocd-envs links (mindsdb/argocd-envs#40)" in run.stdout


def test_the_customer_label_is_refused_before_the_links_are_read():
    assert RUN.index('if [ -n "$LABEL_HOST" ]; then') < RUN.index(STAFF_FUNCTIONS_START)
    assert "A customer environment's file, pr-envs/${PARENT_APP}.yaml in argocd-state, is written by hand" in RUN


def test_the_status_is_set_only_on_a_push_and_waited_on_either_way():
    assert RUN.index("grep -qx 'pushed=true'") < RUN.index('context: "argocd/pr-env"') < RUN.index('select(.context == "argocd/pr-env")')
    assert "argocd app" not in RUN


GH_API_START = "gh_api() {"
GH_API_END = "\n\n# ECR image-existence guard."
WAIT_START = "wait_obsolete_reason() {"
MAX_POLLS = 3

PR_PATH = "/repos/mindsdb/repo/pulls/7"
OWN_STATUS_PATH = "/repos/mindsdb/repo/commits/head/status"
MID_STATUS_PATH = "/repos/mindsdb/repo/commits/mid-head/status"
NEW_STATUS_PATH = "/repos/mindsdb/repo/commits/new-head/status"
PR_TOKEN = "pull-request-token"
STATUS_TOKEN = "status-token"

# A stubbed GitHub API. Each (token, path) pair answers from the files under
# $API_DIR/<token><path>/: one file per poll, and `last` for every later poll.
# A pair with no files answers 403, as GitHub does for a token that may not read
# the resource. `curl -f` turns an error code into exit 22 with no body, `-o`
# writes the body to a file, and `-w` prints the code. The stubbed `sleep` counts
# polls and ends a wait that is still going after MAX_POLLS with exit 99.
CURL_STUB = rf"""
POLL=0
sleep() {{
  POLL=$((POLL + 1))
  if [ "$POLL" -ge {MAX_POLLS} ]; then echo "test: still waiting after $POLL polls"; exit 99; fi
}}
curl() {{
  local out="" write_code="" fail="" token="" url="" prev="" arg dir file code body
  for arg in "$@"; do
    case "$prev" in
      -o) out="$arg" ;;
      -w) write_code=1 ;;
    esac
    case "$arg" in
      -[!-]*f*) fail=1 ;;
      "Authorization: Bearer "*) token="${{arg#Authorization: Bearer }}" ;;
      https://api.github.com/*) url="${{arg#https://api.github.com}}" ;;
    esac
    prev="$arg"
  done
  dir="$API_DIR/$token$url"
  file="$dir/$POLL"
  [ -f "$file" ] || file="$dir/last"
  if [ -f "$file" ]; then
    code="$(head -n 1 "$file")"; body="$(tail -n +2 "$file")"
  else
    code=403; body='{{"message": "Resource not accessible by personal access token"}}'
  fi
  if [ -n "$fail" ] && [ "$code" -ge 400 ]; then return 22; fi
  if [ -n "$out" ]; then printf '%s' "$body" > "$out"; else printf '%s' "$body"; fi
  if [ -n "$write_code" ]; then printf '%s' "$code"; fi
}}
"""


@dataclass(frozen=True)
class Reply:
    """One answer from the stubbed GitHub API."""

    code: int
    body: str


def pr_reply(*, state: str = "open", head: str = "head", labels: tuple[str, ...] = ("deploy",)) -> Reply:
    return Reply(200, json.dumps({"state": state, "head": {"sha": head}, "labels": [{"name": name} for name in labels]}))


def status_reply(state: str | None, description: str | None = None) -> Reply:
    statuses = [{"context": "argocd/pr-env", "state": state, "description": description}] if state else []
    return Reply(200, json.dumps({"statuses": [{"context": "ci/other", "state": "success"}, *statuses]}))


@dataclass(frozen=True)
class Wait:
    """How the action's wait ended: exit code, log, and the step's outputs."""

    returncode: int
    stdout: str
    outputs: str


def wait_for_argocd(
    tmp_path: Path,
    replies: dict[tuple[str, str], list[Reply]],
    *,
    status_token: str = STATUS_TOKEN,
    wait_timeout: int = 0,
) -> Wait:
    """Run the action's wait loop against a stubbed GitHub.

    `replies` maps a (token, path) pair to its answers, one per poll; the last
    answer repeats. With wait_timeout=0 the loop polls once and then reports
    the deadline.
    """
    api_dir = tmp_path / "api"
    for (token, path), answers in replies.items():
        directory = api_dir / f"{token}{path}"
        directory.mkdir(parents=True)
        for name, reply in [*enumerate(answers), ("last", answers[-1])]:
            (directory / str(name)).write_text(f"{reply.code}\n{reply.body}", encoding="utf-8")
    outputs = tmp_path / "github-output"
    outputs.write_text("", encoding="utf-8")
    script = "\n".join(["set -euo pipefail", CURL_STUB, run_slice(GH_API_START, GH_API_END), RUN[RUN.index(WAIT_START) :]])
    env = {
        **os.environ,
        "API_DIR": str(api_dir),
        "OWN_REPO": "mindsdb/repo",
        "OWN_HEAD_SHA": "head",
        "PR_NUMBER": "7",
        "PARENT_APP": "pr-repo-7",
        "STATUS_URL": "https://argo.example/applications/pr-repo-7",
        "WAIT_TIMEOUT": str(wait_timeout),
        "GH_TOKEN": PR_TOKEN,
        "STATUS_TOKEN": status_token,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(outputs),
    }
    run = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    return Wait(run.returncode, run.stdout + run.stderr, outputs.read_text(encoding="utf-8"))


def test_the_action_exposes_the_deploy_steps_obsolete_output():
    assert ACTION["outputs"]["obsolete"]["value"] == "${{ steps.deploy.outputs.obsolete }}"
    assert [step.get("id") for step in ACTION["runs"]["steps"] if "run" in step] == ["deploy"]


class TestWaitingForArgocd:
    def test_reads_the_status_with_the_status_token(self, tmp_path):
        wait = wait_for_argocd(tmp_path, {(PR_TOKEN, PR_PATH): [pr_reply()], (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("success")]})
        assert wait.returncode == 0, wait.stdout
        assert "Argo CD deployed pr-repo-7 from head." in wait.stdout
        assert wait.outputs == "obsolete=false\n"

    def test_a_refused_read_names_its_http_code(self, tmp_path):
        wait = wait_for_argocd(
            tmp_path,
            {(PR_TOKEN, PR_PATH): [pr_reply()], (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("success")]},
            status_token=PR_TOKEN,
        )
        assert wait.returncode == 1
        assert "::warning::Reading the argocd/pr-env status on head returned HTTP 403." in wait.stdout
        assert "within 0s (the last status read returned HTTP 403)" in wait.stdout
        assert wait.outputs == ""

    @pytest.mark.parametrize("state", ["failure", "error"])
    def test_a_failed_sync_on_the_head_fails_the_step(self, tmp_path, state):
        wait = wait_for_argocd(tmp_path, {(PR_TOKEN, PR_PATH): [pr_reply()], (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply(state)]})
        assert wait.returncode == 1
        assert f"::error::Argo CD reported {state} for pr-repo-7: the parent's sync failed or timed out." in wait.stdout
        assert wait.outputs == ""

    def test_a_failed_sync_prints_what_argocd_said(self, tmp_path):
        said = status_reply("failure", "Not healthy: auth Progressing")
        wait = wait_for_argocd(tmp_path, {(PR_TOKEN, PR_PATH): [pr_reply()], (STATUS_TOKEN, OWN_STATUS_PATH): [said]})
        assert wait.returncode == 1
        assert "::error::Argo CD reported failure for pr-repo-7: Not healthy: auth Progressing." in wait.stdout

    def test_the_default_wait_outlasts_argocds_sync_timeout(self):
        # controller.sync.timeout.seconds in Kubernetes-Foundational-Services' argo-cd chart.
        assert int(ACTION["inputs"]["wait-timeout"]["default"]) > 3600


class TestStoppingAnObsoleteWait:
    """The wait ends with obsolete=true and exit 0 once it can no longer succeed."""

    def test_a_closed_pr_stops_the_wait(self, tmp_path):
        wait = wait_for_argocd(
            tmp_path,
            {(PR_TOKEN, PR_PATH): [pr_reply(state="closed")], (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")]},
            wait_timeout=1800,
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=true\n"
        assert (
            "::notice::Stopped waiting: mindsdb/repo#7 is closed or lost its deploy label, so Argo CD deletes "
            "pr-repo-7.\n"
        ) in wait.stdout

    def test_a_removed_deploy_label_stops_the_wait(self, tmp_path):
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(labels=("argocd-envs:main",))],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=true\n"
        assert "is closed or lost its deploy label" in wait.stdout

    def test_a_label_removed_mid_wait_stops_it_at_the_next_poll(self, tmp_path):
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(), pr_reply(labels=())],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=true\n"

    def test_the_pr_check_comes_before_a_success_on_the_old_head(self, tmp_path):
        # Argo CD finishes the running sync before it handles the deletion, so the
        # head can turn green after the label went. The environment is going away.
        wait = wait_for_argocd(
            tmp_path,
            {(PR_TOKEN, PR_PATH): [pr_reply(labels=())], (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("success")]},
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=true\n"
        assert "Argo CD deployed" not in wait.stdout

    @pytest.mark.parametrize("label", ["Deploy", "DEPLOY"])
    def test_the_deploy_label_matches_in_any_case(self, tmp_path, label):
        wait = wait_for_argocd(
            tmp_path,
            {(PR_TOKEN, PR_PATH): [pr_reply(labels=(label,))], (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("success")]},
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=false\n"

    @pytest.mark.parametrize("state", ["success", "failure", "error"])
    def test_a_report_on_the_new_head_stops_the_wait(self, tmp_path, state):
        # After a push, Argo CD posts this rollout's result on the new head.
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(head="new-head")],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")],
                (STATUS_TOKEN, NEW_STATUS_PATH): [status_reply(state)],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=true\n"
        assert (
            f"::notice::Stopped waiting: mindsdb/repo#7 moved to new-head, and Argo CD already reported {state} "
            "there for this rollout. The environment keeps that result until the run for the new head deploys it.\n"
        ) in wait.stdout

    def test_a_report_on_a_head_the_pr_moved_past_stops_the_wait(self, tmp_path):
        # Two pushes: Argo CD posts this rollout's result on the first new head,
        # and the PR moves to a second one before the wait reads it. The second
        # head stays empty, because its deploy waits for this job.
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(head="mid-head"), pr_reply(head="new-head")],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")],
                (STATUS_TOKEN, MID_STATUS_PATH): [status_reply(None), status_reply("success")],
                (STATUS_TOKEN, NEW_STATUS_PATH): [status_reply(None)],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=true\n"
        assert (
            "::notice::Stopped waiting: mindsdb/repo#7 moved to mid-head, and Argo CD already reported success "
            "there for this rollout."
        ) in wait.stdout

    def test_a_failed_read_on_one_moved_head_still_reads_the_others(self, tmp_path):
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(head="mid-head"), pr_reply(head="new-head")],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")],
                (STATUS_TOKEN, MID_STATUS_PATH): [status_reply(None), Reply(502, "Bad Gateway")],
                (STATUS_TOKEN, NEW_STATUS_PATH): [status_reply("success")],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=true\n"
        assert "moved to new-head, and Argo CD already reported success there" in wait.stdout


class TestKeepingAWaitThatCanStillSucceed:
    """The wait goes on whenever it cannot tell that the rollout is obsolete."""

    @pytest.mark.parametrize("state", ["pending", None])
    def test_a_new_head_without_a_report_keeps_the_wait(self, tmp_path, state):
        # The new head's deploy waits for this job, so the next report there is this rollout's.
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(head="new-head")],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")],
                (STATUS_TOKEN, NEW_STATUS_PATH): [status_reply(state)],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 99, wait.stdout
        assert f"still waiting after {MAX_POLLS} polls" in wait.stdout
        assert wait.outputs == ""

    def test_a_report_on_the_own_head_after_a_push_ends_the_wait_as_usual(self, tmp_path):
        # A sync that ends before the ApplicationSet copies the new head reports on this head.
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(head="new-head")],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("success")],
                (STATUS_TOKEN, NEW_STATUS_PATH): [status_reply(None)],
            },
        )
        assert wait.returncode == 0, wait.stdout
        assert wait.outputs == "obsolete=false\n"
        assert "Argo CD deployed pr-repo-7 from head." in wait.stdout

    def test_a_failed_status_read_on_the_new_head_keeps_the_wait(self, tmp_path):
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [pr_reply(head="new-head")],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")],
                (STATUS_TOKEN, NEW_STATUS_PATH): [Reply(502, "Bad Gateway")],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 99, wait.stdout
        assert wait.outputs == ""

    @pytest.mark.parametrize(
        "failed_read",
        [
            Reply(502, "Bad Gateway"),
            Reply(200, "<html>unicorn</html>"),
            Reply(200, '{"state": "open", "head": {"sha": "x"}}'),
            Reply(200, "{}"),
            Reply(200, "null"),
        ],
        ids=["http-error", "not-json", "no-labels", "empty-object", "null"],
    )
    def test_a_failed_pr_read_keeps_the_wait(self, tmp_path, failed_read):
        wait = wait_for_argocd(
            tmp_path,
            {
                (PR_TOKEN, PR_PATH): [failed_read],
                (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending"), status_reply("success")],
            },
            wait_timeout=1800,
        )
        assert wait.returncode == 0, wait.stdout
        assert "Argo CD deployed pr-repo-7 from head." in wait.stdout
        assert wait.outputs == "obsolete=false\n"

    def test_a_failed_pr_read_still_reaches_the_deadline(self, tmp_path):
        wait = wait_for_argocd(
            tmp_path,
            {(PR_TOKEN, PR_PATH): [Reply(502, "Bad Gateway")], (STATUS_TOKEN, OWN_STATUS_PATH): [status_reply("pending")]},
        )
        assert wait.returncode == 1
        assert "::error::Argo CD has not reported on head within 0s" in wait.stdout
        assert wait.outputs == ""
