"""The per-item delivery loop: build -> verify -> review -> merge.

One `ItemRun` takes one backlog item from To Do to Done (or parks it):

  claim     lock the item, move it to In Progress
  workspace isolated git worktree on `<type>/<id>-<slug>`, cut from the base branch
  implement the owning senior (plus contributors) builds it; the orchestrator commits
  verify    the orchestrator runs the project's CI commands; failures go back to the
            owner as bounded fix rounds
  qa        Jummy validates user-facing items and adds acceptance tests
  review    independent read-only reviewers chosen from the diff, in parallel;
            blockers go back to their owners as bounded fix rounds; the
            merge-readiness gatekeeper runs last
  gates     anything a human must decide parks the item with a question
  merge     local merge, a merge request, or a branch left for a human

Checkpoints make a parked item resumable: after `sdlc approve` it continues at
the merge; after `sdlc answer` it rebuilds with the answer.
"""
from __future__ import annotations

import re
import textwrap
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import config, gates, gitops, memory, prompts, resilience, schemas
from .backlog import Backlog, WorkItem
from .forge import MR, Forge
from .handoffs import Handoff, RunLog
from .project import Project, TEMPLATES, now, refresh_commands
from .registry import Registry
from .runner import AgentResult, Budget, Runner

CHECKPOINTS = ("implemented", "verified", "reviewed")


class BudgetStop(Exception):
    """The run or item budget ran out mid-item; the item pauses rather than failing."""


class LimitStop(Exception):
    """The subscription's usage limit was hit; the item pauses with its work saved."""
_PRINT_LOCK = threading.Lock()


@dataclass
class Options:
    interactive: bool = False     # a human is at the terminal and may be prompted
    auto: bool = False            # accept stated defaults as recorded assumptions
    assume_yes: bool = False      # pre-approve gates whose policy is `ask`
    parallel: int = 1
    item_budget: float = 0.0
    keep_worktrees: bool = False
    wait_for_reset: bool = True   # on a usage limit, wait for the reset instead of stopping


@dataclass
class Outcome:
    item: str
    result: str                   # done | in_review | blocked | skipped | failed
    message: str = ""
    cost: float = 0.0


class Context:
    """Everything a loop step needs, shared across items in one run."""

    def __init__(self, project: Project, registry: Registry, opts: Options, *, budget: float = 0.0,
                 label: str = "", echo=print):
        self.project = project
        self.registry = registry
        self.opts = opts
        self.backlog = Backlog(project)
        self.runlog = RunLog(project.state_dir, label)
        self._echo = echo
        self.runner = Runner(project.root, home=project.home, log_dir=self.runlog.dir,
                             budget=Budget(budget), deny_extra=project.policy.get("deny_commands") or [],
                             echo=self.echo, policy=project.policy)

    def echo(self, msg: str) -> None:
        with _PRINT_LOCK:
            self._echo(msg)
        self.runlog.append_log(msg)

    def ask(self, question: str, default: str = "") -> str | None:
        """Prompt the human when one is present; None means park."""
        if not self.opts.interactive:
            return None
        with _PRINT_LOCK:
            try:
                ans = input(f"\n[human] {question}\n" + (f"  (enter for: {default})\n" if default else "") + "> ")
            except EOFError:
                return None
        return ans.strip() or default or None

    def decide_gate(self, gate: str, item: WorkItem, question: str) -> str:
        """Return approved | rejected | park for a human gate on an item."""
        if gate in (item["approved_gates"] or []):
            return "approved"
        return self.gate_policy(gate, f"{item.id}: {question}")

    def gate_policy(self, gate: str, question: str) -> str:
        """Apply the project's policy for a gate nobody has approved yet."""
        mode = self.project.gate_mode(gate)
        if mode == "auto":
            return "approved"
        if mode == "ask":
            if self.opts.assume_yes:
                return "approved"
            if self.opts.interactive:
                ans = self.ask(f"[gate:{gate}] {question}\nApprove? [y/N]")
                if ans is None:
                    return "park"
                return "approved" if ans.lower() in ("y", "yes") else "rejected"
        return "park"


def slugify(text: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:n].rstrip("-") or "work"


