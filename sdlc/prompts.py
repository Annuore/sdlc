"""Prompt contracts for every step of the delivery loop.

Each prompt is a handoff packet rendered as Markdown:
where the agent is, what it must read, what it owns in this step, what it must not
do, and the structured result it returns. Personas carry the discipline; these
carry the step.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config
from .backlog import WorkItem
from .project import TEMPLATES, Project


def _docs_in(project: Project, ws: Path) -> Path:
    try:
        return ws / project.docs_dir.relative_to(project.root)
    except ValueError:
        return project.docs_dir


def framework(project: Project, ws: Path) -> str:
    names = project.display_names
    rename = ""
    if names:
        rename = ("\nPersona names in this project: "
                  + ", ".join(f"{k} is called {v}" for k, v in names.items()) + ".")
    mem = project.memory_dir
    docs = _docs_in(project, ws)
    brief = ""
    if project.design_enabled:
        brief = (f"\n- Design brief (every user-facing change follows it; propose changes to it, never drift "
                 f"from it silently): {project.design_brief}")
    return f"""## Framework
You operate under the sdlc constitution ({config.constitution_path(project.home)}). A CLAUDE.md inside the project
overrides it for anything scoped to that project. Ownership boundaries are strict: do your discipline's
work and route everything else.{rename}
- Project: {project.name} (key {project.key}); source of truth: {project.root}
- Read first: {mem / 'shared-context.md'} (the compact current picture).
- Registers ({mem}/decisions.md, risks.md, assumptions.md, blockers.md) are append-only logs: Grep them
  for what touches your item; never read them whole.
- Design docs: {docs}/requirements, {docs}/architecture, {docs}/adr, {docs}/api{brief}
- Writing standard for any document: no em dash characters, no filler openers, no AI-tell vocabulary."""


def item_block(item: WorkItem) -> str:
    ac = "\n".join(f"- {c}" for c in item.acceptance_criteria) or "- (none recorded)"
    meta = [f"type {item.type}", f"owner {item.owner}"]
    if item["epic"]:
        meta.append(f"epic {item['epic']}")
    if item["requirements"]:
        meta.append("requirements " + ", ".join(item["requirements"]))
    if item.user_facing:
        meta.append("user-facing")
    out = f"""## Work item {item.id}: {item.title}
{' | '.join(meta)}

### Description
{item.description or '(none)'}

### Acceptance criteria (the contract this change is reviewed against)
{ac}"""
    if item.answers:
        out += f"\n\n### Answers and decisions from the human (binding)\n{item.answers}"
    return out


def workspace_block(project: Project, ws: Path, branch: str, base_ref: str, in_place: bool) -> str:
    cmds = "\n".join(f"  - {c.name}: `{c.run}`" + (f" (in {c.cwd}/)" if c.cwd else "") for c in project.commands)
    cmds = cmds or "  - none configured yet; add the project's own format, lint, test, and build scripts if you create them"
    where = (f"You are working directly in {ws} on its current branch." if in_place else
             f"You are working in an isolated git worktree at {ws}, on branch `{branch}` cut from `{base_ref}`.")
    return f"""## Workspace
{where} Only this directory is yours to change.
The orchestrator commits, runs the independent reviews, and merges. Do not commit, push, merge, rebase,
switch branches, create worktrees, or touch live environments; those commands are blocked for you.
Secret files (.env, keys) are unreadable by design; use `.env.example`-style templates and references.
Verification the orchestrator runs after you, exactly as CI would:
{cmds}"""


_IMPL_RULES = {
    "ope": ("Ship unit and component tests in the same change: every acceptance criterion is exercised by at "
            "least one test. Instrument new code paths with structured logs and the project's telemetry conventions."),
    "anu": ("Validate everything you change with the offline tools that apply (terraform fmt/validate, helm lint, "
            "helm template, kubeconform, hadolint, docker build). Never apply to a live environment: deployment "
            "is a separate, human-approved release. Document rollback for anything stateful."),
    "jummy": ("Write deterministic tests that follow the repository's existing test layout and tooling. You do "
              "not change application code; defects go in `handoffs` to their owner."),
    "charles": ("Implement the design as real frontend code within the approved design system, accessible and "
                "responsive by construction. Data wiring and non-visual behavior stay with Ope."),
    "dayo": ("Produce the architecture artifact this item asks for. Do not implement application or "
             "infrastructure code. The em dash rule is absolute for everything you write."),
}


def implement(project: Project, item: WorkItem, ws: Path, branch: str, base_ref: str, agent: str,
              team: list[str], work_dir: Path, in_place: bool, prior: str = "", feedback: str = "") -> str:
    delegate = (f"Do the work yourself. Delegate to a subagent ({', '.join(team)}) only when the item spans "
                "several areas or a specialist pass clearly pays for itself: every delegation starts a fresh "
                "context and costs far more than doing a small change directly.") if team else ""
    role_line = _IMPL_RULES.get(agent, "")
    if item["acceptance"]:
        role_line += (" This is an acceptance run: it counts only if you executed these journeys against the "
                      "running application (start it, drive it in a real browser or runtime, use real assets). "
                      "Mocked unit tests do not count. If the app cannot be run here, return NEEDS_CONTEXT naming "
                      "exactly what is missing (a command, a credential, a browser), not a pass.")
    contrib = ""
    if prior:
        contrib = f"\n## Already done on this branch\n{prior}\nDo your discipline's part of this item; do not redo or rewrite the work above.\n"
    fix = f"\n{feedback}\n" if feedback else ""
    return f"""# Handoff {item.id}: orchestrator -> {agent}

