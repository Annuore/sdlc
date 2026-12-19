"""`sdlc package`: take an existing application to real users.

A packaging campaign is a sequence of stages, each owned by agents. The orchestrator
does only the mechanical parts: it starts the app, runs commands, writes reports, and
deploys once a human approves.

  survey        Dayo maps the app: what it is, how to start it from a clean checkout,
                its critical journeys, and how it ships today
  test          the orchestrator starts the app; Jummy's testers use it in parallel as
                independent first-time users, one lens each (journeys, first use, UX,
                UI, accessibility, API, security, performance, store rules); their
                findings become a readiness report
  plan          Dayo turns the evidence into backlog items and a launch plan (channels,
                cost, accounts, release strategy), checked by an independent reviewer
  launch gate   a human approves the launch plan (policy `launch_plan`)
  build         the delivery loop builds the items: worktree, CI gate, review, merge
  test again    the next round verifies every earlier finding and the journeys; open
                blockers and majors loop back to plan and build, up to `max_rounds`
  release       Anu declares the release manifest, the orchestrator runs its build and
                preflight, Tayo scans the whole candidate, the release gatekeeper decides
  release gate  a human approves the production release (policy `production_release`),
                bound to the exact commit
  deploy        the orchestrator runs each target's deploy in the human's environment
  verify        live validation per target; a failure offers the declared rollback

Lessons applied: gates once passed while the app was broken because QA ran on mocks, so
here the orchestrator itself starts the app and a tester who did not drive it cannot
pass it; stale servers broke later tests, so every round stops what it started.

State lives in `<state>/package/`; `sdlc package` resumes wherever a campaign stopped.
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, gitops, memory, phases, prompts, resilience, schemas, yamlish
from .backlog import LABELS, similarity
from .gates import EM_DASH
from .handoffs import Handoff
from .pipeline import Context, cleanup
from .project import Project, env_for_commands, now

STAGES = ("survey", "test", "plan", "launch_gate", "build", "release", "release_gate", "deploy", "verify", "done")
PHASES = {"survey": ("discovery", "dayo"), "test": ("qa", "jummy"), "plan": ("planning", "dayo"),
          "launch_gate": ("planning", "dayo"), "build": ("implementation", "ope"), "release": ("release", "anu"),
          "release_gate": ("release", "jummy"), "deploy": ("deployment", "anu"),
          "verify": ("production validation", "jummy"), "done": ("operations", "anu")}

# (lens, agent): each lens is one independent tester driving the running app.
LENSES = (
    ("journeys", "jummy-e2e-engineer"),
    ("first-use", "jummy-exploratory-tester"),
    ("ux", "jummy-ux-reviewer"),
    ("ui", "jummy-ui-reviewer"),
    ("accessibility", "jummy-accessibility-engineer"),
    ("api", "jummy-api-tester"),
    ("security", "jummy-security-tester"),
    ("performance", "jummy-performance-tester"),
    ("store", "jummy-store-readiness-reviewer"),
)
DEPTH = {
    "quick": {"journeys", "first-use", "ux", "store"},
    "standard": {"journeys", "first-use", "ux", "ui", "accessibility", "api", "security", "store"},
    "deep": {name for name, _ in LENSES},
}
STORE_TARGETS = {"ios", "android", "desktop"}
SEVERITY = {"blocker": 0, "major": 1, "minor": 2, "info": 3}
OPEN = ("blocker", "major")
JOURNEY_RANK = {"fail": 0, "blocked": 1, "not_run": 2, "pass": 3}
LENS_WIDTH = 3
# Waits a plain rerun of `sdlc package` retries; the others need `sdlc approve` or `sdlc answer`:
# gate (approve or redirect), question (answer, or approve Dayo's defaults), known_issues (approve to
# ship with the open findings as known risks, or answer to fix more), app (answer).
RETRYABLE = {"retry", "items", "merge", "env", "deploy", "live"}
# Gates no policy value and no --yes can pass: a person approves this exact release with
# `sdlc approve package --sha <commit>`.
HUMAN_ONLY = ("production_release", "accepted_security_risk")
VERIFY_RETRY_DELAY = 15
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")

# --- environments ------------------------------------------------------------
# Commands the orchestrator runs on an agent's word (the app under test with its setup and
# teardown, a release's build and preflight) get an allowlisted environment, a scratch HOME, and
# every credential store pointed at an empty place, so a command that slips past `refused()` finds
# no credentials to act with. Deploy, verify, and rollback, which a human approves verbatim, run
# with the human's own environment.
_ENV_ALLOW = {
    "PATH", "LANG", "LANGUAGE", "TERM", "COLORTERM", "TMPDIR", "TZ", "USER", "LOGNAME", "SHELL", "CI",
    "FORCE_COLOR", "NO_COLOR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "NODE_OPTIONS",
    "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_NDK_HOME", "NDK_HOME", "DEVELOPER_DIR", "SDKROOT",
    "NVM_DIR", "NVM_BIN", "NVM_INC", "PYENV_ROOT", "PYENV_VERSION", "GOROOT", "GOBIN", "RUSTUP_HOME", "GEM_HOME", "GEM_PATH", "PNPM_HOME", "VOLTA_HOME", "ASDF_DIR", "ASDF_DATA_DIR", "SDKMAN_DIR",
    "BUN_INSTALL", "HOMEBREW_PREFIX", "HOMEBREW_CELLAR", "HOMEBREW_REPOSITORY", "FLUTTER_ROOT", "PUB_CACHE",
    "DOTNET_ROOT", "PLAYWRIGHT_BROWSERS_PATH",
}
_ENV_ALLOW_PREFIX = ("LC_",)
# Toolchains installed under the real HOME keep working when HOME is a scratch directory.
_TOOLCHAIN_HOMES = {"RUSTUP_HOME": ".rustup", "NVM_DIR": ".nvm", "PYENV_ROOT": ".pyenv", "VOLTA_HOME": ".volta",
                    "ASDF_DATA_DIR": ".asdf", "SDKMAN_DIR": ".sdkman"}
_CREDENTIAL_STORES = {"AWS_SHARED_CREDENTIALS_FILE": "file", "AWS_CONFIG_FILE": "file", "KUBECONFIG": "file",
                      "GOOGLE_APPLICATION_CREDENTIALS": "file", "GIT_CONFIG_GLOBAL": "file", "CLOUDSDK_CONFIG": "dir",
                      "AZURE_CONFIG_DIR": "dir", "DOCKER_CONFIG": "dir"}
# Names that are, or select, a credential or a production endpoint.
_SENSITIVE_ENV = re.compile(
    r"(^|_)(TOKEN|TOKENS|SECRET|SECRETS|PASSWORD|PASSWD|PASSPHRASE|KEY|KEYS|CREDENTIALS?|AUTH|SESSION|COOKIE|PAT|"
    r"DSN|WEBHOOK)(_|$)|(DATABASE|DB|MONGO|MONGODB|POSTGRES|POSTGRESQL|PG|MYSQL|REDIS|DIRECT|SUPABASE|NEON|PRISMA|"
    r"AMQP|RABBITMQ|KAFKA|ELASTIC)\w*_(URL|URI)$|^(AWS_|AZURE_|ARM_|GOOGLE_|GCLOUD_|CLOUDSDK_|GCP_|DIGITALOCEAN_|"
    r"CLOUDFLARE_|VERCEL_|NETLIFY_|FLY_|HEROKU_|RAILWAY_|RENDER_|EXPO_|EAS_|FASTLANE_|MATCH_|APP_STORE_|ASC_|"
    r"SUPPLY_|STRIPE_|OP_|DOPPLER_|VAULT_|KUBE|DOCKER_HOST$|SSH_)", re.I)
_RECIPE_FORBIDDEN = {"HOME", "PATH", "GIT_SSH_COMMAND", "GIT_CONFIG_NOSYSTEM", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                     "XDG_STATE_HOME", "XDG_CACHE_HOME", "NPM_CONFIG_USERCONFIG", "NPM_CONFIG_GLOBALCONFIG",
                     "GH_CONFIG_DIR", "NETRC", "GRADLE_USER_HOME", "CARGO_HOME", "GNUPGHOME", "GOPATH",
                     *_CREDENTIAL_STORES}
_URL_WITH_PASSWORD = re.compile(r"://[^/\s:@]+:[^/\s@]+@")


def command_env(scratch: Path, extra: dict | None = None, passthrough: list[str] | None = None,
                isolate_home: bool = True) -> tuple[dict, list[str]]:
    """The environment for commands run on an agent's word. Returns (env, recipe names it dropped)."""
    keep = set(passthrough or [])
    real_home = Path(os.environ.get("HOME") or Path.home())
    env = {k: v for k, v in os.environ.items() if k in _ENV_ALLOW or k.startswith(_ENV_ALLOW_PREFIX) or k in keep}
    env.setdefault("CI", "1")
    env.setdefault("FORCE_COLOR", "0")
    scratch.mkdir(parents=True, exist_ok=True)
    if isolate_home:
        for var, rel in _TOOLCHAIN_HOMES.items():
            if var not in env and (real_home / rel).is_dir():
                env[var] = str(real_home / rel)
        env["HOME"] = str(scratch)
        for var, rel in (("XDG_CONFIG_HOME", ".config"), ("XDG_DATA_HOME", ".local/share"),
                         ("XDG_STATE_HOME", ".local/state"), ("XDG_CACHE_HOME", ".cache")):
            env[var] = str(scratch / rel)
    else:
        env["HOME"] = str(real_home)
    empty = scratch / ".no-credentials"
    empty.mkdir(parents=True, exist_ok=True)
    for var, kind in _CREDENTIAL_STORES.items():
        if var in keep:
            continue
        target = empty / var.lower()
        if kind == "dir":
            target.mkdir(exist_ok=True)
        env[var] = str(target)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_SSH_COMMAND": "ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityFile=/dev/null"})
    dropped = []
    for k, v in (extra or {}).items():
        k, v = str(k), str(v)
        under_home = v.startswith("~") or str(real_home) in v
        if k not in keep and (_SENSITIVE_ENV.search(k) or k.upper() in _RECIPE_FORBIDDEN or under_home
                              or _URL_WITH_PASSWORD.search(v)):
            dropped.append(k)
            continue
        env[k] = v
    return env, dropped


def agent_env() -> dict:
    """The environment for package agents: the human's credentials removed, the Claude CLI's own
    authentication kept. A human may export deploy credentials in the shell that runs
    `sdlc package`; no tester or validator should inherit them."""
    cloud = os.environ.get("CLAUDE_CODE_USE_BEDROCK") or os.environ.get("CLAUDE_CODE_USE_VERTEX")

    def keep(k: str) -> bool:
        if k.startswith(("ANTHROPIC_", "CLAUDE_")):
            return True
        if cloud and k.startswith(("AWS_", "GOOGLE_", "CLOUD_ML_", "VERTEX_", "GCLOUD_", "CLOUDSDK_")):
            return True
        return not _SENSITIVE_ENV.search(k)
    return {k: v for k, v in os.environ.items() if keep(k)}


def _secret_values(names: list[str]) -> list[str]:
    vals = {os.environ[n] for n in names if os.environ.get(n)}
    vals |= {v for k, v in os.environ.items() if _SENSITIVE_ENV.search(k) and not k.startswith(("CLAUDE_",))}
    return sorted((v for v in vals if len(v) >= 8), key=len, reverse=True)


_COPY_SKIP = ("node_modules", ".venv", "venv", "dist", "build", ".next", ".nuxt", "target", "__pycache__", ".git",
              ".sdlc", "coverage", ".expo", "Pods", ".gradle", ".turbo", ".cache")


def _skipped(name: str) -> bool:
    """Left out of a non-git project's copy: build output, caches, and secret files."""
    return name in _COPY_SKIP or any(fnmatch.fnmatch(name, pat.split("/")[-1]) for pat in config.SECRET_PATHS)


