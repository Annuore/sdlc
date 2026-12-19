"""CLI entry: `sdlc <command> ...` for the delivery loop.

  sdlc load [PATH] [--new] [--light]     initialize or reload a project
  sdlc status | team | backlog | show ID  inspect
  sdlc intake "<need>" [--seed FILE]     requirements + design (Dayo), reviewed, approved
  sdlc plan [focus]                      decompose the design into backlog items
  sdlc build ID                          one item: build, verify, review, merge
  sdlc run                               burn the backlog down autonomously
  sdlc auto "<need>"                     intake -> plan -> run
  sdlc task "<request>"                  triage an ad-hoc request, then build it
  sdlc package [--target web,ios,...]    test an existing app as a user, complete it, ship it
  sdlc package status | rollback [T]     the packaging campaign
  sdlc approve ID|architecture|package   record a human approval, resume the item
  sdlc answer ID|package "<text>"        answer a parked question, rebuild the item
  sdlc retry ID | cancel ID | merge ID | sync
  sdlc ask AGENT "<question>"            consult one agent, read-only
  sdlc validate | memory | decisions | risks | blockers | handoffs
  sdlc pipeline "<task>"                 the previous per-feature pipeline (legacy)

A bare `sdlc "<request>"` is `sdlc task`; with a legacy-only flag it is `sdlc pipeline`.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import config, gates, handoffs, phases, project as proj, resilience
from .backlog import LABELS, Backlog
from .pipeline import Context, ItemRun, Options
from .registry import Registry

COMMANDS = ("load", "status", "team", "backlog", "show", "intake", "plan", "build", "run", "auto", "accept",
            "task", "package", "approve", "answer", "retry", "cancel", "merge", "sync", "ask", "validate",
            "memory", "decisions", "risks", "blockers", "handoffs", "pipeline")
LEGACY_FLAGS = ("--spawn-subagents", "--no-spawn-subagents", "--route-via-agent", "--only", "--dry-run")
EXIT = {"done": 0, "in_review": 0, "skipped": 0, "paused": 3, "limited": 3, "blocked": 2, "failed": 1}
LONG_COMMANDS = {"intake", "plan", "build", "run", "auto", "task", "package", "merge", "sync"}

BANNER_ORDER = ("dayo", "ope", "anu", "jummy", "tayo", "charles")


def sdlc_home(arg: str = "") -> Path:
    for cand in (arg, config.DEFAULT_ROOT):
        if cand and config.agents_dir(Path(cand).expanduser()):
            return Path(cand).expanduser().resolve()
    found = config.workspace_root()
    if config.agents_dir(found):
        return found
    return Path(__file__).resolve().parent.parent


def _common(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--project", "-P", default="", help="project path or light-mode project name (default: cwd)")
    ap.add_argument("--repo", default="", help="legacy: project subdirectory of the sdlc home")
    ap.add_argument("--root", default="", help="sdlc home holding .claude/agents (default: auto)")
    ap.add_argument("--yes", action="store_true", help="pre-approve human gates whose policy is `ask`")
    ap.add_argument("--auto", action="store_true",
                    help="never prompt; accept stated defaults as recorded assumptions")
    ap.add_argument("--no-input", action="store_true", help="never prompt; park anything that needs a human")
    ap.add_argument("--budget", type=float, default=None, help="dollar cap for this command's agent spend")
    ap.add_argument("--item-budget", type=float, default=None, help="dollar cap per item")
    ap.add_argument("--parallel", type=int, default=1, help="items built at once, each in its own worktree")
    ap.add_argument("--max-items", type=int, default=0, help="stop after this many items")
    ap.add_argument("--keep-worktrees", action="store_true", help="keep each item's worktree after merge")
    ap.add_argument("--no-wait", action="store_true",
                    help="on a usage limit, stop instead of waiting for the reset")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sdlc", description="sdlc: an agentic delivery loop for the sdlc team.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("load", help="initialize or reload a project")
    p.add_argument("path", nargs="?", default="")
    p.add_argument("--new", action="store_true", help="create a new application (greenfield) at PATH")
    p.add_argument("--light", action="store_true",
                   help="keep sdlc state outside the repo and scaffold nothing into it")
    p.add_argument("--name", default="")
    p.add_argument("--key", default="", help="work item id prefix, e.g. CP")
    p.add_argument("--docs", default="", help="design docs directory (default: <repo>/docs)")
    p.add_argument("--base", default="", help="branch items are cut from and merged into")
    p.add_argument("--merge", choices=("local", "mr", "none"), default=None)
    p.add_argument("--auto-merge", dest="auto_merge", action="store_true", default=None)
    p.add_argument("--no-auto-merge", dest="auto_merge", action="store_false")
    p.add_argument("--describe", default="", help="new application: what to build (starts intake)")

    for name in ("status", "team", "backlog", "sync", "validate", "memory", "decisions", "risks",
                 "blockers", "handoffs", "run"):
        sub.add_parser(name)
    sub.choices["backlog"].add_argument("--status", default="", help="filter by status")

    p = sub.add_parser("show")
    p.add_argument("id")
    p = sub.add_parser("intake", help="requirements and architecture (Dayo)")
    p.add_argument("need")
    p.add_argument("--seed", action="append", default=[], help="existing design notes to refine")
    p = sub.add_parser("plan", help="decompose the design into backlog items")
    p.add_argument("focus", nargs="?", default="")
    for name in ("build", "retry", "merge"):
        sub.add_parser(name).add_argument("id")
    p = sub.add_parser("auto", help="intake -> plan -> run")
    p.add_argument("need")
    p.add_argument("--seed", action="append", default=[])
    p.add_argument("--new", default="", help="create a new application at this path first")
    p = sub.add_parser("accept", help="queue an end-to-end acceptance run for finished epics")
    p.add_argument("epics", nargs="*", help="epic names (default: every finished epic without one)")
    p = sub.add_parser("task", help="triage an ad-hoc request and build it through the loop")
    p.add_argument("request")
    p = sub.add_parser("package", help="test an existing app as an independent user, plan and build what launch "
                                       "needs, package it, and ship it after human approval")
    p.add_argument("action", nargs="?", default="run", choices=("run", "status", "rollback"))
    p.add_argument("target_name", nargs="?", default="", help="rollback: one target (default: every deployed one)")
    p.add_argument("--target", action="append", default=[],
                   help="where to ship: web, api, ios, android, desktop (repeat or comma-separate)")
    p.add_argument("--depth", choices=("quick", "standard", "deep"), default=None,
                   help="how many independent test lenses run (default: policy package.depth)")
    p.add_argument("--restart", action="store_true", help="archive this campaign and start a new one with a survey")
    p.add_argument("--release", action="store_true",
                   help="after a launch: retest the current code and ship it as a new release")
    p = sub.add_parser("approve")
    p.add_argument("target", help="item id, `architecture`, or `package`")
    p.add_argument("--note", default="")
    p.add_argument("--sha", default="", help="package: the release candidate's commit (required to ship it)")
    p = sub.add_parser("answer")
    p.add_argument("id", help="item id, or `package`")
    p.add_argument("text")
    p = sub.add_parser("cancel")
    p.add_argument("id")
    p.add_argument("--reason", default="")
    p = sub.add_parser("ask", help="consult one agent read-only")
    p.add_argument("agent")
    p.add_argument("question")
    p = sub.add_parser("pipeline", help="legacy per-feature pipeline")
    p.add_argument("task")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--route-via-agent", action="store_true")
    p.add_argument("--spawn-subagents", action="store_true", default=config.SPAWN_SUBAGENTS)
    p.add_argument("--no-spawn-subagents", dest="spawn_subagents", action="store_false")
    p.add_argument("--only", default="")

    for sp in sub.choices.values():
        _common(sp)
    return ap


def normalize_argv(argv: list[str]) -> list[str]:
    if not argv or argv[0] in COMMANDS or argv[0].startswith("-"):
        return argv
    if any(a.split("=")[0] in LEGACY_FLAGS for a in argv[1:]):
        return ["pipeline", *argv]
    return ["task", *argv]


# ---------------------------------------------------------------------------

def _opts(args) -> Options:
    interactive = sys.stdin.isatty() and not args.auto and not args.no_input
    return Options(interactive=interactive, auto=args.auto, assume_yes=args.yes,
                   parallel=max(1, args.parallel), item_budget=args.item_budget or 0.0,
                   keep_worktrees=args.keep_worktrees, wait_for_reset=not args.no_wait)


def _project(home: Path, args) -> proj.Project | None:
    target = args.project or args.repo or None
    return proj.resolve(home, target)


def _context(home: Path, p: proj.Project, args, label: str) -> Context:
    budget = args.budget if args.budget is not None else float(p.policy.get("run_budget_usd") or 0)
    return Context(p, Registry.load(home), _opts(args), budget=budget, label=label)


def _banner(reg: Registry) -> None:
    print("SDLC Engineering Organization\n\nSenior Agents\n")
    for name in BANNER_ORDER:
        a = reg.agents.get(name)
        if a:
            print(f"{name.capitalize()}\n{a.description.split('. ')[0]}.\n")


def cmd_load(home: Path, args) -> int:
    reg = Registry.load(home)
    path, new, describe = args.path, args.new, args.describe
    if not path and sys.stdin.isatty() and not args.no_input:
        _banner(reg)
        choice = input("Choose project initialization mode:\n\n1. Load an existing project\n"
                       "2. Create a new application\n> ").strip()
        if choice == "2":
            new = True
            describe = describe or input("Describe the application or platform you want to build:\n> ").strip()
            path = input("Where should the new application live (directory path)?\n> ").strip()
        else:
            path = input("Enter the absolute or relative path to the project directory:\n> ").strip()
    if not path:
        print("error: give a project path (sdlc load PATH)", file=sys.stderr)
        return 1
    root = Path(path).expanduser().resolve()
    existing = proj.resolve(home, str(root)) if root.exists() else None
    if existing and not new:
        print(f"Loaded {existing.name} ({existing.mode}) from {existing.state_dir}")
        return cmd_status(home, args, existing)
    if new:
        proj.init_greenfield_repo(root, base=args.base or "main")
    elif not root.is_dir():
        print(f"error: {root} does not exist (use --new to create a new application)", file=sys.stderr)
        return 1
    p = proj.scaffold(home, root, mode="light" if args.light else "full",
                      project_type="greenfield" if new else "brownfield", name=args.name or None,
                      key=args.key or None, docs=args.docs or None, merge=args.merge,
                      base=args.base or None, auto_merge=args.auto_merge, description=describe)
    print(f"Initialized {p.name} (key {p.key}, {p.mode}, {p.config['project']['type']})")
    print(f"  source of truth: {p.root}\n  state: {p.state_dir}\n  docs: {p.docs_dir}")
    g = p.git
    print(f"  git: base={g.get('base_branch') or '-'} merge={g.get('merge')} auto_merge={g.get('auto_merge')}")
    cmds = ", ".join(c.name for c in p.commands) or "none detected yet"
    print(f"  verification commands: {cmds}")
    if g.get("merge") == "mr" and not g.get("auto_merge"):
        print("  note: merge requests open for a human to merge; set git.auto_merge: true in project.yaml"
              " to let the loop merge once every gate passes.")
    if new and describe:
        print("\nDayo begins architecture discovery.")
        args.need, args.seed = describe, []
        return cmd_intake(home, args, p)
    nxt = 'sdlc intake "<what to build or change>"' if new else 'sdlc task "<request>"  or  sdlc intake "<change>"'
    print(f"\nNext: {nxt}   (or `sdlc auto` for intake -> plan -> run)")
    return 0


def cmd_status(home: Path, args, p: proj.Project | None = None) -> int:
    p = p or _project(home, args)
    if p is None:
        return _no_project()
    bl = Backlog(p)
    handoffs.reconcile(p.state_dir, bl)
    st = p.load_state()
    wf = p.config.get("workflow", {})
    print(f"Project: {p.name} ({p.key}, {p.mode}, {p.config.get('project', {}).get('type')})")
    print(f"Source of Truth: {p.root}")
    print(f"Current Phase: {st.get('current_phase', wf.get('current_phase'))}   "
          f"Current Agent: {p.display(st.get('current_owner', wf.get('current_owner', '-')))}")
    print(f"Architecture: {str(p.approvals.get('architecture', 'not_required')).upper()}")
    g = p.git
    print(f"Merge: {g.get('merge')} into {g.get('base_branch') or '-'} (auto_merge={g.get('auto_merge')})")
    print("Gate: " + (", ".join(c.name for c in p.commands) or "no verification commands configured"))
    pol = p.policy
    models = {**config.MODEL_BY_ROLE, **(pol.get("models") or {})}
    effort = {**config.EFFORT_BY_ROLE, **(pol.get("effort") or {})}
    roles = ("impl", "design", "review", "triage", "qa")
    print("Models: " + ", ".join(f"{r}={models.get(r) or 'agent default'}/{effort.get(r) or '-'}" for r in roles)
          + f"   review profile: {pol.get('review_profile', 'lean')}"
          + f"   on usage limit: {pol.get('on_usage_limit', 'wait')}")
    counts = bl.counts()
    print("Backlog: " + (", ".join(f"{LABELS[s]} {n}" for s, n in counts.items() if n) or "empty"))
    for it in bl.items():
        if it.status in ("in_progress", "in_review"):
            print(f"  {LABELS[it.status]}: {it.id} {it.title}")
    blocked = [it for it in bl.items() if it.status == "blocked"]
    if blocked:
        print(f"Blockers: {len(blocked)}")
        for it in blocked:
            print(f"  {it.id} {it.title}\n    {it['question'] or it['blocked_reason']}")
    pending = list((p.state_dir / "handoffs" / "pending").glob("*.yaml"))
    print(f"Pending Handoffs: {len(pending)}")
    ready = bl.ready()
    if ready:
        print("Next ready: " + ", ".join(f"{it.id} {it.title}" for it in ready[:3]))
    if st.get("last_run"):
        print(f"Last run: {st.get('last_run_stop', '')} ({st['last_run']}/summary.md)")
    from . import package
    line = package.status_line(p)
    if line:
        print(line)
    return 0


def _no_project() -> int:
    print("error: no sdlc project here. Run `sdlc load PATH` first, or pass --project.", file=sys.stderr)
    return 1


def cmd_team(home: Path) -> int:
    reg = Registry.load(home)
    for s in BANNER_ORDER:
        a = reg.agents.get(s)
        if not a:
            continue
        print(f"\n{s} - {a.description.split('. ')[0]}")
        for sa in sorted(reg.subagents(a.discipline or s), key=lambda x: x.name):
            kind = "advisory" if sa.advisory else "builder"
            print(f"  {sa.name:34} {kind:9} {sa.description.split('. ')[0][:90]}")
    return 0


def cmd_intake(home: Path, args, p: proj.Project | None = None) -> int:
    p = p or _project(home, args)
    if p is None:
        return _no_project()
    ctx = _context(home, p, args, "intake")
    out = phases.run_intake(ctx, args.need, args.seed)
    print(f"\n{out.item}: {out.result} {out.message}")
    if out.result == "done":
        print("Next: `sdlc plan` to build the backlog.")
    return EXIT.get(out.result, 1)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    argv = normalize_argv(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(argv)
    home = sdlc_home(args.root)
    if not config.agents_dir(home):
        print(f"error: no sdlc roster (.claude/agents or agents/) under {home}", file=sys.stderr)
        return 1
    cmd = args.cmd

    if cmd == "load":
        return cmd_load(home, args)
    if cmd == "team":
        return cmd_team(home)
    if cmd == "pipeline":
        return cmd_pipeline(home, args)

    if cmd in LONG_COMMANDS:
        resilience.keep_awake()
    p = _project(home, args)
    if cmd == "status":
        return cmd_status(home, args, p)
    if p is None:
        return _no_project()
    if cmd == "intake":
        return cmd_intake(home, args, p)

    bl = Backlog(p)
    if cmd == "backlog":
        for it in bl.items():
            if args.status and it.status != args.status:
                continue
            deps = f" <- {', '.join(it.depends_on)}" if it.depends_on else ""
            print(f"{it.id:10} {LABELS[it.status]:12} {it.owner:7} p{it.priority} {it.title}{deps}")
        return 0
    if cmd == "show":
        it = bl.get(args.id)
        print(it.path.read_text() if it else f"no item {args.id}")
        return 0 if it else 1
    if cmd in ("memory", "decisions", "risks", "blockers"):
        name = {"memory": "shared-context"}.get(cmd, cmd)
        f = p.memory_dir / f"{name}.md"
        print(f.read_text() if f.exists() else f"(no {name}.md yet)")
        if cmd == "memory":
            cs = p.memory_dir / "current-state.md"
            print(cs.read_text() if cs.exists() else "")
        return 0
    if cmd == "handoffs":
        handoffs.reconcile(p.state_dir, bl)
        for bucket in ("pending", "active", "completed"):
            files = sorted((p.state_dir / "handoffs" / bucket).glob("*.yaml"))
            print(f"{bucket}: {len(files)}")
            for f in files[-15:]:
                print(f"  {f.stem}")
        return 0
    if cmd == "validate":
        results = gates.run_commands(p, p.root)
        print(gates.render_report(results))
        return 0 if all(r.ok for r in results) else 2

    ctx = _context(home, p, args, cmd)
    if cmd == "plan":
        created = phases.run_plan(ctx, args.focus)
        return 0 if created else 2
    if cmd in ("build", "merge"):
        it = bl.get(args.id)
        if it is None:
            print(f"no item {args.id}")
            return 1
        if cmd == "build" and it.status in ("blocked",):
            print(f"{it.id} is blocked: {it['question'] or it['blocked_reason']}\n"
                  f"Use `sdlc answer {it.id} \"...\"`, `sdlc approve {it.id}`, or `sdlc retry {it.id}`.")
            return 2
        out = ItemRun(ctx, it).execute(only_merge=(cmd == "merge"))
        print(f"\n{out.item}: {out.result} {out.message}  (${out.cost:.2f})")
        return EXIT.get(out.result, 1)
    if cmd == "run":
        outs = phases.run_loop(ctx, max_items=args.max_items, parallel=ctx.opts.parallel)
        return 2 if any(o.result == "blocked" for o in outs) else 0
    if cmd == "sync":
        for o in phases.sync_in_review(ctx):
            print(f"{o.item}: {o.result} {o.message}")
        return 0
    if cmd == "auto":
        return cmd_auto(home, ctx, args)
    if cmd == "task":
        return cmd_task(ctx, args)
    if cmd == "package":
        return cmd_package(ctx, args)
    if cmd == "accept":
        from .pipeline import queue_acceptance
        epics = args.epics or sorted({it["epic"] for it in bl.items() if it["epic"]})
        queued = 0
        for e in epics:
            open_items = [x for x in bl.items() if x["epic"] == e and not x["acceptance"]
                          and x.status not in ("done", "cancelled")]
            if open_items:
                print(f"skip '{e}': {len(open_items)} item(s) still open")
                continue
            acc = queue_acceptance(ctx, e)
            print(f"queued {acc.id} {acc.title}" if acc else f"skip '{e}': nothing delivered or already queued")
            queued += bool(acc)
        print(f"{queued} acceptance run(s) queued; `sdlc run` builds them")
        return 0
    if cmd == "approve":
        print(phases.approve(ctx, args.target, args.note, args.sha))
        return 0
    if cmd == "answer":
        print(phases.answer(ctx, args.id, args.text))
        return 0
    if cmd == "retry":
        print(phases.retry(ctx, args.id))
        return 0
    if cmd == "cancel":
        print(phases.cancel(ctx, args.id, args.reason))
        return 0
    if cmd == "ask":
        return cmd_ask(ctx, args)
    return 1


def cmd_auto(home: Path, ctx: Context, args) -> int:
    out = phases.run_intake(ctx, args.need, args.seed)
    if out.result not in ("done", "in_review"):
        hint = ("`sdlc run` resumes it." if out.result in ("paused", "limited") else
                "Resolve it with `sdlc answer` or `sdlc approve`, then run `sdlc plan` and `sdlc run`.")
        print(f"\nintake {out.item} is {out.result}: {out.message}\n{hint}")
        return EXIT.get(out.result, 1)
    created = phases.run_plan(ctx, focus="", need_confirm=False)
    if not created:
        return 2
    outs = phases.run_loop(ctx, max_items=args.max_items, parallel=ctx.opts.parallel, prior=[out])
    return 2 if any(o.result == "blocked" for o in outs) else 0


def cmd_task(ctx: Context, args) -> int:
    items, needs_arch = phases.run_triage(ctx, args.request)
    if needs_arch:
        ctx.echo("This request needs an architecture decision first; running intake.")
        out = phases.run_intake(ctx, args.request, [])
        if out.result not in ("done", "in_review"):
            print(f"\nintake {out.item} is {out.result}: {out.message}")
            return EXIT.get(out.result, 1)
        items = phases.run_plan(ctx, focus=args.request, need_confirm=False)
    if not items:
        return 2
    outs = phases.run_loop(ctx, max_items=args.max_items, parallel=ctx.opts.parallel,
                           only={it.id for it in items})
    return 2 if any(o.result == "blocked" for o in outs) else 0


def cmd_package(ctx: Context, args) -> int:
    from . import package
    if args.action == "status":
        print(package.status(ctx.project, ctx.backlog))
        return 0
    if args.action == "rollback":
        ok, msg = package.rollback(ctx, args.target_name)
        print(msg)
        return 0 if ok else 1
    targets, unknown = package.parse_targets(args.target)
    if unknown:
        print(f"error: unknown target(s) {', '.join(unknown)}; use {', '.join(package.schemas.TARGETS)}",
              file=sys.stderr)
        return 1
    return package.Campaign(ctx, targets=targets, depth=args.depth, restart=args.restart, release=args.release,
                            max_items=args.max_items).run()


def cmd_ask(ctx: Context, args) -> int:
    reg, p = ctx.registry, ctx.project
    if not reg.has(args.agent):
        print(f"unknown agent: {args.agent} (see `sdlc team`)")
        return 1
    from . import prompts
    prompt = f"{prompts.framework(p, p.root)}\n\n## Question\n{args.question}\n\nAnswer from your discipline. " \
             "You are read-only in this consultation; recommend, and name who would own any change."
    res = ctx.runner.spawn(reg.get(args.agent), prompt, role="review", cwd=p.root, add_dirs=[p.state_dir],
                           team_json=reg.team_json(args.agent) if reg.get(args.agent).is_senior else "",
                           phase=f"ask:{args.agent}")
    return 0 if res.returncode == 0 else 1


def cmd_pipeline(home: Path, args) -> int:
    from .orchestrator import Options as LegacyOptions, Orchestrator
    opts = LegacyOptions(dry_run=args.dry_run, assume_yes=args.yes, route_via_agent=args.route_via_agent,
                         only=[s.strip() for s in args.only.split(",") if s.strip()] or None,
                         repo=args.repo or None, spawn_subagents=args.spawn_subagents)
    return Orchestrator(home, opts).run(args.task)


if __name__ == "__main__":
    raise SystemExit(main())