{framework(project, ws)}

{item_block(item)}

{workspace_block(project, ws, branch, base_ref, in_place)}
{contrib}{fix}
## Your job
1. READ before acting: the architecture doc and ADRs that govern this area, the referenced requirements and
   interface contracts, the project CLAUDE.md, and the code you will touch. Follow existing patterns.
2. PLAN: write a short plan to {work_dir / 'plan.md'} (approach, files to touch, test strategy, which
   acceptance criterion each change satisfies). Reference AC ids; do not restate them.
3. EXECUTE: {delegate} Keep the diff scoped to this item.
4. {role_line}
5. VERIFY: run the verification commands above until they pass. Do not weaken, skip, or delete tests or lint
   rules to get a pass.
6. Architecture boundaries, API contracts, and data-model decisions belong to Dayo. If the item cannot be
   built without changing one, stop and return NEEDS_CONTEXT naming the decision.
7. Work that belongs to another discipline (a manifest, pipeline, or image change for anu; E2E coverage for
   jummy; a design decision for dayo) goes in `handoffs`, not in this diff. The orchestrator turns each
   handoff into a backlog item.
8. If you cannot proceed without a human decision (product intent, a security trade-off, a destructive
   operation), return NEEDS_CONTEXT with one specific `question` and the options you see. Never guess.

Return the structured result. `commit_subject` is an imperative summary without a type prefix, 72
characters at most. Use status DONE_WITH_CONCERNS (and list them) rather than hiding a known gap."""


def fix_gate(failures: str, rnd: int) -> str:
    return f"""## Fix round {rnd}: the mechanical gate failed
The orchestrator ran the project's verification and it failed. Fix the root cause.

{failures}"""


def fix_review(findings: list[tuple[str, dict]], summaries: dict[str, str], rnd: int) -> str:
    lines = []
    for reviewer, f in findings:
        loc = f.get("file", "")
        if loc and f.get("line"):
            loc += f":{f['line']}"
        lines.append(f"- [{reviewer} | {f.get('severity', 'blocker')}] {loc + ': ' if loc else ''}{f.get('issue', '')}"
                     + (f"\n  Fix: {f['fix']}" if f.get("fix") else ""))
    if not lines:
        lines = [f"- [{r}] {s}" for r, s in summaries.items()]
    return f"""## Fix round {rnd}: independent review blocked this change
Resolve every finding below. If you believe a finding is wrong, still return, and explain why in
`concerns`; the reviewer sees your note on re-review. A finding that needs a human decision is a
NEEDS_CONTEXT, not a guess.

""" + "\n".join(lines)


def resolve_conflict(base_ref: str, files: list[str]) -> str:
    listed = "\n".join(f"- {f}" for f in files)
    return f"""## Merge conflict with `{base_ref}`
