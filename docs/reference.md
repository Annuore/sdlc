# sdlc harness: full reference

The top-level [README](../README.md) is the two-minute overview. This page is the operator's manual.

The sdlc team (Dayo, Ope, Anu, Jummy, Tayo, and Charles where active) runs as real `claude` processes
through one loop:

```
requirements -> design -> plan -> build -> verify -> review -> merge
   (Dayo)       (Dayo)    (Dayo)  (owner)  (orchestrator) (reviewers)  (policy)
```

The orchestrator (this package) sequences the loop and enforces the gates. It never does specialist work:
it cuts branches, commits what agents produce, runs the project's CI commands, picks reviewers, routes
findings back to their owners, parks what needs a human, and merges only what passed. Every decision it
makes lands in files, so any phase can be resumed days later.

## Quick start

```bash
# New application: scaffold a repo, then let Dayo run discovery with you
./sdlc-run load ~/dev/payments --new --describe "multi-tenant payments API"

# Existing repository (full layout: .sdlc/ and docs/ inside the repo)
./sdlc-run load ~/dev/portal

# Existing repository whose own conventions forbid scaffolding (state stays in this workspace)
./sdlc-run load ~/dev/client-repo --light

# One change, end to end: triage -> build -> verify -> review -> merge
./sdlc-run task "add password reset by email" --project ~/dev/portal

# A new product or a major change, hands off: intake -> plan -> run
./sdlc-run auto "customer self-service portal" --project ~/dev/portal --auto --yes --budget 40

# An existing app to real users: test it as a customer, complete it, package it, ship it
./sdlc-run package --project ~/dev/portal --target web,ios,android

# Step by step
./sdlc-run intake "customer self-service portal" --seed notes/portal.md
./sdlc-run plan
./sdlc-run run --parallel 2
./sdlc-run status
```

Inside Claude Code, `/sdlc <request>` drives the same commands, surfaces parked questions to you, and feeds
your answers back.

## What happens to one work item

1. **Claim.** An exclusive lock plus a move to In Progress. Items whose dependencies are not Done, or that
   need an unapproved architecture (`BLOCKED_BY_ARCHITECTURE`), are never started.
2. **Workspace.** A git worktree per item on `<type>/<ID>-<slug>`, cut from the base branch, outside your
   checkout. Your working tree is never touched, so the loop can run while you work.
3. **Implement.** The owning senior gets a handoff packet (item, acceptance criteria, answers, the files to
   read, the verification commands) plus its own subagent team, and returns a schema-validated result.
   Contributors from other disciplines follow on the same branch. Work that belongs to another discipline
   comes back as a handoff and becomes a new backlog item that depends on this one.
4. **Commit.** The orchestrator commits with a Conventional Commit subject, the agent's summary, and
   `Refs: <ID>` and `Sdlc-Agent: <owner>` trailers. Agents cannot commit, push, merge, or switch branches.
5. **Verify.** The orchestrator runs the project's commands (format, lint, typecheck, test, build) exactly
   as CI would, plus the em dash check on Dayo's artifacts and a secret backstop. A failure goes back to
   the owner with the output, for up to `max_fix_rounds`. A check that already fails on the base branch
   is reported as pre-existing and does not block (`policy.baseline_failures`).
6. **QA.** User-facing items go to Jummy, who adds acceptance tests and a UX pass. Jummy reports "authored,
   not executed" rather than claiming a run that could not happen.
7. **Review.** Read-only reviewers are chosen from what the diff touched and run in parallel:
   `ope-code-reviewer` (code), `ope-security-engineer` (auth, tokens, crypto, permissions),
   `anu-iac-reviewer` (IaC, manifests, Dockerfiles, pipelines), `tayo` (dependencies, SAST, secrets,
   images, licenses), `dayo-architecture-reviewer` (design docs). Blockers go to the owner each finding
   names, with the author's reply shown to the reviewer on re-review, for up to `max_review_rounds`. Then
   `jummy-merge-readiness-reviewer` walks every acceptance criterion with file:line evidence.
8. **Human gates.** Destroying stateful infrastructure, irreversible migrations, material security
   trade-offs, Tayo's accepted risks, and architecture approval park the item with the question. The loop
   never hangs on a person and never bulldozes a gate; it moves on to other work.
9. **Merge.** Per `git.merge`: `local` (merge into the base branch, only when the checkout holding it has
   no uncommitted changes), `mr` (push, open a merge request with the role-labeled review record, and
   merge it pinned to the reviewed commit once CI passes when `auto_merge` is on), or `none` (branch left
   for a human). The branch is brought up to date with the base first; conflicts go to the owner.

