# github-actions

Use an action from this repo in your workflow like this:

```
- name: Pull MindsDB Github Actions
  uses: actions/checkout@v4
  with:
    repository: mindsdb/github-actions
    path: github-actions
- uses: ./github-actions/<action-name>
```

**NOTE: This needs to go AFTER any `actions/checkout` step for the current repo**

## Public web probe

The `Public web probe` workflow checks public Console routes, Cowork, and the MindsHub website every
five minutes. It runs from a GitHub-hosted runner, so it tests the same edge routes a user reaches
without depending on either Kubernetes cluster. Every response must be exactly `200`, redirects are
not followed, and each endpoint must contain its own stable body marker.

The monitoring tiers use the shortest cadence that each runner supports:

| Tier | Cadence | Runner | Contract |
| --- | --- | --- | --- |
| Public uptime | 60 seconds | Cloudflare Health Checks | Production and staging Console, production Cowork, and the website public paths return 200 with their body markers; direct ALB and Pages checks remain non-paging diagnostics |
| Public route matrix | 5 minutes | This GitHub Actions workflow | Every endpoint below serves its expected body through the edge |
| Staging integration | Nightly | Each service repository | Existing deployed suites run with writes allowed |
| Production smoke | Nightly | `cowork-server` | A bounded authenticated GET-only selection runs without writes or model turns |
| Certificates | Existing | Prometheus | `CertificatesExpiringIn7Days` retains certificate coverage |

An authenticated 15-minute browser journey is not scheduled by this work. It needs a separate
interaction contract and test plan before it can become an actionable signal.

The first attempt covers 21 public endpoints: all 18 Console environment and route pairs, the
production and staging Cowork roots, and the MindsHub website root. If any endpoint fails, the
script waits 15 seconds and retries only those failures. A recovered retry keeps the run green and
sends no failure alert. An endpoint that fails twice makes the run red and passes every persistent
failure to `notify-main-failure.yml`, which posts to the engineering Slack channel. That message
names each failing environment, route, and observed result. A `200` response without the configured
marker is reported as either `status 200 missing SPA marker` or
`status 200 missing website marker`. A redirect names its destination, as in
`production /cowork status 301 to /cowork/`, because the status alone says a route moved but not
where to, and the destination is usually the diagnosis.

**One breakage pages once, then hourly.** A failing endpoint alerts on the run that breaks it, then
goes quiet, then repeats itself once an hour for as long as it lasts, because `notify-pipeline-status`
collapses a failure whose predecessor also failed. At this cadence the alternative is roughly 220
messages a day for a single unfixed route, which is how a real page gets scrolled past. Routine green
runs stay silent through the same lookup.

The hourly repeat is not a formality. A run's conclusion records **that** it failed, never **what**
failed, so two dead routes and a total console outage are both `failure`. Suppressing every repeat
would let the second grow behind an alert already sent for the first. The repeat bounds how long a
change in the failing set can go unmentioned; raise `repeat-alert-after-minutes` for a known noisy
breakage, but do not try to disable it.

The reviewable source of truth is [`config/console-route-probe.json`](config/console-route-probe.json).
The Console matrix crosses these environments:

<!-- console-route-probe-environments:start -->
- `production`: `https://console.mindshub.ai`
- `staging`: `https://console.staging.mindshub.ai`
<!-- console-route-probe-environments:end -->

with these routes:

<!-- console-route-probe-routes:start -->
- `/`
- `/home`
- `/cowork`
- `/cowork-web`
- `/login`
- `/settings`
- `/billing`
- `/projects`
- `/assets/`
<!-- console-route-probe-routes:end -->

The same configuration checks three roots separately because they do not serve the nine Console
routes:

<!-- standalone-public-probes:start -->
- `production Cowork`: `https://cowork.mindshub.ai/` requires `<div id="root"></div>`
- `staging Cowork`: `https://cowork.staging.mindshub.ai/` requires `<div id="root"></div>`
- `production website`: `https://mindshub.ai/` requires `<meta property="og:site_name" content="MindsHub by MindsDB">`
<!-- standalone-public-probes:end -->

Run the same probe locally without changing its production configuration:

```bash
python3 scripts/probe_console_routes.py --retry-delay-seconds 0
```

ENG-2317 is the activation gate. Do not merge or promote this workflow to the `github-actions`
`main` branch, and do not manually dispatch it, until ENG-2317 is deployed to production and the
local command above passes all 18 Console environment and route pairs and all 21 public endpoints. A
merge to `main` enables the cron; a merge or dispatch before that gate can send an immediate
failure or recovery message through the real Slack integration.

## Release-train reusable workflows

Four reusable workflows automate the weekly `staging → main` release cycle.
They live in `.github/workflows/` and are called from ~25-line per-repo wrappers
(same pattern as `stale-deploy-label.yml`):

| Reusable workflow | Name (keep identical in callers) | What it does |
|---|---|---|
| `release-freeze.yml` | `Staging Freeze` | Sets the repo's `staging_frozen` property, which puts staging under the org freeze ruleset (skips if staging == main) |
| `release-pr.yml` | `Create staging to main release PR` | Keeps the `staging → main` PR open and current: a draft that lists what is queued, marked ready for review when the freeze opens |
| `release-unfreeze.yml` | `Staging Unfreeze` | Clears the property when the release PR merges, then syncs `main` back into `staging` |
| `sync-main-to-staging.yml` | `Sync main to staging` | Merges `main` into `staging` after **any** push to main, not just the release merge |

`release-unfreeze.yml` syncs main back only on the release path, because its wrapper's guard requires the merged PR's head branch to be `staging`. A commit that reaches main any other way (a hotfix PR, a revert, a direct merge) fires nothing, and on a squash-merge repo that leaves the next release PR diffed against a `main` that `staging` does not contain. `sync-main-to-staging.yml` closes that window on `push: main`.

Both push `staging` as the release-train App, and merging the release PR fires both, so a caller that installs both **must put them in the same `concurrency` group**:

```yaml
concurrency:
  group: sync-main-to-staging
  cancel-in-progress: false
```

The sync is idempotent (it exits 0 when `staging` already contains `main`), so whichever run loses the race no-ops.