The orchestrator merged the latest `{base_ref}` into this branch and these files conflict:
{listed}
Resolve every conflict marker so both the base's intent and this item's intent survive, run the
verification commands, and return. Do not commit; the orchestrator completes the merge commit."""


REVIEW_FOCUS = {
    "ope-code-reviewer": (
        "Correctness, edge cases, error handling, readability, maintainability, and conformance to the approved "
        "architecture and ADRs. Check that the tests really exercise each acceptance criterion, that nothing "
        "regresses, and that there is no dead code, silent failure, or hard-coded configuration."),
    "ope-security-engineer": (
        "Application security of the changed code: injection, broken access control and authorization, "
        "authentication and session handling, secret exposure, unsafe deserialization, SSRF, input validation, "
        "and unsafe dependency use. A material security trade-off is human_gate high_risk_security."),
    "anu-iac-reviewer": (
        "Every infrastructure-as-code, manifest, image, and pipeline change in the diff. Anything that would "
        "destroy or replace a stateful resource is human_gate destructive_infra."),
    "tayo": (
        "Scan what this branch changes, from the worktree root, with these exact commands (skip one only when "
        "its trigger did not change, and say so):\n"
        "  - SAST, new findings only: `semgrep scan --config p/default --metrics=off --quiet --baseline-commit {base} .`\n"
        "  - dependencies, when a manifest or lockfile changed: `osv-scanner scan source -r .`\n"
        "  - images, IaC, and manifests, when they changed: `trivy fs --scanners vuln,secret,misconfig "
        "--severity HIGH,CRITICAL --quiet --skip-dirs node_modules .`\n"
        "  - secrets in this branch's commits already ran in the mechanical gate (gitleaks); see its result above.\n"
        "If a scanner is not installed, say which; never report a scan you did not run. Judge each finding: a "
        "pattern match in a test or on input no user controls is not a blocker. BLOCK on an exploitable critical "
        "or high, any committed secret, or a license incompatible with the project's distribution. "
        "PASS_WITH_RISKS lists each carried risk in `risks`; the orchestrator asks a human to accept them."),
    "dayo-architecture-reviewer": (
        "Challenge the architecture: unnecessary complexity, single points of failure, hidden coupling, security "
        "boundaries, scaling limits, operational cost, and whether the documents match each other and the code."),
    "dayo-requirements-reviewer": (
        "Completeness and testability of the requirements and design, before they become a backlog."),
    "jummy-merge-readiness-reviewer": (
        "The definition of done. Walk every acceptance criterion and fill `ac_checklist` with file:line evidence; "
        "confirm tests exist for new behavior; confirm the diff is scoped to this item; confirm design docs and "
        "interface contracts were updated when behavior or contracts changed and that accepted ADRs were not "
        "edited in place; confirm no secrets, personal settings, or stray files; confirm every earlier blocker "
        "was actually resolved. BLOCK if any criterion is unmet or untested."),
}


def review(project: Project, item: WorkItem, ws: Path, branch: str, base_ref: str, reviewer: str,
           work_dir: Path, changed: list[str], commits: list[str], gate_report: str,
           earlier: dict[str, dict], artifacts: list[str] | None = None, response: str = "",
           diff_text: str = "", combined: bool = False) -> str:
    focus = REVIEW_FOCUS.get(reviewer, "Review this change within your discipline and standards.")
    focus = focus.replace("{base}", base_ref)
    if combined:
        focus += (" No separate code review runs on this item, so you are also its general reviewer: "
                  + REVIEW_FOCUS["ope-code-reviewer"])
    earlier_txt = ""
    if earlier:
        earlier_txt = "\n## Verdicts so far (role-labeled)\n" + "\n".join(
            f"- {r}: {v.get('verdict', '?')}: {v.get('summary', '')[:400]}" for r, v in earlier.items())
    what = (f"Branch `{branch}` against `{base_ref}` in {ws}.\n"
            f"- Full diff: {work_dir / 'diff.patch'} (or `git diff {base_ref}...HEAD`)\n"
            f"- Changed files: {', '.join(changed[:80]) or '(none)'}\n"
            f"- Commits: {'; '.join(commits[:20]) or '(none)'}\n"
            f"- Implementation plan: {work_dir / 'plan.md'}")
    if artifacts:
        what += "\n- Artifacts to review: " + ", ".join(artifacts)
    if diff_text:
        what += ("\n\nThe full diff is below. Open other files only when you need context the diff does "
                 "not show; every extra turn re-reads this whole conversation.\n\n```diff\n"
                 + diff_text.rstrip() + "\n```")
    if response:
        earlier_txt += ("\n## The author's reply to your previous findings\n" + response +
                        "\nRe-check each earlier finding against the new commits. Accept a reasoned dispute when "
                        "the evidence supports it; keep blocking when it does not.")
    return f"""# Review {item.id}: {reviewer}

{framework(project, ws)}

{item_block(item)}

## What to review
{what}

## Mechanical gate (run by the orchestrator)
{gate_report}
{earlier_txt}

## Your focus
{focus}

## Rules
- Your value is independence. Judge what is on the page, not what the author meant. Cite file:line for
  every finding.
- verdict BLOCK only for real defects that must be fixed before merge. PASS_WITH_RISKS for risks you
  accept and list in `risks`. PASS when the change meets the bar; say so plainly. Do not manufacture
  findings to look thorough, and do not re-litigate style.
- Every finding names the discipline that must fix it (ope, anu, jummy, dayo, charles) or `human`.
- Set human_gate (with a `question`) only when a person must decide: architecture_change,
  destructive_infra, irreversible_migration, high_risk_security, accepted_security_risk.
- You are read-only here: write tools and mutating commands are blocked."""


def qa_validate(project: Project, item: WorkItem, ws: Path, branch: str, base_ref: str, work_dir: Path,
                team: list[str], changed: list[str]) -> str:
    return f"""# Handoff {item.id}: orchestrator -> jummy (QA validation)

{framework(project, ws)}

{item_block(item)}

{workspace_block(project, ws, branch, base_ref, False)}

## What changed
{', '.join(changed[:80]) or '(nothing yet)'}; plan at {work_dir / 'plan.md'}.

## Your job
Validate this item from the customer's perspective against its acceptance criteria.
1. Author or extend automated tests that exercise the criteria end to end (browser E2E for user flows, API
   tests for endpoints), following the repository's existing test layout and tooling. Delegate to your
   subagents ({', '.join(team)}) where useful.
2. Run them if the environment allows. If the application cannot run here (missing services or
   credentials), say "authored, not executed" and use PASS_WITH_RISKS. Never claim a run you did not do.
3. Check the changed surface for UX quality: labels, error, empty, and loading states, navigation, and
   accessibility basics.
4. You do not change application code. Defects go in `findings` with their owner; BLOCK only for defects a
   customer would hit.