Every step writes a handoff packet (`handoffs/active` then `handoffs/completed`), a log line on the item,
and the run log. Checkpoints (`implemented`, `verified`, `reviewed`) make every stop resumable.

## When the loop needs you

```bash
./sdlc-run status                      # blocked items and their questions
./sdlc-run blockers                    # the blocker register
./sdlc-run approve GR-004              # approve a parked gate; the item resumes at the merge
./sdlc-run approve architecture        # approve the latest intake
./sdlc-run answer GR-003 "use SQLite"  # answer or redirect; the item rebuilds with your answer
./sdlc-run retry GR-005                # requeue after fixing an environment problem
./sdlc-run cancel GR-006 --reason "out of scope"
./sdlc-run run                         # continue
```

Prompting modes: with a terminal the harness asks directly. `--no-input` never asks and parks instead.
`--auto` never asks and accepts the default Dayo proposed for a question, recording it as an assumption.
`--yes` pre-approves gates whose policy is `ask` (architecture by default); it never overrides `park`.

## Running continuously

`sdlc run` is idempotent over the backlog, so it composes with anything that runs a command on a schedule:
`/loop 30m ./sdlc-run run --no-input` inside Claude Code, cron, or a CI schedule. It stops on its own when
no item is ready, when the budget is spent, when `--max-items` is reached, or when
`policy.max_consecutive_failures` items in a row were parked (something systemic needs a human).
`--parallel N` builds N ready items at once, each in its own worktree; merges are serialized.

## Commands

| Command | Does |
| --- | --- |
| `load [PATH] [--new] [--light]` | initialize or reload a project (interactive with no PATH) |
| `status`, `team`, `backlog`, `show ID` | inspect |
| `intake "<need>" [--seed FILE]` | requirements and architecture as a reviewed, approved Dayo item |
| `plan [focus]` | decompose the design into items; an independent reviewer checks the criteria are testable |
| `task "<request>"` | triage an ad-hoc request into items (intake first if it needs an architecture decision), then build them |
| `build ID`, `merge ID`, `sync` | one item; retry a deferred merge; reconcile merge requests with the forge |
| `run`, `auto "<need>"` | burn down the backlog; intake then plan then run |
| `package [--target T] [--depth D]` | take an existing app to launch: survey, live user testing, launch plan, build, retest, release, deploy (see below) |
| `package status`, `package rollback [T]`, `package --release`, `package --restart` | the campaign's state; undo a target's release; ship an update; start over |
| `approve`, `answer`, `retry`, `cancel` | human actions on parked items (`approve package` and `answer package` for the campaign) |
| `ask AGENT "<question>"` | consult one agent read-only |
| `validate` | run the verification commands in the project checkout |
| `memory`, `decisions`, `risks`, `blockers`, `handoffs` | the shared memory registers |
| `pipeline "<task>"` | the previous per-feature pipeline, kept for compatibility |

Common flags: `--project PATH` (default: the current directory), `--budget USD`, `--item-budget USD`,
`--parallel N`, `--max-items N`, `--keep-worktrees`, `--yes`, `--auto`, `--no-input`.

A bare `./sdlc-run "<request>" --repo backend` still works: it runs `task`, or the legacy `pipeline`
when a legacy-only flag (`--dry-run`, `--spawn-subagents`, `--route-via-agent`, `--only`) is present.

## Configuration: `.sdlc/project.yaml`

`load` detects what it can; edit the rest. Defaults live in `config.py`.