def _tree_stamp(root: Path) -> str:
    """The identity of a project without git: what its copy holds (copies keep sizes and times), so a
    release approved for one stamp can only ever ship that content."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _skipped(d))
        for name in sorted(n for n in filenames if not _skipped(n)):
            f = Path(dirpath) / name
            try:
                info = f.stat()
            except OSError:
                continue
            h.update(f"{f.relative_to(root)}:{info.st_size}:{int(info.st_mtime)}\n".encode())
    return h.hexdigest()[:12]


# --- the command check -------------------------------------------------------------
_WRAPPERS = {"env", "exec", "command", "nohup", "time", "nice", "xargs", "eval", "npx", "bunx", "cross-env",
             "caffeinate", "stdbuf", "chronic", "sudo", "doas"}
_WRAPPER_VALUE_OPTS = {"-n", "-u", "-k", "-s", "-I", "-L", "-P", "--signal", "--kill-after", "-p", "--package"}
_TWO_WORD = {("npm", "exec"), ("pnpm", "dlx"), ("pnpm", "exec"), ("yarn", "dlx"), ("yarn", "exec"), ("bun", "x")}
_UNTIL_DASHDASH = {("doppler", "run"), ("op", "run"), ("infisical", "run"), ("dotenv", "-e")}
_ALIASES = {"eas-cli": "eas", "flyctl": "fly", "netlify-cli": "netlify", "firebase-tools": "firebase",
            "vercel.js": "vercel"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_INTERPRETERS = _SHELLS | {"node", "python", "python3", "ruby", "deno", "bun", "tsx", "ts-node", "perl"}
_SEPARATOR_CHARS = set(";&|()")
# Inline assignments that would point a command back at the human's credentials.
_LOCATION_OVERRIDE = re.compile(
    r"^(HOME|XDG_[A-Z_]+|AWS_[A-Z_]+|KUBECONFIG|DOCKER_CONFIG|GIT_CONFIG[A-Z_]*|GIT_SSH[A-Z_]*|NPM_CONFIG_USERCONFIG|"
    r"NPM_CONFIG_GLOBALCONFIG|GH_CONFIG_DIR|NETRC|CLOUDSDK_CONFIG|AZURE_CONFIG_DIR|GOOGLE_APPLICATION_CREDENTIALS|"
    r"GRADLE_USER_HOME|CARGO_HOME|GNUPGHOME|SSH_AUTH_SOCK)=", re.I)
_TASK_RUNNERS = {"npm", "pnpm", "yarn", "bun", "make", "just", "task", "rake", "gradlew", "gradle"}
_RUNNER_VALUE_OPTS = {"--prefix", "-C", "--dir", "--cwd", "--filter", "-F", "-w", "--workspace", "-f", "--file",
                      "--makefile", "-p", "--project", "--project-dir"}
_SHIP_VERB = re.compile(r"(deploy|release|publish|ship|upload|submit)(?:[:_-](.+))?")
_SAFE_SUFFIX = re.compile(r"(build|bundle|package|pack|compile|assets|notes|changelog|dry-?run|preview|plan|check|"
                          r"validate|verify|test|lint|local)", re.I)
_SHIP_SCRIPT = re.compile(r"(deploy|release|publish|submit|ship)[\w.-]*\.(sh|bash|py|js|mjs|cjs|ts|rb|pl)")
_DRY_FLAGS = {"--dry-run", "--dryrun"}
# Shipping commands whose own `--dry-run` really changes nothing.
_REAL_DRY_RUN = {"npm publish", "pnpm publish", "yarn publish", "yarn npm publish", "cargo publish",
                 "helm upgrade", "helm install", "kubectl apply", "kubectl create", "wrangler deploy",
                 "supabase db push"}
# Vercel subcommands that stay on this machine; any other use of the CLI can ship.
_VERCEL_LOCAL = {"build", "dev", "help", "--version", "-v", "--help"}


def _simple_commands(cmd: str) -> list[list[str]]:
    """Shell-accurate words of each simple command (quotes, escapes, operators). Raises ValueError
    for a command that does not parse."""
    lex = shlex.shlex(cmd.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""  # bash starts a comment only at the beginning of a word; handled below
    out: list[list[str]] = []
    cur: list[str] = []
    comment = False
    for t in lex:
        if t and set(t) <= _SEPARATOR_CHARS:
            if cur:
                out.append(cur)
            cur, comment = [], False
        elif not comment:
            if t.startswith("#"):
                comment = True
            else:
                cur.append(t)
    if cur:
        out.append(cur)
    return out


def _unwrap(words: list[str]) -> list[str]:
    for _ in range(12):
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]
        if not words:
            return words
        base = os.path.basename(words[0])
        if base in _WRAPPERS or base == "timeout":
            words = words[1:]
            while words and words[0].startswith("-"):
                opt = words.pop(0)
                if opt in _WRAPPER_VALUE_OPTS and words:
                    words.pop(0)
            if base == "timeout" and words:
                words = words[1:]
            continue
        if len(words) > 1 and (base, words[1]) in _TWO_WORD:
            words = words[2:]
            continue
        if len(words) > 1 and (base, words[1]) in _UNTIL_DASHDASH:
            words = words[words.index("--") + 1:] if "--" in words else []
            continue
        break
    if words:
        base = os.path.basename(words[0])
        words = [_ALIASES.get(base, base), *words[1:]]
    return words


def _rule_matches(words: list[str], rule: str) -> bool:
    """Token match that sees through options placed before a subcommand (`kubectl --context x -n y apply`)."""
    tokens = (rule[:-2] if rule.endswith(":*") else rule).split()
    if not words or words[0] != tokens[0]:
        return False
    if not rule.endswith(":*"):
        return words == tokens
    i, slack = 1, 3
    for w in words[1:]:
        if i == len(tokens):
            break
        if w == tokens[i]:
            i += 1
        elif w.startswith("-"):
            continue
        elif slack:
            slack -= 1
        else:
            return False
    return i == len(tokens)


def _ships(words: list[str]) -> bool:
    """A project's own shipping entry point: a task named for shipping, or a deploy or release script."""
    base = words[0]
    if base in _TASK_RUNNERS:
        rest, skip, after = [], False, []
        for i, w in enumerate(words[1:], 1):
            if skip:
                skip = False
            elif w == "--":
                after = words[i + 1:]
                break
            elif w in _RUNNER_VALUE_OPTS:
                skip = True
            elif not w.startswith("-"):
                rest.append(w)
        via_run = bool(rest) and rest[0] in ("run", "run-script")
        script = (rest[1:] if via_run else rest)[:1]
        script = script[0] if script else ""
        if base in ("gradle", "gradlew"):
            return bool(re.fullmatch(r"(?:publish|upload)\w*", script)) and not script.endswith("MavenLocal")
        m = _SHIP_VERB.fullmatch(script)
        if not m or _SAFE_SUFFIX.fullmatch(m.group(2) or ""):
            return False
        if base == "make":
            dry = any(w in ("-n", "--dry-run", "--just-print", "--recon") for w in words)
        elif base == "npm" and via_run:
            dry = any(w in _DRY_FLAGS for w in after)  # npm keeps flags before `--` for itself
        else:
            dry = any(w in _DRY_FLAGS for w in words)
        return not dry
    target = words[0]
    if base in _INTERPRETERS:
        target = next((w for w in words[1:] if not w.startswith("-")), "")
    return bool(_SHIP_SCRIPT.fullmatch(os.path.basename(target))) and not any(w in _DRY_FLAGS for w in words)


def refused(cmd: str, extra: list[str] | None = None) -> str:
    """The deny rule an agent-authored command trips, or "". Agents cannot run these commands
    themselves, so the orchestrator will not run them on an agent's say-so either; only the
    deploy, verify, and rollback a human approved are exempt. A backstop, not the boundary: the
    isolated environment is what keeps an unrecognized command from reaching credentials."""
    rules = list(config.DENY_BASH) + list(extra or [])
    try:
        commands = _simple_commands(cmd or "")
    except ValueError:
        return "a command the orchestrator cannot parse"
    for raw in commands:
        if any(t.startswith("<<") for t in raw):
            return "an inline here-document script"
        if any(_LOCATION_OVERRIDE.match(t) for t in raw):
            return "a credential location override"
        for t in raw:
            for inner in re.findall(r"\$\((.*)\)", t) + re.findall(r"`([^`]*)`", t):
                found = refused(inner, extra)
                if found:
                    return found
        words = _unwrap(raw)
        if not words:
            continue
        if any(c.isspace() for c in words[0]):
            # A whole command passed as one string (`env -S '...'`, `eval "..."`): parse it as one.
            found = refused(" ".join(words), extra)
            if found:
                return found
            continue
        if words[0] in _SHELLS:
            opts = []
            for w in words[1:]:
                if not w.startswith("-"):
                    break
                opts.append(w)
            if any(o == "-c" or re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", o) for o in opts):
                body = words[1 + len(opts):]
                found = refused(body[0], extra) if body else ""
                if found:
                    return found
                continue
        if words[0] == "docker" and any(w == "--push" or "type=registry" in w for w in words):
            return "docker push"
        if words[0] == "vercel" and next((w for w in words[1:] if not w.startswith("-")), "") not in _VERCEL_LOCAL:
            return "vercel"
        if _ships(words):
            return "a deploy or release script"
        for rule in rules:
            if _rule_matches(words, rule):
                prefix = rule[:-2] if rule.endswith(":*") else rule
                if prefix in _REAL_DRY_RUN and any(w == "--dry-run" or w.startswith("--dry-run=") for w in words):
                    continue
                return prefix
    return ""


def fingerprint(cand: dict) -> str:
    """What a production approval covers: the commit and every command the release will run."""
    fields = [[e.get(k) for k in ("target", "channel", "track", "build", "deploy", "rollback", "verify_cmd", "verify_url")]
              + [sorted(e.get("secrets") or [])] for e in (cand.get("manifest") or {}).get("targets") or []]
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:16]
    return f"{cand.get('sha', '')}:{digest}"


class Stop(Exception):
    """A spawn hit the budget or the usage limit; the campaign pauses at its stage."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def _contains(root: Path, base: str, branch: str) -> bool:
    """Whether `base` already holds everything `branch` changes."""
    if gitops.is_ancestor(root, branch, base):
        return True
    merged = gitops.git(["merge-tree", "--write-tree", base, branch], root, check=False).splitlines()
    return bool(merged) and merged[0] == gitops.git(["rev-parse", f"{base}^{{tree}}"], root, check=False)


_GUARDED = ("isolate_home", "pass_env", "env_file", "auto_rollback")


def policy_digest(project: Project) -> str:
    """The safety settings a campaign runs under. A change nobody approved parks the campaign: an agent
    that edits project.yaml must not be able to switch the protections off quietly."""
    pol = project.policy
    pkg = pol.get("package") or {}
    data = {"package": {k: pkg.get(k) for k in _GUARDED}, "deny_commands": pol.get("deny_commands") or [],
            "launch_plan": (pol.get("human_gates") or {}).get("launch_plan")}
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _remote_endpoints(ws: Path) -> list[str]:
    """Hosts the test build's configuration points at that are not this machine."""
    try:
        text = (ws / ".env").read_text(errors="ignore")
    except OSError:
        return []
    hosts = set()
    for m in re.finditer(r"https?://[^\s'\"]+", text):
        host = urllib.parse.urlsplit(m.group(0)).hostname or ""
        if host and host not in ("localhost", "127.0.0.1", "::1", "0.0.0.0") and not host.endswith(".localhost"):
            hosts.add(host)
    return sorted(hosts)


def _manifest_problems(man: dict, targets: list[str]) -> list[str]:
    """What makes a release manifest unshippable before anything runs."""
    out, entries = [], man.get("targets") or []
    missing = [t for t in targets if t not in {e.get("target") for e in entries}]
    if missing:
        out.append(f"no release entry for {', '.join(missing)}")
    for e in entries:
        t = e.get("target")
        if not str(e.get("deploy") or "").strip():
            out.append(f"{t}: no deploy command")
        bad = [str(x) for x in e.get("secrets") or [] if not _ENV_NAME.match(str(x))]
        if bad:
            out.append(f"{t}: `secrets` must name environment variables, not {', '.join(bad)}")
        if e.get("verify_url") and not str(e["verify_url"]).startswith("https://"):
            out.append(f"{t}: verify_url must be an https URL")
    return out


def release_question(pkg: Path, cand: dict, targets: list[str]) -> str:
    """The production release question, with every command the approval covers spelled out."""
    gk, tayo = cand.get("gatekeeper") or {}, cand.get("tayo") or {}
    risks = list(gk.get("risks") or []) + list(tayo.get("risks") or []) + list(cand.get("problems") or [])
    cmds = []
    for e in (cand.get("manifest") or {}).get("targets") or []:
        verify = e.get("verify_url") or (f"`{e['verify_cmd']}`" if e.get("verify_cmd") else "not declared")
        cmds.append(f"{e.get('target')}: deploy `{e.get('deploy')}`; rollback `{e.get('rollback') or 'none'}`; "
                    f"verify {verify}" + (f"; needs {', '.join(e['secrets'])}" if e.get("secrets") else ""))
    sha = cand["sha"]
    return (f"Ship {sha[:10]} to {', '.join(targets)}? Release decision {gk.get('verdict')}, security "
            f"{tayo.get('verdict')}. " + " | ".join(cmds)
            + (f". Carried risks: {'; '.join(risks)[:600]}" if risks else "")
            + f". Candidate: {pkg / 'release' / 'release-candidate.md'}  ->  approve with "
            f"`sdlc approve package --sha {sha[:10]}` (it ships exactly this), or redirect with "
            "`sdlc answer package \"...\"`")


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

class State:
    """The campaign's state file, `<state>/package/state.yaml`. Rich artifacts (survey,
    findings, plans, the release candidate) live beside it as JSON and Markdown."""

    def __init__(self, project: Project):
        self.dir = project.path("package")
        self.path = self.dir / "state.yaml"
        self.data: dict = (yamlish.load(self.path.read_text()) or {}) if self.path.exists() else {}

    def __getitem__(self, key):
        return self.data.get(key)

    def __setitem__(self, key, value) -> None:
        self.data[key] = value

    @property
    def stage(self) -> str:
        return str(self.data.get("stage") or "survey")

    @property
    def round(self) -> int:
        return int(self.data.get("round") or 1)

    @property
    def targets(self) -> list[str]:
        return list(self.data.get("targets") or [])

    @property
    def answers(self) -> list[str]:
        return list(self.data.get("answers") or [])

    @property
    def approvals(self) -> dict:
        return self.data.setdefault("approvals", {})

    def note(self, msg: str) -> None:
        hist = list(self.data.get("history") or [])
        hist.append(f"{now()} [{self.stage}] {' '.join(msg.split())[:400]}")
        self.data["history"] = hist[-200:]

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.data["updated"] = now()
        tmp = self.path.with_suffix(".yaml.tmp")
        tmp.write_text("# sdlc package campaign. Written by the orchestrator; resume with `sdlc package`.\n"
                       + yamlish.dump(self.data))
        os.replace(tmp, self.path)