List every test file you added or changed in `files_changed`."""


def intake(project: Project, item: WorkItem, ws: Path, need: str, seeds: list[str], team: list[str],
           brownfield: bool, answers: str) -> str:
    docs = _docs_in(project, ws)
    tpl = TEMPLATES / "docs"
    update_note = ("Your earlier round already wrote these documents. Read only the parts the new answers affect "
                   "and update them; do not redo discovery or rewrite what still holds.\n") if answers else ""
    seed_txt = "\n".join(f"- {s}" for s in seeds) or "- (none provided)"
    existing = [p for p in ("requirements", "architecture", "adr", "api") if (docs / p).exists()]
    discovery = ""
    if brownfield:
        discovery = f"""
This is an existing system. If {docs / 'architecture' / 'current-state.md'} does not exist or is stale,
first map the system (delegate to dayo-system-discovery) and write it, marking each statement OBSERVED,
INFERRED, ASSUMED, or UNKNOWN. Design only the change the need calls for."""
    return f"""# Intake {item.id}: requirements and architecture (dayo)

{framework(project, ws)}

## The need
{need}

## Seed material (read first; refine it rather than starting from a blank page)
{seed_txt}
Existing design docs in this project: {', '.join(existing) or 'none yet'}.
{discovery}

## Human answers so far (binding)
{answers or '(none yet)'}

## Your job
Write or update these in {docs} (templates in {tpl}):
1. requirements/requirements.md: functional and non-functional requirements with stable IDs (AUTH-001
   style), each with acceptance expectations concrete enough to test; out of scope; constraints; success
   metrics.
2. architecture/architecture.md: context, components, data, interfaces, cross-cutting concerns (security,
   observability, reliability), deployment model, and alternatives with risks. If the direction is
   undecided, compare two or three options with trade-offs and recommend one.
3. api/ICD-NNN-<name>.md for every interface boundary.
4. adr/ADR-NNN-<title>.md for each significant, hard-to-reverse decision. Accepted ADRs are immutable: to
   reverse one, write a new ADR that supersedes it.
5. Update {project.memory_dir / 'shared-context.md'} with the compressed current understanding.
Delegate analysis to your subagents ({', '.join(team)}) only where a specialist pass clearly pays for itself.
{update_note}If the application has a user interface, set `has_ui` and settle its visual direction with the human
before building: ask for palette, references, and tone as an open question with a default. Then write the
design brief at {project.design_brief} from the template {tpl / 'design-brief.md'}: tokens, type, layout
shells, navigation, component states (hover, focus, pressed, disabled, loading, empty, error), and
accessibility, kept under 15KB. A generic look is a defect the human will reject later.

Grounding rule: never invent requirements. Every requirement traces to the need, the seed material, or a
human answer. Anything you assume goes in `assumptions`.
Questions: put in `open_questions` only what materially changes the architecture. Give each the options you
see and the `default` you would proceed on. Mark `blocking` only when no safe default exists.
The em dash rule is absolute: the orchestrator rejects any artifact that contains one.
If the stack is decided, set `verification_commands` to what CI will run once code exists.

Return the structured result. `summary` is what the human reads at the architecture approval gate:
decisions, trade-offs, risks, cost, security, and operational implications."""


def plan(project: Project, design_dir: Path, focus: str, backlog_summary: str, team: list[str],
         greenfield: bool, intake_id: str = "") -> str:
    design_rule = ""
    if project.design_enabled:
        design_rule = (f"- Design is on for this project (brief: {project.design_brief}). If the design system is "
                       "not built yet, the first user-facing item is owned by charles: implement the brief's "
                       "tokens, base components with every interaction state, and the navigation shell. Every "
                       "other user-facing item depends on it, and Ope wires data and behavior into Charles's "
                       "components rather than styling screens ad hoc.\n")
    skeleton = ""
    if greenfield and not backlog_summary.strip():
        skeleton = ("- This is a new application. The first items set up the skeleton: repository layout, toolchain "
                    "with format, lint, test, and build commands, a CI pipeline, and a walking skeleton that runs "
                    "end to end. Later items depend on them.\n")
    return f"""# Plan the backlog: {project.name} (dayo)

{framework(project, design_dir)}

## Design to decompose (read first)
{design_dir}/requirements, {design_dir}/architecture, {design_dir}/adr, {design_dir}/api
{('Focus for this plan: ' + focus) if focus else ''}

## Existing backlog
{backlog_summary or '(empty)'}

## Your job
Decompose the design into work items the loop can build one at a time.
- Each item is independently shippable, scoped to one concern, and small enough for one focused build.
  Prefer fewer, larger items over many small ones: fold polish, copy, and follow-up tweaks into the item
  they belong to, and never create an item that only re-verifies another. Every item costs a full build
  and review cycle.
- Do not plan QA-only items per feature: when the last item of an epic merges, the loop queues one
  end-to-end acceptance run of that epic.
