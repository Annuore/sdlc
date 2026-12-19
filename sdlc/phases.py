"""The loop's phases, composed from items: intake, plan, triage, run, auto.

  intake  requirements + design, as a Dayo item that is reviewed and approved
  plan    decompose the design into backlog items with testable criteria
  triage  turn an ad-hoc request into items (the requirements step for one task)
  run     burn the backlog down autonomously, parking what needs a human
  auto    intake -> plan -> run in one command

Everything the phases decide is written to the backlog and memory, so each phase
can also be run on its own, days apart.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, gitops, memory, prompts, resilience, schemas
from .backlog import LABELS, WorkItem
from .forge import MR, Forge
from .pipeline import Context, ItemRun, Outcome, cleanup
from .project import now


# ---------------------------------------------------------------------------
# Intake
# ---------------------------------------------------------------------------

def create_intake(ctx: Context, need: str, seeds: list[str]) -> WorkItem:
    title = "Requirements and architecture: " + " ".join(need.split())[:80]
    item = ctx.backlog.create(title=title, owner="dayo", type="docs", kind="intake", description=need,
                              acceptance_criteria=[
                                  "Requirements carry stable IDs and testable acceptance expectations.",
                                  "Architecture, interface contracts, and ADRs cover every decision the need implies.",
                                  "Independent requirements and architecture reviews pass.",
                                  "No em dash in any Dayo artifact.",
                                  "A human approved the architecture direction."],
                              priority=1, source="sdlc intake")
    if seeds:
        item.meta["seeds"] = [str(Path(s).expanduser().resolve()) for s in seeds]
        item.save()
    ctx.project.set_phase("requirements", "dayo")
    return item


def run_intake(ctx: Context, need: str, seeds: list[str]) -> Outcome:
    item = create_intake(ctx, need, seeds)
    ctx.echo(f"intake item {item.id} created")
    out = ItemRun(ctx, item).execute()
    if out.result == "done":
        ctx.project.set_phase("planning", "dayo")
    return out


def latest_intake(ctx: Context) -> WorkItem | None:
    items = [it for it in ctx.backlog.items() if it.kind == "intake" and it.status != "cancelled"]
    return items[-1] if items else None


def design_dir(ctx: Context) -> tuple[Path, str]:
    """Where planning should read the design: the base checkout once the latest
    intake merged, or that intake's worktree while it is still under review."""
    p = ctx.project
    it = latest_intake(ctx)
    if it and it.status != "done" and p.is_git:
        wt = p.worktree_root / it.id
        if wt.exists():
            try:
                return wt / p.docs_dir.relative_to(p.root), it.id
            except ValueError:
                return p.docs_dir, it.id
    return p.docs_dir, (it.id if it and it.status != "done" else "")


# ---------------------------------------------------------------------------
# Plan and triage
# ---------------------------------------------------------------------------

def _backlog_summary(ctx: Context) -> str:
    return "\n".join(f"- {it.id} [{LABELS[it.status]}] {it.title} (owner {it.owner})"
                     for it in ctx.backlog.items())


def _validate_plan(ctx: Context, data: dict) -> list[str]:
    errors = []
    keys = {i.get("key") for i in data.get("items") or []}
    existing = {it.id.upper() for it in ctx.backlog.items()}
    for i in data.get("items") or []:
        if i.get("owner") not in config.BUILD_OWNERS or not ctx.registry.has(i.get("owner", "")):
            errors.append(f"{i.get('key')}: owner '{i.get('owner')}' is not an available builder")
        if not i.get("acceptance_criteria"):
            errors.append(f"{i.get('key')}: no acceptance criteria")
        for d in i.get("depends_on") or []:
            if d not in keys and d.upper() not in existing:
                errors.append(f"{i.get('key')}: depends on unknown '{d}'")
    graph = {i["key"]: [d for d in i.get("depends_on") or [] if d in keys] for i in data.get("items") or []}
    seen, stack = set(), set()

    def cyclic(k: str) -> bool:
        if k in stack:
            return True
        if k in seen:
            return False
        seen.add(k)
        stack.add(k)
        bad = any(cyclic(d) for d in graph.get(k, []))
        stack.discard(k)
        return bad
    if any(cyclic(k) for k in graph):
        errors.append("dependency cycle in the plan")
    return errors