def clear_release_approvals(st: "State") -> None:
    """Every new candidate needs its own approval; nothing a person approved carries forward."""
    for g in HUMAN_ONLY:
        st.approvals.pop(g, None)
    st["candidate_fp"] = None


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def parse_targets(values: list[str]) -> tuple[list[str], list[str]]:
    """Split `--target web,ios --target android` into (known, unknown)."""
    out, bad = [], []
    for v in values or []:
        for t in re.split(r"[,\s]+", v.strip().lower()):
            if not t:
                continue
            t = {"play": "android", "playstore": "android", "appstore": "ios", "app-store": "ios"}.get(t, t)
            (out if t in schemas.TARGETS else bad).append(t)
    return sorted(set(out), key=out.index), bad


# ---------------------------------------------------------------------------
# Mechanics the orchestrator performs itself
# ---------------------------------------------------------------------------

def _local_url(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and (u.hostname or "") in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def _answers_http(url: str) -> bool:
    if not str(url).startswith(("http://", "https://")):
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=5) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:  # noqa: BLE001 - a readiness probe answers yes or no, it never raises
        return False


def _tail(path: Path, lines: int = 60) -> str:
    try:
        return "\n".join(path.read_text(errors="ignore").rstrip().splitlines()[-lines:])
    except OSError:
        return ""


def _redact(path: Path, values: list[str]) -> None:
    """Replace secret values in a log the orchestrator wrote, and keep it private."""
    try:
        text = path.read_text(errors="ignore")
        for v in values:
            text = text.replace(v, "[REDACTED]")
        path.write_text(text)
        os.chmod(path, 0o600)
    except OSError:
        pass


def run_cmd(cmd: str, cwd: Path, log: Path, timeout: int = 0, env: dict | None = None,
            redact: list[str] | None = None) -> tuple[bool, int]:
    """Run one shell command, appending its output to `log`. Returns (ok, exit code)."""
    log.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600 if redact else 0o644)
    if redact:
        os.chmod(log, 0o600)
    try:
        with os.fdopen(fd, "a") as out:
            out.write(f"\n$ {cmd}   ({now()})\n")
            out.flush()
            try:
                proc = subprocess.run(["/bin/sh", "-c", cmd], cwd=str(cwd), stdout=out, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, env=env if env is not None else env_for_commands(),
                                      timeout=timeout or config.COMMAND_TIMEOUT, start_new_session=True)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                rc = 124
                out.write(f"timed out after {timeout or config.COMMAND_TIMEOUT}s\n")
            except OSError as e:
                rc = 127
                out.write(f"{e}\n")
    finally:
        if redact:
            _redact(log, redact)
    return rc == 0, rc


def stop_process(proc: subprocess.Popen | None) -> None:
    """Stop a started app and everything in its process group, even after the group leader exited."""
    if proc is None:
        return
    if proc.poll() is not None:
        try:
            if os.getsid(proc.pid) != proc.pid:
                return  # the pid was reused by an unrelated process; its group is not ours
        except ProcessLookupError:
            pass  # the leader is gone; its group, if any members remain, still carries its id
        except PermissionError:
            return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        deadline = time.time() + (10 if sig == signal.SIGTERM else 5)
        gone = False
        while time.time() < deadline:
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                gone = True
                break
            time.sleep(0.2)
        if gone:
            break
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def _place_env(ws: Path, recipe: dict, env_file: str) -> str:
    """Put the test configuration at `ws/.env`. Returns an error, or "" when all is well."""
    dest = ws / ".env"
    if dest.is_symlink():
        return ("the repository commits .env as a symbolic link; the orchestrator will not start an app that "
                "reads configuration through it")
    if dest.exists():
        return ""
    src: Path | None = None
    if env_file:
        src = Path(env_file).expanduser()  # chosen by the human in project.yaml
        if not src.is_file():
            return f"package.env_file {src} is not a file"
    elif recipe.get("env_template"):
        name = str(recipe["env_template"])
        try:
            real = (ws / name).resolve(strict=True)
            real.relative_to(ws.resolve())
        except (OSError, ValueError):
            return f"env_template `{name}` is not a file inside the checkout"
        if not real.is_file() or any(fnmatch.fnmatch(real.name, pat.split("/")[-1]) for pat in config.SECRET_PATHS):
            return f"env_template `{name}` is a secret file, not a template"
        src = real
    if src is None:
        return ""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(src.read_bytes())
    return ""


def start_app(ws: Path, recipe: dict, log: Path, timeout: int, scratch: Path, env_file: str = "",
              deny: list[str] | None = None, pass_env: list[str] | None = None,
              isolate_home: bool = True) -> tuple[subprocess.Popen | None, dict]:
    """Start the app from the survey's recipe and wait until it answers.

    Returns (process, app); app records whether it is up, its URL, and its log. The caller stops the
    process with `stop_process` when testing is over."""
    url = str(recipe.get("url") or "")
    app = {"up": False, "surface": recipe.get("surface", "web"), "url": url, "log": str(log)}
    if url and not _local_url(url):
        app["error"] = f"the recipe's URL {url} is not on this machine; testers only ever drive a local instance"
        return None, app
    for cmd in [*(recipe.get("setup") or []), recipe.get("start") or "", *(recipe.get("teardown") or [])]:
        rule = refused(cmd, deny)
        if rule:
            app["error"] = (f"the recipe command `{cmd}` was refused: `{rule}` is only ever run by a human-approved "
                            "release, never to start an app for testing")
            return None, app
    start = str(recipe.get("start") or "").strip()
    if not start:
        app["error"] = "the survey found no command that starts the app"
        return None, app
    ready = recipe.get("ready") or ("http" if url else "none")
    matcher = None
    if ready == "log":
        try:
            matcher = re.compile(str(recipe.get("ready_match") or ""))
        except re.error as e:
            app["error"] = f"ready_match is not a valid pattern ({e})"
            return None, app
        if not recipe.get("ready_match"):
            app["error"] = "ready is `log` but the recipe gives no ready_match"
            return None, app
    err = _place_env(ws, recipe, env_file)
    if err:
        app["error"] = err
        return None, app
    app["remote_endpoints"] = _remote_endpoints(ws)
    env, dropped = command_env(scratch, recipe.get("env"), pass_env, isolate_home)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"# app bring-up {now()}\n" + (f"# not passed to the app (credentials or credential selectors): "
                                                 f"{', '.join(dropped)}\n" if dropped else ""))
    for cmd in recipe.get("setup") or []:
        ok, rc = run_cmd(cmd, ws, log, env=env)
        if not ok:
            app["error"] = f"setup `{cmd}` exited {rc}\n{_tail(log)}"
            return None, app
    if ready == "http" and url and _answers_http(url):
        app["error"] = (f"something was already answering at {url} before the app started (another server holds "
                        "the port); stop it or move the recipe to a free port, so the test reaches this build")
        return None, app
    with log.open("a") as out:
        out.write(f"\n$ {start}   (start, {now()})\n")
        out.flush()
        proc = subprocess.Popen(["/bin/sh", "-c", start], cwd=str(ws), stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=env, start_new_session=True)
    try:
        t0 = time.time()
        while time.time() - t0 < timeout:
            rc = proc.poll()
            if ready == "exit":
                if rc is None:
                    time.sleep(1)
                    continue
                app["up"] = rc == 0
                if rc != 0:
                    app["error"] = f"start exited {rc}\n{_tail(log)}"
                # Its group may still hold what it launched; the caller stops it after testing.
                return proc, app
            if rc is not None:
                app["error"] = f"the app exited ({rc}) before it was ready\n{_tail(log)}"
                stop_process(proc)
                return None, app
            if ready == "http" and url and _answers_http(url):
                app["up"] = True
            elif matcher is not None and matcher.search(log.read_text(errors="ignore")):
                app["up"] = True
            elif ready == "none" and time.time() - t0 > 5:
                app["up"] = True
            if app["up"]:
                return proc, app
            time.sleep(1)
    except BaseException:
        stop_process(proc)
        raise
    stop_process(proc)
    app["error"] = f"not ready after {timeout}s ({ready} check on {url or recipe.get('ready_match', '-')})\n{_tail(log)}"
    return None, app


def select_lenses(app: dict, targets: list[str], depth: str, rnd: int, history: dict, has) -> list[tuple[str, str]]:
    """Which testers run this round. Every lens that applies runs in round 1; later rounds rerun the
    journeys and UX, plus any lens that has not yet run clean."""
    wanted = DEPTH.get(depth) or DEPTH["standard"]
    ui = bool(app.get("has_ui", True))
    applies = {"ux": ui, "ui": ui, "accessibility": ui, "api": bool(app.get("has_api")),
               "security": bool(app.get("has_auth")), "store": bool(set(targets) & STORE_TARGETS)}
    picks = [(n, a) for n, a in LENSES if n in wanted and applies.get(n, True) and has(a)]
    if rnd > 1:
        picks = [(n, a) for n, a in picks if n in ("journeys", "ux") or not (history.get(n) or {}).get("clean")]
    return picks


def aggregate(rnd: int, app: dict, results: dict[str, dict]) -> dict:
    """Merge every lens's result into one readiness record: deduplicated findings with ids,
    a journey matrix (the worst result wins), and the missing capabilities."""
    findings: list[dict] = []
    if app.get("remote_endpoints"):
        findings.append({"severity": "info", "area": "security", "owner": "anu", "lenses": ["bring-up"],
                         "title": "The test build calls services that are not on this machine",
                         "observed": "configured endpoints: " + ", ".join(app["remote_endpoints"])})
    if not app.get("up"):
        findings.append({"severity": "blocker", "area": "reliability", "owner": "ope", "lenses": ["bring-up"],
                         "title": "The app does not start from a clean checkout",
                         "observed": str(app.get("error", ""))[:2000], "evidence": app.get("log", "")})
    for lens, r in results.items():
        for f in r.get("findings") or []:
            f = {**f, "lenses": [lens]}
            dup = next((g for g in findings if similarity(g["title"], f["title"]) >= 0.6), None)
            if dup is None:
                findings.append(f)
                continue
            dup["lenses"] = sorted(set(dup["lenses"]) | {lens})
            if SEVERITY.get(f["severity"], 3) < SEVERITY.get(dup["severity"], 3):
                dup["severity"] = f["severity"]
            if f.get("evidence") and f["evidence"] not in str(dup.get("evidence", "")):
                dup["evidence"] = "; ".join(x for x in (dup.get("evidence"), f["evidence"]) if x)
    findings.sort(key=lambda f: SEVERITY.get(f.get("severity"), 3))
    for i, f in enumerate(findings, 1):
        f["id"] = f"R{rnd}-{i:03d}"
    journeys: dict[str, dict] = {}
    for lens, r in results.items():
        for j in r.get("journeys") or []:
            cur = journeys.get(j["id"])
            if cur is None or JOURNEY_RANK.get(j["result"], 2) < JOURNEY_RANK.get(cur["result"], 2):
                journeys[j["id"]] = {**j, "lens": lens}
    missing: list[dict] = []
    for r in results.values():
        for m in r.get("missing_capabilities") or []:
            if not any(similarity(m["title"], x["title"]) >= 0.6 for x in missing):
                missing.append(m)
    verdicts = {lens: {k: r.get(k) for k in ("verdict", "executed", "summary", "environment", "agent")}
                for lens, r in results.items()}
    return {"round": rnd, "app": {k: v for k, v in app.items() if k != "error"} | {"error": str(app.get("error", ""))[:2000]},
            "verdicts": verdicts, "journeys": list(journeys.values()), "findings": findings, "missing": missing}


def render_report(name: str, sha: str, rep: dict) -> str:
    app = rep["app"]
    out = [f"# Readiness report: {name}, round {rep['round']}", "",
           f"Independent user testing on {now()} against {sha[:10]}. "
           f"App start: {'PASS' if app.get('up') else 'FAIL'}"
           + (f" ({app.get('surface')} at {app.get('url')})" if app.get("url") else f" ({app.get('surface')})") + ".",
           "", "## Verdicts by lens", "", "| Lens | Executed | Verdict | Summary |", "| --- | --- | --- | --- |"]
    for lens, v in rep["verdicts"].items():
        summary = " ".join(str(v.get("summary") or "").split())[:300].replace("|", "/")
        out.append(f"| {lens} | {'yes' if v.get('executed') else 'NO'} | {v.get('verdict')} | {summary} |")
    if not rep["verdicts"]:
        out.append("| (none ran) | | | |")
    out += ["", "## Journeys", ""]
    for j in rep["journeys"] or []:
        out.append(f"- {j['id']}" + (f" {j['name']}" if j.get("name") else "") + f": {j['result'].upper()} ({j.get('lens')})"
                   + (f"; evidence {j['evidence']}" if j.get("evidence") else "")
                   + (f"; {j['notes']}" if j.get("notes") else ""))
    if not rep["journeys"]:
        out.append("- none were exercised")
    out += ["", f"## Findings ({len(rep['findings'])})", ""]
    for f in rep["findings"]:
        out.append(f"### {f['id']} [{f['severity']}/{f.get('area', '?')}] {f['title']}")
        out.append(f"Owner {f.get('owner', '?')}; found by {', '.join(f.get('lenses') or [])}"
                   + (f"; journey {f['journey']}" if f.get("journey") else ""))
        for label in ("steps", "expected", "observed", "evidence"):
            if f.get(label):
                out.append(f"- {label.capitalize()}: {f[label]}")
        out.append("")
    if rep["missing"]:
        out += ["## Missing capabilities", ""] + [f"- {m['title']} ({m.get('severity', 'major')}): {m.get('why', '')}"
                                                 for m in rep["missing"]] + [""]
    if not app.get("up"):
        out += ["## Bring-up failure", "", "```", str(app.get("error", ""))[-3000:], "```", ""]
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------
# The campaign
# ---------------------------------------------------------------------------