```yaml
commands:                  # the mechanical gate, in order; mirror your CI job exactly
  format: pnpm run format:check
  lint: pnpm run lint
  test: pnpm run test
  build: pnpm run build
  api-test: {run: go test ./..., cwd: backend}
commands_source: manual    # `auto` lets the harness re-detect as the stack grows

git:
  base_branch: main
  merge: mr                # local | mr | none
  auto_merge: false        # mr: true lets the loop merge once every gate passes
  branch_pattern: "{type}/{id}-{slug}"
  commit_trailers: []      # e.g. ["Co-Authored-By: Claude <noreply@anthropic.com>"]
  worktree_root: ""        # default: <sdlc home>/.sdlc/worktrees/<project>

policy:
  max_fix_rounds: 3
  max_review_rounds: 2
  max_attempts: 3
  max_consecutive_failures: 3
  run_budget_usd: 0        # 0 = no cap
  item_budget_usd: 0
  qa_validation: user_facing        # always | user_facing | never
  baseline_failures: allow          # allow | block
  require_gate_commands: false
  deny_commands: []                 # extra shell prefixes no agent may run
  extra_reviewers: [{agent: charles, when: user_facing}]
  human_gates:                      # ask | auto | park
    architecture: ask
    destructive_infra: park
    irreversible_migration: park
    high_risk_security: park
    accepted_security_risk: ask
    launch_plan: ask                # sdlc package: what to build and where to ship
    production_release: park        # sdlc package: always a person (`sdlc approve package --sha`)
  package:
    depth: standard                 # quick | standard | deep: how many test lenses run
    max_rounds: 3                   # test -> fix -> retest rounds before asking the human
    bringup_rounds: 2               # attempts to start the app from a clean checkout
    ready_timeout: 240              # seconds to wait for it to answer
    env_file: ""                    # a non-production env file for the test instance
    pass_env: []                    # credential-like variables the test instance may still see
    isolate_home: true              # agent-authored commands get a scratch HOME (no CLI logins)
    auto_rollback: false            # run the declared rollback when live validation fails

agents:
  display_names: {anu: Sam}       # per-project persona renames
```

## Token economy

Each agent is a fresh Claude Code process, and its fixed context is paid again on every turn, so the loop
keeps that context small and shared:

- **Lean spawns** (`SDLC_LEAN_SPAWN=1`, the default): each agent loads only its role's tools, with no
  skills, no MCP connectors, and no auto-memory. Machine-specific prompt sections are moved out of the
  system prompt, so every spawn shares one cached prefix. Measured: startup context fell from about 43k
  newly written tokens per spawn to about 3k new tokens plus cheap cached reads.
- **Lean review profile** (`policy.review_profile: lean`, the default):
  - One general reviewer, the merge-readiness gate, which also covers correctness.
  - Specialists only when the diff calls for them: security, infrastructure, or Tayo for dependency, image,
    or infrastructure changes.
  - Jummy's QA pass only when interface files change.
  - `standard` restores a separate code review, QA on every user-facing item, and Tayo on every code change.
- **Models and effort per role:**
  - Reviewers run on Sonnet. Dayo's design work keeps its own model.
  - Reasoning effort defaults to `medium` for building and review, `high` for design, and `low` for triage.
  - Override per project with `policy.models` and `policy.effort`, or globally with `SDLC_MODEL_<ROLE>` and
    `SDLC_EFFORT_<ROLE>`.
- **Fewer turns:** diffs up to 30k characters go straight into the review prompt
  (`SDLC_INLINE_DIFF_CHARS`), reviewers stop at 40 turns, and implementers do small items themselves
  rather than delegating.
- **Caps:** `--budget` and `--item-budget` stop spending outright.

To see where tokens go, open a run's `.jsonl` logs: each spawn's `result` event records turns, cache
writes, cache reads, and output tokens per model.

- **Reading:** a hook refuses whole-file reads of text files over 100KB (`SDLC_READ_GUARD_KB`), and slices
  of them over 2,000 lines. A file an agent reads stays in its context for every later turn.
- **Memory registers:** agents read `shared-context.md` and only search the append-only registers. The
  registers drop exact repeats and move older entries to `memory/archive/` past about 24KB.

## Long unattended runs

- **Usage limits:** when a spawn hits the subscription's session or usage limit, the item pauses (its
  uncommitted work is saved as a `wip:` commit on its branch), and the run waits for the reset time in the
  message, then checks availability with a one-turn Haiku call and carries on. `--no-wait` (or
  `policy.on_usage_limit: stop`) ends the run instead; `sdlc run` resumes the paused items later.
  `policy.max_limit_wait_hours` caps the wait (default 12).
- **Dropped connections:** a transient API error is retried once by resuming the agent's session, instead of
  parking the item.
- **Sleep:** on macOS, long commands hold off idle sleep with `caffeinate` for as long as they run.
- **Leftover servers:** after every spawn, dev or preview servers left listening inside the item's worktree
  are stopped, so they cannot hold ports for the next item's end-to-end tests.
- **Epic acceptance:** when the last item of an epic merges, the loop queues one Jummy acceptance run that
  must drive the real, running app through every journey the epic delivered (mocked unit tests do not
  count). Defects come back as handoffs. Turn off with `policy.epic_acceptance: false`.