- One implementing owner per item: ope (application code), anu (infrastructure, CI/CD, images,
  manifests), jummy (test-only work), charles (customer-facing UI design and its frontend code, when the
  project's design step is on), dayo (documents or spikes). A feature that crosses disciplines becomes
  separate items linked by depends_on.
{design_rule}
{skeleton}- Acceptance criteria are concrete and verifiable (Given/When/Then or a checklist) so a test and the
  merge-readiness reviewer can check each one. Never "works correctly".
- Trace each item to requirement IDs. depends_on uses the temporary keys of items in this plan or existing
  item IDs. priority runs from 1 (first) to 5.
- For a design change on an existing backlog, add and amend only. Use `amend` to update the criteria of
  existing To Do items or cancel obsolete ones; never recreate an item that exists.
- If decomposition reveals a gap in the design, put it in open_questions instead of inventing a requirement.
Delegate analysis to your subagents ({', '.join(team)}) as useful. You cannot write files in this step; the
orchestrator writes the backlog from your result."""


def triage(project: Project, request: str) -> str:
    return f"""# Triage a request: {project.name}

{framework(project, project.root)}

## Request
{request}

## Your job
Turn this request into the smallest set of work items that deliver it, usually one. Read the architecture
doc and the relevant code enough to write concrete, testable acceptance criteria.
- One implementing owner per item (ope, anu, jummy, charles, dayo); split cross-discipline work into items
  linked by depends_on.{" Visual or interaction design work (look, layout, component states) is owned by charles; Ope owns data and behavior." if project.design_enabled else ""}
- Set needs_architecture to true only if the request needs a new service, a new data model, a new external
  integration, a change to an accepted architecture decision, or a technology choice not already made.
- Never invent scope the request does not ask for. If the request is ambiguous in a way that changes what
  gets built, put the question in open_questions.
You cannot write files; return the structured result."""


# ---------------------------------------------------------------------------
# sdlc package: take an existing app to real users
# ---------------------------------------------------------------------------

def _answers_block(answers: list[str]) -> str:
    return "\n".join(f"- {a}" for a in answers) or "(none yet)"


def package_survey(project: Project, pkg_dir: Path, targets: list[str], answers: list[str]) -> str:
    asked = ", ".join(targets) if targets else "not stated; recommend them from what the app is"
    return f"""# Package survey: {project.name} (dayo)

{framework(project, project.root)}

## Why
The human wants this existing application in front of real users: online, in the App Store, or in Google
Play. Before anyone tests or builds, map what the app is and how a user would reach it. Targets the human
asked for: {asked}.

## Human answers so far (binding)
{_answers_block(answers)}

## Your job
Read the repository at {project.root} (README, manifests, entry points, routes or screens, configuration,
CI, Dockerfiles, store configuration such as app.json, eas.json, fastlane, Info.plist, AndroidManifest).
Delegate to dayo-system-discovery only if the repository is large. Return:
1. `app`: what kind of application this is, its frameworks and platforms, and whether it has a UI, an API,
   sign-in, payments, or personal data.
2. `run`: the exact recipe the orchestrator will use to start it from a clean checkout so testers can use
   it as customers: setup commands (install, build, database migrations or seed), the start command, the URL,
   and how to tell it is ready. Prefer the project's own documented commands. Services it needs (a database,
   a cache) start in setup (for example `docker compose up -d db`) and stop in teardown. Use `env_template`
   for a committed `.env.example`; `env` holds non-secret values only. For a mobile app, prefer a web build
   when the framework has one; otherwise use the simulator or emulator surface.
3. `journeys`: the critical journeys a real customer attempts, in order of importance, each with the steps a
   tester follows (sign up, first meaningful action, the core task, settings, sign out). Infer them from the
   screens and routes, not from tests.
4. `distribution`: how the app ships today, if at all, and the targets you recommend.
5. `gaps`: launch gaps you can already see from the repository (no privacy policy, no error tracking, no
   production build, no store metadata, no account deletion). Mark each OBSERVED or INFERRED.
Ask in `open_questions` only what changes what gets tested or where it ships, with your default.
You are read-only here; the orchestrator writes the survey to {pkg_dir}. No em dashes anywhere."""


def package_recipe(project: Project, ws: Path, recipe: dict, failure: str, attempt: int) -> str:
    return f"""# Package bring-up {attempt}: {project.name} (anu)

{framework(project, ws)}

## What happened
The orchestrator tried to start the application from a clean checkout at {ws} with this recipe, and it did
not come up:
```json
{json.dumps(recipe, indent=2)}
```
Output (tail):
```
{failure[-6000:]}
```

