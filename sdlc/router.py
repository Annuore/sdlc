"""Decide which agents handle a task and in what order.

Two modes:
  - keyword (default): deterministic, fast, testable, no process spawn.
  - agent: spawn the `sdlc-orchestrator` persona as a real process and ask it to
    return a routing plan as JSON. Honors "select the best agent before work".
"""
from __future__ import annotations
import json
from dataclasses import dataclass

from . import config


@dataclass
class Plan:
    primary: str                 # the discipline the task centers on
    steps: list[str]             # ordered agent names to spawn
    needs_architecture: bool
    user_facing: bool
    rationale: str


def _score(task: str) -> dict[str, int]:
    t = task.lower()
    return {d: sum(kw in t for kw in kws) for d, kws in config.ROUTE_KEYWORDS.items()}


def keyword_plan(task: str) -> Plan:
    t = task.lower()
    scores = _score(task)
    # Primary = highest-scoring discipline; default to ope (implementation).
    primary = max(scores, key=lambda d: (scores[d], d == "ope")) if any(scores.values()) else "ope"
    needs_arch = any(s in t for s in config.ARCH_SIGNALS)
    user_facing = any(s in t for s in config.USER_FACING_SIGNALS)

    steps: list[str] = []
    if primary == "dayo" and not needs_arch and scores["ope"] == 0:
        steps = ["dayo"]                                   # pure design/advice
    elif primary == "jummy":
        steps = ["jummy"]
    elif primary == "tayo":
        steps = ["tayo"]
    elif primary == "anu":
        steps = ["anu", "tayo"]
        if user_facing:
            steps.append("jummy")
    else:  # ope-centered feature work: the full per-feature pipeline
        if needs_arch:
            steps.append("dayo")
        steps.append("ope")
        steps.append("anu")
        steps.append("tayo")
        steps.append("jummy")

    # Tayo is a standing gate: ensure it runs on any change that touches code/images.
    if "ope" in steps or "anu" in steps:
        if "tayo" not in steps:
            steps.insert(steps.index("jummy") if "jummy" in steps else len(steps), "tayo")

    rationale = f"keyword scores={scores}, arch={needs_arch}, user_facing={user_facing}"
    return Plan(primary, steps, needs_arch, user_facing, rationale)


def subagent_applies(cond: str, task: str, plan: "Plan") -> bool:
    """Decide whether a subagent with condition `cond` runs for this task."""
    if cond in ("always", "always_last", "brownfield"):
        return True
    if cond == "user_facing":
        return plan.user_facing
    if cond == "arch":
        return plan.needs_architecture
    t = task.lower()
    return any(kw in t for kw in config.SIGNALS.get(cond, []))


def team_for(senior: str, task: str, plan: "Plan") -> list[str]:
    """Ordered subagent names to spawn for a senior, reviewer/gatekeeper last."""
    chain = config.TEAM_CHAINS.get(senior, [])
    selected, last = [], []
    for name, cond in chain:
        if cond == "always_last":
            last.append(name)
        elif subagent_applies(cond, task, plan):
            selected.append(name)
    return selected + last


def agent_plan(task: str, runner, registry) -> Plan:
    """Spawn the orchestrator persona to classify. Falls back to keyword_plan on
    any parsing failure so routing is never a hard dependency on the model."""
    orch = registry.get("sdlc-orchestrator")
    ask = (
        f"Classify this task and return ONLY a JSON object, no prose:\n"
        f'{{"primary": "<dayo|ope|anu|jummy|tayo>", '
        f'"steps": ["<agent>", ...], "needs_architecture": <bool>, '
        f'"user_facing": <bool>, "rationale": "<one line>"}}\n\n'
        f"Task: {task}"
    )
    res = runner.run_agent(orch, ask, phase="route")
    try:
        start = res.output.index("{")
        end = res.output.rindex("}") + 1
        data = json.loads(res.output[start:end])
        steps = [s for s in data["steps"] if s in config.SENIORS.values()]
        if not steps:
            raise ValueError("empty steps")
        return Plan(data.get("primary", steps[0]), steps,
                    bool(data.get("needs_architecture")),
                    bool(data.get("user_facing")),
                    "orchestrator: " + data.get("rationale", ""))
    except Exception as e:  # noqa: BLE001 - routing must degrade gracefully
        fb = keyword_plan(task)
        fb.rationale = f"orchestrator parse failed ({e}); fell back to {fb.rationale}"
        return fb