- **Duplicates:** a handoff or plan item whose title matches an open item is folded into that item instead of
  becoming a new one.

## Security scanning

- **Every item:** when `gitleaks` is installed, the mechanical gate scans the commits the item's branch adds;
  a committed credential fails the gate (and must be rotated, not just removed).
- **Tayo** runs when dependencies, images, infrastructure, or security-sensitive code change (and on every
  code change in the `standard` profile), with fixed commands: `semgrep --baseline-commit` (new findings
  only, metrics off), `osv-scanner` for dependencies, and `trivy fs` for images, IaC, and manifests. It
  judges findings rather than passing raw scanner output through.
- Install: `brew install gitleaks semgrep osv-scanner trivy`. A missing scanner is reported, never faked.

## Design up front

For projects with a user interface (`ui: true` in project.yaml, detected from the stack at load or set by
Dayo at intake; force with `policy.design: on | off`):

- Intake settles the visual direction with you and writes a compact design brief (default
  `docs/design/design-brief.md`, or `paths.design_brief`) from `templates/docs/design-brief.md`.
- Planning makes Charles own the design-system foundation (tokens, components with every interaction
  state, navigation shell); other user-facing items depend on it.
- Charles reviews every change to interface files against the brief, and every prompt points UI work at it.

## Packaging and launch (`sdlc package`)

For an existing application that should reach real users. Each stage is owned by agents; the orchestrator
only starts the app, runs commands, writes the reports, and deploys once a human approves.

| Stage | Who | What happens |
| --- | --- | --- |
| survey | Dayo | Maps the app: kind, frameworks, the recipe that starts it from a clean checkout, the critical journeys a customer attempts, and how it ships today. `survey.md` |
| test | Jummy's testers | The orchestrator starts the app in a detached worktree (`_package`) and checks it answers. Testers then use it in parallel as independent first-time users, one lens each. `qa/round-N/report.md` |
| plan | Dayo, then dayo-requirements-reviewer | Items that close every blocker and major (minors fold into them), the missing capabilities a launch needs, the packaging work, and one committed journey regression suite. Plus `launch-plan.md`: targets, channels, monthly cost, what you provide, release strategy, rollback |
| launch gate | you | `sdlc approve package`, or `sdlc answer package "..."` to replan. No item exists until you approve |
| build | the delivery loop | The items go through worktree, CI gate, review, and merge as usual |
| test again | Jummy's testers | Every earlier finding is verified, and the journeys and UX run again (plus any lens not yet clean). Open blockers and majors go back to plan, for up to `max_rounds` rounds |
| release | Anu, Tayo, jummy-release-gatekeeper | Anu declares each target's build, preflight, deploy, verify, and rollback; Tayo scans the whole repository; the orchestrator runs build and preflight; the gatekeeper decides. `release/release-candidate.md` |
| release gate | you | `sdlc approve package --sha <commit>` ships that exact commit and its commands; if anything changes, a new candidate is prepared and asked again |
| deploy, verify | orchestrator, Jummy | Each deploy runs in your environment. Live validation then checks the URL or runs the verify command. On failure: `sdlc package rollback <target>` |

Testers (lenses), chosen by `--depth` and by what the app is:

| Lens | Agent | When |
| --- | --- | --- |
| journeys | jummy-e2e-engineer | always: every critical journey, end to end, with its failure paths |
| first-use | jummy-exploratory-tester | always: a newcomer with only the link; dead ends and broken states |
| ux | jummy-ux-reviewer | apps with a UI: navigation, copy, feedback states, cognitive load |
| ui | jummy-ui-reviewer | UI, standard and deep: three widths, visual consistency |
| accessibility | jummy-accessibility-engineer | UI, standard and deep: WCAG 2.2 AA with axe-core and keyboard |
| api | jummy-api-tester | apps with an API, standard and deep |
| security | jummy-security-tester | apps with sign-in, standard and deep: behavioral, local instance only |
| performance | jummy-performance-tester | deep: Lighthouse on the mobile profile, throttled network |
| store | jummy-store-readiness-reviewer | iOS, Android, or desktop targets: App Review and Google Play policy |

What you run (inside Claude Code, `/sdlc:package` drives all of it):

```bash
sdlc package --target web,android --budget 30 --no-input    # runs until it needs you
sdlc package status                                         # stage, round, reports, what it waits on
sdlc approve package                                        # approve the launch plan
sdlc approve package --sha 1a2b3c4d5e                       # approve shipping that exact release candidate
sdlc answer package "skip the admin console for launch"     # redirect at any wait
sdlc package --no-input                                     # continue
sdlc package rollback web                                   # undo a release that failed live validation
sdlc package --release --no-input                           # later: retest and ship an update
```