## Your job
Find how this application is meant to run (README, package scripts, compose files, Procfile, Makefile,
framework conventions) and return a corrected `run` recipe that starts it locally for testing. You may run
commands in {ws} to try it, then stop anything you started. The checkout is discarded after testing, so do
not change application code or configuration to make it start: if it cannot run without such a change (a
missing script, a crash at startup, a required secret with no template), return BLOCKED and put the cause
in `question`. It becomes the first finding of the readiness report. Never read or invent credentials."""


LENS_FOCUS = {
    "journeys": (
        "Walk every critical journey end to end, happy path first, then its obvious failure paths: wrong input, "
        "empty input, back button, refresh mid-flow, double submit, signing out and back in. Record pass or fail "
        "per journey with evidence. A journey that only works with insider knowledge fails."),
    "first-use": (
        "Be a first-time user who was given only the link. Can you tell within a minute what this is and what to "
        "do first? Then go off the happy path: deep links, unusual order of steps, state left half done, long "
        "and unicode input, slow network. Hunt for dead ends, broken states, and anything that loses your work."),
    "ux": (
        "Usability, at the same priority as function: navigation and discoverability, labels and copy a customer "
        "understands, workflow length, feedback on every action (loading, success, error, and empty states), "
        "guards on destructive actions, consistency between screens, and cognitive load. Name the exact screen "
        "and element behind every point of confusion."),
    "ui": (
        "Visual quality at 390px, 768px, and 1440px wide: spacing, alignment, typography, hierarchy, contrast, "
        "broken images, overflow, layout shift, consistency between screens, and dark mode if the app offers "
        "it. Screenshot every journey screen at each width. A generic or unfinished look is a finding."),
    "accessibility": (
        "WCAG 2.2 AA: run axe-core on every journey screen, then check keyboard-only use, visible focus, labels "
        "and accessible names, landmarks and headings, contrast, zoom to 200 percent, and reduced motion."),
    "api": (
        "Black-box the API the app exposes or calls: contracts, status codes, validation errors, authentication "
        "on every protected route, behavior on retries, and error bodies a client can act on."),
    "security": (
        "Behavioral security as an outsider: sign-up, sign-in, reset, and sign-out flows; session expiry; "
        "access between two separate accounts you create; protected routes while signed out; obvious injection "
        "in inputs; security headers; and secrets shipped in the client bundle. Never attack anything but this "
        "local instance."),
    "performance": (
        "Performance as a customer feels it: Lighthouse with the mobile profile on the journey pages, largest "
        "contentful paint, interaction delay, bundle weight, behavior on a throttled network, and API latency "
        "under light concurrency."),
    "store": (
        "Store readiness, as an App Review or Google Play reviewer would judge it, for the targets above: in-app "
        "account deletion when accounts exist, a privacy policy URL, permission purpose strings that match real "
        "use, Sign in with Apple when other social sign-in exists on iOS, in-app purchase rules for digital "
        "goods, data safety and privacy declarations that match what the app collects, content rating, icon and "
        "launch screen, crash on launch, placeholder or test content, and listing metadata (name, description, "
        "screenshots, support URL). Inspect the build configuration (app.json or app.config, eas.json, fastlane, "
        "Info.plist, AndroidManifest, build.gradle) as a reviewer inspects a binary, and use the running app."),
}


def package_lens(project: Project, lens: str, ws: Path, sha: str, app: dict, journeys: list[dict],
                 evidence: Path, rnd: int, previous: list[dict], targets: list[str], answers: list[str]) -> str:
    jl = "\n".join(f"- {j.get('id')}: {j.get('name')}" + (f" ({'; '.join(j.get('steps') or [])})" if j.get("steps")
                                                          else "") for j in journeys) or "- (none listed; find them)"
    if app.get("up"):
        where = (f"- Surface: {app.get('surface')}" + (f"; URL: {app['url']}" if app.get("url") else "")
                 + f"\n- Started by the orchestrator from a clean checkout of {sha[:10]} at {ws}; it is running now."
                 f"\n- Its output: {app.get('log')}")
    else:
        where = (f"- The orchestrator could not start the app ({app.get('error', 'unknown')}). Test only what your "
                 f"lens can check without it, and say so.")
    if app.get("remote_endpoints"):
        where += ("\n- NOT LOCAL: this build's configuration calls " + ", ".join(app["remote_endpoints"]) + ". Treat "
                  "them as production: no security probing, load, or destructive actions that would reach them.")
    prev = ""
    if previous:
        prev = ("\n## Findings from the previous round (verify each one)\n"
                + "\n".join(f"- {f['id']} [{f['severity']}] {f['title']}: {f.get('observed', '')[:200]}" for f in previous)
                + "\nReport every one that still reproduces as a finding again, with its id in the title.\n")
    return f"""# Package test round {rnd}: {lens} (as an independent user)

{framework(project, ws)}