class ItemRun:
    def __init__(self, ctx: Context, item: WorkItem):
        self.ctx = ctx
        self.item = item
        self.p = ctx.project
        self.budget = Budget(ctx.opts.item_budget or self.p.policy.get("item_budget_usd") or 0)
        self.outcome = Outcome(item.id, "failed")
        self.ws: Path = self.p.root
        self.branch = ""
        self.base_ref = ""
        self.in_place = True
        self.verdicts: dict[str, dict] = {}
        self.review_record: list[str] = []
        self.results: dict[str, str] = {}
        self.work = self.p.work_dir(item.id)
        self._pending_hook_failure: gates.GateResult | None = None
        self._intake_result: dict = {}
        self._baseline: dict[str, bool] | None = None
        self.responses: dict[str, str] = {}
        self._diff_text = ""      # reviewer -> the author's reply to its findings

    # --- plumbing -------------------------------------------------------------------
    def echo(self, msg: str) -> None:
        self.ctx.echo(msg if msg.startswith("[") else f"[{self.item.id}] {msg}")

    def _team(self, senior: str) -> list[str]:
        agent = self.ctx.registry.agents.get(senior)
        folder = agent.discipline if agent and agent.discipline else senior
        return [a.name for a in self.ctx.registry.subagents(folder)]

    def _add_dirs(self, agent: str, role: str) -> list[Path]:
        dirs = [self.work, self.p.memory_dir, self.p.path("agents", agent)]
        if role in ("review", "triage"):
            dirs = [self.p.state_dir]
        try:
            self.p.docs_dir.relative_to(self.p.root)
        except ValueError:
            dirs.append(self.p.docs_dir)
        if agent == "dayo":
            dirs.append(TEMPLATES)
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        return dirs

    def spawn(self, agent: str, prompt: str, *, role: str, schema: dict, phase: str,
              cwd: Path | None = None) -> AgentResult:
        reg = self.ctx.registry
        a = reg.get(agent)
        h = Handoff(id=f"{self.item.id}-{self.ctx.runlog.next_seq():03d}-{agent}", frm="orchestrator", to=agent,
                    task=f"{phase}: {self.item.title}", project=self.p.name, reason=phase,
                    acceptance_criteria=self.item.acceptance_criteria, return_to="orchestrator",
                    context_paths=[str(self.work / "plan.md"), str(self.p.architecture_doc)],
                    item=self.item.id)
        self.ctx.runlog.write_handoff(h, "active")
        try:
            res = self.ctx.runner.spawn(a, prompt, role=role, cwd=cwd or self.ws, schema=schema,
                                        add_dirs=self._add_dirs(agent, role),
                                        team_json=reg.team_json(agent) if a.is_senior else "",
                                        phase=f"{self.item.id}:{phase}", item_budget=self.budget, echo=self.echo)
        except BaseException as e:
            # Lesson: an interrupted review left its packet in active/ for days after the item was done.
            self.ctx.runlog.complete_handoff(h, "BLOCKED", f"interrupted: {type(e).__name__}: {e}")
            raise
        self.outcome.cost += res.cost
        if not self.in_place:
            resilience.reap_servers(self.ws, echo=self.echo)
        if res.error == "budget exhausted":
            self.ctx.runlog.complete_handoff(h, "BLOCKED", "budget exhausted")
            raise BudgetStop()
        if res.error.startswith("usage_limit"):
            self.ctx.runlog.complete_handoff(h, "BLOCKED", res.error)
            raise LimitStop(res.error.split(":", 1)[-1].strip())
        summary = (res.structured or {}).get("summary") or res.error or res.output[-600:]
        done = res.structured is not None and res.status in config.STATUS_OK
        self.ctx.runlog.complete_handoff(h, "COMPLETED" if done else "BLOCKED", summary)
        self.ctx.runlog.record({"item": self.item.id, "phase": phase, "agent": agent, "status": res.status,
                                "verdict": res.verdict, "cost": round(res.cost, 4), "error": res.error,
                                "at": now()})
        return res

    def _park(self, reason: str, question: str = "") -> bool:
        self.item.set_status("blocked", reason, question)
        memory.append(self.p, "blocker", f"{self.item.title}: {question or reason}", ref=self.item.id)
        self.outcome.result, self.outcome.message = "blocked", question or reason
        self.echo(f"PARKED: {reason}" + (f"\n  question: {question}" if question else ""))
        return False

    def _save_wip(self, why: str) -> None:
        """Commit whatever an interrupted agent left uncommitted, so a resume builds on it."""
        if self.in_place or not self.p.is_git or not self.ws.exists():
            return
        try:
            sha = gitops.commit_all(self.ws, f"wip: {self.item.id} checkpoint at {why}\n\nRefs: {self.item.id}\n")
        except gitops.GitError:
            return
        if sha:
            self.echo(f"saved interrupted work as {sha[:10]}")

    def _checkpoint(self, name: str) -> None:
        self.item.meta["checkpoint"] = name
        self.item.save()

    # --- entry -------------------------------------------------------------------------
    def execute(self, only_merge: bool = False) -> Outcome:
        it = self.item.reload()
        bl = self.ctx.backlog
        if it.status != "todo" and not (only_merge and it.status in ("in_review", "blocked")):
            return Outcome(it.id, "skipped", f"status is {it.status}")
        unmet = bl.unmet_deps(it)
        if unmet:
            return Outcome(it.id, "skipped", f"waiting on {', '.join(unmet)}")
        if it.kind == "work" and it.owner != "dayo" and self.p.architecture_required():
            return Outcome(it.id, "skipped", "BLOCKED_BY_ARCHITECTURE: approve the architecture first")
        attempts = int(it["attempts"] or 0) + (0 if only_merge else 1)
        if attempts > int(self.p.policy["max_attempts"]):
            self._park(f"attempt limit ({self.p.policy['max_attempts']}) reached",
                       "This item keeps failing. Review the log, then `sdlc retry` or rewrite it.")
            return self.outcome
        if not bl.claim(it):
            return Outcome(it.id, "skipped", "locked by another run")
        try:
            it.meta["attempts"] = attempts
            it.set_status("in_progress", "merge" if only_merge else f"attempt {attempts}")
            self.p.save_state(current_owner=it.owner, last_updated_by="orchestrator",
                              active_work=[{"item": it.id, "owner": it.owner, "title": it.title}])
            self.echo(f"=== {it.id} {it.title} (owner {self.p.display(it.owner)}, {it.kind}) ===")
            if not self._workspace():
                return self.outcome
            cp = it["checkpoint"] if it["checkpoint"] in CHECKPOINTS and self._branch_has_work() else None
            if only_merge and cp != "reviewed":
                self._park("nothing to merge yet: the item has not passed review")
                return self.outcome
            if cp is None:
                if not (self._intake() if it.kind == "intake" else self._implement()):
                    return self.outcome
                self._checkpoint("implemented")
                cp = "implemented"
            if cp == "implemented":
                if not self._verify():
                    return self.outcome
                if it.kind == "work" and self._needs_qa() and not self._qa():
                    return self.outcome
                self._checkpoint("verified")
                cp = "verified"
            if cp == "verified":
                if not self._review():
                    return self.outcome
                self._checkpoint("reviewed")
            if not self._human_gates():
                return self.outcome
            self._merge()
            return self.outcome
        except BudgetStop:
            it.meta["attempts"] = max(0, int(it["attempts"] or 1) - 1)
            it.set_status("todo", "paused: budget reached; the next run resumes it")
            self.outcome.result, self.outcome.message = "paused", "budget reached"
            self.echo("PAUSED: budget reached")
            return self.outcome
        except LimitStop as e:
            self._save_wip("usage limit")
            it.meta["attempts"] = max(0, int(it["attempts"] or 1) - 1)
            it.set_status("todo", f"paused: usage limit ({e}); the next run resumes it")
            self.outcome.result, self.outcome.message = "limited", str(e)
            self.echo(f"PAUSED: usage limit ({e})")
            return self.outcome
        except Exception as e:  # noqa: BLE001 - a crash must park the item, not kill the loop
            self.ctx.runlog.save_output(f"{it.id}-traceback", traceback.format_exc())
            self._park(f"orchestrator error: {e}")
            return self.outcome
        finally:
            if not self.in_place and self.ws.exists():
                resilience.reap_servers(self.ws, echo=self.echo)
            bl.release(it)
            memory.write_current_state(self.p, bl)
            self.p.save_state(active_work=[], last_updated_by="orchestrator")

    # --- workspace ---------------------------------------------------------------------
    def _workspace(self) -> bool:
        p, it = self.p, self.item
        if not p.is_git:
            self.ws, self.in_place = p.root, True
            return True
        g = p.git
        if not g.get("worktrees", True):
            if not gitops.is_clean(p.root, include_untracked=False):
                return self._park("working tree has uncommitted changes; in-place mode needs a clean checkout")
            self.ws, self.in_place = p.root, True
            self.base_ref = gitops.head_sha(p.root)
            self.branch = gitops.current_branch(p.root)
            return True
        base = g.get("base_branch") or gitops.current_branch(p.root)
        self.base_ref = base
        if g.get("merge") == "mr" and gitops.remote_url(p.root, g["remote"]):
            if gitops.fetch(p.root, g["remote"], base) and gitops.ref_exists(p.root, f"{g['remote']}/{base}"):
                self.base_ref = f"{g['remote']}/{base}"
        if not gitops.ref_exists(p.root, self.base_ref):
            return self._park(f"base branch '{self.base_ref}' does not exist",
                              "Set git.base_branch in project.yaml to the branch items should merge into.")
        itype = "arch" if it.kind == "intake" else it.type
        self.branch = it["branch"] or g["branch_pattern"].format(type=itype, id=it.id, slug=slugify(it.title))
        path = p.worktree_root / it.id
        self.ws = gitops.worktree_add(p.root, path, self.branch, self.base_ref)
        self.in_place = False
        if it["branch"] != self.branch:
            it.meta["branch"] = self.branch
            it.save()
        self.echo(f"workspace {self.ws} on {self.branch} (from {self.base_ref})")
        return True

    def _branch_has_work(self) -> bool:
        if self.in_place:
            return True
        return bool(gitops.commits_since(self.ws, self.base_ref))

    def _changed(self) -> list[str]:
        if not self.p.is_git or self.in_place:
            return []
        return gitops.changed_files(self.ws, self.base_ref)

    # --- commit ------------------------------------------------------------------------
    def _commit(self, agent: str, res: AgentResult | None, kind: str = "") -> gates.GateResult | None:
        """Commit whatever the agent changed. Returns a failed gate result if a hook rejects it."""
        if not self.p.is_git:
            return None
        st = (res.structured if res else None) or {}
        ctype = kind or ("arch" if self.item.kind == "intake" else self.item.type)
        subject = (st.get("commit_subject") or self.item.title).strip().rstrip(".")
        subject = re.sub(r"^(feat|fix|chore|docs|refactor|test|infra|ci|arch|perf|build)(\([^)]*\))?:\s*", "",
                         subject, flags=re.I)[:72]
        body = textwrap.fill(" ".join(str(st.get("summary", "")).split()), 72) if st.get("summary") else ""
        trailers = [f"Refs: {self.item.id}", f"Sdlc-Agent: {agent}"] + list(self.p.git.get("commit_trailers") or [])
        msg = f"{ctype}: {subject}\n\n" + (body + "\n\n" if body else "") + "\n".join(trailers) + "\n"
        excl = [".sdlc"] if self.in_place else []
        try:
            sha = gitops.commit_all(self.ws, msg, exclude=excl)
        except gitops.GitError as e:
            return gates.GateResult("commit-hooks", "git commit (repository hooks)", False, 1, str(e)[-4000:], 0)
        if sha:
            self.echo(f"committed {sha[:10]} {ctype}: {subject}")
        return None

    # --- implement ----------------------------------------------------------------------
    def _agent_step(self, agent: str, feedback: str = "", prior: str = "", phase: str = "implement") -> AgentResult | None:
        it = self.item
        prompt = prompts.implement(self.p, it, self.ws, self.branch, self.base_ref, agent, self._team(agent),
                                   self.work, self.in_place, prior=prior, feedback=feedback)
        res = self.spawn(agent, prompt, role="impl", schema=schemas.IMPLEMENT, phase=f"{phase}:{agent}")
        st = res.structured or {}
        if res.structured is None:
            self._park(f"{agent} did not return a result ({res.error or 'no structured output'})",
                       "Check the run log; rerun with `sdlc retry` once the cause is fixed.")
            return None
        if res.status in config.STATUS_STOP:
            q = st.get("question") or "; ".join(st.get("concerns") or []) or st.get("summary", "")
            self._park(f"{agent} returned {res.status}", q)
            return None
        for c in st.get("concerns") or []:
            memory.append(self.p, "risk", c, source=agent, ref=it.id)
        self._handoffs(agent, st.get("handoffs") or [])
        return res

    def _handoffs(self, agent: str, handoffs: list[dict]) -> None:
        for h in handoffs:
            to = h.get("to")
            if to not in config.BUILD_OWNERS:
                continue
            dup = self.ctx.backlog.similar_open(h.get("title", ""))
            if dup is not None:
                # Lesson: follow-ups raised again and again became duplicate items to cancel by hand.
                dup.append("Description", f"\nAlso raised by {agent} while building {self.item.id}: {h.get('reason', '')}")
                dup.log(f"handoff from {agent} ({self.item.id}) folded in instead of a duplicate item")
                dup.save()
                self.echo(f"handoff {agent} -> {to}: folded into existing {dup.id} {dup.title}")
                continue
            new = self.ctx.backlog.create(
                title=h.get("title", "follow-up"), owner=to, type="infra" if to == "anu" else "feat",
                description=f"Raised by {agent} while building {self.item.id}: {h.get('reason', '')}",
                acceptance_criteria=h.get("acceptance_criteria") or [], depends_on=[self.item.id],
                epic=self.item["epic"] or "", requirements=self.item["requirements"] or [],
                source=f"handoff from {agent}")
            pkt = Handoff(id=f"{new.id}-from-{self.item.id}", frm=agent, to=to, task=new.title,
                          project=self.p.name, reason=h.get("reason", ""),
                          acceptance_criteria=new.acceptance_criteria, return_to="jummy", item=new.id)
            self.ctx.runlog.write_handoff(pkt, "pending")
            self.echo(f"handoff {agent} -> {to}: created {new.id} {new.title}")

    def _implement(self) -> bool:
        res = self._agent_step(self.item.owner)
        if res is None:
            return False
        fail = self._commit(self.item.owner, res)
        prior = f"- {self.item.owner}: {(res.structured or {}).get('summary', '')}"
        for c in self.item.contributors:
            if not self.ctx.registry.has(c):
                continue
            r = self._agent_step(c, prior=prior, phase="contribute")
            if r is None:
                return False
            fail = self._commit(c, r) or fail
            prior += f"\n- {c}: {(r.structured or {}).get('summary', '')}"
        if fail:
            self._pending_hook_failure = fail
            return True
        if not self.in_place and not self._branch_has_work():
            return self._park("the implementation produced no changes",
                              "Is this item already done, or does it need clearer acceptance criteria?")
        return True

    # --- intake (Dayo) -----------------------------------------------------------------
    def _intake(self) -> bool:
        it = self.item
        need = it.description
        seeds = list(it["seeds"] or [])
        brownfield = self.p.config.get("project", {}).get("type") == "brownfield"
        for rnd in range(3):
            prompt = prompts.intake(self.p, it, self.ws, need, seeds, self._team("dayo"), brownfield, it.answers)
            res = self.spawn("dayo", prompt, role="design", schema=schemas.INTAKE, phase=f"intake-{rnd + 1}")
            st = res.structured
            if st is None:
                return self._park(f"dayo did not return a result ({res.error or 'no structured output'})")
            if res.status in config.STATUS_STOP and not st.get("open_questions"):
                return self._park(f"dayo returned {res.status}", st.get("summary", ""))
            for a in st.get("assumptions") or []:
                memory.append(self.p, "assumption", a, source="dayo", ref=it.id)
            for r in st.get("risks") or []:
                memory.append(self.p, "risk", r, source="dayo", ref=it.id)
            (self.work / "intake-summary.md").write_text(st.get("summary", "") + "\n")
            if isinstance(st.get("has_ui"), bool) and st["has_ui"] != bool(self.p.config.get("ui")):
                self.p.config["ui"] = st["has_ui"]
                self.p.save()
            self._record_verification(st.get("verification_commands") or {})
            blocking = [q for q in st.get("open_questions") or [] if q.get("blocking")]
            for q in st.get("open_questions") or []:
                if not q.get("blocking") and q.get("default"):
                    memory.append(self.p, "assumption", f"{q['question']} -> {q['default']}", source="dayo", ref=it.id)
            if not blocking:
                self._intake_result = st
                self._commit("dayo", res, kind="arch")
                return True
            unresolved = []
            for q in blocking:
                ans = self.ctx.ask(f"{q['question']}\n  why: {q.get('why', '')}\n  options: "
                                   f"{'; '.join(q.get('options') or [])}", q.get("default", ""))
                if ans is None and self.ctx.opts.auto and q.get("default") and \
                        self.p.policy.get("accept_default_assumptions", True):
                    ans = q["default"]
                    memory.append(self.p, "assumption", f"{q['question']} -> {ans} (auto-accepted default)",
                                  source="orchestrator", ref=it.id)
                if ans is None:
                    unresolved.append(q)
                else:
                    it.append("Answers", f"- {q['id']}: {q['question']} -> {ans}")
            it.save()
            if unresolved:
                self._commit("dayo", res, kind="arch")
                qs = " | ".join(f"{q['id']}: {q['question']}" for q in unresolved)
                return self._park("intake needs answers before the architecture can be finalized", qs)
        return self._park("intake still has blocking questions after three rounds")

    def _record_verification(self, cmds: dict) -> None:
        # Proposed, not enforced: the commands only become the gate once the code they
        # run against exists (auto-detection adopts the real ones after the skeleton merges).
        if cmds and not self.p.config.get("commands"):
            self.p.config["commands_proposed"] = {k: v for k, v in cmds.items() if v}
            self.p.save()
            self.echo(f"verification commands proposed by the architecture: {', '.join(cmds)}")

    # --- verify ------------------------------------------------------------------------
    def _gate_results(self) -> list[gates.GateResult]:
        refresh_commands(self.p)
        changed = self._changed()
        isolated = self.p.is_git and not self.in_place
        added = gitops.added_lines(self.ws, self.base_ref) if isolated else ""
        was_clean = isolated and gitops.is_clean(self.ws, include_untracked=True)
        results = gates.run_commands(self.p, self.ws, echo=self.echo, env=self.ctx.runner.env)
        if was_clean:
            # Build outputs and caches the commands left behind must never reach a commit.
            gitops.restore_clean(self.ws)
        if isolated and self.p.policy.get("baseline_failures", "allow") == "allow" and \
                any(not r.ok for r in results):
            if self._baseline is None:
                self._baseline = gates.baseline(self.p, self.base_ref, echo=self.echo)
            gates.apply_baseline(results, self._baseline)
        pending = self._pending_hook_failure
        if pending is not None:
            results.append(pending)
            self._pending_hook_failure = None
        if self.item.kind == "intake" or self.item.owner == "dayo" or any(
                f.startswith(("docs/", str(self.p.docs_dir))) for f in changed):
            results.append(gates.em_dash_check(self.p, self.ws, changed))
        results.append(gates.secret_check(added, changed))
        if isolated:
            leaks = gates.gitleaks_check(self.ws, self.base_ref)
            if leaks is not None:
                results.append(leaks)
        return results

    def _verify(self) -> bool:
        maxr = int(self.p.policy["max_fix_rounds"])
        for rnd in range(maxr + 1):
            results = self._gate_results()
            report = gates.render_report(results)
            (self.work / "gate.md").write_text(f"# Mechanical gate ({now()})\n\n{report}\n")
            self.results["gate"] = report
            failures = [r for r in results if not r.ok]
            self.item.log("gate " + ("PASS" if not failures else "FAIL") + ": "
                          + ", ".join(f"{r.name} {'ok' if r.ok else 'failed'}" for r in results))
            self.item.save()
            if not failures:
                if (not self.p.commands and self.p.policy.get("require_gate_commands")
                        and self.item.kind == "work"):
                    return self._park("no verification commands are configured",
                                      "Add the CI commands under `commands:` in project.yaml.")
                return True
            if rnd == maxr:
                names = ", ".join(r.name for r in failures)
                return self._park(f"mechanical gate still failing after {maxr} fix rounds ({names})",
                                  "Inspect the gate log; fix the environment or the item, then `sdlc retry`.")
            by_owner: dict[str, list[gates.GateResult]] = {}
            for r in failures:
                owner = r.owner or self.item.owner
                if not self.ctx.registry.has(owner):
                    owner = self.item.owner
                by_owner.setdefault(owner, []).append(r)
            for owner, fails in by_owner.items():
                res = self._agent_step(owner, feedback=prompts.fix_gate(gates.render_failures(fails), rnd + 1),
                                       phase=f"fix-gate-{rnd + 1}")
                if res is None:
                    return False
                hook = self._commit(owner, res, kind="fix")
                if hook:
                    self._pending_hook_failure = hook
        return False

    # --- QA validation -----------------------------------------------------------------
    def _needs_qa(self) -> bool:
        mode = self.p.policy.get("qa_validation", "user_facing")
        if self.item.owner == "jummy" or not self.ctx.registry.has("jummy"):
            return False
        if mode == "always":
            return True
        if mode != "user_facing" or not self.item.user_facing:
            return False
        # Lean: a QA pass only when interface files changed, not for every item tagged user-facing.
        if self.p.policy.get("review_profile", "lean") == "lean":
            return gates.classify(self.p, self._changed()).frontend
        return True

    def _qa(self) -> bool:
        maxr = int(self.p.policy["max_review_rounds"])
        for rnd in range(maxr + 1):
            prompt = prompts.qa_validate(self.p, self.item, self.ws, self.branch, self.base_ref, self.work,
                                         self._team("jummy"), self._changed())
            res = self.spawn("jummy", prompt, role="impl", schema=schemas.REVIEW, phase=f"qa-{rnd + 1}")
            v = res.structured
            if v is None:
                return self._park(f"jummy did not return a verdict ({res.error or 'no structured output'})")
            self.verdicts["jummy"] = v
            self.review_record.append(f"jummy (QA validation) - {v.get('verdict')}: {v.get('summary', '')}")
            res.structured = {**v, "commit_subject": f"add acceptance tests for {self.item.id}"}
            hook = self._commit("jummy", res, kind="test")
            if hook:
                self._pending_hook_failure = hook
            if not self._verify():
                return False
            if v.get("verdict") != "BLOCK":
                for r in v.get("risks") or []:
                    memory.append(self.p, "risk", r, source="jummy", ref=self.item.id)
                return True
            if rnd == maxr:
                return self._park("QA validation still blocks after fix rounds", v.get("summary", ""))
            if not self._fix_findings({"jummy": v}, rnd + 1):
                return False
        return False

    # --- review ------------------------------------------------------------------------
    def _write_review_inputs(self) -> tuple[list[str], list[str]]:
        changed = self._changed()
        commits = gitops.commits_since(self.ws, self.base_ref) if (self.p.is_git and not self.in_place) else []
        self._diff_text = ""
        if self.p.is_git and not self.in_place:
            patch = gitops.diff(self.ws, self.base_ref)
            (self.work / "diff.patch").write_text(patch)
            if len(patch) <= config.INLINE_DIFF_CHARS:
                self._diff_text = patch
        (self.work / "changed.txt").write_text("\n".join(changed) + "\n")
        return changed, commits

    def _run_reviewers(self, names: list[str], changed: list[str], commits: list[str]) -> dict[str, AgentResult]:
        artifacts = None
        if self.item.kind == "intake":
            artifacts = [str(x) for x in self._intake_result.get("artifacts", [])]

        def one(name: str) -> tuple[str, AgentResult]:
            earlier = {k: v for k, v in self.verdicts.items() if k != name} if name.endswith("readiness-reviewer") else {}
            combined = (name.endswith("readiness-reviewer") and "ope-code-reviewer" not in self.verdicts
                        and "ope-code-reviewer" not in names)
            prompt = prompts.review(self.p, self.item, self.ws, self.branch, self.base_ref, name, self.work,
                                    changed, commits, self.results.get("gate", ""), earlier, artifacts,
                                    response=self.responses.get(name, ""), diff_text=self._diff_text,
                                    combined=combined)
            return name, self.spawn(name, prompt, role="review", schema=schemas.REVIEW, phase=f"review:{name}")

        width = max(1, min(4, len(names)))
        with ThreadPoolExecutor(max_workers=width) as pool:
            out = dict(pool.map(one, names))
        if not self.in_place and self.p.is_git:
            discarded = gitops.restore_clean(self.ws)
            if discarded:
                self.echo(f"WARNING: a read-only reviewer left changes behind; discarded: {discarded[:5]}")
        return out

    def _review(self) -> bool:
        changed, commits = self._write_review_inputs()
        added = gitops.added_lines(self.ws, self.base_ref) if (self.p.is_git and not self.in_place) else ""
        prof = gates.classify(self.p, changed, added)
        reviewers, final = gates.select_reviewers(self.p, self.item.kind, self.item.user_facing, prof,
                                                  self.ctx.registry.has)
        self.echo(f"reviewers: {', '.join(reviewers) or '(none)'}" + (f"; final gate: {final}" if final else ""))
        pending = list(reviewers)
        final_ok = final is None
        maxr = int(self.p.policy["max_review_rounds"])
        for rnd in range(maxr + 1):
            results = self._run_reviewers(pending, changed, commits) if pending else {}
            if not final_ok and not any(r.verdict == "BLOCK" for r in results.values()):
                results.update(self._run_reviewers([final], changed, commits))
            broken = [n for n, r in results.items() if r.structured is None]
            if broken:
                errs = "; ".join(f"{n}: {results[n].error or 'no verdict'}" for n in broken)
                return self._park(f"review could not complete ({errs})",
                                  "A reviewer failed to return a verdict; rerun with `sdlc retry`.")
            for n, r in results.items():
                self.verdicts[n] = r.structured
                self.review_record.append(f"{n} - {r.verdict}: {r.structured.get('summary', '')}")
            self.item.log("review: " + ", ".join(f"{n} {r.verdict}" for n, r in results.items()))
            self.item.save()
            blocked = {n: self.verdicts[n] for n in results if self.verdicts[n].get("verdict") == "BLOCK"}
            if final and final in results and final not in blocked:
                final_ok = True
            (self.work / "reviews.md").write_text("# Review record (role-labeled)\n\n"
                                                  + "\n".join(f"- {r}" for r in self.review_record) + "\n")
            if not blocked:
                if final_ok:
                    self._record_risks()
                    return True
                continue
            if rnd == maxr:
                summary = " | ".join(f"{n}: {v.get('summary', '')[:200]}" for n, v in blocked.items())
                return self._park(f"review blockers unresolved after {maxr} fix rounds", summary)
            human_only = all(all(f.get("owner") == "human" for f in (v.get("findings") or []) if
                                 f.get("severity") in ("blocker", "major")) and (v.get("findings") or [])
                             for v in blocked.values())
            if human_only:
                q = " | ".join(v.get("question") or v.get("summary", "") for v in blocked.values())
                return self._park("reviewers raised issues only a human can resolve", q)
            if not self._fix_findings(blocked, rnd + 1):
                return False
            if not self._verify():
                return False
            changed, commits = self._write_review_inputs()
            pending = [n for n in blocked if n != final]
            final_ok = final is None
        return False

    def _fix_findings(self, blocked: dict[str, dict], rnd: int) -> bool:
        by_owner: dict[str, list[tuple[str, dict]]] = {}
        summaries: dict[str, dict] = {}
        for reviewer, v in blocked.items():
            fs = [f for f in v.get("findings") or [] if f.get("severity") in ("blocker", "major")]
            if not fs:
                by_owner.setdefault(self.item.owner, [])
                summaries.setdefault(self.item.owner, {})[reviewer] = v.get("summary", "")
            for f in fs:
                owner = f.get("owner") if f.get("owner") in config.BUILD_OWNERS else self.item.owner
                if not self.ctx.registry.has(owner):
                    owner = self.item.owner
                by_owner.setdefault(owner, []).append((reviewer, f))
        for owner, findings in by_owner.items():
            res = self._agent_step(owner, feedback=prompts.fix_review(findings, summaries.get(owner, {}), rnd),
                                   phase=f"fix-review-{rnd}")
            if res is None:
                return False
            st = res.structured or {}
            reply = f"{owner}: {st.get('summary', '')}"
            if st.get("concerns"):
                reply += " Disputed or open: " + "; ".join(st["concerns"])
            for reviewer in {r for r, _ in findings} | set(summaries.get(owner, {})):
                self.responses[reviewer] = (self.responses.get(reviewer, "") + "\n" + reply).strip()
            hook = self._commit(owner, res, kind="fix")
            if hook:
                self._pending_hook_failure = hook
        return True

    def _record_risks(self) -> None:
        for n, v in self.verdicts.items():
            if v.get("verdict") == "PASS_WITH_RISKS" and n != "tayo":
                for r in v.get("risks") or [v.get("summary", "")]:
                    memory.append(self.p, "risk", r, source=n, ref=self.item.id)

    # --- human gates -------------------------------------------------------------------
    def _human_gates(self) -> bool:
        it = self.item
        needed: list[tuple[str, str]] = []
        if it.kind == "intake":
            summary = self._intake_result.get("summary", "")
            saved = self.work / "intake-summary.md"
            if not summary and saved.exists():
                summary = saved.read_text()
            needed.append(("architecture", f"Approve the architecture? Docs on branch {self.branch or 'current'}"
                                           f" at {self.ws}. Summary: {summary[:1500]}"))
        for n, v in self.verdicts.items():
            g = v.get("human_gate") or "none"
            if g != "none":
                needed.append((g, f"{n}: {v.get('question') or v.get('summary', '')}"))
            if n == "tayo" and v.get("verdict") == "PASS_WITH_RISKS":
                needed.append(("accepted_security_risk",
                               "Accept these security risks? " + "; ".join(v.get("risks") or [v.get("summary", "")])))
        merged: dict[str, str] = {}
        for gate, question in needed:
            merged[gate] = (merged[gate] + " | " + question) if gate in merged else question
        needed = list(merged.items())
        parked = []
        for gate, question in needed:
            decision = self.ctx.decide_gate(gate, it, question)
            if decision == "approved":
                approved = list(it["approved_gates"] or [])
                if gate not in approved:
                    approved.append(gate)
                    it.meta["approved_gates"] = approved
                memory.append(self.p, "decision", f"gate {gate} approved for {it.title}",
                              source="human" if self.ctx.opts.interactive else "policy", ref=it.id)
                if gate == "architecture":
                    self.p.approvals["architecture"] = "approved"
                    self.p.save()
            elif decision == "rejected":
                it.meta.pop("checkpoint", None)
                it.save()
                return self._park(f"gate {gate} rejected", "Give direction with `sdlc answer "
                                  f"{it.id} \"...\"`; the item rebuilds with it.")
            else:
                parked.append((gate, question))
        it.save()
        if parked:
            it.meta["pending_gates"] = [g for g, _ in parked]
            it.save()
            q = " | ".join(f"[{g}] {q}" for g, q in parked)
            return self._park("waiting for human approval: " + ", ".join(g for g, _ in parked),
                              q + f"  ->  approve with `sdlc approve {it.id}`, or redirect with `sdlc answer {it.id} \"...\"`")
        it.meta.pop("pending_gates", None)
        it.save()
        return True

    # --- merge -------------------------------------------------------------------------
    def _record_text(self) -> str:
        if self.review_record:
            return "\n".join(f"- {r}" for r in self.review_record)
        saved = self.work / "reviews.md"
        if saved.exists():
            lines = [ln for ln in saved.read_text().splitlines() if ln.startswith("- ")]
            if lines:
                return "\n".join(lines)
        return "- (no reviews recorded)"

    def _gate_text(self) -> str:
        if self.results.get("gate"):
            return self.results["gate"]
        saved = self.work / "gate.md"
        return saved.read_text().split("\n", 2)[-1].strip() if saved.exists() else "not run"

    def _merge(self) -> None:
        p, it, g = self.p, self.item, self.p.git
        if not p.is_git or self.in_place:
            return self._done("committed in place" if p.is_git else "completed (not a git repository)")
        mode = g.get("merge", "local")
        if mode == "none":
            return self._in_review(f"branch {self.branch} passed all gates; ready for a human to merge")
        if not self._sync_base():
            return
        msg = (f"Merge {it.id}: {it.title}\n\nRefs: {it.id}\n\nReviews:\n{self._record_text()}\n"
               f"\nGate:\n{self._gate_text()}\n")
        if mode == "local":
            ok, detail = gitops.merge_into_base(p.root, g["base_branch"] or self.base_ref, self.branch, msg,
                                                p.worktree_root / "_integration")
            if ok:
                return self._done(f"merged into {g['base_branch'] or self.base_ref} ({detail[:10]})")
            return self._in_review(f"local merge deferred: {detail}")
        self._merge_request(msg)

    def _sync_base(self) -> bool:
        g = self.p.git
        ref = g.get("base_branch") or self.base_ref
        if g.get("merge") == "mr" and gitops.remote_url(self.p.root, g["remote"]):
            gitops.fetch(self.p.root, g["remote"], ref)
            if gitops.ref_exists(self.p.root, f"{g['remote']}/{ref}"):
                ref = f"{g['remote']}/{ref}"
        if gitops.is_ancestor(self.ws, ref, "HEAD"):
            return True
        self.echo(f"bringing {self.branch} up to date with {ref}")
        ok, conflicts = gitops.merge_in(self.ws, ref, f"Merge {ref} into {self.branch}")
        if not ok:
            if not conflicts:
                gitops.abort_merge(self.ws)
                return self._park(f"could not merge {ref} into the branch")
            res = self._agent_step(self.item.owner, feedback=prompts.resolve_conflict(ref, conflicts),
                                   phase="resolve-conflict")
            left = gitops.git(["diff", "--name-only", "--diff-filter=U"], self.ws, check=False)
            if res is None or left.strip() or self._has_markers(conflicts):
                gitops.abort_merge(self.ws)
                if res is not None:
                    return self._park("merge conflicts with the base branch could not be resolved", left)
                return False
            gitops.git(["add", "-A"], self.ws)
            gitops.git(["commit", "-q", "--no-edit"], self.ws)
        return self._verify()

    def _has_markers(self, files: list[str]) -> bool:
        for f in files:
            try:
                text = (self.ws / f).read_text(errors="ignore")
            except OSError:
                continue
            if re.search(r"^(<{7}|>{7}) ", text, re.M):
                return True
        return False

    def _merge_request(self, msg: str) -> None:
        p, it, g = self.p, self.item, self.p.git
        ok, out = gitops.push(self.ws, g["remote"], self.branch)
        if not ok:
            return self._in_review(f"push failed: {out[-400:]}")
        fg = Forge.for_remote(gitops.remote_url(p.root, g["remote"]), self.ws)
        if fg is None:
            return self._in_review(f"branch {self.branch} pushed; no forge CLI to open the merge request")
        mr = MR(str(it["mr"]).split("|")[0], str(it["mr"]).split("|")[-1]) if it["mr"] else None
        if mr is None:
            body = self._mr_body()
            mr, out = fg.create(self.branch, g["base_branch"], f"{it.id}: {it.title}", body,
                                bool(g.get("delete_branch", True)))
            if mr is None:
                return self._in_review(f"branch pushed, merge request not created: {out[-400:]}")
            it.meta["mr"] = f"{mr.id}|{mr.url}"
            it.save()
            fg.comment(mr, "sdlc review record (role-labeled)\n\n" + self._record_text())
            self.echo(f"merge request {mr.url}")
        if not g.get("auto_merge"):
            return self._in_review(f"merge request open for a human to merge: {mr.url}")
        sha = gitops.head_sha(self.ws)
        ok, out = fg.merge(mr, sha, bool(g.get("delete_branch", True)))
        state = fg.state(mr)
        if state == "merged":
            return self._done(f"merged through {mr.url}")
        if ok:
            return self._in_review(f"auto-merge queued behind CI: {mr.url}")
        return self._in_review(f"merge request open; merge not possible yet: {out[-300:]}")

    def _mr_body(self) -> str:
        it = self.item
        ac = "\n".join(f"- {c}" for c in it.acceptance_criteria) or "- (none recorded)"
        return f"""## Summary
{it.description}

## Work item
{it.id}: {it.title}. Requirements: {', '.join(it['requirements'] or []) or 'n/a'}.

## Acceptance criteria
{ac}

## Verification (mechanical gate, run by the orchestrator)
{self._gate_text()}

## Review (role-labeled)
{self._record_text()}

## Risk and rollback
Revert the merge commit of this request. Anything stateful is called out in the review record above.

---
Built and reviewed by the sdlc delivery loop. Merges only through this request, pinned to the reviewed commit.
"""

    def _in_review(self, reason: str) -> None:
        self.item.set_status("in_review", reason)
        self.outcome.result, self.outcome.message = "in_review", reason
        self.echo(f"IN REVIEW: {reason}")

    def _done(self, detail: str) -> None:
        it = self.item
        it.meta.pop("checkpoint", None)
        it.meta.pop("pending_gates", None)
        it.set_status("done", detail)
        memory.append(self.p, "decision", f"{it.title}: {detail}", source="orchestrator", ref=it.id)
        self.outcome.result, self.outcome.message = "done", detail
        self.echo(f"DONE: {detail}")
        cleanup(self.p, it, merged=True, keep=self.ctx.opts.keep_worktrees)
        self._queue_epic_acceptance()

    def _queue_epic_acceptance(self) -> None:
        """When the last item of an epic merges, queue one end-to-end acceptance run of it.

        Lesson: items passed their gates while the running app was broken, because QA ran
        against mocks and every "not executed in a real browser" risk was accepted. One
        real run per epic catches what per-item mocks cannot, for one spawn."""
        epic, it = self.item["epic"], self.item
        if not epic or it["acceptance"] or not self.p.policy.get("epic_acceptance", True):
            return
        peers = [x for x in self.ctx.backlog.items() if x["epic"] == epic and not x["acceptance"]]
        if any(x.status not in ("done", "cancelled") for x in peers):
            return
        if all(x["package"] for x in peers):
            # A packaging campaign retests its own items in its next live test round.
            return
        acc = queue_acceptance(self.ctx, epic, source=f"epic acceptance after {it.id}")
        if acc is not None:
            self.echo(f"epic '{epic}' complete: queued {acc.id} {acc.title}")