Safety:

- **Agents never ship.** Hosting deploys, store uploads (EAS, fastlane, altool), package publishes, production
  migrations, and the `sdlc` command itself are on every agent's deny list.
- **Only a person releases.** `production_release` and `accepted_security_risk` ignore policy values and `--yes`.
  `sdlc approve package --sha <commit>` approves one candidate, and the approval is bound to a fingerprint of
  that commit plus every deploy, rollback, and verify command shown in the question. If the record changes,
  the base moves, or the campaign goes back to planning, the approval is void.
- **Commands authored by agents run without credentials.** This covers the survey's run recipe and the
  manifest's build and preflight. They run with:
  - an allowlisted environment and a scratch HOME (`package.isolate_home`), so CLI logins are absent
  - AWS, Kubernetes, gcloud, Azure, Docker, and git credential stores pointed at empty files
  - no SSH agent

  They are also screened by the deny list, which sees through `sh -c`, `$(...)`, `&`, absolute paths,
  `npx`/`xargs`/`env -S`/`timeout` wrappers, and options placed before a subcommand. A deploy or release
  script is refused unless it carries a dry-run flag.
- **Package agents run without credential variables too.** This covers testers, validators, and the
  builders, reviewers, and gate commands the loop runs for a campaign. Tokens you export for the deploy
  reach only the deploy. Only the Claude CLI's own authentication is kept.
- **The safety settings are pinned.** Changing `package.isolate_home`, `pass_env`, `env_file`,
  `auto_rollback`, `deny_commands`, or the `launch_plan` gate in project.yaml parks the campaign until you
  accept the change with `sdlc approve package`.
- **The test instance stays local.** Its URL must be on this machine. A committed `.env` symlink, or an
  `env_template` outside the checkout, is refused. Endpoints in the test configuration that are not on this
  machine are reported, and testers are told to treat them as production. Use `package.env_file` for test
  configuration and `package.pass_env` for exceptions such as a private registry token.
- **Approved commands run in your environment.** Deploy, verify, and rollback run from a fresh checkout of the
  approved commit. Their required variable names are checked first. Logs are redacted and private, and agents
  cannot read them.
- **Rollback is deliberate.** `sdlc package rollback <target>` runs the rollback approved with that release,
  from that release's commit. `auto_rollback` acts only on a confirmed outage: a verify command that fails
  twice, or an executed blocker that the orchestrator's own probe confirms.
- **One change at a time.** A lock covers every run, approval, answer, and rollback. It holds as long as its
  process lives, through usage-limit waits too.
- **Started apps are stopped.** Each round stops the app's whole process group, including after an
  interruption, runs the teardown, and removes the checkout. A project without git is tested in a copy that
  leaves out its secret files, never in place.

Residual risks to know about:

- A neutrally named script, or `python -c` and `node -e`, gets past any deny list. The isolated environment
  is what contains it, and project scripts are reviewed by the loop when they are written.
- Every agent runs as your OS user with your real home directory. An agent with shell access could
  therefore use a CLI you are logged in to, or rewrite files the orchestrator trusts, including the stored
  approval. That gives it nothing it could not already do through those CLIs. Approval checks cannot close
  this gap; isolation at the OS level can. For a repository you do not fully trust, choose one:
  - Run `sdlc package` from an account that has no production CLI logins (the deploy then needs its
    credentials exported as variables, which reach only the deploy).
  - Enable Claude Code's Bash sandbox for that account: `sandbox.enabled`, `allowUnsandboxedCommands: false`,
    and `filesystem.denyRead` for credential directories. It needs a recent CLI, and browsers and simulators
    need extra settings (`allowMachLookup`, local binding). sdlc does not switch it on for you, because it
    cannot verify that setup on your machine.
  - Do not run other sdlc work on the same machine while a campaign holds production credentials.
- Live validation against production is limited by its prompt rules and by the test account you provide.

Cost: the survey, each lens, and each plan is one agent process; testers run three at a time. A first round
of a standard web app is eight spawns before any building (the survey, five testers, the plan, and its review),
and building costs what the delivery loop always costs. `sdlc status` shows the models; set
`policy.models.qa` to change the testers' model. Cap any run with `--budget`.

## Guardrails

