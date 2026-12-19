"""Legacy per-feature pipeline (`sdlc pipeline`): seniors in sequence, no git.

Kept for compatibility. The delivery loop (`sdlc task`, `sdlc run`) replaces it:
it adds requirements, a backlog, worktrees, a mechanical gate, review fix rounds,
and merges.


The orchestrator itself spawns nothing but the agents named in the plan. Each
senior process natively delegates to its own discipline subagents through the
Claude Code Task mechanism, so the full process tree is: orchestrator ->
senior process -> subagent processes.
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from pathlib import Path

from . import config, router
from .handoffs import Handoff, RunLog
from .registry import Registry
from .runner import Runner, AgentResult


@dataclass
class Options:
    dry_run: bool = False
    assume_yes: bool = False        # auto-pass human gates (unattended)
    route_via_agent: bool = False
    only: list[str] | None = None   # restrict the plan to these agents
    repo: str | None = None         # subdir to run in (e.g. "backend")
    spawn_subagents: bool = False   # expand each senior into real subagent processes


class Orchestrator:
    def __init__(self, root: Path, opts: Options, echo=print):
        self.root = root
        self.opts = opts
        self.echo = echo
        self.registry = Registry.load(root)
        cwd = root / opts.repo if opts.repo else root
        self.log = RunLog(root / ".sdlc", "pipeline")
        self.runner = Runner(cwd, dry_run=opts.dry_run, echo=echo, home=root)

    def _gate(self, name: str) -> bool:
        """Human approval gate. Auto-pass under --yes or --dry-run."""
        if self.opts.assume_yes or self.opts.dry_run:
            self.echo(f"[gate:{name}] auto-approved ({'dry-run' if self.opts.dry_run else '--yes'})")
            return True
        try:
            ans = input(f"[gate:{name}] approve and continue? [y/N] ").strip().lower()
        except EOFError:
            self.echo(f"[gate:{name}] no TTY; halting. Re-run with --yes to auto-approve.")
            return False
        return ans in ("y", "yes")

    def run(self, task: str) -> int:
        if self.opts.route_via_agent and not self.opts.dry_run:
            plan = router.agent_plan(task, self.runner, self.registry)
        else:
            plan = router.keyword_plan(task)
        if self.opts.only:
            plan.steps = [s for s in plan.steps if s in self.opts.only] or plan.steps

        self.echo("=" * 68)
        self.echo(f"TASK: {task}")
        self.echo(f"PLAN: {' -> '.join(plan.steps)}   (primary={plan.primary})")
        self.echo(f"WHY : {plan.rationale}")
        self.echo("=" * 68)

        upstream = ""
        for i, name in enumerate(plan.steps):
            agent = self.registry.get(name)

            # Architecture human gate after Dayo on greenfield/major work.
            h = Handoff(
                id=f"{i:02d}-{name}",
                frm=plan.steps[i - 1] if i else "orchestrator",
                to=name,
                task=task,
                context=upstream,
                acceptance_criteria=self._criteria(name, plan),
                return_to=plan.steps[i - 1] if i else "human",
            )
            self.log.write_handoff(h)
            res = self._run_step(agent, h, task, plan, i)
            self.log.save_output(f"{i:02d}-{name}", res.output)
            self.log.record({"step": i, "agent": name, "status": res.status,
                             "returncode": res.returncode})

            if res.status in config.STATUS_STOP or res.status == "UNKNOWN" \
                    or re.search(r"\bBLOCK\b", res.output[-2000:]):
                self.echo(f"\nPipeline halted at {name}: {res.status}. "
                          f"See .sdlc/runs for the log.")
                return 2

            upstream = self._summarize(name, res.output)

            if name == "dayo" and plan.needs_architecture:
                if not self._gate(config.HUMAN_GATES["after_dayo_greenfield"]):
                    self.echo("Architecture not approved; stopping before implementation.")
                    return 3

        # Final release gate before a human pushes the changes.
        if any(s in plan.steps for s in ("ope", "anu")):
            if not self._gate(config.HUMAN_GATES["before_release"]):
                self.echo("Release not approved; changes left in the working tree.")
                return 4

        self.echo("\nPipeline complete. Changes are uncommitted in the working tree; follow the "
                  "project's CLAUDE.md for where they go. `sdlc task` does this end to end.")
        return 0

    def _run_step(self, agent, h: Handoff, task: str, plan: router.Plan,
                  i: int) -> AgentResult:
        """One pipeline step. With --spawn-subagents a senior step becomes a
        plan-mode lead pass plus one real process per applicable subagent."""
        if not self.opts.spawn_subagents or not agent.is_senior:
            return self.runner.run_agent(agent, h.as_prompt(), phase=agent.name)

        team = [t for t in router.team_for(agent.name, task, plan)
                if t in self.registry.agents]
        if not team:
            return self.runner.run_agent(agent, h.as_prompt(), phase=agent.name)

        # Lead pass: the senior plans and delegates, read-only in plan mode.
        lead_prompt = h.as_prompt() + (
            "\n\n## You are the lead\nDo not implement yourself. Plan the work and "
            "state, in a few lines each, what these subagents should do: "
            + ", ".join(team) + ".")
        lead = self.runner.run_agent(
            agent, lead_prompt, phase=f"{agent.name}:lead",
            perm_override=config.PERMISSION_MODE["advisory"])
        self.log.save_output(f"{i:02d}-{agent.name}-lead", lead.output)
        if lead.status in config.STATUS_STOP:
            return lead

        ctx = self._summarize(f"{agent.name} lead", lead.output)
        statuses = [lead.status]
        last = lead
        for j, sub_name in enumerate(team):
            sub = self.registry.get(sub_name)
            sh = Handoff(id=f"{i:02d}.{j:02d}-{sub_name}", frm=agent.name,
                         to=sub_name, task=task, context=ctx, return_to=agent.name)
            self.log.write_handoff(sh)
            r = self.runner.run_agent(sub, sh.as_prompt(), phase=sub_name)
            self.log.save_output(f"{i:02d}.{j:02d}-{sub_name}", r.output)
            statuses.append(r.status)
            last = r
            if r.status in config.STATUS_STOP:
                return r
            ctx = self._summarize(sub_name, r.output)

        agg = "DONE_WITH_CONCERNS" if "DONE_WITH_CONCERNS" in statuses else "DONE"
        return AgentResult(agent.name, agg, ctx, last.returncode, last.command)

    @staticmethod
    def _criteria(name: str, plan: router.Plan) -> list[str]:
        base = {
            "dayo": ["Architecture summary, decisions, trade-offs, and risks stated.",
                     "No em dashes or AI-tell vocabulary in any document."],
            "ope": ["Tests ship in the same commit.", "Lint zero-errors, build passes."],
            "anu": ["Dockerfile/manifests validate; rollback strategy exists."],
            "tayo": ["No new unaccepted critical/high findings; secrets clean."],
            "jummy": ["QA decision: PASS / PASS WITH KNOWN RISKS / BLOCK with evidence."],
        }
        return base.get(name, [])

    @staticmethod
    def _summarize(name: str, output: str) -> str:
        tail = "\n".join(output.strip().splitlines()[-40:])
        return f"{name} produced:\n{tail}"
