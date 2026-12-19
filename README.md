# sdlc: a multi-agent software delivery harness with guardrails

A team of AI agents designs, builds, tests and reviews code. The harness decides what gets committed,
verified and merged. The agents don't.

The harness is about 8,700 lines of standard-library Python. It runs each agent as its own Claude Code
process, and each work item gets its own git worktree, lock and audit trail. In three weeks of use on a
personal web app it merged 136 work items, and its reviewers blocked 58 changes before they could merge.

## The team and the lifecycle

Six senior agents own one discipline each. Each senior leads a team of narrower specialists it can
delegate to: 6 seniors and 56 specialists, plus a router, defined in [`.claude/agents/`](.claude/agents/).

| Senior | Discipline | Owns in the loop | Specialists |
| --- | --- | --- | --- |
| **Dayo** | Solutions architect | requirements, architecture, ADRs, the backlog plan | 11: requirements, API, data, domain, integration, security, resilience, performance, discovery, two reviewers |
| **Ope** | Full-stack engineer | application code and developer tests | 11: backend, frontend, API, database, unit tests, refactoring, docs, explorer, performance, code and security reviewers |
| **Anu** | DevOps and platform | IaC, containers, CI/CD, Kubernetes, release manifests | 14: Terraform, Kubernetes, GitOps, CI/CD, cloud, network, containers, platform security, observability, reliability, FinOps, release, app store, IaC reviewer |
| **Charles** | UI/UX designer | the design system and design review of interface changes | none |
| **Jummy** | QA and product quality | acceptance tests, the QA pass, merge readiness, the release decision | 13: test strategy, E2E, API, exploratory, accessibility, UX, UI, performance, security, regression, store readiness, merge-readiness and release gatekeepers |
| **Tayo** | Security scanning gate | dependency, SAST, secret, image, licence and supply-chain scans. Reports only and never fixes | 7 scanners |

```mermaid
flowchart TB
    YOU(["You: a request, answers, approvals"])

    subgraph P1["1. Requirements, design and plan"]
        DAYO["Dayo and specialists<br/>requirements, architecture, ADRs,<br/>backlog items with acceptance criteria"]
        DREV["dayo-requirements-reviewer<br/>dayo-architecture-reviewer<br/>check the criteria are testable"]
    end

    subgraph P2["2. Build: one git worktree and lock per item"]
        OWNER["Owning senior with its specialists<br/>Ope: application code<br/>Anu: infrastructure and pipelines<br/>Charles: design system"]
        COMMIT["Harness commits<br/>agents cannot commit, push or merge"]
    end

    subgraph P3["3. Verify: the harness runs CI's own commands"]
        CI{"format, lint, typecheck,<br/>test, build, gitleaks"}
    end

    subgraph P4["4. QA, user-facing items only"]
        JUMMY["Jummy<br/>acceptance tests and a UX pass"]
    end

    subgraph P5["5. Review: reviewers picked from the diff, run in parallel"]
        REV["Code: ope-code-reviewer<br/>Auth, tokens, crypto: ope-security-engineer<br/>IaC, manifests, pipelines: anu-iac-reviewer<br/>UI files: charles<br/>Design docs: dayo-architecture-reviewer"]
        TAYO["Tayo<br/>dependencies, SAST, secrets,<br/>images, licences"]
        READY{"jummy-merge-readiness-reviewer<br/>every acceptance criterion,<br/>with file:line evidence"}
    end

    subgraph P6["6. Merge"]
        GATE{"Human gate?<br/>destroys state, irreversible migration,<br/>security trade-off, accepted risk"}
        MERGE["Merge pinned to the reviewed commit"]
    end

    YOU -- "need" --> DAYO
    DAYO --> DREV
    DREV -- "architecture approval" --> YOU
    YOU -- "approve" --> OWNER
    OWNER -- "schema-checked result" --> COMMIT --> CI
    CI -- "fail: output to the owner, up to 3 rounds" --> OWNER
    CI -- "pass" --> JUMMY --> REV
    JUMMY --> TAYO
    REV --> READY
    TAYO --> READY
    READY -- "BLOCK: findings to the owner, up to 2 rounds" --> OWNER
    READY -- "PASS" --> GATE
    GATE -- "yes: park the item, move on to other work" --> YOU
    YOU -- "approve or answer" --> MERGE
    GATE -- "no" --> MERGE
```