**A hotfix staging already holds lands on its own.** Both syncs merge through `scripts/sync_staging.py`. A hotfix lands on staging first and is then cherry-picked onto main, so staging usually holds the change before main's push fires the sync. A plain `git merge` still conflicts when staging has since edited a neighboring line. On a conflict, the script records the merge with `-s ours`, which keeps staging's content and makes `main` an ancestor of `staging`, only when two checks pass. First, every commit main gained since the merge base has an equal patch among the staging commits made since main last came in. A patch counts as equal when `git rev-list --cherry-mark` matches it, or when its changed lines match a staging commit's with no context lines compared, so a hotfix staging holds beside lines main lacks still counts. That second match ignores where the lines sit, so it counts only when staging's side of each conflict also carries every line main's side adds or removes; the same line changed at another spot in the file still fails. Releases squash staging into main, so older staging commits never join main's history, and one from releases ago can't vouch for a change staging has since undone. Second, main's changes that merge cleanly leave staging's tree as it is, which catches a change staging reverted. The run log then carries a notice naming the held commits, and the merge commit's message names them too. If main brings a change staging lacks, a merge commit with no patch to compare, or a clean change staging's tree doesn't have, the run fails. Its error names the conflicting files, the missing commits and the files that differ, and a person resolves it. Staging takes squash merges only, so a hand-made merge PR into staging does not make `main` an ancestor. First bring each commit staging lacks onto staging: cherry-pick it onto a branch off `staging` and squash-merge that PR. When the cherry-pick changes the same lines, the next sync finds the equal patch and lands on its own, even when the lines around them differ. When it needed edits to the changed lines themselves, the sync still conflicts. Then open a PR on `main` that sets only the conflicting lines to staging's version, after checking that those lines use nothing that exists only on staging, and the next sync merges cleanly. For a file the error says differs, decide which side is right: land main's change on staging again, or revert it on `main` too.

The chain is event-driven: `Staging Freeze` finishing fires the release-PR
workflow via `workflow_run`; merging that PR fires `Staging Unfreeze`. The
`workflow_run` link matches on the **caller** workflow's name, so callers must
keep the names above verbatim.

### The release PR is open all week

The release queue used to be invisible until Friday: the only way to know what the next release would ship was to diff two branches by hand. So the release-PR wrapper also fires after each staging pipeline, and the reusable **updates** an open PR rather than skipping it. The commit list and contributor list are rewritten every run, so the PR is a live view of what would ship right now, from the first merge after an unfreeze.

**The list holds only what no release has shipped.** `scripts/release_commits.py` starts it at the head of the newest merged `staging → main` PR and lists the non-merge commits on staging that neither main nor that head contains. `main..staging` alone is wrong on a squash-merge repo: a squashed release puts one new commit on main, so the staging commits it shipped stay "ahead" forever, and that list grows every week until GitHub refuses the body (65,536 characters). With merge-commit releases the two ranges are the same. With no merged release PR yet, or a head staging no longer contains, the list falls back to `main..staging`, and a failed lookup does the same with a warning in the run log. The title's count is that list's count. Every run writes the whole list to its step summary. A list longer than the body allows is cut, and the body links that run's summary: a compare link can't stand in, since GitHub fails to render a range long enough to need the cut.

**It opens as a draft and becomes ready at freeze time.** An always-open `staging → main` PR is otherwise a merge button sitting next to production all week, and the point of the freeze window is that staging is only a release candidate inside it. Draft is what makes the rolling PR safe, and the draft → ready transition is a visible signal that the window opened. It only ever moves draft → ready: re-drafting a PR a human deliberately marked ready would fight them.

The second trigger is `workflow_run`, not `push: staging`, deliberately. A second workflow on `push: staging` would be a second disconnected run tree, which the workflow lint forbids. Add the repo's own staging pipeline by name:

```yaml
on:
  workflow_run:
    workflows: ["Staging Freeze", "Staging - Build and Deploy on push to staging"]
    types: [completed]
```

### Wrappers carry no notify job

All four reusables **post their own Slack alert** as a final step. Wrappers used to own that job, written `if: failure()` with the default `status: failed`, which made all twenty-one of them structurally incapable of reporting that a failure had been FIXED. On 2026-08-14 cowork's `main → staging` sync failed and alerted, the re-run succeeded, and the notify job was *skipped* — leaving the channel holding a red alert for a sync that had already recovered.

So a wrapper is now triggers plus a `uses:`, and it grants `actions: read` so the recovery lookup works:

```yaml
jobs:
  freeze:
    permissions:
      contents: read
      actions: read                     # turns the "recovered" message on
    uses: mindsdb/github-actions/.github/workflows/release-freeze.yml@main
    secrets: inherit
```

The four release-train reusables declare **no `permissions:` block at all**, so their job inherits exactly what the calling job grants. That is what makes the grant above work, and getting it wrong is silent: a `permissions:` block in a called workflow is the ceiling for its own token as well, so declaring `contents: read` there caps the token to `contents: read` and the recovery lookup is refused no matter what the caller granted. Declaring `actions: read` instead is not an option either — every caller that has not yet granted it would fail to *load*, and these wrappers reach a repo's default branch only at the next weekly release, so the two can never be merged in step. Inheriting gives both halves: the grant where a caller has it, and a refused lookup that logs why and stays quiet where it does not.

The cost is worth naming. `scripts/workflow_graph.py` check 2 compares what a callee *declares* against what its callers grant, so a job that declares nothing is invisible to it. That check cannot help on these four.

`notify-main-failure.yml` is the exception: it *does* declare `actions: read`, at workflow level, and always has. Every caller of it must grant the scope or the run is a `startup_failure`.

## Merge-to-main panic alerts

`notify-main-failure.yml` posts a "pipeline failed" alert to the engineering
Slack channel when a workflow that runs on push to `main`/`staging` (or the
freeze/unfreeze cycle) fails, and a green "recovered" message on the first run
that goes green again afterwards. It posts its own message (repo, pipeline label,
workflow, branch, commit, triggering actor, run link) rather than the
deploy-notification composite, whose copy is deploy-specific and reads wrong for
non-deploy pipelines. It uses the same Slack bot token.

Add **one** terminal job per push-triggered workflow that depends on **every**
job in the workflow. Depend on all jobs, not just the leaves: a mid-graph failure
skips its dependents (which is not a failure), so a notify job that only needs
the leaves could itself be skipped.

A `uses:` job cannot branch on status, so instead of one job per outcome the
single job runs unless the workflow was cancelled and derives the outcome from
`needs.*.result`:

```yaml
  notify:
    needs: [linter, run-unit-tests, build, scan, migrate, deploy, integration-tests]  # every job
    if: ${{ !cancelled() && !contains(needs.*.result, 'cancelled') }}
    permissions:
      contents: read
      actions: read                     # the prior-run lookup behind recovery
    uses: mindsdb/github-actions/.github/workflows/notify-main-failure.yml@<sha> # v1
    with:
      env-name: "prod build+deploy"     # short label for the pipeline
      status: ${{ contains(needs.*.result, 'failure') && 'failed' || 'recovered' }}
    secrets: inherit
```

`recovered` is not the same as green: the reusable looks up the previous
conclusive run of the same workflow on the same branch and stays silent unless it
failed, so a routine green merge posts nothing.

**The same lookup collapses repeated failures.** A red run whose predecessor was
also red posts nothing, so a standing breakage pages once rather than on every
run. The two directions fail open in opposite ways on purpose: with no evidence,
an alert posts and a recovery does not, because an unreported failure costs more
than a duplicate one.

**Collapsed is not muted.** A conclusion says that a run failed, not what failed,
so a suppressed repeat could hide an outage that grew behind an alert already
sent. A still-failing pipeline therefore reports itself again every
`repeat-alert-after-minutes` (default 60), measured from the oldest failure in
the current streak so the repeat lands once per window at any cadence. An
unreadable or missing streak clock posts rather than staying quiet, and setting
the interval to zero or a non-number falls back to the default instead of
muting the channel.

