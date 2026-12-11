"""Unit tests for the workflow permission gate (``scripts/workflow_graph.py``).

The gate exists because of a real failure in a consuming repo: a shared reusable's
jobs declared a ``pull-requests`` scope that the push callers did not grant, GitHub
rejected those runs at file load with ``startup_failure`` and zero jobs, and merges
to a deploy branch went undeployed with nothing said — the terminal notify job
cannot fire in a run that never started.

These tests pin the rule and, at the bottom, replay that exact shape, so the class
cannot come back the next time someone adds a scope to a shared reusable, in any
of the repos that call ``workflow-lint.yml``.
"""

import importlib.util
from pathlib import Path

import pytest
import yaml

_GATE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "workflow_graph.py"
_spec = importlib.util.spec_from_file_location("workflow_graph", _GATE_PATH)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

READ_DEFAULT = gate.DEFAULT_GRANTS["read"]


def write(directory: Path, name: str, body: dict) -> None:
    (directory / name).write_text(yaml.safe_dump(body, sort_keys=False), encoding="utf-8")


def caller(job_permissions: dict | None = None, *, workflow_permissions: dict | None = None) -> dict:
    job: dict = {"uses": "./.github/workflows/callee.yml"}
    if job_permissions is not None:
        job["permissions"] = job_permissions
    body: dict = {"on": {"push": None}, "jobs": {"call": job}}
    if workflow_permissions is not None:
        body["permissions"] = workflow_permissions
    return body


def callee(job_permissions: dict | None = None, *, workflow_permissions: dict | None = None) -> dict:
    job: dict = {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}
    if job_permissions is not None:
        job["permissions"] = job_permissions
    body: dict = {"on": {"workflow_call": None}, "jobs": {"work": job}}
    if workflow_permissions is not None:
        body["permissions"] = workflow_permissions
    return body


def run(tmp_path: Path, default: str = "read"):
    workflows = gate.load_workflows(tmp_path)
    return gate.check(workflows, gate.DEFAULT_GRANTS[default])


class TestNormalize:
    def test_absent_block_is_none_not_empty(self):
        """Declaring nothing and declaring `{}` are different: only one overrides."""
        assert gate.normalize(None) is None
        assert gate.normalize({}) == {}

    def test_read_all_and_write_all_shorthands_expand(self):
        assert gate.normalize("read-all") == {scope: "read" for scope in gate.SCOPES}
        assert gate.normalize("write-all") == {scope: "write" for scope in gate.SCOPES}

    def test_explicit_block_is_stringified(self):
        assert gate.normalize({"contents": "read"}) == {"contents": "read"}

    def test_unknown_shorthand_is_an_error_not_a_silent_pass(self):
        with pytest.raises(ValueError, match="unknown permissions shorthand"):
            gate.normalize("all-of-it")

    def test_unreadable_block_is_an_error(self):
        with pytest.raises(ValueError, match="unreadable permissions block"):
            gate.normalize(["contents: read"])