def _lock_stale(path: Path) -> bool:
    """A campaign lock is stale when its process is gone. A live process keeps it however long it
    runs (a usage-limit wait can last hours); a lock from another host expires after a day."""
    try:
        info = yamlish.load(path.read_text()) or {}
    except (OSError, ValueError):
        info = {}
    if not info:
        # Only a crash leaves a lock without its owner; give a writer a moment before assuming one.
        try:
            return time.time() - path.stat().st_mtime > 60
        except OSError:
            return True
    if info.get("host") == socket.gethostname():
        try:
            os.kill(int(info.get("pid") or 0), 0)
            return False
        except PermissionError:
            return False
        except (ProcessLookupError, ValueError, OverflowError):
            return True
    return time.time() - float(info.get("epoch") or 0) > 24 * 3600


@contextlib.contextmanager
def campaign_lock(project: Project):
    """Held for every change to a campaign: a run, an approval, an answer, a rollback."""
    lock = project.path("locks", "package.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.exists() and _lock_stale(lock):
        lock.unlink(missing_ok=True)
    # Written whole, then linked into place: another run never sees an empty lock and takes it as stale.
    tmp = lock.with_name(f".package.lock.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(yamlish.dump({"owner": "package", "pid": os.getpid(), "host": socket.gethostname(),
                                 "epoch": time.time(), "at": now()}))
    try:
        os.link(tmp, lock)
    except FileExistsError:
        yield False
        return
    finally:
        tmp.unlink(missing_ok=True)
    try:
        yield True
    finally:
        lock.unlink(missing_ok=True)


LOCKED = "another `sdlc package` run is active on this project; wait for it to stop (or delete {lock} if it is gone)"