That lookup needs `actions: read` on this job, because the default workflow token
carries contents + packages read only and a called workflow can never hold more
than its caller grants. Without it the lookup is refused and the job stays silent
(it never fails the run), so a missing recovery message is the symptom to look
for — and, since the deduplication reads the same evidence, a caller missing the
grant also re-pages every run of a standing failure.

The lookup asks the per-workflow runs endpoint rather than paging the branch's
recent runs, so one frequent cron cannot crowd another workflow out of its own
history. It used to read fifty branch-wide runs and filter afterwards, which the
five-minute public web probe compressed to about four hours of coverage; any
workflow whose previous run was older than that found no evidence and silently
dropped its recovery message.

### Scoping staging alerts to the freeze window

A staging failure is not the same event all week. Once the freeze window is open, `staging` is the release candidate and a red pipeline blocks the release. Before it, `staging` is the integration branch and the same red is routine, so paging the channel for it is what teaches people to scroll past the channel.

`freeze-scoped: true` on a **staging** caller implements that policy, in *both* directions:

| Where it happened | Freeze window | Result |
|---|---|---|
| `main`, failed or recovered | n/a | posted |
| `staging`, failed or recovered | open | posted |
| `staging`, failed or recovered | not open | **nothing posted** |

```yaml
    with:
      env-name: "staging build+deploy"
      status: ${{ contains(needs.*.result, 'failure') && 'failed' || 'recovered' }}
      freeze-scoped: true
```

**That last row means both halves.** It used to mean only the failure half, and the recovery posted regardless — so the channel was told a staging pipeline had recovered from a failure it was never told about. On 2026-08-13 cowork-server's staging publish failed on the commit that *fixed* a broken release candidate; the failure was correctly silent, and the re-run three and a half hours later posted a green "Recovered". The only thing anyone heard about a stalled rc stream was the good news. Half a story is worse than none: it reads as noise at best and as a resolved prod incident at worst.

There is no muted middle setting. Outside the window a staging pipeline posts nothing at all — no red, no green, no grey. The run is still red in the Actions tab, and `pipeline-watchdog.yml` covers both a staging branch that stops building entirely and one that is **still red when the freeze opens**.

A workflow triggered on **both** main and staging from one notify job must not hardcode `true`, or main failures get silenced too. Pass an expression:

```yaml
      freeze-scoped: ${{ github.ref_name == 'staging' }}
```

Freeze state is read from the `staging_frozen` custom property itself, not inferred from workflow history — a freeze that skipped itself because staging had nothing unreleased still concludes `success`, and history cannot tell that apart from a real freeze. This reuses the same App that sets the property (`vars.RELEASE_APP_CLIENT_ID` + `secrets.RELEASE_APP_PRIVATE_KEY`); no extra `permissions:` on the caller. If the App token or the property lookup fails, it escalates to the red alert rather than downgrading, so a lookup problem can never silence a real release-blocking failure.

Leave `freeze-scoped` off for prod and freeze/unfreeze callers: a failure there is always worth interrupting for.

**Release-train wrappers no longer add a notify job at all** — `release-freeze.yml`, `release-unfreeze.yml`, `sync-main-to-staging.yml` and `release-pr.yml` each end with one. See "Wrappers carry no notify job" above for why, and for the `actions: read` grant they need.

The alert itself lives in the `notify-pipeline-status` **composite action**, which both shapes of caller run. A pipeline needs a terminal *job* that `needs:` every other job, so it calls this reusable workflow; a release-train workflow owns a single job and simply ends with the composite step. Same copy, same freeze scoping, same recovery detection, one implementation.

The notify job runs on `ubuntu-latest` by default. It posts a Slack message and needs no cluster, no cloud and no self-hosted anything, and an alert that runs on the self-hosted fleet cannot report that the self-hosted fleet is down — the one outage where every pipeline goes red at once is the one where it would have nothing to run on.

For a workflow that also runs on `pull_request`, add `&& github.event_name == 'push'` to the `if:` so PR-run failures (which the author already sees) don't alert the channel.

Requires two org secrets, reaching the workflow via `secrets: inherit`:
`SLACK_ENG_CHANNEL_ID` (the engineering channel; distinct from the deploy-chatter
`SLACK_DEPLOYMENTS_CHANNEL_ID`) and `GH_ACTIONS_SLACK_BOT_TOKEN`. The Slack bot
must be a member of that channel.

`workflow_dispatch` on the reusable itself is a smoke test: it posts a sample
message in either style, skipping the prior-run lookup so both `recovered` and a
repeated `failed` always post.

### The one failure it cannot see: a run that never started

`notify-main-failure` is a job *inside* the pipeline, so it covers every failure where the run exists. It cannot cover `conclusion: startup_failure` — GitHub rejecting the run at load time, with **zero jobs** — because there is no job to put the alert in. The run appears in the Actions tab and nowhere else, so whatever it would have deployed didn't ship.

That is not a corner case. It is produced by a caller job granting narrower `permissions:` than a called workflow's jobs declare (the cap is checked when the file *loads*, not when a job runs), by a `uses: ./.github/workflows/x.yml` path that does not exist on the ref, by malformed YAML, and by an org Actions policy that blocks the run's event, which the org audit log records as `workflows.actions_policy_violation`. It has already cost one repository's `staging` ten hours of running the previous image across two merges, with the recovery message being the first thing the channel heard about it.

`notify-startup-failure.yml` watches from outside, on a schedule. It sweeps the deploy branches and alerts when the newest conclusive run of a workflow is a `startup_failure` inside the lookback window, restricted to runs where no job ran — precisely the set the in-run notify job could not have reported. The message names the run and both causes: the `permissions:` or YAML on that ref, or an Actions policy.

**Only runs the branch started for itself count**: a `push`, a `schedule`, a `workflow_dispatch`, a `workflow_run` or a `repository_dispatch`. GitHub gives a pull request run its head branch, so a `staging` listing also returns the release pull request's runs, CI and the CLA check included, and those say nothing about whether `staging` deployed. Both sweeps share the list, `DEPLOY_EVENTS` in `scripts/branch_health.py`, and filter before they pick each workflow's newest run, so a later pull request run can't hide a red push. A deploy started by any other event goes unwatched.

A caller:

```yaml
name: Pipeline watchdog
on:
  schedule:
    - cron: "*/30 * * * *"
  workflow_dispatch:

jobs:
  startup-failures:
    permissions:
      contents: read
      actions: read                     # run + job history for the sweep
    uses: mindsdb/github-actions/.github/workflows/notify-startup-failure.yml@main
    with:
      branches: "main staging"
      lookback-minutes: 90
    secrets: inherit
```

### The second thing it watches: a branch that is STILL red

The same watchdog runs a second sweep, `red-branch-sweep` (on by default), for the case where a pipeline failed and *nobody is being told*. Three ways that happens, all of which have:

| Case | Why the in-run notify job did not cover it |
|---|---|
| Staging broke mid-week | The alert was deliberately silenced, and the branch is still red when Friday's freeze makes it the release candidate |
| It was reported once and stayed broken | One message is easy to miss and there is no second one |
| A single job was re-run | "Re-run failed jobs" re-runs dependents, so notify fires again. The per-job **"Re-run this job"** button does not, so a run can go red to green with notify never running twice |

It is a **backstop, not an echo**: a finding must be at least `min-age-minutes` old (default 30), which turns the message from "this failed" — which the pipeline already said — into "this is still failing and nobody has touched it". On `staging` it only speaks while the freeze is on, and **the window opening is itself a trigger**, so a branch that broke on Tuesday is reported on Friday. That is keyed on a successful run of the `Staging Freeze` workflow rather than on a clock, so moving the freeze moves the alerting with it and neither has to know about the other.

`startup_failure` is reported only by the first sweep and excluded from this one, so one incident never produces two alerts. It still counts as the newest run, though, so a startup failure supersedes an older red rather than letting the sweep reach past it and report both.

**Know how wide it is.** The sweep reads run history, not notify wiring, so by default it reports *any* red workflow on a swept branch — including a scheduled job or a one-off check that never opted into an in-run alert. Pass `workflows:` with the paths that matter to narrow it. The sweep never reports the watchdog itself, which it derives from `github.workflow_ref` rather than asking the caller.

**What the wide default leaves out** is the runs GitHub synthesizes for its own products: `dynamic/dependabot/dependabot-updates`, `dynamic/github-code-scanning/codeql`, `dynamic/pages/pages-build-deployment`. They have no workflow file, GitHub attributes them to the default branch, and in a `main` run listing they look exactly like a pipeline. A Dependabot version update that fails is not a statement about whether `main` got deployed, which is the only thing either sweep is asking, so both sweeps drop the `dynamic/` prefix. Naming one in `workflows:` reports it again; an explicit ask wins.

Age is measured from the current attempt's `run_started_at`, not the run's `created_at`. A re-run keeps the original `created_at` forever, so an age window measured from it filters out the very attempt that just failed — and a re-run is the most common way a failure gets fixed, or re-broken.

Selection logic lives in `scripts/branch_health.py` with unit tests, because it is date arithmetic plus a two-way trigger and that does not belong in a jq expression.

Alerts repeat, by design: one failing push produces about three messages at that cadence and window, and then silence. Alerting only on the *transition* into a broken state gives exactly one message per break, which was rejected after replaying it against that incident — it would have said nothing about the second failing push, since the run before that one had also failed to start. A stateless sweep cannot be exactly-once, so the choice is a message that can be missed or a few that cannot, and the window is what bounds the few.

Two things to know when adding it. GitHub only runs `schedule` triggers from a repository's **default branch**, so a watchdog merged to `staging` and no further is inert — `workflow_dispatch` is there to prove it before it reaches `main`. And widening `lookback-minutes` on a manual dispatch replays a past incident, which is how to check it would have caught one.

## Workflow lint

`workflow-lint.yml` lints the CALLING repo's workflows. Three layers, only one of which is ours:

| Layer | Blocking | What it is |
| --- | --- | --- |
| `actionlint` | yes | The established syntax + expression + shellcheck linter |
| permission check | yes | `scripts/workflow_graph.py` — the two gaps neither tool covers: one run tree per event, and a callee that declares a permission its caller lacks |
| `zizmor` | advisory by default | The established Actions *security* auditor (template injection, credential persistence, unpinned actions) |

```yaml
  workflow-lint:
    permissions:
      contents: read
    uses: mindsdb/github-actions/.github/workflows/workflow-lint.yml@main
    with:
      default-permissions: read     # Settings -> Actions -> Workflow permissions
    secrets: inherit
```

`zizmor` is advisory because pointing it at existing pipelines surfaces a backlog, and a lint job that is red on arrival gets ignored rather than fixed. Flip `zizmor-blocking: true` per repo once its backlog is triaged.

**The permission check is not redundant with either tool**, which was verified against a tree that had already broken a deploy branch: `actionlint` reported nothing, and `zizmor --persona=auditor` reported only its generic "no `permissions:` block" note, equally true of jobs that work fine. What it checks is that no called workflow declares a permission its caller lacks. GitHub caps a called workflow at the calling job's grant and enforces that cap when the workflow **file is loaded**, so a job in a shared reusable naming a scope one caller does not grant does not run with less — it rejects that caller's whole run as a `startup_failure` with **zero jobs**, which means the pipeline's own notify job cannot report it either. In one repository that cost two silently undeployed merges to `staging` and ten hours of serving the previous image.

The rule it enforces: **a job in a shared reusable declares only what all its callers grant, and inherits anything only one of them needs.** Inheriting is the only thing that composes — the PR caller grants `pull-requests: write` and the comment posts, the push callers grant `contents: read` and the same job runs without a scope it never needed. And the reason it has to be a gate rather than a convention: a pull request only exercises the PR caller, which is usually the one that *does* grant the scope, so the mistake merges green and breaks on the merge commit.

It also refuses to read cluster secrets by hand — see `k8s-secret` below.

Blind spot to know about: it can only read local (`./.github/workflows/...`) callees, and lists remote ones as unchecked. The cap applies to those too, so a scope added to a reusable *here* must be granted by every consumer's calling job.

## The release-freeze contract

A freeze is one thing: the repo's `staging_frozen` custom property, set to `true` or `false`. A single org-level ruleset, managed outside this repository, blocks pushes to `staging` in every repo where it is `true`; the workflows never touch the ruleset. Four workflows care — freeze and unfreeze write it, and the two alerting paths read it to decide whether a red staging is worth interrupting anyone for.

They used to carry three separate copies of that knowledge, and only two of them took the name as an input; the alerting path hardcoded it. Renaming it in one repo would therefore have moved the freeze and left the alerting reading a name that no longer existed — silent in the direction that hurts, because a reader that cannot establish the state escalates, so every ordinary mid-week staging red would have paged the channel forever and the cause would have looked like a Slack problem.

`scripts/freeze_state.py` now owns it, with two modes that fail in opposite directions on purpose:

| Mode | Used by | On a lookup failure |
|---|---|---|
| `read --on-error escalate` | the alert paths | report frozen, exit 0 — never downgrade a real release-blocking failure, and never redden a green run |
| `read --on-error fail` | `release-pr.yml` | leave the PR a draft — the safe direction there is the opposite one, since "ready" invites a merge of an unvalidated branch |
| `set --frozen …` | freeze and unfreeze | fail loudly — a freeze that did not apply must stop the release train rather than let the window appear to open |

A property the org does not define is a lookup error in both modes, not "thawed": that is provisioning drift, and the reader escalating on it is what makes the drift visible instead of silently opening every repo.