Every arrow in the diagram is the harness. It claims the item, cuts the worktree, builds the handoff
packet each agent reads, commits the result, runs the checks, picks the reviewers, routes findings back
to whoever owns them, parks what needs a person, and merges. No agent ever hands work straight to
another agent.

**The rules the diagram enforces:**
- Agents can't commit, push, merge, switch branches or deploy. Only the harness touches git, and a
  person approves every production release.
- Every item gets its own git worktree, so the loop never touches your working copy and can build
  several items at once (`--parallel N`).
- Verification runs the same commands CI runs. A check that already fails on the base branch is reported
  as pre-existing and doesn't block the item.
- Reviewers are chosen from what the diff touched. A docs change doesn't pay for an infrastructure
  review, and an auth change always gets a security review.
- Risky changes wait for a person, and the loop moves on to other work instead of waiting or forcing the
  change through.
- Every step writes a handoff file and a checkpoint, so a stopped run resumes where it stopped, even days
  later.

## Status

**Works today:** the full loop (intake, plan, build, verify, QA, review, merge), parallel items,
resume after a crash or a usage limit, merge through GitHub or GitLab or locally, and `sdlc package`,
which tests an existing app as real users would, fixes what they find and ships it behind a release gate.

**Measured on a personal ear-training web app, 30 Sep to 20 Oct 2026** (from the harness's own run
records):

| Measure | Result |
| --- | --- |
| Work items merged | 136 |
| Agent runs (each one a separate Claude Code process) | 791 |
| Reviewer BLOCK verdicts | 58, which led to 46 fix-and-re-review rounds |
| Merge conflicts resolved by the owning agent | 13 |
| Model cost | $1,211 API-equivalent, about $8.90 per merged item (see below) |
| New context loaded when an agent starts | about 43k tokens before the lean-start change, about 3k after |

The cost is what the Claude CLI reports for each run. The runs used a Claude subscription, so it's the
API-list-price equivalent, not an amount billed.

**Tests:** 79 tests, which pass in about 4 minutes. The end-to-end tests drive the real harness against
throwaway git repositories, with a fake `claude` binary ([`sdlc/tests/fake_claude.py`](sdlc/tests/fake_claude.py))
that speaks the CLI's stream-json protocol and plays every agent. No model is called and nothing costs
money.

**Next:** GitHub Actions (ruff, tests, gitleaks), more unit tests on `gates.py` and `gitops.py`, a
recorded demo, and splitting `package.py` (2,100 lines).

## Run it

**Without a model ($0).** This runs the whole loop end to end against throwaway repos with the fake
agent:

```bash
git clone https://github.com/annuore/sdlc.git && cd sdlc
python3 -m unittest discover -s sdlc/tests -t .     # 79 tests, about 4 minutes, ends in "OK"
```