def _show_plan(ctx: Context, data: dict) -> None:
    ctx.echo(f"\nPLAN: {data.get('summary', '')}")
    for i in data.get("items") or []:
        deps = f" <- {', '.join(i.get('depends_on') or [])}" if i.get("depends_on") else ""
        ctx.echo(f"  {i['key']}: [{i['owner']}/{i['type']}] {i['title']} (p{i.get('priority', 3)}){deps}")
        for c in i.get("acceptance_criteria") or []:
            ctx.echo(f"      - {c}")
    for a in data.get("amend") or []:
        ctx.echo(f"  amend {a['id']}: {'cancel' if a.get('cancel') else 'update'} ({a.get('reason', '')})")


def write_plan(ctx: Context, data: dict, extra_deps: list[str] | None = None, source: str = "plan") -> list[WorkItem]:
    created: dict[str, WorkItem] = {}
    items = data.get("items") or []
    for i in list(items):
        dup = ctx.backlog.similar_open(i["title"])
        if dup is not None:
            dup.append("Description", f"\nPlanned again ({source}): {i.get('description', '')}")
            dup.log(f"duplicate plan item '{i['title']}' folded in")
            dup.save()
            created[i["key"]] = dup
            ctx.echo(f"plan item '{i['title']}' duplicates {dup.id}; folded in")
            items.remove(i)
    for i in items:
        it = ctx.backlog.create(title=i["title"], owner=i["owner"], type=i.get("type", "feat"),
                                description=i.get("description", ""),
                                acceptance_criteria=i.get("acceptance_criteria") or [],
                                requirements=i.get("requirements") or [], epic=i.get("epic", ""),
                                priority=int(i.get("priority") or 3), user_facing=bool(i.get("user_facing")),
                                contributors=[c for c in i.get("contributors") or [] if c in config.BUILD_OWNERS],
                                source=source)
        created[i["key"]] = it
    for i in items:
        it = created[i["key"]]
        deps = [created[d].id if d in created else d.upper() for d in i.get("depends_on") or []]
        deps = [d for d in deps if d != it.id]
        it.meta["depends_on"] = sorted(set(deps + list(extra_deps or [])))
        it.save()
    for a in data.get("amend") or []:
        old = ctx.backlog.get(a["id"])
        if old is None or old.status not in ("todo", "blocked"):
            continue
        if a.get("cancel"):
            old.set_status("cancelled", a.get("reason", "cancelled by plan"))
            continue
        if a.get("acceptance_criteria"):
            old.set_ac(a["acceptance_criteria"])
        if a.get("description"):
            old.sections["Description"] = a["description"]
        old.log(f"amended by plan: {a.get('reason', '')}")
        old.save()
    for q in data.get("open_questions") or []:
        memory.append(ctx.project, "blocker", f"plan question {q.get('id')}: {q.get('question')}", source="dayo")
    return list(created.values())