The four release-train reusables and both notify reusables check these scripts out at `job.workflow_sha` — the commit of the workflow file that defines the running job, so a consumer that pins the workflow to a SHA gets that SHA's scripts too. Pinning a workflow while its scripts float is not a pin.

Use `job.workflow_sha`, not `github.job_workflow_sha`. The latter looks right, is quoted in GitHub's OIDC documentation, and does not exist in the `github` context — it is a token claim only ([actions/runner#2417](https://github.com/actions/runner/issues/2417)), so it evaluates to empty and `actions/checkout` silently falls back to the default branch. GitHub added `job.workflow_sha`, `job.workflow_ref`, `job.workflow_repository` and `job.workflow_file_path` for exactly this in April 2026. actionlint does not know them yet, hence the scoped ignore in `.github/actionlint.yaml`.

`workflow-lint.yml` deliberately does **not** pin: it pulls `scripts/workflow_graph.py` from the default branch, so a lint-rule fix reaches every consumer without seven wrapper bumps.

## Migration freshness

Two pull requests can each add a database migration on the same parent. Each passes CI on its own, and the second one to merge leaves the base branch with two migration heads, so every pull request after it fails until someone merges the heads. GitHub never re-runs a pull request's checks when its base moves, and its "require branches to be up to date" setting covers every pull request, not only the few that touch migrations.

`migration-freshness` is one required check that covers only those few. A pull request is *protected* when it changes a path that matches the caller's patterns, or a line of a version constant the caller names. A protected pull request passes only when its head contains the live tip of its base branch. Its head tree is then the tree the merge produces, so the caller's own migration-graph check runs on the head and sees what the base will see. An unprotected pull request passes in seconds without reading the base.

| Mode | Runs on | What it does |
|---|---|---|
| `pr` | `pull_request` with types `opened`, `reopened`, `synchronize` and `edited`, in a workflow of its own, as a job named `migration-freshness` | Passes an unprotected pull request, fails a protected one whose head lacks the tip, and outputs `protected=true` so the caller runs its graph check on the head |
| `refresh` | every push to a gated base, and `workflow_dispatch`, in a workflow of its own | Writes a `failure` status named `migration-freshness` on each open protected pull request the push left behind |
| `backfill` | once, by hand, when the rule turns on | `refresh`, plus a `success` status on unprotected open pull requests that have none |

The refresher exists because a green check run stays green after the base moves. GitHub requires a check run and a commit status that share a required name to both pass ([troubleshooting required status checks](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/collaborating-on-repositories-with-code-quality-features/troubleshooting-required-status-checks)), so the stale pull request stays blocked until its author merges the base and the check passes on the new head. The refresher never writes `success`, because a head that lacks the tip once lacks it for good.

The calling job has no `needs:` and no `if:`, because GitHub counts a skipped job as passing. A pull request whose base is not one of `gated-bases` passes without a lookup, and a refresh or backfill on such a base writes nothing. Each GitHub call is tried up to three times. One that still fails fails the check in `pr` mode, and the run in `refresh` and `backfill`. A listing at GitHub's 3,000-file limit, or a constant file whose diff GitHub did not return, counts as protected.

```yaml
# .github/workflows/migration-freshness.yml
name: Migration freshness

on:
  pull_request:
    types: [opened, reopened, synchronize, edited]

jobs:
  migration-freshness:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: read
    steps:
      - id: scope
        uses: mindsdb/github-actions/migration-freshness@main
        with:
          mode: pr
          protected-paths: |
            app/db/alembic/versions/*
      - if: steps.scope.outputs.protected == 'true'
        uses: actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09 # v5.1.0
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          persist-credentials: false
      - if: steps.scope.outputs.protected == 'true'
        run: pytest tests/test_migration_graph.py
```

The job runs on `edited` too, which GitHub sends when a pull request's base changes. A pull request moved onto a gated base is then checked against its new base, and the caller's graph check runs again on its head. A title or body edit re-runs the job as well, which takes seconds on an unprotected pull request and re-runs the graph check on a protected one. `pr` mode writes nothing, so a fork's read-only token is enough. The refresher runs only on `push` to the gated bases and on `workflow_dispatch`, so neither workflow needs `pull_request_target`. The refresher's job needs `statuses: write` beside the two read permissions the example shows. A required status check also blocks direct pushes to the branch, so the ruleset that requires `migration-freshness` lists the App that pushes release and sync commits as a bypass actor, or its sync and unfreeze pushes fail. Patterns use `fnmatch`, where `*` also matches `/`: `*/migrations/*` covers every app's migrations folder at any depth. A pattern that ends in `/` matches no file, so the action refuses it, and it refuses an empty list too.

One race remains. A merge that lands in the minute or so between a base push and the refresher's write still goes through. Only strict mode or a merge queue closes it, and both apply to every pull request. The caller's graph check on the base branch's own push stays the backstop. Two gaps sit outside the rule. A hotfix migration on `main` reaches `staging` through the App's sync push, which bypasses the rule, so no pull request check runs before it lands, and the graph check on that push to `staging` is the backstop there too. A `[skip ci]` head leaves the check unreported, and a `[skip ci]` merge skips the refresher.

## Reading a Kubernetes secret

`k8s-secret` fetches one key from a Secret, fails when it is absent, masks it, and only then exports it — in that order, which is the part a hand-rolled fetch gets wrong, because `::add-mask::` only scrubs output that comes *after* it.

```yaml
      - uses: mindsdb/github-actions/k8s-secret@main
        with:
          namespace: pr-<repo>-123
          secret: <secret-name>
          key: <KEY_IN_THAT_SECRET>
          env-var: PR_KEYCLOAK_CLIENT_SECRET
```

### Which source a secret should come from

There is no blanket answer, and "prefer Kubernetes because it is the source of truth" is wrong for the credentials that matter most. Pick by what the value is:

| The value is | Source | Why |
| --- | --- | --- |
| Ephemeral and namespace-local (a per-PR environment's own credentials) | **Kubernetes**, via `k8s-secret` | No GitHub Environment can exist for `pr-<repo>-204`, so a copy is impossible; the namespace is the only source there is |
| A permanent environment's real credential (prod/staging DB, Stripe live, prod vendor tokens) | **GitHub Environment** | A job can only read it by declaring `environment: prod`, and that environment requires a reviewer. A k8s Secret has no such gate — *any* job on a runner with cluster read can fetch it, unreviewed |
| Needed to reach the cluster, or used on a GitHub-hosted runner | **GitHub secret** | Package-install tokens, the ArgoCD token that creates the namespace, Snyk, Slack. Reading these from the cluster is circular |

The middle row is the one worth being explicit about, because the intuition points the wrong way. Moving prod credentials out of a GitHub Environment and into a cluster read would *remove* the required-reviewer gate standing in front of them today, and it would force the jobs that use them onto a runner inside newprod (nothing else can reach newprod), which means granting *more* jobs prod cluster access. Both are the wrong direction.

What actually goes wrong with a GitHub secret is different and has a cheaper fix: a reference to a secret that does not exist resolves to the **empty string** rather than failing, so a rename reaches the vendor as no credential and comes back as an unexplained 401. The fix for that is to assert the value is non-empty and name it in the error, not to migrate its storage.

`k8s-secret` is also not a containment boundary. The ability to read Secrets belongs to the self-hosted runner, which holds cluster credentials because it deploys. What bounds *that* is who can trigger a run on such a runner — hence a `pull_request`-triggered job on a public repo needs `if: github.event.pull_request.head.repo.full_name == github.repository` — and the runner ServiceAccount's RBAC.

## PR environment rollout

`argocd-pr-env-deploy` resolves what a PR deploys (its own image, and every
`Deploys:` link in its description), commits that to
[argocd-state](https://github.com/mindsdb/argocd-state) as
`pr-envs/pr-<repo>-<N>.yaml`, and waits for the commit status `argocd/pr-env`
that Argo CD's notifications controller sets on the PR's head commit once the
environment is up. The environment's parent Application reads that file as its
values. Nothing talks to Argo CD, so the job runs on `ubuntu-latest`; it
assumes the ECR push role first, which the image-existence checks use.

The file's `tags` and `revisions` are replaced whole on every deploy, so a
`Deploys:` link removed from the description drops its pin on the next deploy,
and the staff console (opt-in: a `mindshub_stafftools` anchor PR or a
`Deploys: mindshub_stafftools#<N|staging|main>` line) goes with its line.
`services.apiHost`, which mindshub_services' stacks workflow writes, stays.

Two things the description used to carry are refused with a comment: a
`Deploys: argocd-envs#N` line (the parent chart's branch is an
`argocd-envs:<branch>` label on the PR, which Argo CD reads itself) and a
`customer:<hostBase>` label (a customer environment's file is written by hand,
in a reviewed PR to argocd-state).

A re-run of the same commit pushes nothing and reads the status Argo CD last
set. To deploy again, push a commit.

The wait ends early when it can no longer succeed. On every poll, the action
reads the PR with `gh-token`. The wait stops when the PR is closed or has lost
its `deploy` label (the label matches in any case), because Argo CD then
deletes the environment. The wait also stops when Argo CD already reported
success, failure, or error for `argocd/pr-env` on a head the PR moved to during
the wait. After a push, the ApplicationSet copies the new head into the
parent's annotation within about a minute, and from then on Argo CD reports the
running rollout on the new head. A sync that ends before that copy reports on
the old head, where the wait reads it as usual. A second push can move the PR
on before the wait reads the report on the first new head, so the wait
remembers every head the PR moved to and reads each one on every poll. A
pending or missing status on those heads keeps the wait going, because the
caller's per-PR lock holds their deploys until this job ends. A failed PR read
or status read also keeps the wait going. When the wait stops early, the step
exits 0, sets the `obsolete` output to `true`, and changes nothing in Argo CD.
When Argo CD reports success on the head this run deploys, `obsolete` is
`false`. Callers give the step an `id` and skip whatever would use the
environment when `obsolete` is `true`. The `deploy` label can still go between
a green wait and the caller's next step, so a caller whose later jobs use the
environment reads the PR again (open, same head, `deploy` present) before it
reports the environment as up, as the example's last step does.

```yaml
  deploy-pr-env:
    runs-on: ubuntu-latest
    # Above the action's 65-minute wait-timeout, so the action reports why it
    # stopped waiting before the job is cancelled.
    timeout-minutes: 70
    # One rollout per PR at a time. A queued deploy for a newer head waits here,
    # so the action can tell this rollout's report on the new head from its own.
    # actionlint 1.7.12 predates `queue`, so callers ignore its
    # 'unexpected key "queue" for "concurrency" section' message.
    concurrency:
      group: ${{ github.workflow_ref }}-deploy-pr-env
      cancel-in-progress: false
      queue: max
    permissions:
      contents: read
      id-token: write   # the ECR push role
      statuses: write   # set argocd/pr-env to pending, then read it while waiting
    steps:
      - uses: aws-actions/configure-aws-credentials@61815dcd50bd041e203e49132bacad1fd04d2708 # v5.1.1
        with:
          role-to-assume: ${{ vars.ECR_PUSH_ROLE_ARN }}
          aws-region: us-east-1
      - name: Mint a token for argocd-state
        id: release-train
        uses: actions/create-github-app-token@bcd2ba49218906704ab6c1aa796996da409d3eb1 # v3.2.0
        with:
          client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
          private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
          owner: mindsdb
          repositories: argocd-state
          permission-contents: write
      - uses: mindsdb/github-actions/argocd-pr-env-deploy@main
        id: argocd
        with:
          state-token: ${{ steps.release-train.outputs.token }}
          gh-token: ${{ secrets.GH_PULL_REQUEST_READ_TOKEN }}
      # Later jobs test the environment only when this step sets deployed=true.
      - name: Record that the environment is up
        id: rollout
        if: steps.argocd.outputs.obsolete != 'true'
        env:
          GH_TOKEN: ${{ secrets.GH_PULL_REQUEST_READ_TOKEN }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
        run: |
          set -euo pipefail
          pr="$(gh api "repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER")"
          if jq -e --arg sha "$HEAD_SHA" '.state == "open" and .head.sha == $sha and
              any(.labels[]; (.name | ascii_downcase) == "deploy")' <<<"$pr" >/dev/null; then
            echo "deployed=true" >> "$GITHUB_OUTPUT"
          else
            echo "::notice::PR #${PR_NUMBER} closed, moved past ${HEAD_SHA}, or lost its deploy label during the rollout."
          fi
```

`prune-pr-environments.yml` (hourly) deletes the GitHub Environment and the
argocd-state file of every PR env whose PR is closed or has lost the `deploy`
label; a file with a `hostBase` is a customer environment's and is left alone.

### Stale `deploy` labels

`stale-deploy-label.yml` removes `deploy` from every open PR that has been idle
for `stale-days` (3 by default) and carries no `customer:` label, and it
comments on the PR. Argo CD then deletes the environment. GitHub starts no
workflow run for a label event that a workflow's own token causes, so the
workflow removes the label with the release-train App token when the caller
passes `RELEASE_APP_PRIVATE_KEY`. That removal starts the calling repository's
`pull_request` `unlabeled` run, which can mark the environment comment as gone.
That run is the same one a person's removal starts, so the caller's whole
`pull_request` workflow runs, tests included. A caller that reuses an earlier
test result only for the same merge commit tests again when the PR's base has
moved, as it usually has after days without activity, so each removal can cost a
full test run. The App token covers only the calling repository, so
`target-repo` must be the caller itself. A caller that passes no key still
works: the job removes the label with its own token, logs a notice, and no
`unlabeled` run starts. The idle comment always uses the job's own token, so it
starts no `issue_comment` run.

```yaml
jobs:
  prune:
    permissions:
      pull-requests: write
      issues: write
      contents: read
    uses: mindsdb/github-actions/.github/workflows/stale-deploy-label.yml@main
    with:
      target-repo: <owner>/<this repo>
    # Passes RELEASE_APP_PRIVATE_KEY, so the removal starts the unlabeled run.
    secrets: inherit
```

## PR environment comments

`pr-env-comment.yml` posts and keeps updating one comment saying where a PR's environment is and how to sign in. The account, Secret name, namespace, and hosts arrive as **inputs** — this repo is public, and while none of those is a credential, together they are a free recon package. The mechanism is shared; the facts stay in the private caller. A reusable that cannot be described without naming our infrastructure has not earned promotion here.

```yaml
  pr-env-comment:
    needs: [deploy-pr-env]
    # No `permissions:` here — see the permission rule above. The dev caller grants
    # `pull-requests: write`; the push callers must not have to.
    uses: mindsdb/github-actions/.github/workflows/pr-env-comment.yml@main
    with:
      env-name: pr-<repo>-${{ github.event.pull_request.number }}
      login-email: someone@example.com
      password-secret: some-secret
      password-key: SOME_KEY
      links: '[{"label":"Console","url":"https://..."}]'
    secrets: inherit
```

Layout is fixed and deliberate: who to sign in as and the one command that prints the password come first, links next, everything else in a collapsed `<details>`. It never posts the password itself — a PR comment is permanent, org-wide, and un-redactable.

## CalVer releases

`calver-release.yml` cuts the `v<major>.<yy>.<m>.<d>.<seq>` tag and its GitHub
Release for the calling repo, picking the next unused sequence for today so
several releases a day are fine. Call it as the first job of a push-to-main
release pipeline and read `tag` / `version` from its outputs:

```yaml
  auto-release:
    permissions:
      contents: write                   # tag + release creation
    uses: mindsdb/github-actions/.github/workflows/calver-release.yml@<sha> # v1
    with:
      calver-major: "2"                 # per-repo constant
      runs-on: ubuntu-24.04             # optional, defaults to ubuntu-latest

  build:
    needs: auto-release
    uses: ./.github/workflows/prod-build.yml
    with:
      tag: ${{ needs.auto-release.outputs.tag }}
```

Two guards stay in the caller: `concurrency:` (one release at a time, caller owns
the group name) and skipping auto-version commits with
`if: "!contains(github.event.head_commit.message, '[skip ci]')"`.

## CLA assistant

`cla-assistant.yml` runs the contributor-agreement check on the public repos. The
wrapper keeps the `issue_comment` + `pull_request_target` triggers (the action
reads those payloads directly) and declares the permissions, and passes the
agreement URL. That is the whole wrapper:

```yaml
permissions:
  actions: read
  contents: write
  pull-requests: write
  statuses: write

jobs:
  cla:
    uses: mindsdb/github-actions/.github/workflows/cla-assistant.yml@<sha> # v1
    with:
      path-to-document: 'https://github.com/mindsdb/mindshub/blob/main/assets/contributions-agreement/individual-contributor.md'
```

`mindsdb/mindshub` is the repository that holds the agreement. `mindsdb/mindsdb`
and `mindsdb/minds` both still resolve to it through a rename redirect, and
neither belongs in a new caller: a redirect stops being harmless the moment
somebody creates a repository at the old name, and this is the page a
contributor reads before agreeing to it.

**Staff sign like everybody else, and the allowlist is bots.** It defaults here
and a wrapper does not pass it. Fifteen repos used to carry six different
hand-maintained lists naming 25 people between them, and by the time anyone
counted, 11 of those 25 had left the org and were still exempt from signing. A
list of people is an access-control list, so it needs an owner and a review, and
nobody was ever going to give six copies either. Asking an employee for one
comment is cheaper, and it produces a signature rather than an assumption that
an employment agreement was in place and covered the work.

Bots stay, because a bot cannot sign. It cannot post the agreement sentence, so
without an exemption its pull request is red forever, and `lightwood` alone has
36 Dependabot pull requests in its last 100. Four are listed, and the check
reads committers rather than pull request authors. `dependabot[bot]` and
`mindsdb-release-train[bot]` open their own pull requests and commit them.
`snyk-bot` opens none: a human opens the Snyk upgrade pull request and
`snyk-bot` is the committer inside it, so such a PR has two committers and the
human still signs. Claude Code commits as `claude` (GitHub ID 81847). Its
exemption applies only beside a committer outside the allowlist, who must sign.
A Claude-only PR stays blocked until a human adds a commit and signs. It
matches the account ID, not the name, so an unlinked Git author named `claude`
still has to sign.
Both `snyk-bot` and `claude` have ordinary GitHub logins without a `[bot]` suffix. `github-actions[bot]`
needs no entry: the action already filters user id 41898282 in `graphql.ts`.

The workflow adapts the pinned action's allowlist filter to use its own signer
list. The action keeps the first identity for each name across the first 100
commits, then removes the GitHub Actions bot. The linked Claude account is kept
apart from any namesake there. Both the Claude exemption and
signature check use that list. Closing a PR still goes straight to the
action's conversation-locking path.

**Never put a `*` in that list.** The action compiles `bot*` to
`new RegExp("bot.*")` and calls `.test()`, which is unanchored and searches
anywhere in the string, so `bot*` also exempts `robotnik`, `sabotage` and
`elliotbotson`. That is an opt-out anybody can grant themselves by choosing a
username. Every entry is an exact login and matching is case-sensitive
`pattern === committer`, which is why the old lists' `Stpmax` never once matched
`StpMax`. `tests/test_cla_allowlist.py` fails the build on either mistake.

Signatures are committed to the calling repo's own `cla` branch, so each repo
keeps its own ledger. `path-to-signatures` and `branch` default to that shape;
pass them only where a repo already keeps its ledger somewhere else.

**A new caller needs no setup, because the reusable creates the ledger itself.**
Both halves of it, and the action supplies neither. The branch: the action writes
through the contents API, and that API answers 404 for a `branch:` that does not
exist rather than creating one. The file: the action does try, and the code is
dead — `setupClaCheck.ts` guards its create path with `error.status === "404"`,
a string compared strictly against Octokit's numeric `RequestError.status`, so
the branch never runs and a missing ledger fails the job with `Could not
retrieve repository contents. Status: 404` instead. Upstream is archived, so the
first step creates the branch at the default-branch tip and seeds an empty
ledger, byte-identical to what the action would have written. Every run after
the first short-circuits on two API calls.

**There is no runner input, and that is the point.** This check calls the GitHub
API and nothing else, so it never needs a pod in our clusters. Ten public repos
reached `mdb-dev` through a hand-rolled copy of this job, and an outside account
opening a pull request or leaving a comment started every one of those runs with
no approval, because `pull_request_target` and `issue_comment` both execute in
base-repo context.

**The permission that is read rather than write is `actions`.** The upstream
README asks for `actions: write`. The only write it buys is
`pullRerunRunner.ts` re-running a previously failed CLA run, and that API
refuses a `GITHUB_TOKEN`, so the call fails and the action logs and continues.
Dropping the scope altogether does break it: the same file lists the repo's
workflows first, and `main.ts` turns any throw into a failed job.

**The job carries the event filter, not the step.** `issue_comment` fires on a
comment on any issue in the repo, from any account. Filtering inside the step
still starts a runner for every one of them. Filtering on the job means the run
reports it as skipped. Every `pull_request_target` still runs, because the bot
has to look at each opened, synchronized and closed pull request to decide
whether its author has signed. Four repos learned that the hard way, gating on
`github.event_name == 'pull_request'` while triggering on events that are not
`pull_request`, so their check quietly never asked anybody to sign.

### The `pull_request_target` policy

GitHub blocks `pull_request_target` in public repositories by default from 2 Dec 2026, unless an Actions event policy allows it ([Securely using pull_request_target](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)). Every caller triggers on `pull_request_target`, so without a policy the check never starts on a public repo.

`config/cla-actions-policy.json` is that policy. It allows `pull_request_target` and `issue_comment` for `.github/workflows/cla.yml` in every repository, and names no other workflow.

- It targets the wrapper by path, not repositories by name, so a new caller is covered the day it adds `cla.yml`.
- Its events are an allow-list. `issue_comment` is on it because signing and `recheck` arrive as comments, and the policy refuses any event it doesn't list.
- Allowing this one workflow is safe because the reusable checks out no pull request code: it runs a `gh api` step and the pinned action, nothing else.

`tests/test_cla_actions_policy.py` fails the build if the target widens or an event drops.

The `integrations/github` Terraform provider has no resource for Actions policies yet, so an org admin creates the policy with the [REST API](https://docs.github.com/en/rest/actions/policies), from a checkout of this repository:

```sh
gh api -X POST orgs/mindsdb/actions/policies \
  -H "X-GitHub-Api-Version: 2026-03-10" --input config/cla-actions-policy.json
```

To read it back, `gh api orgs/mindsdb/actions/policies -H "X-GitHub-Api-Version: 2026-03-10"`. To change it, `PUT` the file to `orgs/mindsdb/actions/policies/<id>`, and to remove it, `DELETE` that path. The list gives the id.

A run the policy refuses ends as `startup_failure` with zero jobs. The org audit log records it as `workflows.actions_policy_violation` with `"allowed": false`, naming the repository and the event but not the workflow file.

### Prerequisites (provisioned once, org level, scoped to the release-train repos)

- **`mindsdb-release-train` GitHub App** with `Administration`, `Contents`, and
  `Pull requests: write`, installed on each repo, and set as a **bypass actor**
  on the org `staging-freeze` ruleset. Per-job tokens are minted with
  `actions/create-github-app-token`.
- **`vars.RELEASE_APP_CLIENT_ID`** (org variable) and
  **`secrets.RELEASE_APP_PRIVATE_KEY`** (org secret) — the private key reaches
  the reusable workflows via `secrets: inherit` in the caller.
- The **`staging_frozen` org custom property** and the **`staging-freeze` org
  ruleset** that targets repos where it is `true`, both managed outside this
  repository. The workflows only set the property — they
  never touch the ruleset or the underlying branch protection.

### Caller wrappers

Drop these four files into each repo's `.github/workflows/`. Adjust the cron per
repo if desired; branch names default to `staging`/`main`. Each is triggers plus
a `uses:` — **no notify job**, because every reusable posts its own.

> **Pinning:** these call `@main`, matching every other call site in this repo.
> The reusables check their own scripts and composite out at `job.workflow_sha`,
> so a caller that *does* pin to a SHA gets that SHA's behaviour end to end
> rather than a pinned workflow running `main`'s logic. Note that the previously pinned wrappers had gone two commits stale and
> were still running a `release-unfreeze.yml` that skipped the sync-back on a
> manual dispatch, months after that was fixed here.

`staging-freeze.yml`:

```yaml
name: Staging Freeze
on:
  schedule:
    - cron: '47 13 * * 5'          # Friday 13:47 UTC, off the top of the hour
  workflow_dispatch:

permissions:
  contents: read

jobs:
  freeze:
    permissions:
      contents: read
      actions: read                # turns the "recovered" message on
    uses: mindsdb/github-actions/.github/workflows/release-freeze.yml@main
    secrets: inherit
```

`staging-unfreeze.yml`:

```yaml
name: Staging Unfreeze
on:
  pull_request:
    types: [closed]
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read

concurrency:                       # shared with sync-main-to-staging.yml
  group: sync-main-to-staging
  cancel-in-progress: false

jobs:
  unfreeze:
    if: >
      github.event_name == 'workflow_dispatch' ||
      (github.event.pull_request.merged == true &&
       github.event.pull_request.head.ref == 'staging' &&
       github.event.pull_request.head.repo.full_name == github.repository)
    permissions:
      contents: read
      actions: read
    uses: mindsdb/github-actions/.github/workflows/release-unfreeze.yml@main
    secrets: inherit
```

`sync-main-to-staging.yml`:

```yaml
name: Sync main to staging

# run-tree-ok: a release-train hook, not a stage of this repo's push:main
# pipeline. Folding it in would make the sync conditional on that pipeline
# succeeding, which is the exact failure it exists to prevent.

on:
  push:
    branches: [main]
  workflow_dispatch:

concurrency:                       # shared with staging-unfreeze.yml
  group: sync-main-to-staging
  cancel-in-progress: false

permissions:
  contents: read

jobs:
  sync:
    permissions:
      contents: read
      actions: read
    uses: mindsdb/github-actions/.github/workflows/sync-main-to-staging.yml@main
    secrets: inherit
```

`weekly-merge-staging.yml` — note the second `workflow_run` source, which is
this repo's own staging pipeline **by name**, and is what keeps the release PR
current all week:

```yaml
name: Create staging to main release PR
on:
  workflow_run:
    workflows: ["Staging Freeze", "Staging - Build and Deploy on push to staging"]
    types: [completed]
  workflow_dispatch:

permissions:
  contents: read

# The find-then-create in the reusable is not atomic, so two overlapping runs
# (the freeze and a staging merge in the same minute) would race.
concurrency:
  group: release-pr
  cancel-in-progress: false

jobs:
  create-pr:
    # Both sources spelled out. A failed FREEZE means staging was never locked, so
    # the release PR would be premature. A failed staging PIPELINE says nothing
    # about what is queued, so the refresh still runs. The pipeline is checked for
    # `head_branch` because it can be dispatched on another ref; the freeze cannot
    # be, since a `schedule` run is attributed to the default branch.
    if: >
      github.event_name == 'workflow_dispatch' ||
      (github.event.workflow_run.name == 'Staging Freeze' &&
       github.event.workflow_run.conclusion == 'success') ||
      (github.event.workflow_run.name == 'Staging - Build and Deploy on push to staging' &&
       github.event.workflow_run.head_branch == 'staging')
    permissions:
      contents: read
      actions: read
    uses: mindsdb/github-actions/.github/workflows/release-pr.yml@main
    secrets: inherit
```