**With real agents.** You need Python 3.10 or later, git, pytest, and the
[Claude Code CLI](https://docs.claude.com/en/docs/claude-code) on your PATH and signed in. This builds one
change on a toy repo, capped at $5:

```bash
export PATH="$PWD:$PATH"        # from the clone: puts the sdlc-run launcher on your PATH
mkdir -p /tmp/toy/tests && cd /tmp/toy && git init -q -b main && echo pytest > requirements.txt && touch tests/__init__.py && git add -A && git commit -qm init
sdlc-run load .                 # expect "verification commands: test" and "merge=local"
sdlc-run task "add fib(n) in fib.py with pytest tests; n < 0 raises ValueError" --no-input --budget 5
sdlc-run status && git log --oneline -3
```

What to expect: the owning agent (Ope, for application code) builds the change in its own worktree, the harness runs `python -m pytest -q`, the
reviewers run, and the item merges into `main` with `Refs:` and `Sdlc-Agent:` trailers on the commit.
Logs for every agent run are in `.sdlc/runs/`.

If an item stops for you, `sdlc-run status` shows the question. Answer it with `sdlc-run approve <ID>` or
`sdlc-run answer <ID> "<text>"`, then run `sdlc-run run`.

Optional scanners for Tayo: `brew install gitleaks semgrep osv-scanner trivy`. A missing scanner is
reported as missing, never faked.

Inside Claude Code, the `/sdlc` command in [`.claude/commands/sdlc.md`](.claude/commands/sdlc.md) drives the
same commands. Every command and setting is in the [full reference](docs/reference.md).

## Design decisions

1. **The harness owns git, not the agents.** Agents can't run `git push`, `merge`, `checkout`, `rebase`
   or `stash`. That list is enforced through the CLI's permission settings (`config.DENY_BASH`), not
   requested in a prompt. The harness writes each commit with a Conventional Commit subject and
   `Refs:` and `Sdlc-Agent:` trailers, so every line traces to an item and an agent.
   *Rejected:* letting the agents run git with instructions to behave. An instruction isn't a control,
   and one confused agent could rewrite history or merge its own work unreviewed.

2. **Merges are pinned to the reviewed commit.** The merge passes the reviewed SHA
   (`glab mr merge --sha`, `gh pr merge --match-head-commit`), so if anything was pushed after review,
   the merge fails instead of shipping it. Production approvals work the same way:
   `sdlc approve package --sha <commit>` is tied to a fingerprint of that commit plus every deploy,
   verify and rollback command. If any of them changes, the approval is void.
   *Rejected:* merging the branch head once checks pass. That leaves a window where unreviewed code can
   merge.

3. **Human gates park the item. They don't block the loop.** Destroying stateful infrastructure,
   irreversible migrations, high-risk security changes and accepted security risks stop the item with the
   question written down, and the loop carries on with other ready work. `--yes` can pre-approve the
   architecture gate, but never a production release or an accepted security risk.
   *Rejected:* blocking until a person answers, which wastes an unattended run. Also rejected: an
   approve-everything flag, which defeats the gate.

4. **Reviewers are chosen from the diff.** `gates.classify` labels the changed files (code, infra,
   dependencies, security-sensitive, frontend, architecture docs), and `gates.select_reviewers` picks only
   the reviewers those labels call for. A single merge-readiness reviewer always runs last. In the
   measured run that reviewer ran 172 times, the security reviewer 72 times and the IaC reviewer only 3.
   *Rejected:* every reviewer on every change. That adds cost to every item, and a reviewer with nothing
   relevant to check adds noise to the findings.

5. **Agent output is schema-checked. The harness never parses prose.** Every agent's final answer must
   match a JSON Schema ([`sdlc/schemas.py`](sdlc/schemas.py)), which the CLI enforces. The harness
   branches on fields such as `status` and `verdict`, and an agent that returns nothing valid parks its
   item. Test results count only when the harness ran the tests itself.
   *Rejected:* reading verdicts out of free text. One reworded "looks good, but..." would turn a block
   into a pass.

## Failure modes

| What goes wrong | What the harness does |
| --- | --- |
| A check fails | The output goes back to the owning agent, for up to 3 fix rounds (`max_fix_rounds`). After that the item is parked. |
| A check already fails on the base branch | Reported as pre-existing and doesn't block (`policy.baseline_failures: allow`). |
| A reviewer blocks | Findings go to the owner each finding names, with the author's reply shown on re-review, for up to 2 rounds. |
| A merge conflict | The branch is updated from the base, and the owning agent resolves the conflict. That happened 13 times in the measured run. |
| An agent returns invalid output or hits its turn limit | It's asked once to wrap up and report honestly. If it still fails, the item is parked with the reason. |
| A read-only reviewer edits files | The changes are discarded with a warning (`pipeline.py`). |
| The subscription usage limit is reached | Uncommitted work is saved as a `wip:` commit, the run waits for the reset time (12 hours at most), checks with a one-turn call and carries on. |
| A transient API error | Retried once by resuming the agent's session. |
| The budget runs out | The item is paused for the next run, not failed. |
| Something systemic is wrong | The run stops after 3 items in a row are parked (`max_consecutive_failures`), instead of burning budget. |
| The process is killed | Checkpoints (`implemented`, `verified`, `reviewed`) and handoff files let `sdlc-run run` resume. |
| An agent claims tests passed | It doesn't count. Only tests the harness ran count, and QA reports "authored, not executed" when it couldn't run them. |

## Security model

**Trust boundary:** the agents are untrusted, and the harness and the person are trusted.

- **Permissions per role.** Implementers can edit files, but only inside their worktree. Reviewers,
  scanners and planners get a read-only shell allowlist (`config.READONLY_BASH`) and can't change files.
- **A deny list for every agent** (`config.DENY_BASH`) covers git history and branch commands, merge and
  pull-request commands, anything that changes a live environment (`kubectl apply`, `terraform apply`,
  `helm upgrade`, `argocd app sync`, `docker push`), every hosting deploy, store upload and package
  publish, and the `sdlc` command itself, so an agent can't approve its own gate.
- **Secrets.** Agents can't read or write `.env` files, keys, certificates, Terraform state or personal
  settings (`config.SECRET_PATHS`). A regex backstop plus `gitleaks` on the branch's commits fails the
  gate if a credential reaches a diff.
- **A minimal agent environment.** Spawned agents run without plugins, MCP connectors, skills or
  auto-memory, so a run depends only on this roster.
- **Commands written by agents run without credentials.** Build and preflight recipes run with an
  allowlisted environment, a scratch home directory, empty AWS, Kubernetes, gcloud, Azure, Docker and git
  credential files, and no SSH agent. Deploy credentials reach only the approved deploy.
- **Only a person releases**, and the approval is tied to an exact commit and command set (decision 2).

**Known gaps.** A deny list matches command prefixes. A neutrally named script, or `python -c`, gets past
it, and agents run as your OS user. The isolated environment limits what such a command can reach, but
the real fix is isolation at the OS level, described below.

## What I'd change for production

- **Isolate each agent at the OS level.** Run each agent in a container or microVM with no credentials, a
  read-only mount of everything outside its worktree, and an allowlist for outbound network traffic. Then
  the deny list becomes a second layer, not the main one.
- **Move state out of files.** The backlog, locks and handoffs are files on one machine. A team version
  needs a database and a work queue so several runners can share one backlog safely.
- **Observability instead of JSONL.** I'd add OpenTelemetry traces per item and per agent run, and
  dashboards for cost per item, block rate per reviewer and time spent in each gate.
- **Measure the reviewers.** I know the reviewers blocked 58 changes, but not what they missed. A
  benchmark of seeded bugs would give a catch rate for each reviewer and model.
- **Provenance.** I'd sign the harness's commits and produce SLSA provenance, so a merged change can be
  shown to have passed through every gate.
- **Code health.** CI on every push, more unit tests on the safety-critical modules (`gates`, `gitops`,
  `forge`), and `package.py` split into smaller modules.

## Repository layout

```
sdlc/                 the harness (Python 3.10+, standard library only)
  pipeline.py         the per-item loop: claim, build, commit, verify, QA, review, merge
  gates.py            the verification gate, change classification, reviewer selection
  runner.py           starts agents, permission profiles, deny list, budgets
  schemas.py          JSON Schemas every agent's result must match
  gitops.py, forge.py worktrees, commits, merge requests pinned to a SHA
  package.py          sdlc package: user testing, launch plan, release gate, deploy, rollback
  tests/              79 tests, with a fake claude binary
.claude/agents/       63 agent definitions: 6 seniors, 56 specialists and a router
.claude/commands/     the /sdlc command for Claude Code
docs/reference.md     every command, setting and safety rule in detail
sdlc-run              the launcher
```