def run_plan(ctx: Context, focus: str = "", need_confirm: bool = True) -> list[WorkItem]:
    p = ctx.project
    ddir, pending_intake = design_dir(ctx)
    if not any((ddir / d).exists() for d in ("requirements", "architecture")) and not focus:
        ctx.echo(f"No design found under {ddir}. Run `sdlc intake \"<need>\"` first, or give a focus.")
        return []
    greenfield = p.config.get("project", {}).get("type") == "greenfield"
    dayo = ctx.registry.get("dayo")
    team = [a.name for a in ctx.registry.subagents("dayo")]
    prompt = prompts.plan(p, ddir, focus, _backlog_summary(ctx), team, greenfield, pending_intake)
    data = None
    for attempt in range(2):
        res = ctx.runner.spawn(dayo, prompt, role="review", schema=schemas.PLAN, cwd=_planning_dir(p),
                               add_dirs=[p.root, p.state_dir, ddir], team_json=ctx.registry.team_json("dayo"),
                               phase="plan")
        data = res.structured
        if data is None:
            ctx.echo(f"planning failed: {res.error or 'no structured result'}")
            return []
        errors = _validate_plan(ctx, data)
        review = _review_plan(ctx, data, ddir) if not errors else None
        if not errors and (review is None or review.get("verdict") != "BLOCK"):
            break
        issues = errors + [f"[{f.get('severity')}] {f.get('issue')}" for f in (review or {}).get("findings") or []]
        if attempt == 1:
            ctx.echo("the plan still has problems after revision:\n  " + "\n  ".join(issues))
            break
        ctx.echo("revising the plan:\n  " + "\n  ".join(issues))
        prompt += "\n\n## Revise: the previous plan had these problems\n" + "\n".join(f"- {x}" for x in issues)
    if not data or not data.get("items") and not data.get("amend"):
        ctx.echo("the plan produced no items")
        return []
    _show_plan(ctx, data)
    if need_confirm and ctx.opts.interactive and not ctx.opts.auto:
        ans = ctx.ask("Create these backlog items? [Y/n]", "y")
        if ans is None or ans.lower() not in ("y", "yes"):
            ctx.echo("plan discarded")
            return []
    created = write_plan(ctx, data, extra_deps=[pending_intake] if pending_intake else None)
    p.set_phase("implementation", "ope")
    memory.write_current_state(p, ctx.backlog)
    ctx.echo(f"created {len(created)} items: {', '.join(i.id for i in created)}")
    return created


def _review_plan(ctx: Context, data: dict, ddir: Path) -> dict | None:
    """Independent check that every item's criteria are testable before the loop builds them."""
    if not ctx.registry.has("dayo-requirements-reviewer"):
        return None
    reviewer = ctx.registry.get("dayo-requirements-reviewer")
    lines = []
    for i in data.get("items") or []:
        lines.append(f"### {i['key']}: {i['title']} ({i['owner']})\n{i.get('description', '')}\n"
                     + "\n".join(f"- {c}" for c in i.get("acceptance_criteria") or []))
    prompt = (f"# Review a proposed backlog: {ctx.project.name}\n\n{prompts.framework(ctx.project, ddir)}\n\n"
              f"Design: {ddir}\n\n## Proposed items\n" + "\n\n".join(lines) +
              "\n\n## Your focus\nIs every acceptance criterion concrete and testable? Does each item trace to a "
              "requirement? Is anything the design requires missing, or anything invented? BLOCK only for "
              "untestable criteria, invented scope, or a missing piece the design clearly requires.")
    res = ctx.runner.spawn(reviewer, prompt, role="review", schema=schemas.REVIEW, cwd=_planning_dir(ctx.project),
                           add_dirs=[ctx.project.root, ctx.project.state_dir, ddir], phase="plan-review")
    return res.structured


def _planning_dir(p) -> Path:
    """Where triage and planning agents run. Not the project root: Claude Code files a session
    under its working directory, and these used to fill the user's own session list."""
    return p.work_dir("_planning")


def run_triage(ctx: Context, request: str) -> tuple[list[WorkItem], bool]:
    p = ctx.project
    name = "dayo-requirements-analyst" if ctx.registry.has("dayo-requirements-analyst") else "dayo"
    res = ctx.runner.spawn(ctx.registry.get(name), prompts.triage(p, request), role="triage",
                           schema=schemas.PLAN, cwd=_planning_dir(p), add_dirs=[p.root, p.state_dir],
                           phase="triage")
    data = res.structured
    if data is None:
        ctx.echo(f"triage failed: {res.error or 'no structured result'}")
        return [], False
    if data.get("needs_architecture"):
        return [], True
    errors = _validate_plan(ctx, data)
    if errors:
        ctx.echo("triage produced an invalid plan:\n  " + "\n  ".join(errors))
        return [], False
    _show_plan(ctx, data)
    return write_plan(ctx, data, source="sdlc task"), False


# ---------------------------------------------------------------------------
# Run (autonomous burndown)
# ---------------------------------------------------------------------------

