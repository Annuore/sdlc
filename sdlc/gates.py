"""Mechanical gates and reviewer selection.

The mechanical gate is what CI would do: the orchestrator itself runs the
project's verification commands and deterministic checks, so "tests pass" is
evidence, not an agent's claim. Reviewer selection is
driven by what the diff actually touched, not by keywords in the task.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import config
from .project import Project, env_for_commands

EM_DASH = "\u2014"
_TAIL_LINES = 120
_BASELINE_LOCK = threading.Lock()


@dataclass
class GateResult:
    name: str
    command: str
    ok: bool
    returncode: int
    output: str
    seconds: float
    owner: str = ""        # who fixes a failure (defaults to the item owner)

    def line(self) -> str:
        mark = "PASS" if self.ok else "FAIL"
        return f"{mark} {self.name} ({self.seconds:.0f}s): {self.command}"


def run_commands(project: Project, ws: Path, echo=print, env: dict | None = None) -> list[GateResult]:
    """`env` replaces the inherited environment (a packaging campaign keeps the human's credentials
    away from project scripts its agents changed)."""
    run_env = env_for_commands() if env is None else {"CI": "1", "FORCE_COLOR": "0", **env}
    results = []
    for cmd in project.commands:
        cwd = ws / cmd.cwd if cmd.cwd else ws
        echo(f"[gate] {cmd.name}: {cmd.run}" + (f"  (in {cmd.cwd})" if cmd.cwd else ""))
        t0 = time.time()
        try:
            proc = subprocess.run(["/bin/sh", "-c", cmd.run], cwd=str(cwd), capture_output=True, text=True,
                                  timeout=config.COMMAND_TIMEOUT, env=run_env)
            rc, out = proc.returncode, (proc.stdout + proc.stderr)
        except subprocess.TimeoutExpired as e:
            rc, out = 124, f"timed out after {config.COMMAND_TIMEOUT}s\n{e.stdout or ''}{e.stderr or ''}"
        except OSError as e:
            rc, out = 127, str(e)
        tail = "\n".join(out.rstrip().splitlines()[-_TAIL_LINES:])
        r = GateResult(cmd.name, cmd.run, rc == 0, rc, tail, time.time() - t0)
        echo(f"[gate] {r.line()}")
        results.append(r)
    return results


def baseline(project: Project, base_ref: str, echo=print) -> dict[str, bool]:
    """Which verification commands already pass on the base branch.

    Cached per base commit. A command that already fails on the base is a
    pre-existing failure: reported, not blamed on the item being built."""
    from . import gitops
    if not project.commands or not project.is_git:
        return {}
    try:
        sha = gitops.git(["rev-parse", base_ref], project.root)
    except gitops.GitError:
        return {}
    with _BASELINE_LOCK:
        return _baseline_locked(project, base_ref, sha, echo)


def _baseline_locked(project: Project, base_ref: str, sha: str, echo) -> dict[str, bool]:
    from . import gitops, yamlish
    cache_path = project.path("work", "baseline.yaml")
    cache = yamlish.load(cache_path.read_text()) if cache_path.exists() else {}
    key = f"{sha}:{'|'.join(c.name + '=' + c.run for c in project.commands)}"
    entry = ((cache or {}).get("entries") or {}).get(sha)
    if entry and entry.get("key") == key:
        return {k: bool(v) for k, v in (entry.get("results") or {}).items()}
    path = project.worktree_root / "_baseline"
    with gitops.REPO_LOCK:
        if path.exists():
            gitops.worktree_remove(project.root, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        gitops.git(["worktree", "add", "--quiet", "--detach", str(path), sha], project.root)
    try:
        echo(f"[gate] establishing baseline on {base_ref} ({sha[:10]})")
        results = {r.name: r.ok for r in run_commands(project, path, echo=echo)}
    finally:
        gitops.worktree_remove(project.root, path)
    cache = {"entries": {sha: {"key": key, "results": results}}}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(yamlish.dump(cache))
    return results


def apply_baseline(results: list[GateResult], base: dict[str, bool]) -> list[GateResult]:
    """Downgrade failures that also fail on the base branch to non-blocking notes."""
    for r in results:
        if not r.ok and base.get(r.name) is False:
            r.ok = True
            r.command += "  [pre-existing failure on the base branch; not blocking]"
    return results


def _in_ws(project: Project, ws: Path, p: Path) -> Path:
    try:
        return ws / p.relative_to(project.root)
    except ValueError:
        return p


def dayo_paths(project: Project, ws: Path) -> list[Path]:
    docs = _in_ws(project, ws, project.docs_dir)
    return [docs / "architecture", docs / "adr", docs / "requirements", docs / "api",
            project.path("agents", "dayo")]


def em_dash_check(project: Project, ws: Path, changed: list[str]) -> GateResult:
    """House style rule: no Dayo artifact may contain an em dash."""
    t0 = time.time()
    roots = [p.resolve() for p in dayo_paths(project, ws)]
    hits = []
    candidates = [ws / f for f in changed] + [f for r in roots[-1:] if r.is_dir() for f in r.rglob("*.md")]
    for f in candidates:
        try:
            rf = f.resolve()
        except OSError:
            continue
        if not f.is_file() or not any(rf.is_relative_to(r) for r in roots):
            continue
        for no, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
            if EM_DASH in line:
                hits.append(f"{f}:{no}: {line.strip()[:140]}")
    cmd = "em dash check on Dayo artifacts (docs/architecture, docs/adr, docs/requirements, docs/api)"
    return GateResult("em-dash", cmd, not hits, 1 if hits else 0, "\n".join(hits[:60]),
                      time.time() - t0, owner="dayo")


_SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("Stripe live key", re.compile(r"\b[rs]k_live_[0-9a-zA-Z]{20,}\b")),
]


def secret_check(added: str, changed: list[str]) -> GateResult:
    """A cheap backstop so an obvious credential never reaches a merge. Tayo's
    scanners do the real work; this only catches what must never pass."""
    t0 = time.time()
    hits = [f"{label}: {m.group(0)[:12]}..." for label, rx in _SECRET_PATTERNS for m in rx.finditer(added)]
    for f in changed:
        name = Path(f).name
        if any(fnmatch.fnmatch(f, p.replace("**/", "*")) or fnmatch.fnmatch(name, p.replace("**/", ""))
               for p in config.SECRET_PATHS):
            hits.append(f"secret-bearing file committed: {f}")
    return GateResult("secrets", "secret backstop (credential patterns, secret files)", not hits,
                      1 if hits else 0, "\n".join(hits), time.time() - t0)


def gitleaks_check(ws: Path, base_ref: str) -> GateResult | None:
    """Secret scan of the commits this branch adds, when gitleaks is installed. Cheap and
    near-deterministic, so it runs on every item, not only when Tayo is selected."""
    import json as _json
    import shutil
    if not shutil.which("gitleaks"):
        return None
    t0 = time.time()
    cmd = ["gitleaks", "git", str(ws), "--log-opts", f"{base_ref}..HEAD", "--no-banner", "--redact",
           "--report-format", "json", "--report-path", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return GateResult("gitleaks", "gitleaks git (branch commits)", True, 0, f"not run: {e}", time.time() - t0)
    try:
        found = _json.loads(proc.stdout or "[]")
    except ValueError:
        found = []
    lines = [f"{f.get('RuleID')}: {f.get('File')}:{f.get('StartLine')} in {str(f.get('Commit'))[:10]} "
             "(rotate this credential; removing it from the code is not enough)" for f in found]
    ok = proc.returncode == 0 and not found
    return GateResult("gitleaks", f"gitleaks git --log-opts {base_ref}..HEAD", ok, proc.returncode,
                      "\n".join(lines) or proc.stderr[-2000:], time.time() - t0)


# ---------------------------------------------------------------------------
# Change classification and reviewer selection
# ---------------------------------------------------------------------------

_INFRA = [r"(^|/)Dockerfile[^/]*$", r"\.dockerfile$", r"(^|/)(docker-)?compose[^/]*\.ya?ml$",
          r"\.tf$", r"\.tfvars$", r"\.hcl$", r"(^|/)Chart\.yaml$", r"(^|/)values[^/]*\.ya?ml$",
          r"(^|/)kustomization\.ya?ml$", r"(^|/)(k8s|kubernetes|manifests|deploy|deployment|helm|charts|"
          r"infra|infrastructure|terraform|argocd|gitops|ops)/", r"(^|/)\.gitlab-ci\.ya?ml$",
          r"(^|/)\.github/workflows/", r"(^|/)Jenkinsfile$", r"(^|/)\.circleci/", r"(^|/)ansible/",
          r"(^|/)playbooks?/"]
_DEPS = [r"(^|/)package\.json$", r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?)$",
         r"(^|/)go\.(mod|sum)$", r"(^|/)requirements[^/]*\.txt$", r"(^|/)pyproject\.toml$",
         r"(^|/)(poetry\.lock|Pipfile(\.lock)?|uv\.lock)$", r"(^|/)Cargo\.(toml|lock)$", r"(^|/)pom\.xml$",
         r"(^|/)build\.gradle(\.kts)?$", r"(^|/)Gemfile(\.lock)?$", r"(^|/)composer\.(json|lock)$"]
_DOCS = [r"\.(md|mdx|rst|adoc)$", r"(^|/)docs/", r"(^|/)(LICENSE|NOTICE|CHANGELOG)[^/]*$",
         r"\.(png|jpe?g|svg|gif)$"]
_TESTS = [r"(^|/)(tests?|__tests__|e2e|spec|specs|cypress|playwright)/", r"_test\.(go|py)$",
          r"(^|/)test_[^/]+\.py$", r"\.(test|spec)\.[cm]?[jt]sx?$"]
_FRONTEND = [r"\.(tsx|jsx|vue|svelte|css|scss|sass|less|html)$"]
_MIGRATION = [r"(^|/)migrations?/", r"(^|/)alembic/", r"(^|/)prisma/migrations/", r"\.sql$"]
# Unambiguous security vocabulary only. Bare "session" and "token" were dropped: in real use they
# matched practice sessions and design tokens in nearly every file of a music app, which pulled
# two security reviewers into 59 changes that had nothing to do with security.
_SECURITY_WORDS = re.compile(
    r"\bauth(?:n|z|entic\w*|ori[sz]\w*)?\b|\blog[_-]?(?:in|out)\b|\bsign[_-]?(?:in|up)\b|passw(?:or)?d|"
    r"\bjwt\b|\boauth|\boidc\b|\bsaml\b|\bcsrf\b|\bcors\b|\brbac\b|\bacl\b|credential|"
    r"\bsecret|\bprivilege|sanitiz|\b(?:b|s)crypt\b|argon2|\bhmac\b|"
    r"crypto\.(?:subtle|createHash|createHmac|createCipher\w*|pbkdf2|scrypt)|"
    r"(?:access|refresh|bearer|api|csrf|id)[_-]?(?:token|key)|api[_-]?key|"
    r"session[_-]?(?:cookie|secret|token)|set-cookie|httponly|\bpermission", re.I)


def _any(patterns: list[str], path: str) -> bool:
    return any(re.search(p, path) for p in patterns)


@dataclass
class ChangeProfile:
    files: list[str]
    code: bool
    infra: bool
    deps: bool
    docs_only: bool
    arch_docs: bool
    frontend: bool
    tests: bool
    migrations: bool
    security: bool


def classify(project: Project, files: list[str], added: str = "") -> ChangeProfile:
    docs_rel = ""
    try:
        docs_rel = str(project.docs_dir.relative_to(project.root)).rstrip("/") + "/"
    except ValueError:
        pass
    arch = [f for f in files if docs_rel and f.startswith(docs_rel)
            and f[len(docs_rel):].split("/", 1)[0] in ("architecture", "adr", "api", "requirements")]
    infra = [f for f in files if _any(_INFRA, f)]
    deps = [f for f in files if _any(_DEPS, f)]
    docs = [f for f in files if _any(_DOCS, f)]
    code = [f for f in files if f not in infra and f not in docs and f not in deps]
    return ChangeProfile(
        files=files,
        code=bool(code),
        infra=bool(infra),
        deps=bool(deps),
        docs_only=bool(files) and len(docs) == len(files),
        arch_docs=bool(arch),
        frontend=any(_any(_FRONTEND, f) for f in files),
        tests=any(_any(_TESTS, f) for f in files),
        migrations=any(_any(_MIGRATION, f) for f in files),
        security=bool(code) and (any(_SECURITY_WORDS.search(f) for f in code)
                                 or bool(_SECURITY_WORDS.search(added[:200000]))),
    )


def select_reviewers(project: Project, item_kind: str, user_facing: bool, prof: ChangeProfile,
                     available) -> tuple[list[str], str | None]:
    """Return (parallel reviewers, final gatekeeper) for this change."""
    picks: list[str] = []
    if item_kind == "intake":
        picks = ["dayo-requirements-reviewer", "dayo-architecture-reviewer"]
        if prof.code or prof.infra:
            picks.append("tayo")
        final = None
    else:
        lean = project.policy.get("review_profile", "lean") == "lean"
        # Lean: the merge-readiness gate doubles as the general code reviewer, and Tayo runs
        # when dependencies, images, or infrastructure change (the secret backstop always runs).
        if (prof.code or prof.migrations) and not lean:
            picks.append("ope-code-reviewer")
        if prof.security:
            picks.append("ope-security-engineer")
        if prof.infra:
            picks.append("anu-iac-reviewer")
        if prof.deps or prof.infra or prof.security or (prof.code and not lean):
            picks.append("tayo")
        if prof.frontend and project.design_enabled:
            # Design quality is reviewed against the brief, so the "looks AI-built" defect is caught
            # per change rather than by the human after a whole epic.
            picks.append("charles")
        if prof.arch_docs:
            picks.append("dayo-architecture-reviewer")
        for rule in project.policy.get("extra_reviewers") or []:
            when = str(rule.get("when", "always"))
            hit = {"always": True, "user_facing": user_facing, "frontend": prof.frontend,
                   "infra": prof.infra, "code": prof.code, "security": prof.security}.get(when, False)
            if hit and rule.get("agent"):
                picks.append(str(rule["agent"]))
        final = "jummy-merge-readiness-reviewer"
    seen, ordered = set(), []
    for p in picks:
        if p not in seen and available(p):
            seen.add(p)
            ordered.append(p)
    return ordered, (final if final and available(final) else None)


def render_failures(results: list[GateResult]) -> str:
    out = []
    for r in results:
        if r.ok:
            continue
        out.append(f"### {r.name} failed (exit {r.returncode})\nCommand: `{r.command}`\n\n```\n{r.output}\n```")
    return "\n\n".join(out)


def render_report(results: list[GateResult]) -> str:
    if not results:
        return "No verification commands are configured for this project."
    return "\n".join(f"- {r.line()}" for r in results)