## You are an independent first-time user
Test this application the way a real customer meets it: from the outside, through its interface, with no
knowledge of how it was built. Learn what it does from what it shows you and from what a customer would read
(the README for setup, the app's own help). Do not read source code to decide what should happen; open it only
to point at the likely place of a defect you already observed. Never change the application, its
configuration, or its data files: the checkout is a throwaway copy and an edit would invalidate the test.

## The running application
{where}
- Targets the human wants to ship to: {', '.join(targets) or 'not decided'}

## Human answers (binding: test accounts, scope, what to skip)
{_answers_block(answers)}

## Critical journeys (from the survey; add any you discover)
{jl}
{prev}
## Your lens
{LENS_FOCUS[lens]}

## Evidence
Work in {evidence}: put every script you run there (Playwright for browsers, Maestro or simctl and adb for
devices, curl for APIs) along with screenshots named after the journey and step, and console or network
errors. Install test tools only there (for example `npm init -y && npm install -D playwright` then
`npx playwright install chromium`), never into the application. Every finding cites its evidence file.

## Rules
- Executed means you drove the running app yourself in this session. If you could not (no browser, no
  simulator, the app was down), set `executed` false and say exactly what was missing. Never report a journey
  as passing that you did not run.
- Severity: blocker means a customer cannot finish a critical journey, loses data, or is put at risk; major
  means they finish only with confusion, a workaround, or a broken state; minor is polish; info is a note.
  A confusing flow is a UX defect, not a matter of taste: report it.
- Every finding has steps, expected, observed, evidence, and the owner who fixes it: ope (behavior and copy),
  charles (visual design, when the project has a design brief), anu (hosting, build, configuration), dayo (a
  missing product decision), or human (legal text, policy, pricing).
- `missing_capabilities`: what customers need that does not exist at all (password reset, account deletion,
  error and not-found pages, empty states, onboarding, legal pages, support contact, offline handling).
- If you find a credential (in the client bundle, a page, a response, a log), report where it is and what
  kind it is. Never copy its value into a finding, a file, or your summary.
- verdict: BLOCK for any blocker; PASS_WITH_RISKS for majors or anything not executed; PASS only when you ran
  it and it is clean. Stop every process you started before you return."""


def package_plan(project: Project, pkg_dir: Path, report: Path, findings: list[dict], missing: list[dict],
                 targets: list[str], answers: list[str], backlog_summary: str, team: list[str], fix: bool,
                 qa_dir: Path, release_issues: list[str]) -> str:
    fl = "\n".join(f"- {f['id']} [{f['severity']}/{f['area']}] {f['title']} (owner {f.get('owner', '?')}; "
                   f"lenses {', '.join(f.get('lenses') or [])}): {f.get('observed', '')[:240]}"
                   for f in findings) or "- (none)"
    ml = "\n".join(f"- {m['title']}: {m.get('why', '')[:200]}" for m in missing) or "- (none)"
    rl = ("\n## Release candidate problems\n" + "\n".join(f"- {r}" for r in release_issues) + "\n") if release_issues else ""
    design = (f"- The project has a design brief ({project.design_brief}); visual and interaction design items are owned "
              "by charles, and ope wires behavior into charles's components.\n") if project.design_enabled else ""
    if fix:
        job = f"""## Your job (fix round)
The launch plan is already approved ({pkg_dir / 'launch-plan.md'}). Plan only the work that closes the
unresolved blocker and major findings and release problems above. Group related findings into one item per
concern. Leave `launch_plan` empty unless the distribution plan itself must change, and say why if it does."""
    else:
        job = f"""## Your job
1. Decide, from the evidence only, what must change before real users get this app. Every blocker and major
   finding becomes work; group related findings into one item per concern (fewer, larger items). Fold minor UX
   and visual findings into the item for the screen they belong to: user experience is a release criterion,
   not polish to defer.
2. Add the missing capabilities a launch needs, only where the evidence or a target's rules require them (an
   app with accounts in the App Store needs in-app account deletion; any app that collects personal data
   needs a privacy policy).
3. For each target, choose the channel (web hosting, App Store through TestFlight, Google Play through the
   internal track, desktop distribution) and justify it by this project's constraints and running cost. Plan
   anu-owned items for what shipping needs and does not exist yet: the production build or container, runtime
   configuration by reference, a release pipeline, a deploy script with a dry run or preflight, a rollback
   path, store build profiles, signing by reference, and store listing metadata. Agents never deploy: the
   orchestrator runs the deploy after a human approves the release.
4. Plan one jummy item that turns the critical journeys into a committed end-to-end regression suite, seeded
   from the scripts the testers left under {qa_dir}, so every later release is checked the same way.
5. Write `launch_plan` (Markdown): targets and channels with reasons and monthly cost; what the human must
   provide (accounts, domains, store listings, legal text, credentials as SECRET_REF names, never values); the
   release strategy (a staged track first, then production) and rollback; the readiness criteria for release;
   and the risks. Fill `targets`, `channels`, and `accounts_needed` to match it."""
    return f"""# Launch readiness plan: {project.name} (dayo)

{framework(project, project.root)}

## Evidence (read first)
- Survey: {pkg_dir / 'survey.md'}
- Readiness report from independent user testing: {report}
- Targets: {', '.join(targets) or 'not stated; recommend them'}

## Open findings
{fl}

## Missing capabilities reported by testers
{ml}
{rl}
## Human answers so far (binding)
{_answers_block(answers)}

## Existing backlog
{backlog_summary or '(empty)'}

{job}