def sync_in_review(ctx: Context) -> list[Outcome]:
    """Reconcile items waiting on a merge: forge state for merge requests, a retry for
    local merges that were deferred."""
    p = ctx.project
    outs = []
    for it in ctx.backlog.items():
        if it.status != "in_review":
            continue
        if it["mr"] and p.is_git:
            fg = Forge.for_remote(gitops.remote_url(p.root, p.git["remote"]), p.root)
            if fg is None:
                continue
            mid, _, url = str(it["mr"]).partition("|")
            state = fg.state(MR(mid, url))
            if state == "merged":
                it.meta.pop("checkpoint", None)
                it.set_status("done", f"merged through {url}")
                memory.append(p, "decision", f"{it.title}: merged through {url}", ref=it.id)
                cleanup(p, it, merged=True)
                outs.append(Outcome(it.id, "done", "merge request merged"))
            elif state == "closed":
                it.set_status("blocked", "merge request closed without merging",
                              "Reopen the merge request or `sdlc answer` with new direction.")
                outs.append(Outcome(it.id, "blocked", "merge request closed"))
        elif p.git.get("merge") == "local" and it["checkpoint"] == "reviewed":
            it.set_status("todo", "retrying the deferred local merge")
            out = ItemRun(ctx, it).execute(only_merge=True)
            outs.append(out)
    return outs


def run_loop(ctx: Context, *, max_items: int = 0, parallel: int = 1, only: set[str] | None = None,
             prior: list[Outcome] | None = None) -> list[Outcome]:
    p = ctx.project
    k = int(p.policy["max_consecutive_failures"])
    ctx.runlog.reconcile(ctx.backlog)
    outcomes = list(prior or []) + sync_in_review(ctx)
    tried: set[str] = set()
    consecutive = 0
    stop = ""
    while True:
        if ctx.runner.budget.exhausted():
            stop = f"budget of ${ctx.runner.budget.cap:.2f} reached"
            break
        ready = [it for it in ctx.backlog.ready() if it.id not in tried]
        if only is not None:
            grown = {it.id for it in ctx.backlog.items() if set(it.depends_on) & only}
            only |= grown
            ready = [it for it in ready if it.id in only]
        if p.architecture_required():
            ready = [it for it in ready if it.owner == "dayo" or it.kind == "intake"]
            if not ready:
                stop = "BLOCKED_BY_ARCHITECTURE: approve the architecture (`sdlc approve architecture`)"
                break
        if not ready:
            stop = "no ready items"
            break
        room = max_items - len([o for o in outcomes if o.result != "skipped"]) if max_items else len(ready)
        if room <= 0:
            stop = f"item limit ({max_items}) reached"
            break
        batch = ready[:max(1, min(parallel, room))]
        tried |= {it.id for it in batch}
        if len(batch) == 1:
            results = [ItemRun(ctx, batch[0]).execute()]
        else:
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                results = list(pool.map(lambda it: ItemRun(ctx, it).execute(), batch))
        limited = [o for o in results if o.result == "limited"]
        for o in results:
            outcomes.append(o)
            if o.result in ("blocked", "failed"):
                consecutive += 1
            elif o.result in ("done", "in_review"):
                consecutive = 0
        if limited:
            # Lesson: a session limit used to park every item it touched for a manual retry.
            wait = ctx.opts.wait_for_reset and p.policy.get("on_usage_limit", "wait") == "wait"
            if not wait or not resilience.wait_for_reset(limited[0].message, ctx.runner.probe, echo=ctx.echo,
                                                         max_hours=float(p.policy.get("max_limit_wait_hours", 12))):
                stop = f"usage limit reached ({limited[0].message}); `sdlc run` resumes the paused items"
                break
            tried -= {o.item for o in limited}
            continue
        if consecutive >= k:
            stop = f"{consecutive} items in a row were parked; something systemic needs a human"
            break
    ctx.echo(f"\nloop stopped: {stop}")
    ctx.runlog.reconcile(ctx.backlog)
    write_summary(ctx, outcomes, stop)
    return outcomes