- **Permission profiles.** Implementers run in `acceptEdits` inside their worktree. Reviewers, scanners,
  and Dayo's planning run in `dontAsk` with a read-only shell allowlist (`config.READONLY_BASH`), so they
  cannot change files; if one ever leaves changes behind, the orchestrator discards them and warns.
- **Deny list for every agent** (`config.DENY_BASH`): push, merge, rebase, checkout, stash, tag, worktree,
  forge merge and create, every command that mutates a live environment (`kubectl apply`,
  `terraform apply`, `helm upgrade`, image push), and every deploy, store upload, or package publish
  (`vercel`, `fly deploy`, `eas submit`, `fastlane`, `npm publish`, and others). Deployment is a separate,
  human-approved release (`sdlc package`).
- **Secrets.** Agents cannot read or write `.env` files, keys, certificates, Terraform state, or personal
  settings (`config.SECRET_PATHS`); a regex backstop blocks credentials in any diff before merge.
- **Plugin isolation.** Plugins enabled in your user or project settings are switched off for spawned
  agents (`--settings`), so a run depends only on this roster. Allow specific ones with
  `SDLC_ALLOWED_PLUGINS=name@marketplace`.
- **Structured results.** Every agent's final answer is validated against a JSON Schema (`schemas.py`)
  by the CLI. The orchestrator branches on fields, never on prose; an agent that returns nothing valid
  parks its item.
- **Budgets and caps.** `--budget` and `--item-budget` cap spend (a spent budget pauses the item for the
  next run instead of failing it); turn caps per role; an agent that hits its turn cap is asked once to
  wrap up and report honestly.
- **Honest completion.** Tests pass only when the orchestrator ran them; verdicts cite file:line; "not
  executed" is reported as such.

## State layout

```
<state>/                       .sdlc/ in the repo (full) or <home>/.sdlc/projects/<name>/ (light)
  project.yaml  state.yaml
  backlog/<ID>.md              work items: front matter, description, criteria, answers, log
  memory/                      shared-context, current-state, decisions, assumptions, risks, blockers, glossary
  handoffs/{pending,active,completed}/
  work/<ID>/                   plan.md, diff.patch, gate.md, reviews.md (ephemeral, never committed)
  runs/<ts>-<cmd>/             run.log, run.json, summary.md, one .log and .jsonl per agent spawn
  locks/                       item claims, and package.lock while a campaign runs
  package/                     sdlc package: state.yaml, survey.md, launch-plan.md, qa/round-N/ (report.md,
                               findings.json, one evidence folder per lens), release/ (manifest, candidate,
                               build and deploy logs), launch-report.md
  package-archive/             earlier campaigns (`sdlc package --restart`)
<docs>/                        requirements/, architecture/, adr/, api/ (Dayo's, versioned with the code)
```

`.sdlc/.gitignore` keeps runtime state out of git; commit `project.yaml`, `memory/`, and `backlog/` if you
want them shared. Templates Dayo writes from live in `templates/`.

## Requirements

- Claude Code CLI on PATH as `claude` (or `SDLC_CLAUDE_BIN`), with `-p`, `--json-schema`, `--agents`,
  `--max-budget-usd`, `--permission-mode dontAsk`, and `--settings`.
- Python 3.10+, no third-party packages. `git`. `glab` (GitLab) or `gh` (GitHub) only for `merge: mr`.
- Scanners Tayo uses (trivy, gitleaks, semgrep, osv-scanner, and the ecosystem auditors) are optional;
  Tayo reports which ones were missing instead of pretending to scan.

## Tests

```bash
python3 -m unittest discover -s sdlc/tests -t .   # from the repo root
```

The end-to-end tests drive the real harness against throwaway git repositories with `tests/fake_claude.py`,
which speaks the CLI's stream-json protocol and plays every persona, so no model is called.

## Files

`__main__.py` CLI · `project.py` project resolution, detection, scaffold · `backlog.py` work items, queue,
locks · `pipeline.py` the per-item loop · `phases.py` intake, plan, triage, run, human actions ·
`prompts.py` step contracts · `schemas.py` result schemas · `gates.py` mechanical gate and reviewer
selection · `runner.py` agent spawning and guardrails · `gitops.py` git · `forge.py` merge requests ·
`memory.py` registers · `handoffs.py` handoff lifecycle and run logs · `registry.py` roster ·
`yamlish.py` YAML subset · `package.py` the packaging and launch campaign · `orchestrator.py`, `router.py`
legacy pipeline · `config.py` defaults.