class Campaign:
    def __init__(self, ctx: Context, *, targets: list[str] | None = None, depth: str | None = None,
                 restart: bool = False, release: bool = False, max_items: int = 0):
        self.ctx = ctx
        self.p = ctx.project
        self.pol = self.p.policy.get("package") or {}
        self._deny = list(self.p.policy.get("deny_commands") or [])
        self._pass_env = list(self.pol.get("pass_env") or [])
        self._isolate = bool(self.pol.get("isolate_home", True))
        self.scratch = config.data_home(self.p.home) / "package-home" / self.p.name
        self.max_items = max_items
        self._request = (list(targets or []), depth, restart, release)
        self.st = State(self.p)
        self.dir = self.st.dir

    # --- setup (always under the lock) ------------------------------------------------
    def _prepare(self) -> None:
        targets, depth, restart, release = self._request
        self.st = State(self.p)
        campaign = 1
        if restart and self.st.data:
            campaign = self._archive() + 1
        if not self.st.data:
            self._new(targets, depth, campaign)
            return
        self._update(targets, depth)
        if release:
            self._next_release()

    def _archive(self) -> int:
        """Move the current campaign aside; returns its number."""
        prior = int(self.st["campaign"] or 1)
        dest = self.p.path("package-archive", f"campaign-{prior}-{time.strftime('%Y%m%d-%H%M%S')}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.dir), str(dest))
        self.echo(f"previous campaign archived at {dest}")
        self.st = State(self.p)
        return prior

    def _new(self, targets: list[str], depth: str | None, campaign: int = 1) -> None:
        st = self.st
        st.data.update({"campaign": campaign, "stage": "survey", "round": 1, "release_start_round": 1,
                        "targets": targets, "targets_from_human": bool(targets),
                        "depth": depth or self.pol.get("depth", "standard"), "items": [], "approvals": {},
                        "answers": [], "deployed": {}, "lens_history": {}, "started": now(),
                        "policy_digest": policy_digest(self.p)})
        st.note(f"campaign started; targets {', '.join(targets) or 'to be recommended'}")
        st.save()

    def _update(self, targets: list[str], depth: str | None) -> None:
        st = self.st
        if depth and depth != st["depth"]:
            st["depth"] = depth
            st.note(f"depth set to {depth}")
        if targets and sorted(targets) != sorted(st.targets):
            st.note(f"targets changed from {st.targets} to {targets}")
            st["targets"], st["targets_from_human"] = targets, True
            if st.stage not in ("survey", "test", "plan"):
                # The approved launch plan, and any release approval, no longer match where the human ships.
                st.approvals.pop("launch_plan", None)
                clear_release_approvals(st)
                st.data.update({"planned": False, "stage": "plan", "waiting": None, "release_start_round": st.round,
                                "extra_rounds": 0, "release_failures": 0, "accept_known_issues": False,
                                "release_issues": [], "release_issues_pending": False})
                self.echo("targets changed; the launch plan will be redone for them")
        st.save()

    def _next_release(self) -> None:
        """Ship an update of an app this campaign already launched: retest it fully, then release.
        The approved launch plan stays; the release approval never carries over."""
        st = self.st
        if st.stage != "done":
            self.echo(f"--release ignored: the campaign is still at {st.stage}")
            return
        clear_release_approvals(st)
        st.data.update({"stage": "test", "round": st.round + 1, "release_start_round": st.round + 1,
                        "extra_rounds": 0, "release_failures": 0, "lens_history": {}, "accept_known_issues": False,
                        "release_issues": [], "waiting": None, "releases": int(st["releases"] or 1) + 1})
        st.note("new release requested: retesting the current base with every tester")
        st.save()

    def echo(self, msg: str) -> None:
        self.ctx.echo(f"[package] {msg}")

    def _ensure_ignored(self) -> None:
        gi = self.p.path(".gitignore")
        if gi.exists():
            lines = gi.read_text().splitlines()
            missing = [x for x in ("package/", "package-archive/") if x not in lines]
            if missing:
                gi.write_text("\n".join(lines + missing) + "\n")

    # --- the loop --------------------------------------------------------------------
    def run(self) -> int:
        with campaign_lock(self.p) as held:
            if not held:
                self.echo(LOCKED.format(lock=self.p.path("locks", "package.lock")))
                return 1
            self._prepare()
            # Deploy credentials the human exported for this campaign reach no agent it starts, including
            # the builders and reviewers the delivery loop runs for it.
            self.ctx.runner.env = agent_env()
            return self._run()

    def _run(self) -> int:
        st = self.st
        self._ensure_ignored()
        handlers = {"survey": self._survey, "test": self._test, "plan": self._plan, "launch_gate": self._launch_gate,
                    "build": self._build, "release": self._release, "release_gate": self._release_gate,
                    "deploy": self._deploy, "verify": self._verify}
        if st["policy_digest"] and st["policy_digest"] != policy_digest(self.p) and \
                (st["waiting"] or {}).get("kind") != "policy":
            self._wait("policy", "the package safety settings in project.yaml changed since the campaign started "
                       "(package.isolate_home, pass_env, env_file, auto_rollback, deny_commands, or the launch_plan "
                       "gate). If you made the change, accept it with `sdlc approve package`; if not, restore them.")
        waiting = st["waiting"] or {}
        if waiting:
            if waiting.get("kind") not in RETRYABLE:
                self.echo(f"WAITING ({waiting.get('kind')}) at {st.stage}: {waiting.get('question')}")
                return 2
            st["waiting"] = None
            st.note(f"retrying after: {waiting.get('question', '')[:200]}")
            st.save()
        while True:
            stage = st.stage
            if stage == "done":
                self.echo(f"campaign complete: {self.dir / 'launch-report.md'}")
                return 0
            phase, owner = PHASES.get(stage, ("packaging", "dayo"))
            self.p.set_phase(phase, owner)
            self.p.save_state(package_stage=stage, package_round=st.round, last_updated_by="orchestrator")
            self.echo(f"=== stage {stage} (round {st.round}) ===")
            try:
                advanced = handlers[stage]()
            except Stop as e:
                st.save()
                if e.kind == "limit" and self.ctx.opts.wait_for_reset and \
                        self.p.policy.get("on_usage_limit", "wait") == "wait" and \
                        resilience.wait_for_reset(str(e), self.ctx.runner.probe, echo=self.ctx.echo,
                                                  max_hours=float(self.p.policy.get("max_limit_wait_hours", 12))):
                    continue
                st.note(f"paused: {e}")
                st.save()
                self.echo(f"PAUSED at {stage}: {e}; `sdlc package` resumes")
                return 3
            st.save()
            if not advanced:
                return 2

    def _wait(self, kind: str, question: str, gates: list[str] | None = None, hard: bool = False) -> bool:
        st = self.st
        st["waiting"] = {"kind": kind, "stage": st.stage, "question": question, **({"gates": gates} if gates else {}),
                         **({"hard": True} if hard else {})}
        st.note(f"waiting ({kind}): {question}")
        st.save()
        memory.append(self.p, "blocker", f"package {st.stage}: {question}", ref="PACKAGE")
        self.echo(f"WAITING ({kind}): {question}")
        return False

    def _decide(self, gate: str, question: str, bind: str = "") -> str:
        approved = self.st.approvals.get(gate)
        if approved and (not bind or approved == bind):
            return "approved"
        if gate in HUMAN_ONLY:
            # Never by policy, never by --yes, never by a prompt an agent could answer: a person runs
            # `sdlc approve package --sha <commit>` for this exact candidate.
            return "park"
        decision = self.ctx.gate_policy(gate, f"package: {question}")
        if decision == "approved":
            self.st.approvals[gate] = bind or "yes"
            memory.append(self.p, "decision", f"package gate {gate} approved by "
                          f"{'a human' if self.ctx.opts.interactive else 'policy'}", ref="PACKAGE")
        return decision

    def _agent(self, name: str, fallback: str) -> str:
        return name if self.ctx.registry.has(name) else fallback

    def _spawn(self, agent: str, prompt: str, *, role: str, schema: dict, phase: str, cwd: Path,
               add_dirs: list[Path], team: bool = False, max_turns: int | None = None):
        reg, log = self.ctx.registry, self.ctx.runlog
        a = reg.get(agent)
        h = Handoff(id=f"package-{log.next_seq():03d}-{agent}", frm="orchestrator", to=agent,
                    task=f"package {phase}", project=self.p.name, reason=phase, return_to="orchestrator",
                    context_paths=[str(self.dir)], item="PACKAGE")
        log.write_handoff(h, "active")
        cwd.mkdir(parents=True, exist_ok=True)
        try:
            res = self.ctx.runner.spawn(a, prompt, role=role, cwd=cwd, schema=schema, add_dirs=add_dirs,
                                        team_json=reg.team_json(agent) if team and a.is_senior else "",
                                        phase=f"package:{phase}", max_turns=max_turns, env=agent_env())
        except BaseException as e:
            log.complete_handoff(h, "BLOCKED", f"interrupted: {type(e).__name__}: {e}")
            raise
        if res.error == "budget exhausted":
            log.complete_handoff(h, "BLOCKED", "budget exhausted")
            raise Stop("budget", "budget reached")
        if res.error.startswith("usage_limit"):
            log.complete_handoff(h, "BLOCKED", res.error)
            raise Stop("limit", res.error.split(":", 1)[-1].strip())
        summary = (res.structured or {}).get("summary") or res.error or res.output[-600:]
        log.complete_handoff(h, "COMPLETED" if res.structured is not None else "BLOCKED", summary)
        log.record({"item": "PACKAGE", "phase": phase, "agent": agent, "status": res.status,
                    "verdict": res.verdict, "cost": round(res.cost, 4), "error": res.error, "at": now()})
        return res

    def _questions(self, questions: list[dict]) -> bool:
        """Settle blocking questions: ask a present human, accept defaults under --auto, else wait."""
        st, unresolved = self.st, []
        answers = st.answers
        for q in questions:
            if not q.get("blocking"):
                if q.get("default"):
                    memory.append(self.p, "assumption", f"{q['question']} -> {q['default']}", source="dayo", ref="PACKAGE")
                continue
            ans = self.ctx.ask(f"{q['question']}\n  why: {q.get('why', '')}\n  options: "
                               f"{'; '.join(q.get('options') or [])}", q.get("default", ""))
            if ans is None and self.ctx.opts.auto and q.get("default"):
                ans = q["default"]
                memory.append(self.p, "assumption", f"{q['question']} -> {ans} (auto-accepted default)",
                              source="orchestrator", ref="PACKAGE")
            if ans is None:
                unresolved.append(q)
            else:
                answers.append(f"{q.get('id', 'Q')}: {q['question']} -> {ans}")
        st["answers"] = answers
        if unresolved:
            st["questions"] = unresolved
            qs = " | ".join(f"{q.get('id', 'Q')}: {q['question']}" + (f" (default: {q['default']})" if q.get("default") else "")
                            for q in unresolved)
            return self._wait("question", qs + "  ->  answer with `sdlc answer package \"...\"`, or accept the "
                                               "defaults with `sdlc approve package`")
        st["questions"] = []
        return True

    # --- checkouts ---------------------------------------------------------------------
    def _base_ref(self) -> str:
        p, g = self.p, self.p.git
        base = g.get("base_branch") or gitops.current_branch(p.root)
        if g.get("merge") == "mr" and gitops.remote_url(p.root, g["remote"]):
            if gitops.fetch(p.root, g["remote"], base) and gitops.ref_exists(p.root, f"{g['remote']}/{base}"):
                return f"{g['remote']}/{base}"
        return base

    def _base_sha(self) -> str:
        if not self.p.is_git:
            return _tree_stamp(self.p.root)
        return gitops.git(["rev-parse", self._base_ref()], self.p.root)

    def _checkout(self, sha: str = "", name: str = "_package") -> tuple[Path, str]:
        """A clean checkout for testing, packaging, and deploying, never the human's own: a detached
        worktree, or for a project without git, a copy without its secrets and build output."""
        p = self.p
        path = p.worktree_root / name
        with gitops.REPO_LOCK:
            if path.exists() and p.is_git:
                gitops.worktree_remove(p.root, path)
            if path.exists():
                # Orchestrator-owned scratch left by a crash.
                shutil.rmtree(path, ignore_errors=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not p.is_git:
                shutil.copytree(p.root, path, symlinks=True,
                                ignore=lambda _d, names: [n for n in names if _skipped(n)])
                # The copy's own stamp is what it really holds, whatever the project held a moment ago.
                return path, _tree_stamp(path)
            target = sha or self._base_sha()
            gitops.git(["worktree", "add", "--quiet", "--detach", str(path), target], p.root)
        return path, target

    def _release_checkout(self, ws: Path) -> None:
        resilience.reap_servers(ws, echo=self.ctx.echo)
        with gitops.REPO_LOCK:
            if self.p.is_git:
                gitops.worktree_remove(self.p.root, ws)
            shutil.rmtree(ws, ignore_errors=True)

    def _command_env(self, extra: dict | None = None) -> dict:
        return command_env(self.scratch, extra, self._pass_env, self._isolate)[0]

    # --- survey ---------------------------------------------------------------------
    def _survey_data(self) -> dict:
        return _read_json(self.dir / "survey.json")

    def _survey(self) -> bool:
        st, p = self.st, self.p
        prompt = prompts.package_survey(p, self.dir, st.targets, st.answers)
        data, errors = None, []
        for attempt in range(2):
            res = self._spawn("dayo", prompt, role="review", schema=schemas.PACKAGE_SURVEY, phase="survey",
                              cwd=self.dir, add_dirs=[p.root, p.state_dir], team=True, max_turns=80)
            data = res.structured
            if data is None:
                return self._wait("retry", f"the survey returned no result ({res.error or 'no structured output'}); "
                                           "rerun `sdlc package`")
            errors = _survey_errors(data)
            if not errors:
                break
            prompt += "\n\n## Revise: the previous survey had these problems\n" + "\n".join(f"- {e}" for e in errors)
        _write_json(self.dir / "survey.json", data)
        if errors:
            return self._wait("question", "the survey is still incomplete: " + "; ".join(errors)
                              + ". Tell Dayo what is missing with `sdlc answer package \"...\"`")
        for a in data.get("assumptions") or []:
            memory.append(p, "assumption", a, source="dayo", ref="PACKAGE")
        (self.dir / "survey.md").write_text(render_survey(p.name, data, st.targets))
        if (data.get("app") or {}).get("kind") == "none":
            return self._wait("app", "Dayo found no runnable application here (see survey.md). Point the campaign "
                                     "at the app with `sdlc answer package \"...\"`, or design one with `sdlc intake`.")
        if not st.targets:
            rec = list((data.get("distribution") or {}).get("recommended_targets") or [])
            st["targets"] = rec or _default_targets(data.get("app") or {})
            st.note(f"targets recommended by the survey: {', '.join(st.targets)} (confirmed at the launch plan)")
        if not self._questions(data.get("open_questions") or []):
            return False
        st["stage"] = "test"
        return True

    # --- test ------------------------------------------------------------------------
    def _test(self) -> bool:
        st, p = self.st, self.p
        rnd = st.round
        survey = self._survey_data()
        if not survey:
            st["stage"] = "survey"
            return True
        qa = self.dir / "qa" / f"round-{rnd}"
        qa.mkdir(parents=True, exist_ok=True)
        ws, sha = self._checkout()
        self.echo(f"round {rnd}: testing {sha[:10]} in {ws}")
        proc, app = None, {"up": False}
        try:
            proc, app = self._bringup(ws, survey, qa)
            lenses = select_lenses(survey.get("app") or {}, st.targets, st["depth"] or "standard",
                                   self._rounds_used(), st["lens_history"] or {}, self.ctx.registry.has)
            if not app.get("up"):
                # Nothing to drive; only the store lens reads configuration without a running app.
                lenses = [(n, a) for n, a in lenses if n == "store"]
            self.echo(f"app {'UP at ' + str(app.get('url') or app.get('surface')) if app.get('up') else 'DID NOT START'}; "
                      f"testers: {', '.join(n for n, _ in lenses) or 'none'}")
            results = self._run_lenses(lenses, ws, sha, app, survey, qa, rnd)
        finally:
            stop_process(proc)
            for cmd in (survey.get("run") or {}).get("teardown") or []:
                if not refused(cmd, self._deny):
                    run_cmd(cmd, ws, qa / "teardown.log", env=self._command_env())
            self._release_checkout(ws)
        rep = aggregate(rnd, app, results)
        names = {j.get("id"): j.get("name") for j in survey.get("journeys") or []}
        for j in rep["journeys"]:
            j.setdefault("name", names.get(j["id"], ""))
        _write_json(qa / "findings.json", rep)
        (qa / "report.md").write_text(render_report(p.name, sha, rep))
        history = dict(st["lens_history"] or {})
        for lens, r in results.items():
            mine = [f for f in rep["findings"] if lens in f.get("lenses", []) and f["severity"] in OPEN]
            history[lens] = {"clean": bool(r.get("executed")) and not mine, "round": rnd}
        st["lens_history"], st["tested_sha"], st["last_report"] = history, sha, str(qa / "report.md")
        open_ = [f for f in rep["findings"] if f["severity"] in OPEN]
        journeys = results.get("journeys") or {}
        st.note(f"round {rnd}: app {'up' if app.get('up') else 'down'}, {len(open_)} open findings, "
                f"{len(rep['findings'])} total; report {qa / 'report.md'}")
        self.echo(f"readiness report: {qa / 'report.md'} ({len(open_)} blocker/major)")
        if app.get("up") and journeys.get("error"):
            return self._wait("retry", f"the journeys tester failed: {journeys.get('summary', '')[:300]}. Rerun "
                              "`sdlc package` to repeat the round (testers that finished are not rerun).")
        if app.get("up") and "journeys" in results and not journeys.get("executed"):
            return self._wait("env", "the app is up but the journeys could not be driven ("
                              + str(journeys.get("summary", ""))[:300] + "). Fix the test environment (a browser "
                              "for Playwright, a simulator or emulator), then rerun `sdlc package` to repeat the round.")
        if not st["planned"]:
            st["stage"] = "plan"
        elif open_:
            if self._rounds_used() >= self._max_rounds():
                return self._rounds_exhausted()
            st["stage"] = "plan"
        else:
            st["stage"] = "release"
        return True

    def _rounds_used(self) -> int:
        """Test rounds of the current release (a `--release` starts a fresh budget)."""
        return self.st.round - int(self.st["release_start_round"] or 1) + 1

    def _max_rounds(self) -> int:
        return int(self.pol.get("max_rounds", 3)) + int(self.st["extra_rounds"] or 0)

    def _rounds_exhausted(self) -> bool:
        return self._wait("known_issues", f"{self._rounds_used()} test rounds ran and blocker or major findings remain "
                          f"(see {self.st['last_report']}). `sdlc approve package` ships with them as known risks; "
                          "`sdlc answer package \"...\"` gives direction and allows one more round.")

    def _bringup(self, ws: Path, survey: dict, qa: Path) -> tuple[subprocess.Popen | None, dict]:
        recipe = dict(survey.get("run") or {})
        rounds = int(self.pol.get("bringup_rounds", 2))
        timeout = int(self.pol.get("ready_timeout", 240))
        app: dict = {"up": False}
        for attempt in range(rounds + 1):
            proc, app = start_app(ws, recipe, qa / f"app-{attempt + 1}.log", timeout, self.scratch,
                                  str(self.pol.get("env_file") or ""), deny=self._deny, pass_env=self._pass_env,
                                  isolate_home=self._isolate)
            if app.get("up"):
                if attempt:
                    survey["run"] = recipe
                    _write_json(self.dir / "survey.json", survey)
                    self.echo("bring-up recipe corrected by anu and saved to the survey")
                return proc, app
            stop_process(proc)
            self.echo(f"bring-up {attempt + 1} failed: {str(app.get('error', '')).splitlines()[0][:200]}")
            if attempt == rounds or not self.ctx.registry.has("anu"):
                break
            # Anu gets a folder of its own: the round's evidence (and the testers' cached results) stay out of reach.
            res = self._spawn("anu", prompts.package_recipe(self.p, ws, recipe, str(app.get("error", "")), attempt + 1),
                              role="impl", schema=schemas.RUN_RECIPE, phase=f"bringup-{attempt + 1}", cwd=ws,
                              add_dirs=[qa.parent / f"bringup-{qa.name}"], max_turns=60)
            resilience.reap_servers(ws, echo=self.ctx.echo)
            if self.p.is_git:
                gitops.restore_clean(ws)
            out = res.structured or {}
            if res.status in config.STATUS_STOP or not out.get("run"):
                app["error"] = f"{app.get('error', '')}\nanu: {out.get('question') or out.get('summary') or res.error}"
                break
            recipe = out["run"]
        return None, app

    def _run_lenses(self, lenses: list[tuple[str, str]], ws: Path, sha: str, app: dict, survey: dict,
                    qa: Path, rnd: int) -> dict[str, dict]:
        if not lenses:
            return {}
        previous = [f for f in (_read_json(self.dir / "qa" / f"round-{rnd - 1}" / "findings.json").get("findings") or [])
                    if f.get("severity") in OPEN] if rnd > 1 else []
        journeys = survey.get("journeys") or []
        caches = {lens: _read_json(qa / f".{lens}.result.json") for lens, _ in lenses}

        def one(pick: tuple[str, str]) -> tuple[str, dict]:
            lens, agent = pick
            ev = qa / lens
            cached = caches.get(lens) or {}
            if cached and cached.get("sha") == sha and cached.get("app_up") == bool(app.get("up")):
                return lens, cached
            prev = previous if lens == "journeys" else [f for f in previous if lens in (f.get("lenses") or [])]
            prompt = prompts.package_lens(self.p, lens, ws, sha, app, journeys, ev, rnd, prev, self.st.targets,
                                          self.st.answers)
            res = self._spawn(agent, prompt, role="qa", schema=schemas.PACKAGE_QA, phase=f"test-{rnd}:{lens}",
                              cwd=ev, add_dirs=[ws])
            data = res.structured or {"verdict": "BLOCK", "executed": False, "findings": [], "error": True,
                                      "summary": f"{agent} returned no result: {res.error or 'no structured output'}"}
            data.update(sha=sha, app_up=bool(app.get("up")), agent=agent)
            # Only a finished, executed run is reused on resume; "could not drive it" is retried.
            if res.structured is not None and data.get("executed"):
                _write_json(qa / f".{lens}.result.json", data)
            return lens, data

        with ThreadPoolExecutor(max_workers=min(LENS_WIDTH, len(lenses))) as pool:
            return dict(pool.map(one, lenses))

    # --- plan --------------------------------------------------------------------------
    def _report(self, rnd: int | None = None) -> dict:
        return _read_json(self.dir / "qa" / f"round-{rnd or self.st.round}" / "findings.json")

    def _plan(self) -> bool:
        st, p, ctx = self.st, self.p, self.ctx
        fix = bool(st["planned"])
        rep = self._report()
        severities = OPEN if fix else (*OPEN, "minor")
        findings = [f for f in rep.get("findings") or [] if f.get("severity") in severities]
        missing = [m for m in rep.get("missing") or [] if not fix or m.get("severity", "major") in OPEN]
        release_issues = list(st["release_issues"] or [])
        report = Path(st["last_report"] or self.dir / "qa")
        backlog = "\n".join(f"- {it.id} [{LABELS[it.status]}] {it.title} (owner {it.owner})"
                            for it in ctx.backlog.items() if it.status in ("todo", "in_progress", "blocked", "in_review"))
        prompt = prompts.package_plan(p, self.dir, report, findings, missing, st.targets, st.answers, backlog,
                                      [a.name for a in ctx.registry.subagents("dayo")], fix, self.dir / "qa",
                                      release_issues)
        data, issues = None, []
        for attempt in range(2):
            res = self._spawn("dayo", prompt, role="review", schema=schemas.PACKAGE_PLAN, phase=f"plan-{st.round}",
                              cwd=self.dir, add_dirs=[p.root, p.state_dir], team=True, max_turns=60)
            data = res.structured
            if data is None:
                return self._wait("retry", f"planning returned no result ({res.error or 'no structured output'}); "
                                           "rerun `sdlc package`")
            errors = phases._validate_plan(ctx, data)
            if not fix and not str(data.get("launch_plan") or "").strip():
                errors.append("launch_plan is empty: the human approves the plan from it")
            if EM_DASH in json.dumps(data, ensure_ascii=False):
                errors.append("the plan contains an em dash; the rule is absolute for Dayo's writing")
            review = phases._review_plan(ctx, data, p.docs_dir) if not errors and data.get("items") else None
            issues = errors + [f"[{f.get('severity')}] {f.get('issue')}" for f in (review or {}).get("findings") or []
                               if (review or {}).get("verdict") == "BLOCK"]
            if not issues:
                break
            prompt += "\n\n## Revise: the previous plan had these problems\n" + "\n".join(f"- {x}" for x in issues)
        name = "plan-proposed.json" if not fix else f"plan-round-{st.round}.json"
        _write_json(self.dir / name, data)
        if issues:
            return self._wait("question", "the launch plan still has problems after revision: " + "; ".join(issues)[:1200]
                              + ". Give Dayo direction with `sdlc answer package \"...\"`")
        if not self._questions(data.get("open_questions") or []):
            return False
        if not fix and data.get("targets") and not st["targets_from_human"]:
            # Targets change only through a launch plan the human approves, never in a fix round.
            st["targets"] = list(data["targets"])
        st["release_issues"] = []
        if not fix:
            (self.dir / "launch-plan.md").write_text(render_launch_plan(p.name, data, st, report))
            st["stage"] = "launch_gate"
            return True
        created = self._create_items(data)
        if not created:
            return self._wait("known_issues", "Dayo planned no work for the open findings (see "
                              f"{self.dir / name}). `sdlc approve package` ships with them as known risks; "
                              "`sdlc answer package \"...\"` gives direction.")
        st["stage"] = "build"
        return True

    def _create_items(self, data: dict) -> list:
        st = self.st
        before = {it.id for it in self.ctx.backlog.items()}
        created = phases.write_plan(self.ctx, data, source=f"sdlc package round {st.round}")
        for it in created:
            if it.id not in before:
                # Only new items are the campaign's own; an existing item it folded into keeps its identity.
                it.meta["package"] = int(st["campaign"] or 1)
                it.save()
        st["items"] = sorted(set(st["items"] or []) | {it.id for it in created})
        st.note(f"items for round {st.round}: {', '.join(it.id for it in created) or 'none'}")
        self.echo(f"{len(created)} item(s) for this round: {', '.join(it.id for it in created)}")
        return created

    def _launch_gate(self) -> bool:
        st = self.st
        data = _read_json(self.dir / "plan-proposed.json")
        if not data:
            st["stage"] = "plan"
            return True
        owners: dict[str, int] = {}
        for i in data.get("items") or []:
            owners[i["owner"]] = owners.get(i["owner"], 0) + 1
        rep = self._report()
        opened = len([f for f in rep.get("findings") or [] if f.get("severity") in OPEN])
        q = (f"Approve the launch plan for {', '.join(st.targets) or 'the recommended targets'}? "
             f"{len(data.get('items') or [])} items ({', '.join(f'{n} {o}' for o, n in owners.items()) or 'none'}) close "
             f"{opened} blocker/major findings and add what shipping needs. Plan: {self.dir / 'launch-plan.md'}. "
             f"Evidence: {st['last_report']}."
             + (f" You provide: {'; '.join(data.get('accounts_needed') or [])}." if data.get("accounts_needed") else ""))
        decision = self._decide("launch_plan", q)
        if decision == "rejected":
            return self._wait("gate", "launch plan rejected; give direction with `sdlc answer package \"...\"`",
                              gates=["launch_plan"])
        if decision != "approved":
            return self._wait("gate", q + "  ->  approve with `sdlc approve package`, or redirect with "
                                          "`sdlc answer package \"...\"`", gates=["launch_plan"])
        with (self.dir / "launch-plan.md").open("a") as f:
            f.write(f"\nApproved {now()}.\n")
        memory.append(self.p, "decision", f"launch plan approved: targets {', '.join(st.targets)}; channels "
                      + ", ".join(f"{c.get('target')} via {c.get('channel')}" for c in data.get("channels") or []),
                      ref="PACKAGE")
        self._create_items(data)
        st["planned"] = True
        st["stage"] = "build"
        return True

    # --- build ------------------------------------------------------------------------
    def _required(self) -> set[str]:
        """The campaign's items plus anything they wait on that is not done yet."""
        bl = self.ctx.backlog
        need, todo = set(self.st["items"] or []), list(self.st["items"] or [])
        while todo:
            it = bl.get(todo.pop())
            for d in (it.depends_on if it else []):
                dep = bl.get(d)
                if dep is not None and dep.id not in need and dep.status not in ("done", "cancelled"):
                    need.add(dep.id)
                    todo.append(dep.id)
        return need

    def _merged_by_hand(self, items: list) -> None:
        """`merge: none` leaves branches for a person; once a branch's content is in the base (a merge, a
        squash, a rebase, or a merge on the remote), its item is done."""
        if not self.p.is_git:
            return
        g, root = self.p.git, self.p.root
        bases = [g.get("base_branch") or gitops.current_branch(root)]
        if gitops.remote_url(root, g["remote"]) and gitops.fetch(root, g["remote"], bases[0]):
            bases.append(f"{g['remote']}/{bases[0]}")
        for it in items:
            if it.status != "in_review" or it["mr"] or not it["branch"] or not gitops.branch_exists(root, it["branch"]):
                continue
            base = next((b for b in bases if gitops.ref_exists(root, b) and _contains(root, b, it["branch"])), None)
            if base:
                it.set_status("done", f"branch {it['branch']} is in {base}")
                memory.append(self.p, "decision", f"{it.title}: merged by a human into {base}", ref=it.id)
                cleanup(self.p, it, merged=True)

    def _build(self) -> bool:
        st, bl = self.st, self.ctx.backlog
        if self.p.is_git:
            phases.sync_in_review(self.ctx)
        only = self._required()
        self._merged_by_hand([it for it in (bl.get(i) for i in only) if it is not None])
        unfinished = [i for i in only if (it := bl.get(i)) is not None and it.status not in ("done", "cancelled")]
        if unfinished and self.p.architecture_required():
            return self._wait("retry", "the project's architecture is not approved, so the loop builds nothing. "
                                       "Approve it with `sdlc approve architecture`, then rerun `sdlc package`.")
        if unfinished:
            phases.run_loop(self.ctx, max_items=self.max_items, parallel=self.ctx.opts.parallel, only=only)
            self._merged_by_hand([it for it in (bl.get(i) for i in only) if it is not None])
            st["items"] = sorted(only)
        items = [it for it in (bl.get(i) for i in only) if it is not None]
        blocked = [it for it in items if it.status == "blocked"]
        review = [it for it in items if it.status == "in_review"]
        pending = [it for it in items if it.status in ("todo", "in_progress")]
        if blocked:
            return self._wait("items", f"{len(blocked)} item(s) the campaign needs wait on a human: "
                              + "; ".join(f"{it.id} {it['question'] or it['blocked_reason']}"[:200] for it in blocked)
                              + ". Resolve them (`/sdlc:unblock`), then rerun `sdlc package`.")
        if review:
            return self._wait("merge", "these wait for a merge: "
                              + ", ".join(f"{it.id} ({it['mr'].split('|')[-1] if it['mr'] else 'branch ' + str(it['branch'])})"
                                          for it in review)
                              + ". Merge them (then `sdlc sync` for merge requests), and rerun `sdlc package`.")
        if pending:
            return self._wait("retry", f"{len(pending)} item(s) are not finished ({', '.join(it.id for it in pending)}); "
                              "the build stopped early (see the run summary). Rerun `sdlc package` to continue.")
        if self._base_sha() == st["tested_sha"]:
            open_ = [f for f in self._report().get("findings") or [] if f.get("severity") in OPEN]
            if (open_ or st["release_issues_pending"]) and not st["accept_known_issues"]:
                return self._wait("known_issues", "nothing new was merged since the last test, and "
                                  + (f"{len(open_)} blocker/major findings are still open" if open_ else
                                     "the last release candidate failed")
                                  + ". `sdlc approve package` ships with them as known risks; "
                                  "`sdlc answer package \"...\"` gives direction.")
            st["stage"] = "release"
            return True
        st["round"] = st.round + 1
        st["release_issues_pending"] = False
        st["stage"] = "test"
        return True

    # --- release ----------------------------------------------------------------------
    def _release(self) -> bool:
        st, p = self.st, self.p
        clear_release_approvals(st)
        rel = self.dir / "release"
        rel.mkdir(parents=True, exist_ok=True)
        ws, sha = self._checkout()
        problems: list[str] = []
        hard: list[str] = []
        man: dict = {}
        checks: list[dict] = []
        tayo: dict = {"verdict": "NOT RUN", "summary": "not run"}
        gk: dict = {"verdict": "NOT RUN", "summary": "not run"}
        evidence = ""
        try:
            res = self._spawn("anu", prompts.release_manifest(p, ws, sha, self.dir / "launch-plan.md", st.targets,
                                                              st.answers),
                              role="review", schema=schemas.RELEASE_MANIFEST, phase="release-manifest", cwd=ws,
                              add_dirs=[self.dir], team=True, max_turns=60)
            if res.structured is None:
                return self._wait("retry", f"the release manifest returned no result ({res.error}); rerun `sdlc package`")
            man = res.structured
            _write_json(rel / "manifest.json", man)
            if res.status in config.STATUS_STOP:
                # Usually something only the human has: an account, a domain, a signing identity.
                return self._wait("question", f"anu cannot declare the release yet: {man.get('question') or man.get('summary')}"
                                  "  ->  answer with `sdlc answer package \"...\"` (the release is prepared again "
                                  "with your answer)")
            hard += _manifest_problems(man, st.targets)
            if not hard:
                # Scan the candidate before anything is built in it, so build output cannot add noise.
                tayo = self._spawn("tayo", prompts.release_scan(p, ws, sha), role="review", schema=schemas.REVIEW,
                                   phase="release-scan", cwd=ws, add_dirs=[self.dir]).structured or \
                    {"verdict": "BLOCK", "summary": "the security scan returned no verdict", "findings": []}
                if tayo.get("verdict") == "BLOCK":
                    problems.append("security scan blocked: " + tayo.get("summary", "")[:400])
                log = rel / "build.log"
                log.write_text(f"# release candidate {sha} build and preflight (no credentials, scratch HOME)\n")
                env = self._command_env()
                for e in man.get("targets") or []:
                    for kind, cmd in [("build", e.get("build"))] + [("preflight", c) for c in e.get("preflight") or []]:
                        if not cmd:
                            continue
                        rule = refused(cmd, self._deny)
                        if rule:
                            checks.append({"target": e["target"], "kind": kind, "cmd": cmd, "ok": False, "rc": -1})
                            hard.append(f"{e['target']} {kind} `{cmd}` was refused: `{rule}` ships or mutates something, "
                                        "so it belongs in `deploy`, which a human approves")
                            continue
                        self.echo(f"{e['target']} {kind}: {cmd}")
                        ok, rc = run_cmd(cmd, ws, log, env=env)
                        checks.append({"target": e["target"], "kind": kind, "cmd": cmd, "ok": ok, "rc": rc})
                        if not ok:
                            hard.append(f"{e['target']} {kind} failed (exit {rc}): `{cmd}`; log {log}")
                evidence = render_evidence(self.dir, st, self._report(), checks, tayo, man)
                gk = self._spawn(self._agent("jummy-release-gatekeeper", "jummy"),
                                 prompts.release_decision(p, ws, sha, evidence), role="review", schema=schemas.REVIEW,
                                 phase="release-decision", cwd=ws, add_dirs=[self.dir]).structured or \
                    {"verdict": "BLOCK", "summary": "the release gatekeeper returned no verdict", "findings": []}
                if gk.get("verdict") == "BLOCK":
                    problems.append("release decision BLOCK: " + gk.get("summary", "")[:400])
        finally:
            self._release_checkout(ws)
        problems = hard + problems
        cand = {"sha": sha, "at": now(), "manifest": man, "checks": checks, "tayo": tayo, "gatekeeper": gk,
                "problems": problems, "accepted_known_issues": bool(st["accept_known_issues"])}
        _write_json(rel / "candidate.json", cand)
        (rel / "release-candidate.md").write_text(render_candidate(p.name, cand, evidence))
        if problems and (hard or not st["accept_known_issues"]):
            # A human may ship over open findings, never over a release that cannot be built or declared.
            st["release_failures"] = int(st["release_failures"] or 0) + 1
            st.note("release candidate rejected: " + "; ".join(problems)[:600])
            if self._rounds_used() >= self._max_rounds() or st["release_failures"] >= self._max_rounds():
                if hard:
                    return self._wait("known_issues", "the release candidate cannot be built or declared: "
                                      + "; ".join(hard)[:800] + ". `sdlc answer package \"...\"` gives direction and "
                                      "allows one more round.", hard=True)
                return self._wait("known_issues", "the release candidate failed: " + "; ".join(problems)[:800]
                                  + ". `sdlc approve package` ships anyway with these as known risks; "
                                  "`sdlc answer package \"...\"` gives direction and allows one more round.")
            st["release_issues"], st["release_issues_pending"] = problems, True
            st["stage"] = "plan"
            return True
        st["candidate_sha"], st["candidate_fp"] = sha, fingerprint(cand)
        st["stage"] = "release_gate"
        return True

    def _release_gate(self) -> bool:
        st = self.st
        cand = _read_json(self.dir / "release" / "candidate.json")
        if not cand or st["candidate_fp"] != fingerprint(cand):
            # Missing, or changed since it was prepared: prepare it again rather than trust it.
            st.note("the release candidate record is missing or changed; preparing it again")
            st["stage"] = "release"
            return True
        sha, fp = cand["sha"], st["candidate_fp"]
        if self._base_sha() != sha:
            st.note(f"base moved past the candidate {sha[:10]}; preparing a new candidate")
            st["stage"] = "release"
            return True
        gates_ = ["production_release"]
        if (cand.get("tayo") or {}).get("verdict") == "PASS_WITH_RISKS":
            gates_.append("accepted_security_risk")
        pending = [g for g in gates_ if self._decide(g, "", bind=fp) != "approved"]
        if pending:
            return self._wait("gate", release_question(self.dir, cand, st.targets), gates=pending)
        st["stage"] = "deploy"
        return True

    # --- deploy and verify ---------------------------------------------------------------
    def _deploy(self) -> bool:
        st = self.st
        cand = _read_json(self.dir / "release" / "candidate.json")
        fp = fingerprint(cand) if cand else ""
        if not cand or fp != st["candidate_fp"] or st.approvals.get("production_release") != fp:
            st.note("deploy refused: the approval does not cover this release record")
            st["stage"] = "release_gate"
            return True
        sha, targets = cand["sha"], (cand.get("manifest") or {}).get("targets") or []
        missing = sorted({s for e in targets for s in e.get("secrets") or [] if not os.environ.get(s)})
        if missing:
            return self._wait("env", f"the deploy needs {', '.join(missing)} in the environment that runs "
                                     "`sdlc package`. Export them in that shell or CI job (never in a file in the "
                                     "repository), then rerun `sdlc package`.")
        deployed = dict(st["deployed"] or {})
        redact = _secret_values([s for e in targets for s in e.get("secrets") or []])
        ws, holds = self._checkout(sha, name="_package-deploy")
        if holds != sha:
            self._release_checkout(ws)
            clear_release_approvals(st)
            st.note(f"the project changed after the release was approved ({sha[:10]} became {holds[:10]})")
            st["stage"] = "release"
            return True
        try:
            for e in targets:
                t = e["target"]
                if (deployed.get(t) or {}).get("fp") == fp:
                    continue
                log = self.dir / "release" / f"deploy-{t}.log"
                for kind in ("build", "deploy"):
                    cmd = e.get(kind)
                    if not cmd:
                        continue
                    self.echo(f"{t} {kind}: {cmd}")
                    ok, rc = run_cmd(cmd, ws, log, env=env_for_commands(), redact=redact)
                    if not ok:
                        st["deployed"] = deployed
                        return self._wait("deploy", f"{t} {kind} failed (exit {rc}); log {log}. Fix the cause and "
                                          "rerun `sdlc package` (targets already shipped are skipped)"
                                          + (f", or `sdlc package rollback {t}` once one has shipped." if deployed else "."))
                deployed[t] = {"sha": sha, "fp": fp, "at": now(), "entry": e}
                st["deployed"] = deployed
                st["released_fp"] = fp
                st.note(f"deployed {t} through {e.get('channel')} at {sha[:10]}")
                st.save()
                memory.append(self.p, "decision", f"released {t} through {e.get('channel')} "
                              f"({e.get('track') or 'default track'}) at {sha[:10]}", ref="PACKAGE")
        finally:
            self._release_checkout(ws)
        st["stage"] = "verify"
        return True

    def _verify(self) -> bool:
        st, p = self.st, self.p
        deployed = st["deployed"] or {}
        survey = self._survey_data()
        results: dict[str, dict] = {}
        redact = _secret_values([s for d in deployed.values() for s in (d.get("entry") or {}).get("secrets") or []])
        for t, d in deployed.items():
            e = d.get("entry") or {}
            r: dict = {"channel": e.get("channel"), "track": e.get("track"), "checks": [], "ok": True, "certain": False}
            if e.get("verify_cmd"):
                log = self.dir / "release" / f"verify-{t}.log"
                ok, rc = run_cmd(e["verify_cmd"], self.dir / "release", log, env=env_for_commands(), redact=redact)
                if not ok:
                    time.sleep(VERIFY_RETRY_DELAY)
                    ok, rc = run_cmd(e["verify_cmd"], self.dir / "release", log, env=env_for_commands(), redact=redact)
                r["checks"].append(f"`{e['verify_cmd']}`: {'ok' if ok else f'exit {rc}, twice'}")
                r["ok"], r["certain"] = ok, not ok
            if e.get("verify_url"):
                ev = self.dir / "release" / f"live-{t}"
                ev.mkdir(parents=True, exist_ok=True)
                plan = ev / "launch-plan.md"
                if (self.dir / "launch-plan.md").exists():
                    shutil.copyfile(self.dir / "launch-plan.md", plan)
                # The validator works only in its own folder: it cannot reach the release record or the state.
                res = self._spawn(self._agent("jummy-e2e-engineer", "jummy"), prompts.live_validation(
                    p, t, e["verify_url"], survey.get("journeys") or [], ev, plan),
                    role="qa", schema=schemas.PACKAGE_QA, phase=f"verify:{t}", cwd=ev, add_dirs=[])
                v = res.structured or {"verdict": "BLOCK", "executed": False, "summary": res.error or "no result"}
                r["checks"].append(f"live validation of {e['verify_url']}: {v.get('verdict')} "
                                   f"({'executed' if v.get('executed') else 'NOT executed'}): {v.get('summary', '')[:300]}")
                if v.get("verdict") == "BLOCK":
                    r["ok"] = False
                    blocker = any(f.get("severity") == "blocker" for f in v.get("findings") or [])
                    # Rolling back on a tester's word alone is too easy to trigger; the orchestrator confirms it.
                    r["certain"] = r["certain"] or (bool(v.get("executed")) and blocker
                                                    and not _answers_http(e["verify_url"]))
                r["url"] = e["verify_url"]
            if not e.get("verify_cmd") and not e.get("verify_url"):
                r["unverified"] = True
                r["checks"].append("no verify command or URL was declared: not verified")
            results[t] = r
        _write_json(self.dir / "release" / "live.json", results)
        failed = [t for t, r in results.items() if not r["ok"]]
        if failed:
            detail = "; ".join(f"{t}: {' / '.join(results[t]['checks'])}" for t in failed)[:900]
            sure = [t for t in failed if results[t]["certain"]]
            if self.pol.get("auto_rollback") and sure:
                done = [t for t in sure if self._rollback_one(t)[0]]
                if done:
                    clear_release_approvals(st)
                    st["release_issues"] = [f"live validation failed and {t} was rolled back: {detail}" for t in done]
                    st["release_issues_pending"] = True
                    st["stage"] = "plan"
                return self._wait("live", f"live validation failed ({detail}); rolled back {', '.join(done) or 'nothing'}. "
                                  "Rerun `sdlc package` to plan the fix, or `sdlc answer package \"...\"` with direction.")
            return self._wait("live", f"live validation failed: {detail}. `sdlc package rollback "
                              f"{failed[0]}` restores the previous release; `sdlc answer package \"...\"` plans a fix "
                              "forward; rerunning `sdlc package` validates again.")
        cand = _read_json(self.dir / "release" / "candidate.json")
        (self.dir / "launch-report.md").write_text(render_launch_report(p.name, st, cand, results, self._report()))
        memory.append(p, "decision", f"launch complete: {', '.join(results)} live", ref="PACKAGE")
        st.note("campaign complete")
        st["stage"] = "done"
        return True

    def _rollback_one(self, target: str) -> tuple[bool, str]:
        """Run the rollback that was approved with the release of `target`, from that release's commit."""
        d = (self.st["deployed"] or {}).get(target)
        if not d:
            return False, f"{target} has not been deployed by this campaign"
        entry = d.get("entry") or {}
        if not entry.get("rollback"):
            return False, f"no rollback was declared for {target}; restore it by hand ({entry.get('notes', '')})"
        redact = _secret_values(entry.get("secrets") or [])
        ws, _ = self._checkout(d.get("sha", ""), name="_package-rollback")
        try:
            ok, rc = run_cmd(entry["rollback"], ws, self.dir / "release" / f"rollback-{target}.log",
                             env=env_for_commands(), redact=redact)
        finally:
            self._release_checkout(ws)
        self.st.note(f"rollback of {target}: {'ok' if ok else f'failed (exit {rc})'}")
        memory.append(self.p, "decision", f"rolled back {target}: {'ok' if ok else 'FAILED'}", ref="PACKAGE")
        if not ok:
            return False, f"the rollback of {target} failed (exit {rc}); see release/rollback-{target}.log"
        deployed = dict(self.st["deployed"] or {})
        deployed.pop(target, None)
        self.st["deployed"] = deployed
        return True, f"rolled back {target}"


# ---------------------------------------------------------------------------
# Human actions and status
# ---------------------------------------------------------------------------

def approve(ctx: Context, note: str = "", sha: str = "") -> str:
    with campaign_lock(ctx.project) as held:
        if not held:
            return LOCKED.format(lock=ctx.project.path("locks", "package.lock"))
        return _approve(ctx, note, sha)


def _approve(ctx: Context, note: str, sha: str) -> str:
    st = State(ctx.project)
    if not st.data:
        return "no package campaign; run `sdlc package` first"
    w = st["waiting"] or {}
    kind = w.get("kind")
    if kind == "gate":
        gates_ = list(w.get("gates") or [])
        if any(g in HUMAN_ONLY for g in gates_):
            cand_sha = str(st["candidate_sha"] or "")
            if len(sha) < 7 or not re.fullmatch(r"[0-9a-f]+", sha.lower()) or not cand_sha.startswith(sha.lower()):
                return (f"approving a production release takes the commit it ships: read "
                        f"{st.dir / 'release' / 'release-candidate.md'}, then run "
                        f"`sdlc approve package --sha {cand_sha[:10]}`")
        for g in gates_:
            st.approvals[g] = st["candidate_fp"] if g in HUMAN_ONLY else "yes"
        memory.append(ctx.project, "decision", f"package gates approved by a human: {', '.join(gates_)}. "
                      + note, source="human", ref="PACKAGE")
    elif kind == "question":
        if not st["questions"]:
            return ("this needs direction, not an approval: " + str(w.get("question", ""))[:400]
                    + "  ->  `sdlc answer package \"...\"`")
        answers = st.answers
        for q in st["questions"] or []:
            answers.append(f"{q.get('id', 'Q')}: {q['question']} -> {q.get('default') or 'your call'} (default accepted by a human)")
        st["answers"], st["questions"] = answers, []
    elif kind == "policy":
        st["policy_digest"] = policy_digest(ctx.project)
        memory.append(ctx.project, "decision", "package safety settings changed and accepted by a human. " + note,
                      source="human", ref="PACKAGE")
    elif kind == "known_issues":
        if w.get("hard"):
            return ("a release that cannot be built or declared cannot be shipped: " + str(w.get("question", ""))[:400]
                    + "  ->  give direction with `sdlc answer package \"...\"`")
        st["accept_known_issues"] = True
        st["stage"] = "release"
        memory.append(ctx.project, "decision", "package: ship with the open findings as known risks. " + note,
                      source="human", ref="PACKAGE")
    else:
        return f"nothing to approve: the campaign is waiting on {kind or 'nothing'}" + \
            (f" ({w.get('question')})" if w else "") + "; rerun `sdlc package`"
    if note:
        st["answers"] = st.answers + [f"approval note: {note}"]
    st["waiting"] = None
    st.note(f"approved ({kind})")
    st.save()
    memory.resolve_blocker(ctx.project, "PACKAGE", f"approved {kind} {note}".strip())
    return f"package {kind} approved; `sdlc package` continues from {st.stage}"


def answer(ctx: Context, text: str) -> str:
    with campaign_lock(ctx.project) as held:
        if not held:
            return LOCKED.format(lock=ctx.project.path("locks", "package.lock"))
        return _answer(ctx, text)


def _answer(ctx: Context, text: str) -> str:
    st = State(ctx.project)
    if not st.data:
        return "no package campaign; run `sdlc package` first"
    w = st["waiting"] or {}
    kind, stage = w.get("kind"), st.stage
    st["answers"] = st.answers + [f"{now()}: {text}"]
    if kind == "gate" and stage == "launch_gate":
        st.approvals.pop("launch_plan", None)
        st["stage"] = "plan"
    elif kind in ("gate", "live", "known_issues"):
        if kind == "known_issues":
            st["extra_rounds"] = int(st["extra_rounds"] or 0) + 1
        clear_release_approvals(st)
        st["release_issues"], st["release_issues_pending"] = [f"direction from the human: {text}"], True
        st["stage"] = "plan"
    elif kind == "question" and stage == "survey" and (st.dir / "survey.json").exists() and \
            not _survey_errors(_read_json(st.dir / "survey.json")):
        st["stage"] = "test"
    elif kind == "app":
        st["stage"] = "survey"
    # Otherwise the stage reruns with the answer: survey and plan questions, the release manifest's
    # question, or a note recorded while the campaign waits on something else.
    st["waiting"], st["questions"] = None, []
    st.note(f"answered: {text[:200]}")
    st.save()
    memory.resolve_blocker(ctx.project, "PACKAGE", text)
    return f"package answered; `sdlc package` continues from {st.stage}"


def rollback(ctx: Context, target: str = "") -> tuple[bool, str]:
    with campaign_lock(ctx.project) as held:
        if not held:
            return False, LOCKED.format(lock=ctx.project.path("locks", "package.lock"))
        camp = Campaign(ctx)
        deployed = camp.st["deployed"] or {}
        if not deployed:
            return False, "nothing has been deployed by this campaign"
        if target and target not in deployed:
            return False, f"{target} is not deployed by this campaign (deployed: {', '.join(deployed)})"
        outcomes = [camp._rollback_one(t) for t in ([target] if target else list(deployed))]
        done = [m for ok, m in outcomes if ok]
        if done:
            clear_release_approvals(camp.st)
            camp.st["release_issues"] = [f"{m} after the release" for m in done]
            camp.st["release_issues_pending"] = True
            camp.st["stage"], camp.st["waiting"] = "plan", None
        camp.st.save()
        msg = "; ".join(m for _, m in outcomes)
        if done:
            msg += ". Rerun `sdlc package` to plan the fix, with `sdlc answer package \"...\"` for direction"
        return bool(done) and all(ok for ok, _ in outcomes), msg


def status_line(project: Project) -> str:
    st = State(project)
    if not st.data:
        return ""
    w = st["waiting"] or {}
    line = (f"Package: campaign {st['campaign'] or 1}, stage {st.stage}, round {st.round}, targets "
            f"{', '.join(st.targets) or '-'}")
    if st["deployed"]:
        line += ", deployed " + ", ".join(f"{t} at {str((d or {}).get('sha', ''))[:10]}" for t, d in st["deployed"].items())
    if w:
        line += f"\n  waiting ({w.get('kind')}): {w.get('question')}"
    return line


def status(project: Project, backlog) -> str:
    st = State(project)
    if not st.data:
        return "No package campaign yet. Start one with `sdlc package [--target web,ios,android]`."
    out = [status_line(project), f"  depth {st['depth']}; state {st.dir}"]
    if st["last_report"]:
        out.append(f"  last readiness report: {st['last_report']}")
    if (st.dir / "launch-plan.md").exists():
        out.append(f"  launch plan: {st.dir / 'launch-plan.md'}")
    if (st.dir / "release" / "release-candidate.md").exists():
        out.append(f"  release candidate: {st.dir / 'release' / 'release-candidate.md'}")
    items = [it for it in (backlog.get(i) for i in st["items"] or []) if it is not None]
    if items:
        out.append("  items: " + ", ".join(f"{it.id} {LABELS[it.status]}" for it in items))
    if (st.dir / "launch-report.md").exists():
        out.append(f"  launch report: {st.dir / 'launch-report.md'}")
    out += ["  recent:"] + [f"    {h}" for h in (st["history"] or [])[-6:]]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Rendering (orchestrator-written records of what agents decided)
# ---------------------------------------------------------------------------

def _survey_errors(data: dict) -> list[str]:
    errors = []
    app = data.get("app") or {}
    if app.get("kind") not in ("library", "none") and not str((data.get("run") or {}).get("start") or "").strip():
        errors.append("no start command in `run`: the orchestrator must be able to start the app for testers")
    if app.get("has_ui", True) and app.get("kind") not in ("library", "none", "api", "cli") and not data.get("journeys"):
        errors.append("no critical journeys: testers need the journeys a customer attempts")
    if EM_DASH in json.dumps(data, ensure_ascii=False):
        errors.append("the survey contains an em dash; the rule is absolute for Dayo's writing")
    return errors


def _default_targets(app: dict) -> list[str]:
    kind = app.get("kind")
    plats = {str(x).lower() for x in app.get("platforms") or []}
    if kind == "mobile":
        return [t for t in ("ios", "android") if t in plats] or ["ios", "android"]
    if kind == "desktop":
        return ["desktop"]
    if kind == "api":
        return ["api"]
    return ["web"]


def _yn(v) -> str:
    return "yes" if v else "no"


def render_survey(name: str, data: dict, targets: list[str]) -> str:
    app, run = data.get("app") or {}, data.get("run") or {}
    dist = data.get("distribution") or {}
    out = [f"# Package survey: {name}", "", f"Surveyed {now()} by Dayo.", "", "## Summary", "", data.get("summary", ""), "",
           "## The app", "",
           f"- Kind: {app.get('kind')}; frameworks: {', '.join(app.get('frameworks') or []) or '-'}; "
           f"platforms: {', '.join(app.get('platforms') or []) or '-'}",
           f"- UI {_yn(app.get('has_ui'))}; API {_yn(app.get('has_api'))}; sign-in {_yn(app.get('has_auth'))}; "
           f"payments {_yn(app.get('has_payments'))}; personal data {_yn(app.get('personal_data'))}", "",
           "## How the orchestrator starts it", "",
           f"- Surface: {run.get('surface')}" + (f"; URL: {run['url']}" if run.get("url") else ""),
           f"- Setup: {', '.join(f'`{c}`' for c in run.get('setup') or []) or 'none'}",
           f"- Start: `{run.get('start', '')}`; ready when: {run.get('ready', 'http')}"
           + (f" (`{run['ready_match']}`)" if run.get("ready_match") else ""),
           ]
    if run.get("notes"):
        out.append(f"- Notes: {run['notes']}")
    out += ["", "## Critical journeys", ""]
    for j in data.get("journeys") or []:
        steps = "; ".join(j.get("steps") or [])
        out.append(f"- {j['id']} {j['name']}" + (f": {steps}" if steps else "") + (f" ({j['why']})" if j.get("why") else ""))
    out += ["", "## Distribution", "", f"- Today: {', '.join(dist.get('existing') or []) or 'nothing found'}",
            f"- Recommended targets: {', '.join(dist.get('recommended_targets') or []) or '-'}"
            + (f"; asked for: {', '.join(targets)}" if targets else "")]
    if dist.get("notes"):
        out.append(f"- {dist['notes']}")
    if data.get("gaps"):
        out += ["", "## Launch gaps seen in the repository", ""] + [f"- {g}" for g in data["gaps"]]
    if data.get("assumptions"):
        out += ["", "## Assumptions", ""] + [f"- {a}" for a in data["assumptions"]]
    return "\n".join(out).rstrip() + "\n"


def render_launch_plan(name: str, data: dict, st: State, report: Path) -> str:
    out = [f"# Launch plan: {name}", "",
           f"Proposed {now()} by Dayo from readiness round {st.round} ({report}). Targets: {', '.join(st.targets)}.",
           "", data.get("launch_plan", "").strip(), ""]
    if data.get("channels"):
        out += ["## Channels", "", "| Target | Channel | Track | Why | Cost |", "| --- | --- | --- | --- | --- |"]
        out += [f"| {c.get('target')} | {c.get('channel')} | {c.get('track', '')} | {c.get('why', '')} | {c.get('cost', '')} |"
                for c in data["channels"]]
        out.append("")
    if data.get("accounts_needed"):
        out += ["## What you provide", ""] + [f"- {a}" for a in data["accounts_needed"]] + [""]
    items = data.get("items") or []
    out += [f"## Work ({len(items)} items)", ""]
    for i in items:
        deps = f"; after {', '.join(i.get('depends_on') or [])}" if i.get("depends_on") else ""
        out.append(f"### {i['key']}: {i['title']} ({i['owner']}, {i.get('type', 'feat')}, p{i.get('priority', 3)}{deps})")
        if i.get("description"):
            out.append(i["description"].strip())
        out += [f"- {c}" for c in i.get("acceptance_criteria") or []] + [""]
    return "\n".join(out).rstrip() + "\n"


def render_evidence(pkg: Path, st: State, rep: dict, checks: list[dict], tayo: dict, man: dict) -> str:
    rounds = sorted(pkg.glob("qa/round-*/report.md"))
    findings = rep.get("findings") or []
    lines = [f"- Readiness reports: {', '.join(str(r) for r in rounds) or 'none'} (final: {st['last_report']})",
             f"- Final round {rep.get('round')}: app {'up' if (rep.get('app') or {}).get('up') else 'DOWN'}; verdicts "
             + ", ".join(f"{k} {v.get('verdict')}{'' if v.get('executed') else ' (NOT executed)'}"
                         for k, v in (rep.get("verdicts") or {}).items()),
             "- Journeys: " + (", ".join(f"{j['id']} {j['result']}" for j in rep.get("journeys") or []) or "none recorded"),
             "- Open findings: " + ("; ".join(f"{f['id']} [{f['severity']}] {f['title']}" for f in findings)[:1500] or "none"),
             "- Build and preflight: " + ("; ".join(f"{c['target']} {c['kind']} {'ok' if c['ok'] else 'FAILED'}"
                                                  for c in checks) or "none declared"),
             f"- Security scan (tayo): {tayo.get('verdict')}: {tayo.get('summary', '')[:500]}",
             "- Manifest: " + "; ".join(f"{e.get('target')} via {e.get('channel')} ({e.get('track') or 'default'})"
                                        for e in man.get("targets") or [])]
    if st["accept_known_issues"]:
        lines.append("- The human chose to ship with the open findings as known risks.")
    return "\n".join(lines)


def render_candidate(name: str, cand: dict, evidence: str) -> str:
    gk, man = cand.get("gatekeeper") or {}, cand.get("manifest") or {}
    out = [f"# Release candidate: {name} at {cand['sha'][:10]}", "", f"Prepared {cand['at']}.", "",
           f"## Decision: {gk.get('verdict')}", "", gk.get("summary", ""), ""]
    if gk.get("risks"):
        out += ["Carried risks:"] + [f"- {r}" for r in gk["risks"]] + [""]
    if cand.get("problems"):
        out += ["## Problems", ""] + [f"- {x}" for x in cand["problems"]] + [""]
    out += ["## Evidence", "", evidence, "", "## Release manifest", ""]
    for e in man.get("targets") or []:
        out += [f"### {e.get('target')}: {e.get('channel')} ({e.get('track') or 'default track'})",
                f"- Build: `{e.get('build') or '-'}`",
                f"- Preflight: {', '.join(f'`{c}`' for c in e.get('preflight') or []) or '-'}",
                f"- Deploy: `{e.get('deploy')}`",
                "- Verify: " + (" and ".join(x for x in (e.get("verify_url"), f"`{e['verify_cmd']}`" if e.get("verify_cmd")
                                                       else "") if x) or "not declared"),
                f"- Rollback: `{e.get('rollback') or 'none declared'}`",
                f"- Needs in the environment: {', '.join(e.get('secrets') or []) or 'nothing'}"]
        if e.get("notes"):
            out.append(f"- Notes: {e['notes']}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def render_launch_report(name: str, st: State, cand: dict, live: dict, rep: dict) -> str:
    man = {e["target"]: e for e in (cand.get("manifest") or {}).get("targets") or []}
    out = [f"# Launch report: {name}", "", f"Shipped {now()} from {cand.get('sha', '')[:10]} after {st.round} test "
           f"round(s).", "", "## Where it is live", "", "| Target | Channel | Track | Verified |", "| --- | --- | --- | --- |"]
    for t, r in live.items():
        out.append(f"| {t} | {r.get('channel')} | {r.get('track') or ''} | "
                   f"{'NOT verified' if r.get('unverified') else 'yes'}{(' ' + r['url']) if r.get('url') else ''} |")
    gk, tayo = cand.get("gatekeeper") or {}, cand.get("tayo") or {}
    out += ["", "## Quality evidence", "", f"- Release decision: {gk.get('verdict')}: {gk.get('summary', '')}",
            f"- Security scan: {tayo.get('verdict')}: {tayo.get('summary', '')[:400]}",
            f"- Final readiness report: {st['last_report']}"]
    known = [f for f in rep.get("findings") or [] if f.get("severity") != "info"]
    if known:
        out += ["", "## Known issues carried", ""] + [f"- {f['id']} [{f['severity']}] {f['title']}" for f in known]
    notes = [f"- {t}: {e['notes']}" for t, e in man.items() if e.get("notes")]
    out += ["", "## Next steps for you", ""] + (notes or ["- Watch the first real users: errors, support requests, and "
                                                         "store reviews."])
    out += ["- Roll back a target with `sdlc package rollback <target>` if something goes wrong."]
    return "\n".join(out).rstrip() + "\n"
