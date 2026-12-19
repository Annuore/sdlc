"""Load the agent roster from `.claude/agents/**/*.md` and expose lookups.

Each agent file has YAML-ish frontmatter (name, description, model, tools) and a
Markdown body that becomes the spawned process's appended system prompt.
"""
from __future__ import annotations
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import config

_FM = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.S)


@dataclass
class Agent:
    name: str
    description: str
    model: str
    tools: list[str]
    body: str
    discipline: str          # folder: dayo/ope/anu/jummy/tayo, or "" for top-level
    path: Path
    is_senior: bool = False
    profile: str = ""        # inferred: advisory vs impl, for permission posture

    @property
    def advisory(self) -> bool:
        # A senior implementer is not advisory; a reviewer/scanner/critic is.
        if self.is_senior:
            return self.name in ("tayo",)  # Tayo is a report-only gate
        return self.profile == "advisory"


def _parse(path: Path) -> Agent | None:
    text = path.read_text()
    m = _FM.match(text)
    if not m:
        return None
    fm, body = m.group(1), m.group(2).strip()
    fields = dict(re.findall(r"^(name|description|model|tools):\s*(.*)$", fm, re.M))
    tools = [t.strip() for t in fields.get("tools", "").split(",") if t.strip()]
    name = fields.get("name", path.stem)
    discipline = path.parent.name if path.parent.name in config.SENIORS else ""
    if not discipline:
        prefix = name.split("-", 1)[0]
        discipline = prefix if prefix in config.SENIORS else ""
    is_senior = name in config.SENIORS.values()
    # Advisory if it has no write/edit capability (reviewers, critics, scanners).
    writes = any(t in tools for t in ("Write", "Edit"))
    profile = "impl" if writes else "advisory"
    return Agent(
        name=name,
        description=fields.get("description", ""),
        model=fields.get("model", "sonnet"),
        tools=tools,
        body=body,
        discipline=discipline,
        path=path,
        is_senior=is_senior,
        profile=profile,
    )


@dataclass
class Registry:
    agents: dict[str, Agent] = field(default_factory=dict)

    @classmethod
    def load(cls, root: Path) -> "Registry":
        reg = cls()
        adir = config.agents_dir(root)
        for p in sorted(adir.rglob("*.md")) if adir else []:
            a = _parse(p)
            if a:
                reg.agents[a.name] = a
        return reg

    def get(self, name: str) -> Agent:
        if name not in self.agents:
            raise KeyError(f"unknown agent: {name}")
        return self.agents[name]

    def has(self, name: str) -> bool:
        return name in self.agents

    def seniors(self) -> list[Agent]:
        return [a for a in self.agents.values() if a.is_senior]

    def subagents(self, discipline: str) -> list[Agent]:
        return [a for a in self.agents.values()
                if a.discipline == discipline and not a.is_senior]

    def team_json(self, senior: str) -> str:
        """The senior's own subagents as a `claude --agents` JSON object, so the
        spawned senior can delegate natively from any working directory."""
        agent = self.agents.get(senior)
        discipline = agent.discipline if agent and agent.discipline else senior
        team = {
            a.name: {"description": a.description, "prompt": a.body,
                     "tools": a.tools, "model": a.model}
            for a in self.subagents(discipline)
        }
        return json.dumps(team) if team else ""
