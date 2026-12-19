"""Spawn a single agent as a real `claude` subprocess.

Each call is one OS process with its own context. The agent's Markdown body is
appended to the system prompt so the process IS that persona; its own subagent
team is injected with `--agents`, so it can delegate from any working directory.

Guardrails applied to every spawn:
  - permission profile by role: implementers edit (acceptEdits), advisory agents
    run in dontAsk with a read-only shell allowlist, so they cannot change files
  - a deny list no agent can override: pushing, merging, switching branches, and
    mutating live environments stay with the orchestrator or a gated release
  - secret files are unreadable
  - plugins installed for the user are switched off, so a run depends only on
    the sdlc roster
  - a JSON Schema for the final answer, validated by the CLI
  - an optional dollar budget and a turn cap
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, resilience
from .registry import Agent

READ_GUARD = Path(__file__).resolve().parent / "hooks" / "read_guard.py"

ROLE_MODE = {"impl": "acceptEdits", "design": "acceptEdits", "review": "dontAsk", "triage": "dontAsk",
             "qa": "acceptEdits"}
_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
_STATUS_RE = re.compile(r"\b(DONE_WITH_CONCERNS|DONE|BLOCKED|NEEDS_CONTEXT)\b")


@dataclass
class AgentResult:
    name: str
    status: str          # DONE / DONE_WITH_CONCERNS / BLOCKED / NEEDS_CONTEXT / UNKNOWN
    output: str
    returncode: int
    command: list[str]
    structured: dict | None = None
    cost: float = 0.0
    session_id: str = ""
    error: str = ""
    denials: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        return str((self.structured or {}).get("verdict", ""))

    @property
    def ok(self) -> bool:
        return self.status in config.STATUS_OK


class Budget:
    """Thread-safe running spend with an optional dollar cap (0 = uncapped)."""

    def __init__(self, cap: float = 0.0):
        self.cap = float(cap or 0)
        self.spent = 0.0
        self._lock = threading.Lock()

    def add(self, amount: float) -> None:
        with self._lock:
            self.spent += float(amount or 0)

    def remaining(self) -> float | None:
        return None if self.cap <= 0 else max(0.0, self.cap - self.spent)

    def exhausted(self) -> bool:
        r = self.remaining()
        return r is not None and round(r, 6) < 0.05


def _read_enabled(path: Path) -> dict:
    try:
        return json.loads(path.read_text()).get("enabledPlugins", {}) or {}
    except (OSError, ValueError, AttributeError):
        return {}


def plugins_to_disable(*dirs: Path) -> list[str]:
    """Every plugin enabled for the user or these projects, minus the allowlist."""
    enabled: set[str] = set()
    sources = [Path.home() / ".claude" / "settings.json"]
    for d in dirs:
        sources += [d / ".claude" / "settings.json", d / ".claude" / "settings.local.json"]
    for s in sources:
        enabled |= {k for k, v in _read_enabled(s).items() if v}
    return sorted(p for p in enabled if p not in config.ALLOWED_PLUGINS)


def _dedupe(xs: list[str]) -> list[str]:
    seen, out = set(), []
    for x in xs:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def allowed_tools(agent: Agent, role: str) -> list[str]:
    tools = list(agent.tools) or ["Read", "Grep", "Glob"]
    if role in ("review", "triage"):
        base = [t for t in tools if t not in _WRITE_TOOLS and t != "Bash"]
        if "Bash" in tools:
            base += [f"Bash({p})" for p in config.READONLY_BASH]
    else:
        base = tools
    return _dedupe(base + config.DELEGATION_TOOLS)


def denied_tools(extra_commands: list[str] | None = None, protected: list[Path] | None = None) -> list[str]:
    # File rules match through Read(...) and Edit(...); Edit covers every file-writing tool.
    rules = [f"Bash({p})" for p in config.DENY_BASH + list(extra_commands or [])]
    for p in config.SECRET_PATHS:
        rules += [f"Read({p})", f"Edit({p})"]
    for d in protected or []:
        rules.append(f"Edit(/{d.resolve()}/**)")
    return rules


def build_command(agent: Agent, prompt: str, cwd: Path, perm_override: str | None = None, *,
                  role: str = "", schema: dict | None = None, add_dirs: list[Path] | None = None,
                  team_json: str = "", max_turns: int | None = None, budget_usd: float | None = None,
                  deny_extra: list[str] | None = None, disable_plugins: list[str] | None = None,
                  resume: str = "", protected: list[Path] | None = None, model: str = "",
                  effort: str = "", exclude_md: list[Path] | None = None) -> list[str]:
    if role:
        mode = perm_override or ROLE_MODE.get(role, "dontAsk")
        turns = max_turns or config.MAX_TURNS_BY_ROLE.get(role, config.MAX_TURNS)
    else:  # legacy pipeline
        mode = perm_override or config.PERMISSION_MODE["advisory" if agent.advisory else "impl"]
        turns = max_turns or config.MAX_TURNS
    cmd = [config.CLAUDE_BIN, "-p", prompt, "--model", model or agent.model,
           "--append-system-prompt", agent.body, "--permission-mode", mode,
           "--max-turns", str(turns), "--output-format", config.OUTPUT_FORMAT]
    if config.OUTPUT_FORMAT == "stream-json":
        cmd.append("--verbose")
    if resume:
        cmd += ["--resume", resume]
    for d in [cwd, *(add_dirs or [])]:
        cmd += ["--add-dir", str(d)]
    cmd += ["--allowedTools", ",".join(allowed_tools(agent, role or ("review" if agent.advisory else "impl")))]
    cmd += ["--disallowedTools", ",".join(denied_tools(deny_extra, protected))]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    if budget_usd is not None and budget_usd > 0:
        cmd += ["--max-budget-usd", f"{budget_usd:.2f}"]
    if team_json:
        cmd += ["--agents", team_json]
    settings: dict = {}
    if disable_plugins:
        settings["enabledPlugins"] = {p: False for p in disable_plugins}
    if role and config.LEAN_SPAWN:
        # Only the tools this role uses (the CLI adds its structured-output tool), no skills,
        # no MCP connectors, no auto-memory, and machine-specific prompt sections moved out of
        # the system prompt so every spawn shares one cached prefix.
        cmd += ["--tools", ",".join(_dedupe(list(agent.tools or ["Read", "Grep", "Glob"]) + config.DELEGATION_TOOLS)),
                "--disable-slash-commands", "--strict-mcp-config", "--exclude-dynamic-system-prompt-sections"]
        settings.update({"autoMemoryEnabled": False, "disableClaudeAiConnectors": True})
        if READ_GUARD.is_file():
            # Whole-file reads of very large files ride along in every later turn.
            settings["hooks"] = {"PreToolUse": [{"matcher": "Read", "hooks": [
                {"type": "command", "command": f"{shlex.quote(sys.executable)} {shlex.quote(str(READ_GUARD))}"}]}]}
        if exclude_md:
            settings["claudeMdExcludes"] = [str(p) for p in exclude_md]
    if effort:
        cmd += ["--effort", effort]
    if settings:
        cmd += ["--settings", json.dumps(settings)]
    return cmd


def _extract_status(text: str) -> str:
    for line in reversed(text.strip().splitlines()):
        m = _STATUS_RE.search(line)
        if m:
            return m.group(1)
    return "UNKNOWN"


_FINISH_PROMPT = (
    "You reached your turn limit. Do not start new work and do not call more tools. "
    "Return the structured result now, describing exactly what is finished and what is not. "
    "If the task is incomplete use status BLOCKED (or verdict BLOCK) and say what remains."
)


class Runner:
    def __init__(self, cwd: Path, dry_run: bool = False, echo=print, *, home: Path | None = None,
                 log_dir: Path | None = None, budget: Budget | None = None,
                 deny_extra: list[str] | None = None, policy: dict | None = None):
        self.cwd = cwd
        self.dry_run = dry_run
        self.echo = echo
        self.home = home or cwd
        self.log_dir = log_dir
        self.budget = budget or Budget()
        self.deny_extra = list(deny_extra or [])
        self._disabled = plugins_to_disable(self.home, cwd)
        # The framework's own files: agents may read them (Dayo writes from the templates;
        # plugin installs carry the constitution) but never change them.
        ref = self.home / "reference"
        self.read_dirs = [ref] if config.is_plugin(self.home) and ref.is_dir() else []
        self.protected = [Path(__file__).resolve().parent / "templates", *self.read_dirs]
        # The workspace constitution is long and every persona already carries its rules; a
        # spawn that would inherit it as a parent CLAUDE.md skips it (the path stays in prompts).
        self.exclude_md = [self.home / "CLAUDE.md"] if (self.home / "CLAUDE.md").is_file() else []
        policy = policy or {}
        self.env: dict | None = None   # replaces the inherited environment for every spawn when set
        self.models = {**config.MODEL_BY_ROLE, **(policy.get("models") or {})}
        self.effort = {**config.EFFORT_BY_ROLE, **(policy.get("effort") or {})}
        self._seq = 0
        self._lock = threading.Lock()

    # --- legacy entry point (sdlc pipeline) -----------------------------------------
    def run_agent(self, agent: Agent, prompt: str, phase: str = "",
                  perm_override: str | None = None) -> AgentResult:
        cmd = build_command(agent, prompt, self.cwd, perm_override, add_dirs=self.read_dirs,
                            disable_plugins=self._disabled, deny_extra=self.deny_extra,
                            protected=self.protected)
        return self._execute(agent, cmd, phase or agent.name, self.cwd, self.echo, schema=None)

    # --- loop entry point ----------------------------------------------------------------
    def spawn(self, agent: Agent, prompt: str, *, role: str, cwd: Path | None = None,
              schema: dict | None = None, add_dirs: list[Path] | None = None,
              team_json: str = "", phase: str = "", max_turns: int | None = None,
              item_budget: Budget | None = None, echo=None, env: dict | None = None) -> AgentResult:
        """`env` replaces the inherited environment for this spawn (sdlc package removes the human's
        credentials from what its agents see)."""
        cwd = cwd or self.cwd
        echo = echo or self.echo
        env = env if env is not None else self.env
        for b in (self.budget, item_budget):
            if b is not None and b.exhausted():
                return AgentResult(agent.name, "BLOCKED", "", 0, [], error="budget exhausted")
        caps = [r for r in (self.budget.remaining(), item_budget.remaining() if item_budget else None)
                if r is not None]
        add_dirs = [*(add_dirs or []), *self.read_dirs]
        tuning = dict(model=self.models.get(role, ""), effort=self.effort.get(role, ""), exclude_md=self.exclude_md)
        cmd = build_command(agent, prompt, cwd, role=role, schema=schema, add_dirs=add_dirs,
                            team_json=team_json, max_turns=max_turns,
                            budget_usd=min(caps) if caps else None,
                            deny_extra=self.deny_extra, disable_plugins=self._disabled,
                            protected=self.protected, **tuning)
        res = self._execute(agent, cmd, phase or agent.name, cwd, echo, schema=schema, role=role,
                            item_budget=item_budget, env=env)
        if res.structured is None and res.error.startswith("transient") and not self.dry_run:
            # A dropped connection is not the agent's failure: pick the session up once.
            echo(f"[{phase}] transient API error; retrying once in 20s")
            time.sleep(20)
            again = (build_command(agent, "The connection dropped mid-response. Continue where you left off "
                                   "and finish the task.", cwd, role=role, schema=schema, add_dirs=add_dirs,
                                   team_json=team_json, deny_extra=self.deny_extra,
                                   disable_plugins=self._disabled, resume=res.session_id,
                                   protected=self.protected, **tuning)
                     if res.session_id else cmd)
            retry = self._execute(agent, again, f"{phase}:retry", cwd, echo, schema=schema, role=role,
                                  item_budget=item_budget, env=env)
            retry.cost += res.cost
            res = retry
        if (res.structured is None and schema and res.session_id and not self.dry_run
                and res.error.startswith("max_turns")):
            echo(f"[{phase}] turn limit reached; asking {agent.name} to wrap up")
            fin_cmd = build_command(agent, _FINISH_PROMPT, cwd, role=role, schema=schema,
                                    add_dirs=add_dirs, max_turns=6, deny_extra=self.deny_extra,
                                    disable_plugins=self._disabled, resume=res.session_id,
                                    protected=self.protected, **tuning)
            fin = self._execute(agent, fin_cmd, f"{phase}:finish", cwd, echo, schema=schema, role=role,
                                item_budget=item_budget, env=env)
            fin.cost += res.cost
            fin.output = res.output + "\n" + fin.output
            if fin.structured is not None:
                return fin
        return res

    def probe(self) -> bool:
        """True when agents can run again (a one-turn Haiku call that is not limit-blocked)."""
        if self.dry_run:
            return True
        cmd = [config.CLAUDE_BIN, "-p", "Reply with exactly: ok", "--model", "haiku", "--max-turns", "1",
               "--tools", "", "--output-format", "json", "--no-session-persistence"]
        if self._disabled:
            cmd += ["--settings", json.dumps({"enabledPlugins": {p: False for p in self._disabled}})]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            return False
        text = proc.stdout + proc.stderr
        return proc.returncode == 0 and resilience.classify(text) != "usage_limit"

    # --- process handling ------------------------------------------------------------------
    def _log_path(self, phase: str) -> Path | None:
        if not self.log_dir:
            return None
        with self._lock:
            self._seq += 1
            seq = self._seq
        safe = re.sub(r"[^A-Za-z0-9_.:-]+", "-", phase).replace(":", "_")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        return self.log_dir / f"{seq:03d}-{safe}"

    def _execute(self, agent: Agent, cmd: list[str], phase: str, cwd: Path, echo, *,
                 schema: dict | None, role: str = "", item_budget: Budget | None = None,
                 env: dict | None = None) -> AgentResult:
        tag = f"[{phase}]"
        perm = cmd[cmd.index("--permission-mode") + 1]
        echo(f"{tag} spawn {agent.name} (model={cmd[cmd.index('--model') + 1]}, perm={perm}"
             + (f", role={role}" if role else "") + ")")
        if self.dry_run:
            echo(f"{tag} DRY-RUN command:\n  {shlex.join(cmd)}")
            return AgentResult(agent.name, "DONE", "(dry-run)", 0, cmd)

        base = self._log_path(phase)
        raw = base.with_suffix(".jsonl").open("w") if base else None
        env = dict(os.environ if env is None else env)
        env.pop("CLAUDECODE", None)
        proc = subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
        captured: list[str] = []
        final: dict = {}
        fired = threading.Event()

        def _kill() -> None:
            fired.set()
            proc.kill()

        timer = threading.Timer(config.AGENT_TIMEOUT, _kill)
        timer.start()
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                if raw:
                    raw.write(line)
                text, ev = self._render(line, echo, tag)
                if text:
                    captured.append(text)
                if ev is not None and ev.get("type") == "result":
                    final = ev
            proc.wait()
        finally:
            timer.cancel()
            if proc.stdout:
                proc.stdout.close()
            if raw:
                raw.close()
        timed_out = fired.is_set()
        out = "".join(captured)
        if base:
            base.with_suffix(".log").write_text(out)

        cost = float(final.get("total_cost_usd") or 0)
        self.budget.add(cost)
        if item_budget is not None:
            item_budget.add(cost)
        structured = final.get("structured_output") if isinstance(final.get("structured_output"), dict) else None
        if structured is None and schema and final.get("result"):
            structured = _parse_json_blob(str(final.get("result")))
        denials = [str(d.get("tool_input", {}).get("command") or d.get("tool_name"))
                   for d in final.get("permission_denials", []) or []]
        error = ""
        if timed_out:
            error = f"timeout after {config.AGENT_TIMEOUT}s"
        elif final.get("is_error") or (final and final.get("subtype") != "success"):
            sub = str(final.get("subtype", "error"))
            error = ("max_turns: " if "max_turns" in sub else f"{sub}: ") + "; ".join(final.get("errors", []) or [])
        elif not final:
            error = f"no result event (exit {proc.returncode})"
        if structured is None:
            kind = resilience.classify(str(final.get("result") or "") + " " + error + " " + out[-400:])
            if kind:
                error = f"{kind}: {(str(final.get('result') or '') or error).strip()[:300]}"

        if structured is not None:
            status = str(structured.get("status") or "DONE")
            if status not in config.ALL_STATUSES:
                status = "DONE"
        elif error:
            status = "BLOCKED"
        else:
            status = _extract_status(out)
        echo(f"{tag} exit={proc.returncode} status={status}"
             + (f" verdict={structured.get('verdict')}" if structured and structured.get("verdict") else "")
             + (f" cost=${cost:.2f}" if cost else "") + (f" error={error}" if error else ""))
        return AgentResult(agent.name, status, out, proc.returncode or 0, cmd, structured, cost,
                           str(final.get("session_id", "")), error, denials)

    @staticmethod
    def _render(line: str, echo, tag: str) -> tuple[str, dict | None]:
        """Turn one stream-json line into printable text; return (text, event)."""
        line = line.rstrip("\n")
        if not line:
            return "", None
        if config.OUTPUT_FORMAT != "stream-json":
            echo(line)
            return line + "\n", None
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            echo(line)
            return line + "\n", None
        etype = ev.get("type")
        if etype == "assistant":
            chunk = ""
            for p in ev.get("message", {}).get("content", []) or []:
                if p.get("type") == "text":
                    chunk += p.get("text", "")
                elif p.get("type") == "tool_use":
                    echo(f"    {tag} {_describe_tool(p)}")
            if chunk.strip():
                echo(chunk)
            return chunk, ev
        if etype == "result":
            return "", ev
        return "", ev


def _describe_tool(p: dict) -> str:
    name, inp = p.get("name", "?"), p.get("input", {}) or {}
    detail = (inp.get("command") or inp.get("file_path") or inp.get("subagent_type")
              or inp.get("pattern") or inp.get("description") or "")
    detail = " ".join(str(detail).split())
    return f"{name}: {detail[:100]}" if detail else name


def _parse_json_blob(text: str) -> dict | None:
    try:
        start, end = text.index("{"), text.rindex("}") + 1
        data = json.loads(text[start:end])
        return data if isinstance(data, dict) else None
    except ValueError:
        return None
