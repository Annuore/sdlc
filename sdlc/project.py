"""Project source of truth: where a project lives, its config, and its state.

A project has a root (normally a git repository), a state directory (backlog,
memory, handoffs, runs) and a docs directory (requirements, architecture, ADRs,
interface contracts). Two layouts:

  full   state in `<root>/.sdlc`, docs in `<root>/docs`
  light  state in `<sdlc home>/.sdlc/projects/<name>`, nothing scaffolded into the
         repo; for repos with their own conventions (light-touch engagements)
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import config, gitops, yamlish

TEMPLATES = Path(__file__).resolve().parent / "templates"
MEMORY_FILES = ("shared-context", "current-state", "decisions", "assumptions",
                "risks", "blockers", "glossary")
STATE_DIRS = ("backlog", "memory", "handoffs/pending", "handoffs/active",
              "handoffs/completed", "sessions", "reviews", "locks", "work", "runs",
              "agents/dayo", "agents/ope", "agents/anu", "agents/jummy", "agents/tayo")
RUNTIME_IGNORES = ("runs/", "locks/", "work/", "sessions/", "handoffs/", "state.yaml", "package/", "package-archive/")
_SKIP_DIRS = {"node_modules", ".git", "vendor", "dist", "build", ".venv", "venv",
              "target", "__pycache__", ".next", ".sdlc", "coverage"}


def today() -> str:
    return dt.date.today().isoformat()


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Command:
    name: str
    run: str
    cwd: str = ""


@dataclass
class Project:
    home: Path          # sdlc home: the workspace holding `.claude/agents`
    root: Path          # project source-of-truth root
    state_dir: Path
    config: dict

    # --- config views -------------------------------------------------------
    @property
    def name(self) -> str:
        return self.config.get("project", {}).get("name") or self.root.name

    @property
    def key(self) -> str:
        return self.config.get("project", {}).get("key") or derive_key(self.name)

    @property
    def mode(self) -> str:
        return self.config.get("project", {}).get("mode", "full")

    @property
    def docs_dir(self) -> Path:
        p = Path(self.config.get("paths", {}).get("docs") or "docs")
        return p if p.is_absolute() else (self.root / p)

    @property
    def git(self) -> dict:
        return _deep_merge(config.DEFAULT_GIT, self.config.get("git", {}))

    @property
    def policy(self) -> dict:
        return _deep_merge(config.DEFAULT_POLICY, self.config.get("policy", {}))

    @property
    def approvals(self) -> dict:
        return self.config.setdefault("approvals", {})

    @property
    def display_names(self) -> dict:
        return self.config.get("agents", {}).get("display_names", {}) or {}

    def display(self, agent: str) -> str:
        return self.display_names.get(agent, agent)

    @property
    def commands(self) -> list[Command]:
        out = []
        for name, spec in (self.config.get("commands") or {}).items():
            if isinstance(spec, dict):
                if spec.get("run"):
                    out.append(Command(name, spec["run"], spec.get("cwd", "")))
            elif spec:
                out.append(Command(name, str(spec)))
        return out

    @property
    def design_enabled(self) -> bool:
        """Design up front: a brief before UI work, Charles on the design system and on UI reviews."""
        mode = str(self.policy.get("design", "auto"))
        return mode == "on" or (mode == "auto" and bool(self.config.get("ui")))

    @property
    def design_brief(self) -> Path:
        rel = self.config.get("paths", {}).get("design_brief") or "design/design-brief.md"
        p = Path(rel)
        if p.is_absolute():
            return p
        return (self.root / rel) if "/" in rel and (self.root / rel).exists() else (self.docs_dir / rel)

    @property
    def is_git(self) -> bool:
        return gitops.is_repo(self.root)

    # --- paths ----------------------------------------------------------------
    def path(self, *parts: str) -> Path:
        return self.state_dir.joinpath(*parts)

    @property
    def backlog_dir(self) -> Path:
        return self.path("backlog")

    @property
    def memory_dir(self) -> Path:
        return self.path("memory")

    def work_dir(self, item_id: str) -> Path:
        d = self.path("work", item_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def worktree_root(self) -> Path:
        custom = self.git.get("worktree_root")
        if custom:
            return Path(custom).expanduser()
        return config.data_home(self.home) / "worktrees" / self.name

    @property
    def architecture_doc(self) -> Path:
        rel = self.config.get("source_of_truth", {}).get("architecture")
        return (self.root / rel) if rel else self.docs_dir / "architecture" / "architecture.md"

    # --- persistence ----------------------------------------------------------
    def save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "project.yaml").write_text(
            "# sdlc project config. Edit freely; the harness preserves your values.\n"
            + yamlish.dump(self.config))

    def load_state(self) -> dict:
        p = self.state_dir / "state.yaml"
        return yamlish.load(p.read_text()) if p.exists() else {}

    def save_state(self, **updates) -> dict:
        st = self.load_state()
        st.update(updates)
        st["last_updated"] = now()
        (self.state_dir / "state.yaml").write_text(yamlish.dump(st))
        return st

    def set_phase(self, phase: str, owner: str) -> None:
        wf = self.config.setdefault("workflow", {})
        wf["current_phase"], wf["current_owner"] = phase, owner
        self.save()
        self.save_state(current_phase=phase, current_owner=owner)

    def architecture_required(self) -> bool:
        return self.approvals.get("architecture", "not_required") not in ("not_required", "approved")

    def gate_mode(self, gate: str) -> str:
        return str(self.policy.get("human_gates", {}).get(gate, "park"))


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def registry_dir(home: Path) -> Path:
    return config.data_home(home) / "projects"


def _load_config(path: Path) -> dict:
    return yamlish.load(path.read_text()) or {}


def open_project(home: Path, state_dir: Path) -> Project:
    cfg = _load_config(state_dir / "project.yaml")
    root_s = cfg.get("project", {}).get("root")
    root = Path(root_s) if root_s else state_dir.parent
    return Project(home=home, root=root.resolve(), state_dir=state_dir.resolve(), config=cfg)


def resolve(home: Path, target: str | None = None) -> Project | None:
    """Find the project for an explicit path, a light-mode project name, or the cwd."""
    candidates: list[Path] = []
    if target:
        t = Path(target).expanduser()
        if not t.is_absolute():
            t = (Path.cwd() / t) if (Path.cwd() / t).exists() else (home / t)
        candidates.append(t.resolve())
        reg = registry_dir(home) / target
        if (reg / "project.yaml").exists():
            return open_project(home, reg)
    else:
        candidates.append(Path.cwd().resolve())
    for start in candidates:
        top = gitops.toplevel(start) or start
        for d in (start, *start.parents):
            if (d / ".sdlc" / "project.yaml").exists() and d != home:
                return open_project(home, d / ".sdlc")
            if d == top or d == d.parent:
                break
        match = _registry_match(home, start)
        if match:
            return match
    return None


def _registry_match(home: Path, path: Path) -> Project | None:
    reg = registry_dir(home)
    if not reg.is_dir():
        return None
    best: Project | None = None
    for d in sorted(reg.iterdir()):
        if not (d / "project.yaml").exists():
            continue
        p = open_project(home, d)
        try:
            path.relative_to(p.root)
        except ValueError:
            continue
        if best is None or len(str(p.root)) > len(str(best.root)):
            best = p
    return best


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def derive_key(name: str) -> str:
    words = [w for w in re.split(r"[^A-Za-z0-9]+", name) if w]
    if len(words) >= 2:
        key = "".join(w[0] for w in words[:4])
    else:
        key = (words[0] if words else "SDLC")[:3]
    return key.upper() if len(key) >= 2 else (key.upper() + "X")


def _node_pm(d: Path, root: Path) -> str:
    for p in (d, *d.parents):
        if (p / "pnpm-lock.yaml").exists():
            return "pnpm"
        if (p / "yarn.lock").exists():
            return "yarn"
        if (p / "bun.lockb").exists() or (p / "bun.lock").exists():
            return "bun"
        if p == root:
            break
    return "npm"


def _node_commands(d: Path, root: Path) -> dict:
    try:
        scripts = json.loads((d / "package.json").read_text()).get("scripts", {}) or {}
    except (OSError, ValueError):
        return {}
    pm = _node_pm(d, root)
    out: dict = {}
    for key, names in (("format", ("format:check", "format-check", "fmt:check", "prettier:check", "check:format")),
                       ("lint", ("lint",)),
                       ("typecheck", ("typecheck", "type-check", "check-types", "tsc", "types")),
                       ("test", ("test:ci", "test", "test:unit")),
                       ("build", ("build",))):
        for n in names:
            body = scripts.get(n, "")
            if body and "no test specified" not in body:
                out[key] = f"{pm} run {n}"
                break
    return out


def _go_commands(d: Path) -> dict:
    return {
        "format": 'out=$(gofmt -l .); [ -z "$out" ] || { echo "gofmt needed:"; echo "$out"; exit 1; }',
        "vet": "go vet ./...",
        "test": "go test ./...",
        "build": "go build ./...",
    }


def _python_commands(d: Path) -> dict:
    text = ""
    for f in ("pyproject.toml", "setup.cfg", "requirements.txt", "requirements-dev.txt", "tox.ini"):
        if (d / f).exists():
            text += (d / f).read_text(errors="ignore")
    out: dict = {}
    if "ruff" in text or (d / "ruff.toml").exists() or (d / ".ruff.toml").exists():
        out["format"] = "ruff format --check ."
        out["lint"] = "ruff check ."
    if "mypy" in text or (d / "mypy.ini").exists():
        out["typecheck"] = "mypy ."
    if "pytest" in text or (d / "tests").is_dir() or (d / "pytest.ini").exists():
        out["test"] = "python -m pytest -q"
    return out


def _rust_commands(d: Path) -> dict:
    return {"format": "cargo fmt --check", "lint": "cargo clippy --all-targets -- -D warnings",
            "test": "cargo test", "build": "cargo build"}


def _make_commands(d: Path) -> dict:
    try:
        text = (d / "Makefile").read_text(errors="ignore")
    except OSError:
        return {}
    out = {}
    for t in ("fmt-check", "format-check", "lint", "typecheck", "test", "build"):
        if re.search(rf"^{re.escape(t)}\s*:", text, re.M):
            out[t.replace("-check", "").replace("fmt", "format")] = f"make {t}"
    return out


def _detect_dir(d: Path, root: Path) -> dict:
    if (d / "package.json").exists():
        return _node_commands(d, root)
    if (d / "go.mod").exists():
        return _go_commands(d)
    if (d / "Cargo.toml").exists():
        return _rust_commands(d)
    if any((d / f).exists() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")):
        return _python_commands(d)
    if (d / "Makefile").exists():
        return _make_commands(d)
    return {}


def detect_commands(root: Path) -> dict:
    """Best-effort verification commands, mirroring what a CI job would run.

    Root-level tooling wins; otherwise each top-level service directory (a
    monorepo's backend/, frontend/, ...) contributes prefixed commands.
    """
    top = _detect_dir(root, root)
    if top:
        return top
    out: dict = {}
    try:
        subdirs = sorted(p for p in root.iterdir() if p.is_dir() and p.name not in _SKIP_DIRS
                         and not p.name.startswith("."))
    except OSError:
        return {}
    for d in subdirs:
        for k, v in _detect_dir(d, root).items():
            out[f"{d.name}-{k}"] = {"run": v, "cwd": d.name}
    return out


def _walk(root: Path, depth: int = 3):
    """Yield files under root up to `depth` levels, skipping vendored and build dirs."""
    stack = [(root, 0)]
    while stack:
        d, lvl = stack.pop()
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.is_dir():
                if lvl < depth and e.name not in _SKIP_DIRS and not e.name.startswith("."):
                    stack.append((e, lvl + 1))
            else:
                yield e


def detect_stack(root: Path) -> list[str]:
    marks = {"package.json": "node", "go.mod": "go", "Cargo.toml": "rust", "pyproject.toml": "python",
             "requirements.txt": "python", "pom.xml": "java", "build.gradle": "java",
             "Dockerfile": "docker", "Chart.yaml": "helm", "kustomization.yaml": "kubernetes"}
    if not root.is_dir():
        return []
    found = set()
    for f in _walk(root):
        if f.name in marks:
            found.add(marks[f.name])
        elif f.suffix == ".tf":
            found.add("terraform")
    if (root / ".gitlab-ci.yml").exists():
        found.add("gitlab-ci")
    if (root / ".github" / "workflows").is_dir():
        found.add("github-actions")
    return sorted(found)


_UI_DEPS = ("react", "react-dom", "vue", "svelte", "@angular/core", "next", "nuxt", "solid-js", "preact",
            "lit", "@sveltejs/kit", "astro", "react-native", "expo")


def detect_ui(root: Path) -> bool:
    """Whether the project has a user interface: a UI framework in a package.json, or UI source files."""
    if not root.is_dir():
        return False
    for f in _walk(root, depth=2):
        if f.name == "package.json":
            try:
                pkg = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
            if any(d in deps for d in _UI_DEPS):
                return True
        elif f.suffix in (".tsx", ".jsx", ".vue", ".svelte", ".swift") or f.name.endswith(".xib"):
            return True
    return False


def detect_git(root: Path) -> dict:
    g: dict = {}
    if not gitops.is_repo(root):
        g["merge"] = "none"
        g["worktrees"] = False
        return g
    remote = "origin" if gitops.remote_url(root, "origin") else (gitops.first_remote(root) or "origin")
    g["remote"] = remote
    g["base_branch"] = gitops.default_branch(root, remote) or gitops.current_branch(root) or "main"
    url = gitops.remote_url(root, remote)
    if url:
        from . import forge
        kind = forge.detect(url)
        g["merge"] = "mr" if kind and forge.cli_available(kind) else "local"
        g["auto_merge"] = False if g["merge"] == "mr" else True
    else:
        g["merge"] = "local"
    return g


# ---------------------------------------------------------------------------
# Scaffold
# ---------------------------------------------------------------------------

def _write_if_missing(path: Path, text: str) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return True


def scaffold(home: Path, root: Path, *, mode: str = "full", project_type: str = "brownfield",
             name: str | None = None, key: str | None = None, docs: str | None = None,
             merge: str | None = None, base: str | None = None, auto_merge: bool | None = None,
             description: str = "") -> Project:
    """Create (or complete) a project's state and config without overwriting anything."""
    root = root.resolve()
    name = name or root.name
    state_dir = (registry_dir(home) / name) if mode == "light" else (root / ".sdlc")
    existing = (state_dir / "project.yaml").exists()
    cfg = _load_config(state_dir / "project.yaml") if existing else {}

    if not existing:
        docs_path = docs or ("docs" if mode == "full" or (root / "docs").is_dir()
                             else str(state_dir / "docs"))
        git = detect_git(root)
        if merge:
            git["merge"] = merge
        if base:
            git["base_branch"] = base
        if auto_merge is not None:
            git["auto_merge"] = auto_merge
        cfg = {
            "project": {"name": name, "key": (key or derive_key(name)).upper(), "type": project_type,
                        "status": "active", "mode": mode, "created": today(),
                        "description": description or ""},
            "source_of_truth": {"path": str(root) if mode == "light" else ".",
                                "architecture": str(Path(docs_path) / "architecture" / "architecture.md")},
            "paths": {"docs": docs_path},
            "agents": {"architect": "dayo", "development": "ope", "devops": "anu",
                       "quality": "jummy", "security": "tayo", "display_names": {}},
            "workflow": {"current_phase": "discovery" if project_type == "brownfield" else "requirements",
                         "current_owner": "dayo"},
            "approvals": {"architecture": "pending" if project_type == "greenfield" else "not_required",
                          "release": "pending"},
            "stack": detect_stack(root) if root.is_dir() else [],
            "ui": detect_ui(root),
            "commands": detect_commands(root) if root.is_dir() else {},
            "commands_source": "auto",
            "git": git,
            "policy": {"human_gates": dict(config.DEFAULT_POLICY["human_gates"])},
        }
        if mode == "light":
            cfg["project"]["root"] = str(root)

    project = Project(home=home, root=root, state_dir=state_dir.resolve(), config=cfg)
    for sub in STATE_DIRS:
        project.path(sub).mkdir(parents=True, exist_ok=True)
    for m in MEMORY_FILES:
        tpl = TEMPLATES / "memory" / f"{m}.md"
        _write_if_missing(project.memory_dir / f"{m}.md",
                          tpl.read_text().replace("{project}", name) if tpl.exists() else f"# {m}\n")
    _write_if_missing(project.path(".gitignore"), "\n".join(RUNTIME_IGNORES) + "\n")
    if mode == "full" and project.docs_dir.is_relative_to(root):
        tpl = TEMPLATES / "docs" / "README.md"
        if tpl.exists():
            _write_if_missing(project.docs_dir / "README.md", tpl.read_text())
    if not existing:
        project.save()
        project.save_state(current_phase=cfg["workflow"]["current_phase"], current_owner="dayo",
                           completed_phases=[], active_work=[], blocked_work=[], pending_handoffs=[],
                           last_updated_by="orchestrator")
    return project


def refresh_commands(project: Project) -> bool:
    """Re-detect gate commands when they were auto-detected and the stack has grown."""
    if project.config.get("commands_source", "auto") != "auto":
        return False
    found = detect_commands(project.root)
    if found and found != project.config.get("commands"):
        project.config["commands"] = found
        project.config["stack"] = detect_stack(project.root)
        project.save()
        return True
    return False


def init_greenfield_repo(root: Path, base: str = "main") -> None:
    """Create an empty git repository with an initial commit for a new application."""
    root.mkdir(parents=True, exist_ok=True)
    if not gitops.is_repo(root):
        gitops.git(["init", "-q", "-b", base], root)
    if not (root / ".gitignore").exists():
        (root / ".gitignore").write_text(".env\n.env.*\n*.pem\n*.key\nnode_modules/\n.venv/\n__pycache__/\n")
    if not gitops.has_commits(root):
        gitops.git(["add", ".gitignore"], root)
        gitops.git(["commit", "-q", "-m", "chore: initialize repository"], root)


def copy_template(name: str, dest: Path) -> None:
    src = TEMPLATES / name
    if src.exists() and not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)


def env_for_commands() -> dict:
    env = dict(os.environ)
    env.setdefault("CI", "1")
    env.setdefault("FORCE_COLOR", "0")
    return env