def write_summary(ctx: Context, outcomes: list[Outcome], stop: str) -> str:
    p = ctx.project
    lines = [f"# sdlc run summary: {p.name}", "", f"Finished {now()}. Stopped because: {stop}.",
             f"Spend: ${ctx.runner.budget.spent:.2f}", "", "## Items"]
    for o in outcomes:
        if o.result == "skipped":
            continue
        lines.append(f"- {o.item} -> {o.result}: {o.message} (${o.cost:.2f})")
    blocked = [it for it in ctx.backlog.items() if it.status == "blocked"]
    if blocked:
        lines += ["", "## Waiting on a human"]
        for it in blocked:
            lines.append(f"- {it.id} {it.title}: {it['question'] or it['blocked_reason']}")
    text = "\n".join(lines) + "\n"
    (ctx.runlog.dir / "summary.md").write_text(text)
    p.save_state(last_run=str(ctx.runlog.dir), last_run_stop=stop, last_updated_by="orchestrator")
    memory.write_current_state(p, ctx.backlog, note=f"{stop}; see {ctx.runlog.dir / 'summary.md'}")
    ctx.echo("\n" + text)
    return text


# ---------------------------------------------------------------------------
# Human actions
# ---------------------------------------------------------------------------

def approve(ctx: Context, target: str, note: str = "", sha: str = "") -> str:
    p = ctx.project
    if target.lower() == "package":
        from . import package
        return package.approve(ctx, note, sha)
    if target.lower() == "architecture":
        it = latest_intake(ctx)
        p.approvals["architecture"] = "approved"
        p.save()
        memory.append(p, "decision", f"architecture approved. {note}", source="human")
        if it and it.status == "blocked" and "architecture" in (it["pending_gates"] or []):
            target = it.id
        else:
            return "architecture approved"
    it = ctx.backlog.get(target)
    if it is None:
        return f"no item {target}"
    gates_ = list(it["pending_gates"] or [])
    approved = list(it["approved_gates"] or [])
    for g in gates_:
        if g not in approved:
            approved.append(g)
    it.meta["approved_gates"] = approved
    it.meta.pop("pending_gates", None)
    if "architecture" in gates_:
        p.approvals["architecture"] = "approved"
        p.save()
    if note:
        it.append("Answers", f"- {now()} approval note: {note}")
    it.meta["attempts"] = max(0, int(it["attempts"] or 1) - 1)
    it.set_status("todo", f"approved by a human: {', '.join(gates_) or 'resume'}")
    memory.resolve_blocker(p, it.id, f"approved {', '.join(gates_) or ''} {note}".strip())
    return f"{it.id} approved ({', '.join(gates_) or 'no pending gates'}); it resumes at the merge on the next run"


def answer(ctx: Context, target: str, text: str) -> str:
    if target.lower() == "package":
        from . import package
        return package.answer(ctx, text)
    it = ctx.backlog.get(target)
    if it is None:
        return f"no item {target}"
    it.append("Answers", f"- {now()}: {text}")
    if it["pending_gates"] or it.kind != "intake":
        it.meta.pop("checkpoint", None)
    it.meta.pop("pending_gates", None)
    it.meta["attempts"] = max(0, int(it["attempts"] or 1) - 1)
    it.set_status("todo", "answered by a human")
    memory.resolve_blocker(ctx.project, it.id, text)
    return f"{it.id} answered; it rebuilds with your answer on the next run"


def retry(ctx: Context, target: str) -> str:
    it = ctx.backlog.get(target)
    if it is None:
        return f"no item {target}"
    it.meta["attempts"] = 0
    it.set_status("todo", "retry requested")
    return f"{it.id} queued again (checkpoint: {it['checkpoint'] or 'none'})"


def cancel(ctx: Context, target: str, reason: str) -> str:
    it = ctx.backlog.get(target)
    if it is None:
        return f"no item {target}"
    it.set_status("cancelled", reason or "cancelled by a human")
    cleanup(ctx.project, it, merged=False)
    return f"{it.id} cancelled"