def queue_acceptance(ctx: Context, epic: str, source: str = "sdlc accept") -> WorkItem | None:
    """Queue one Jummy acceptance run that drives the running app through every journey an
    epic delivered. Returns None when the epic has nothing delivered or already has one queued."""
    if not ctx.registry.has("jummy"):
        return None
    peers = [x for x in ctx.backlog.items() if x["epic"] == epic]
    if any(x["acceptance"] and x.status in ("todo", "in_progress", "blocked") for x in peers):
        return None
    delivered = [x for x in peers if x.status == "done" and x.kind == "work" and not x["acceptance"]]
    if not delivered:
        return None
    acc = ctx.backlog.create(
        title=f"Acceptance: {epic}", owner="jummy", type="test", epic=epic, priority=1,
        description=("Drive the running application end to end through every journey this epic delivered, "
                     "as a customer would, in a real browser or runtime with real assets. Unit tests against "
                     "mocks do not count. Add or extend the project's end-to-end tests for these journeys. "
                     "Report every defect as a handoff to its owner with exact steps."),
        acceptance_criteria=[f"The journey from {x.id} ({x.title}) works in the running app." for x in delivered]
        + ["Every defect found is handed off with reproduction steps."],
        source=source)
    acc.meta["acceptance"] = True
    acc.save()
    return acc


def cleanup(project: Project, item: WorkItem, merged: bool, keep: bool = False) -> None:
    if not project.is_git or keep:
        return
    path = project.worktree_root / item.id
    if path.exists():
        gitops.worktree_remove(project.root, path)
    g = project.git
    if merged and g.get("delete_branch", True) and item["branch"] and g.get("merge") in ("local", "mr"):
        gitops.delete_branch(project.root, item["branch"])