class TestGrantResolution:
    def test_callee_declaring_nothing_always_composes(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        write(tmp_path, "callee.yml", callee())
        violations, _ = run(tmp_path)
        assert violations == []

    def test_callee_within_the_grant_composes(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"contents": "read", "pull-requests": "write"}))
        write(tmp_path, "callee.yml", callee({"pull-requests": "write"}))
        violations, _ = run(tmp_path)
        assert violations == []

    def test_read_is_enough_for_a_read_declaration(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"contents": "write"}))
        write(tmp_path, "callee.yml", callee({"contents": "read"}))
        violations, _ = run(tmp_path)
        assert violations == []

    def test_read_is_not_enough_for_a_write_declaration(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"pull-requests": "read"}))
        write(tmp_path, "callee.yml", callee({"pull-requests": "write"}))
        violations, _ = run(tmp_path)
        assert len(violations) == 1
        assert violations[0].scope == "pull-requests"
        assert (violations[0].granted, violations[0].declared) == ("read", "write")

    def test_job_block_wins_over_the_workflow_block(self, tmp_path):
        """A job-level block replaces the workflow-level one rather than adding to it."""
        write(
            tmp_path,
            "caller.yml",
            caller({"contents": "read"}, workflow_permissions={"pull-requests": "write"}),
        )
        write(tmp_path, "callee.yml", callee({"pull-requests": "write"}))
        violations, _ = run(tmp_path)
        assert len(violations) == 1, "the workflow-level pull-requests grant must not rescue the job"

    def test_workflow_block_applies_when_the_job_declares_nothing(self, tmp_path):
        write(tmp_path, "caller.yml", caller(None, workflow_permissions={"pull-requests": "write"}))
        write(tmp_path, "callee.yml", callee({"pull-requests": "write"}))
        violations, _ = run(tmp_path)
        assert violations == []

    def test_repo_default_applies_when_nothing_is_declared(self, tmp_path):
        write(tmp_path, "caller.yml", caller())
        write(tmp_path, "callee.yml", callee({"contents": "read"}))
        violations, _ = run(tmp_path)
        assert violations == [], "contents: read is inside the default read token"

    def test_repo_default_does_not_cover_other_scopes(self, tmp_path):
        write(tmp_path, "caller.yml", caller())
        write(tmp_path, "callee.yml", callee({"issues": "read"}))
        violations, _ = run(tmp_path)
        assert len(violations) == 1
        assert violations[0].granted == "none"

    def test_a_write_all_repo_default_covers_everything(self, tmp_path):
        write(tmp_path, "caller.yml", caller())
        write(tmp_path, "callee.yml", callee({"issues": "write"}))
        violations, _ = run(tmp_path, default="write")
        assert violations == []

    def test_callee_workflow_level_block_is_checked_too(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        write(tmp_path, "callee.yml", callee(None, workflow_permissions={"packages": "write"}))
        violations, _ = run(tmp_path)
        assert len(violations) == 1
        assert violations[0].callee_job is None


class TestTransitiveAndEdges:
    def test_the_cap_reaches_a_nested_callee(self, tmp_path):
        """The ceiling flows the whole way down, so the walk has to as well."""
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        write(
            tmp_path,
            "callee.yml",
            {
                "on": {"workflow_call": None},
                "jobs": {"nest": {"uses": "./.github/workflows/deep.yml"}},
            },
        )
        write(tmp_path, "deep.yml", callee({"pull-requests": "write"}))
        violations, _ = run(tmp_path)
        assert len(violations) == 1
        assert violations[0].path == (
            "./.github/workflows/caller.yml",
            "./.github/workflows/callee.yml",
            "./.github/workflows/deep.yml",
        )

    def test_remote_callees_are_reported_unchecked_not_assumed_safe(self, tmp_path):
        write(
            tmp_path,
            "caller.yml",
            {
                "on": {"push": None},
                "jobs": {"call": {"uses": "mindsdb/github-actions/.github/workflows/notify.yml@main"}},
            },
        )
        violations, unchecked = run(tmp_path)
        assert violations == []
        assert len(unchecked) == 1
        assert "remote" in str(unchecked[0])

    def test_a_cycle_terminates(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        write(
            tmp_path,
            "callee.yml",
            {
                "on": {"workflow_call": None},
                "jobs": {"back": {"uses": "./.github/workflows/caller.yml"}},
            },
        )
        violations, _ = run(tmp_path)
        assert violations == []

    def test_a_missing_callee_file_is_not_a_permission_finding(self, tmp_path):
        """A bad path is its own startup failure; actionlint and GitHub both say so."""
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        violations, _ = run(tmp_path)
        assert violations == []

    def test_a_typo_in_a_scope_name_is_a_finding(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        write(tmp_path, "callee.yml", callee({"pull_requests": "write"}))
        violations, _ = run(tmp_path)
        assert len(violations) == 1
        assert violations[0].granted == "not a permission scope"

    def test_non_dict_jobs_are_skipped_rather_than_crashing(self, tmp_path):
        write(tmp_path, "caller.yml", {"on": {"push": None}, "jobs": {"weird": "not-a-mapping"}})
        write(tmp_path, "callee.yml", callee())
        violations, unchecked = run(tmp_path)
        assert (violations, unchecked) == ([], [])

    def test_non_mapping_workflow_files_are_ignored(self, tmp_path):
        (tmp_path / "notes.yml").write_text("- just a list\n", encoding="utf-8")
        assert gate.load_workflows(tmp_path) == {}

    def test_a_reusable_workflow_is_not_treated_as_a_root(self, tmp_path):
        """Its ceiling comes from its caller, so the repo default must not be applied to it.

        Without this, every reusable that calls another reusable is measured
        against a grant it never runs with, and the gate cries wolf.
        """
        write(tmp_path, "middle.yml", {"on": {"workflow_call": None}, "jobs": {"nest": {"uses": "./.github/workflows/deep.yml"}}})
        write(tmp_path, "deep.yml", callee({"pull-requests": "write"}))
        violations, _ = run(tmp_path)
        assert violations == [], "nothing can start middle.yml on its own"


class TestTriggerParsing:
    def test_an_unquoted_on_key_parses_as_the_boolean_true(self, tmp_path):
        """The trap: YAML 1.1 resolves a bare `on` to a boolean.

        Every hand-written workflow says `on:` unquoted, so the parsed key is
        ``True`` rather than ``"on"``. A gate that only looked up ``"on"`` would
        decide every workflow was a reusable and check nothing at all. (Note
        ``yaml.safe_dump`` emits ``'on':`` quoted, so a fixture built through it
        would hide this — hence the raw text here.)
        """
        (tmp_path / "hand-written.yml").write_text(
            "name: Hand written\non:\n  push:\n    branches: [main]\njobs:\n"
            "  call:\n    permissions:\n      contents: read\n"
            "    uses: ./.github/workflows/callee.yml\n",
            encoding="utf-8",
        )
        raw = yaml.safe_load((tmp_path / "hand-written.yml").read_text(encoding="utf-8"))
        assert True in raw and "on" not in raw
        assert gate.is_entry_point(raw)
        assert gate.triggers(raw) == {"push": {"branches": ["main"]}}

    def test_a_quoted_on_key_is_read_too(self, tmp_path):
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        raw = yaml.safe_load((tmp_path / "caller.yml").read_text(encoding="utf-8"))
        assert "on" in raw
        assert gate.is_entry_point(raw)

    def test_a_string_trigger_is_an_entry_point(self):
        assert gate.is_entry_point({"on": "push"})

    def test_a_list_of_triggers_is_an_entry_point(self):
        assert gate.is_entry_point({"on": ["push", "workflow_dispatch"]})

    def test_workflow_call_alone_is_not_an_entry_point(self):
        assert not gate.is_entry_point({"on": {"workflow_call": None}})

    def test_a_workflow_call_plus_dispatch_is_an_entry_point(self):
        assert gate.is_entry_point({"on": {"workflow_call": None, "workflow_dispatch": None}})

    def test_a_missing_trigger_block_is_not_an_entry_point(self):
        assert not gate.is_entry_point({})


class TestTheIncident:
    """Replay of the shape that took staging down, as a regression test."""

    @staticmethod
    def _incident_tree(tmp_path: Path) -> None:
        # config-apply.yml as it was: `detect` and `plan` naming a PR scope so the
        # dev caller's rolling comment would work.
        write(
            tmp_path,
            "config-apply.yml",
            {
                "on": {"workflow_call": None},
                "jobs": {
                    "detect": {
                        "runs-on": "ubuntu-latest",
                        "permissions": {"contents": "read", "pull-requests": "read"},
                        "steps": [{"run": "true"}],
                    },
                    "plan": {
                        "runs-on": "ubuntu-latest",
                        "permissions": {"contents": "read", "pull-requests": "write"},
                        "steps": [{"run": "true"}],
                    },
                },
            },
        )
        # The dev caller granted the scope, so every PR was green.
        write(
            tmp_path,
            "dev-build-deploy.yml",
            {
                "on": {"pull_request": None},
                "jobs": {
                    "config-apply": {
                        "permissions": {"contents": "read", "pull-requests": "write"},
                        "uses": "./.github/workflows/config-apply.yml",
                    }
                },
            },
        )
        # The push callers did not, and neither run ever started.
        for name in ("staging-build-deploy.yml", "prod-build-deploy.yml"):
            write(
                tmp_path,
                name,
                {
                    "on": {"push": None},
                    "jobs": {"config-apply": {"uses": "./.github/workflows/config-apply.yml"}},
                },
            )

    def test_the_original_shape_is_caught_on_both_push_paths(self, tmp_path):
        self._incident_tree(tmp_path)
        violations, _ = run(tmp_path)

        callers = {violation.caller for violation in violations}
        assert callers == {
            "./.github/workflows/staging-build-deploy.yml",
            "./.github/workflows/prod-build-deploy.yml",
        }, "the PR path was fine, which is exactly why this merged"
        assert all(violation.scope == "pull-requests" for violation in violations)

    def test_the_finding_says_what_would_happen_and_how_to_fix_it(self, tmp_path):
        self._incident_tree(tmp_path)
        violations, _ = run(tmp_path)
        message = str(violations[0])
        assert "startup_failure" in message
        assert "no job to report it" in message
        assert "if EVERY caller should hold it" in message
        assert "Do not just delete" in message, "the wrong fix has to be named as wrong"

    def test_inheriting_in_the_callee_is_what_resolves_it(self, tmp_path):
        """The fix that composes: the callee stops naming the scope only one caller grants."""
        self._incident_tree(tmp_path)
        write(
            tmp_path,
            "config-apply.yml",
            {
                "on": {"workflow_call": None},
                "jobs": {
                    "detect": {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]},
                    "plan": {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]},
                },
            },
        )
        violations, _ = run(tmp_path)
        assert violations == []


class TestEventKeys:
    def test_push_keys_per_branch(self):
        assert gate.event_keys({"on": {"push": {"branches": ["main", "staging"]}}}) == [
            "push:main#*",
            "push:staging#*",
        ]

    def test_push_with_no_branch_filter_keys_on_the_event(self):
        assert gate.event_keys({"on": {"push": None}}) == ["push#*"]

    def test_pull_request_expands_to_its_declared_types(self):
        assert gate.event_keys({"on": {"pull_request": {"types": ["closed"]}}}) == ["pull_request#closed"]

    def test_unspecified_pull_request_types_are_githubs_defaults_not_everything(self):
        """The false positive this fixes: `closed` and the defaults are disjoint."""
        assert gate.event_keys({"on": {"pull_request": None}}) == [
            "pull_request#opened",
            "pull_request#reopened",
            "pull_request#synchronize",
        ]

    def test_schedule_and_dispatch_are_exempt(self):
        """They have no pipeline to belong to, which is why they get their own run."""
        assert gate.event_keys({"on": {"schedule": [{"cron": "0 5 * * *"}], "workflow_dispatch": None}}) == []

    def test_workflow_call_is_not_an_event_key(self):
        assert gate.event_keys({"on": {"workflow_call": None}}) == []

    def test_a_declared_pull_request_type_becomes_the_only_key(self):
        assert gate.event_keys({"on": {"pull_request": {"types": ["opened"]}}}) == ["pull_request#opened"]

    def test_a_base_branch_filter_narrows_the_key(self):
        """Named for what the code does. The old name here claimed `pull_request`
        keys on the event and not the base, and the code has never done that: the
        branch loop applies to every event, not only `push`. The input had no
        `branches:` at all, so it passed either way and pinned nothing.

        The consequence is a real (and pre-existing) blind spot: a workflow filtered
        to `main` and one with no filter both fire on a PR to `main` and do not
        collide, because a filter is not treated as a subset of no filter.
        """
        assert gate.event_keys({"on": {"pull_request": {"branches": ["main"], "types": ["opened"]}}}) == [
            "pull_request:main#opened"
        ]
        assert gate.event_keys({"on": {"pull_request": {"types": ["opened"]}}}) == ["pull_request#opened"]


class TestRunTrees:
    def test_two_workflows_on_one_event_is_an_error(self, tmp_path):
        """The auto-release regression: two workflows on push:main, two run trees."""
        write(tmp_path, "prod.yml", {"on": {"push": {"branches": ["main"]}}, "jobs": {"a": {"runs-on": "x"}}})
        write(tmp_path, "release.yml", {"on": {"push": {"branches": ["main"]}}, "jobs": {"b": {"runs-on": "x"}}})
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert len(errors) == 1
        assert "push:main" in errors[0]
        assert "prod.yml" in errors[0] and "release.yml" in errors[0]

    def test_different_branches_do_not_collide(self, tmp_path):
        write(tmp_path, "prod.yml", {"on": {"push": {"branches": ["main"]}}, "jobs": {"a": {"runs-on": "x"}}})
        write(tmp_path, "staging.yml", {"on": {"push": {"branches": ["staging"]}}, "jobs": {"b": {"runs-on": "x"}}})
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert errors == []

    def test_a_pr_close_cleanup_does_not_collide_with_the_pr_pipeline(self, tmp_path):
        """Disjoint `types` never co-fire, so they are not two trees for one event.

        This shape (a cleanup on PR close beside the PR pipeline) was the majority
        of what this check reported, and the only way to silence it was a
        `run-tree-ok` comment — which is how a real finding later gets waved
        through on the same file.
        """
        write(
            tmp_path,
            "pipeline.yml",
            {"on": {"pull_request": {"types": ["opened", "synchronize"]}}, "jobs": {"a": {"runs-on": "x"}}},
        )
        write(
            tmp_path,
            "cleanup.yml",
            {"on": {"pull_request": {"types": ["closed"]}}, "jobs": {"b": {"runs-on": "x"}}},
        )
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert errors == []

    def test_an_unspecified_pr_trigger_still_collides_with_an_overlapping_one(self, tmp_path):
        """Declaring nothing is not a licence to share the event with `opened`."""
        write(tmp_path, "tests.yml", {"on": {"pull_request": None}, "jobs": {"a": {"runs-on": "x"}}})
        write(
            tmp_path,
            "scan.yml",
            {"on": {"pull_request": {"types": ["opened", "labeled"]}}, "jobs": {"b": {"runs-on": "x"}}},
        )
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert len(errors) == 1
        assert "tests.yml" in errors[0] and "scan.yml" in errors[0]

    def test_an_overlap_on_several_types_is_reported_once(self, tmp_path):
        """Three shared types said three times says nothing the first one did not."""
        write(tmp_path, "a.yml", {"on": {"pull_request": None}, "jobs": {"a": {"runs-on": "x"}}})
        write(tmp_path, "b.yml", {"on": {"pull_request": None}, "jobs": {"b": {"runs-on": "x"}}})
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert len(errors) == 1

    def test_two_schedules_do_not_collide(self, tmp_path):
        write(tmp_path, "nightly.yml", {"on": {"schedule": [{"cron": "0 5 * * *"}]}, "jobs": {"a": {"runs-on": "x"}}})
        write(tmp_path, "weekly.yml", {"on": {"schedule": [{"cron": "0 5 * * 1"}]}, "jobs": {"b": {"runs-on": "x"}}})
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert errors == []

    def test_a_folded_in_reusable_does_not_collide(self, tmp_path):
        """The fix the error message asks for: one entry point, the rest called."""
        write(
            tmp_path,
            "prod.yml",
            {
                "on": {"push": {"branches": ["main"]}},
                "jobs": {"release": {"uses": "./.github/workflows/calver.yml"}},
            },
        )
        write(tmp_path, "calver.yml", {"on": {"workflow_call": None}, "jobs": {"b": {"runs-on": "x"}}})
        errors, notes = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert (errors, notes) == ([], [])

    def test_an_uncalled_reusable_is_a_note_not_an_error(self, tmp_path):
        write(tmp_path, "orphan.yml", {"on": {"workflow_call": None}, "jobs": {"a": {"runs-on": "x"}}})
        errors, notes = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert errors == []
        assert len(notes) == 1 and "nothing in this repo calls" in notes[0]

    def test_a_workflow_can_be_exempted_with_a_written_reason(self, tmp_path):
        """Some duplication is deliberate: a vendor OIDC claim bound to a filename, or a
        release-train hook that fires on another pipeline's event. The exemption is a
        comment in the file, so the reason lives next to the thing it excuses."""
        write(tmp_path, "prod.yml", {"on": {"push": {"branches": ["main"]}}, "jobs": {"a": {"runs-on": "x"}}})
        (tmp_path / "hook.yml").write_text(
            "# run-tree-ok: fires on the release PR merging, not on this pipeline's behalf\n"
            "name: Hook\non:\n  push:\n    branches: [main]\njobs:\n  b:\n    runs-on: x\n",
            encoding="utf-8",
        )
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert errors == []

    def test_an_unexcused_duplicate_is_still_an_error_alongside_an_exempt_one(self, tmp_path):
        write(tmp_path, "prod.yml", {"on": {"push": {"branches": ["main"]}}, "jobs": {"a": {"runs-on": "x"}}})
        write(tmp_path, "other.yml", {"on": {"push": {"branches": ["main"]}}, "jobs": {"c": {"runs-on": "x"}}})
        (tmp_path / "hook.yml").write_text(
            "# run-tree-ok: deliberate\nname: Hook\non:\n  push:\n    branches: [main]\njobs:\n  b:\n    runs-on: x\n",
            encoding="utf-8",
        )
        errors, _ = gate.check_run_trees(gate.load_workflows(tmp_path))
        assert len(errors) == 1
        assert "hook.yml" not in errors[0]

    def test_a_library_repo_can_silence_the_orphan_note(self, tmp_path):
        """This repo's reusables are called from other repos, by design."""
        write(tmp_path, "orphan.yml", {"on": {"workflow_call": None}, "jobs": {"a": {"runs-on": "x"}}})
        errors, notes = gate.check_run_trees(gate.load_workflows(tmp_path), allow_external_reusables=True)
        assert (errors, notes) == ([], [])


class TestCli:
    def test_clean_tree_exits_zero(self, tmp_path, capsys):
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        write(tmp_path, "callee.yml", callee())
        assert gate.main(["--workflow-dir", str(tmp_path)]) == 0
        assert "every local reusable call composes" in capsys.readouterr().out

    def test_violations_exit_nonzero(self, tmp_path, capsys):
        write(tmp_path, "caller.yml", caller({"contents": "read"}))
        write(tmp_path, "callee.yml", callee({"pull-requests": "write"}))
        assert gate.main(["--workflow-dir", str(tmp_path)]) == 1
        assert "would fail a run before it starts" in capsys.readouterr().err

    def test_an_empty_workflow_dir_is_a_failure_not_a_pass(self, tmp_path, capsys):
        """A gate that reports success when it found nothing to check is worse than none."""
        assert gate.main(["--workflow-dir", str(tmp_path)]) == 1
        assert "No workflows found" in capsys.readouterr().err

    def test_the_repo_default_is_selectable(self, tmp_path):
        write(tmp_path, "caller.yml", caller())
        write(tmp_path, "callee.yml", callee({"issues": "write"}))
        assert gate.main(["--workflow-dir", str(tmp_path), "--default-permissions", "write"]) == 0
        assert gate.main(["--workflow-dir", str(tmp_path), "--default-permissions", "read"]) == 1

    def test_this_repos_own_workflows_pass(self):
        """The default target is `.github/workflows` under the working directory.

        Run from this repo's root that is this repo's own reusables, which is both
        a smoke test of the default and the dogfood check: the repo that defines
        everyone's pipelines should pass its own gate.
        """
        assert gate.main(["--workflow-dir", str(_GATE_PATH.parents[1] / ".github" / "workflows")]) == 0