## Rules
- One implementing owner per item: ope (application behavior, copy, and data), anu (build, packaging,
  hosting, pipelines, store configuration), jummy (test suites), dayo (documents){', charles (visual design)' if project.design_enabled else ''}.
{design}- Acceptance criteria are concrete and cite the finding ids they close (for example "R1-003 no longer
  reproduces: submitting an empty form shows which field is missing"). User-facing items set `user_facing`.
- Never invent product features the evidence does not call for. Product, pricing, legal, or brand decisions go
  in `open_questions` with your default.
- Delegate analysis to your subagents ({', '.join(team)}) only where it clearly pays for itself.
You cannot write files in this step; the orchestrator writes the plan and the backlog from your result.
No em dashes anywhere."""


def release_manifest(project: Project, ws: Path, sha: str, launch_plan: Path, targets: list[str],
                     answers: list[str]) -> str:
    return f"""# Release manifest: {project.name} (anu)

{framework(project, ws)}

## Release candidate
A clean checkout of the base branch at {sha[:10]} is at {ws}. The approved launch plan is {launch_plan}.
Targets: {', '.join(targets)}.

## Human answers (binding)
{_answers_block(answers)}

## Your job
Return one manifest entry per target. Every command must already work from this checkout, using the scripts
and configuration the launch items added; never name something that does not exist.
- `build`: produces the release artifact locally with the platform's own tools and no outside side effects
  (`npm run build`, `docker build`, `npx expo export`, `./gradlew bundleRelease`, `xcodebuild archive`).
- `preflight`: offline validation and dry runs (`helm template | kubeconform`, `terraform validate`,
  `npx expo-doctor`, a deploy script's `--dry-run`). The orchestrator runs build and preflight now, before any
  approval, with no credentials and an empty HOME, and refuses a command that matches the agents' deny list
  (a push, an apply, an upload). Install from the lockfile (`npm ci`, `pnpm install --frozen-lockfile`) so the
  deploy builds exactly what was checked.
- `deploy`: the one command that ships to the target, including any hosted build service (EAS Build and
  Submit, Xcode Cloud, a fastlane lane that uploads). The orchestrator runs it only after a human approves the
  production release, in the human's own environment. You never run it.
- `verify_url` (https) for a live site or API a tester should check, and/or `verify_cmd`, a read-only command
  that proves the release is live (for a store, its processing status). The human approves deploy, verify, and
  rollback exactly as written; they run in the human's environment.
- `rollback`: the command that restores the previous release, or how to halt a staged rollout. Say plainly in
  `notes` when a channel cannot roll back.
- `secrets`: the environment variable names the deploy needs (values never appear anywhere); in `notes`, the
  CLI logins the human must have done.
If a target cannot ship yet (a missing script or account), return BLOCKED with the question. You are
read-only here."""


def release_scan(project: Project, ws: Path, sha: str) -> str:
    return f"""# Release scan: {project.name} (tayo)

{framework(project, ws)}

## Scope
The whole release candidate at {ws} ({sha[:10]}), not a diff. Run from the checkout root (skip a scanner only
when its ecosystem is absent, and say so):
- `semgrep scan --config p/default --metrics=off --quiet .`
- `osv-scanner scan source -r .`
- `trivy fs --scanners vuln,secret,misconfig --severity HIGH,CRITICAL --quiet --skip-dirs node_modules .`
- `gitleaks git --no-banner --redact .` (the full history: a secret ever committed must be rotated)
- dependency licenses against the distribution model (a store binary redistributes every bundled library)

## Verdict
Judge each finding: a pattern match in a test or on input no user controls is not a blocker. BLOCK on an
exploitable critical or high, any committed secret, or a license incompatible with distribution.
PASS_WITH_RISKS lists each carried risk in `risks`; the human accepts them at the release gate. If a scanner is
not installed, say which; never report a scan you did not run."""


def release_decision(project: Project, ws: Path, sha: str, evidence: str) -> str:
    return f"""# Release decision: {project.name} (jummy-release-gatekeeper)

{framework(project, ws)}

## Release candidate {sha[:10]}
{evidence}

## Your job
Decide PASS, PASS_WITH_RISKS, or BLOCK from the evidence above and the files it
names. BLOCK if any blocker finding is open, any critical journey was not executed against the running app in
the final round, the build or preflight failed, or the security scan blocked. Weigh open UX majors as release
risks a customer will feel, not as polish. List every carried risk in `risks`; the human accepts them when
approving the release. `summary` is the release note the human reads before approving."""


def live_validation(project: Project, target: str, url: str, journeys: list[dict], evidence: Path,
                    launch_plan: Path) -> str:
    jl = "\n".join(f"- {j.get('id')}: {j.get('name')}" for j in journeys) or "- (see the launch plan)"
    return f"""# Live validation: {project.name} {target} at {url}

{framework(project, project.root)}

## Your job
The release is live at {url}. Check it as a customer would, right after launch: it loads over HTTPS without
certificate or console errors, assets and fonts load, every journey's entry point and first step work, error
and not-found pages render, and nothing points at a development or localhost address.

## Journeys
{jl}

## Production rules
This is production. No purchases, no deletions, no messages to real people, and no new accounts unless the
launch plan ({launch_plan}) names a production test account. Read and navigate; do not create data.

## Evidence
Work in {evidence} (scripts, screenshots, console logs) as in testing. Set `executed` truthfully. BLOCK only
for a defect a customer hits now; it decides whether the release is rolled back."""
