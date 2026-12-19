"""Tunable settings for the sdlc harness.

Everything that depends on the local `claude` CLI or on house policy lives here,
so adapting the harness to a new CLI version or a stricter permission posture is
a one-file change. Environment variables override the defaults; per-project
policy lives in each project's `.sdlc/project.yaml` and overrides these.
"""
from __future__ import annotations
import os
from pathlib import Path


def agents_dir(home: Path) -> Path | None:
    """The roster: `.claude/agents` in a workspace; inside the plugin, `roster/` (the full team,
    read only by the harness) before `agents/` (the few agents sessions load)."""
    for d in (home / ".claude" / "agents", home / "roster", home / "agents"):
        if d.is_dir():
            return d
    return None


def is_plugin(home: Path) -> bool:
    return (home / ".claude-plugin" / "plugin.json").is_file()


def data_home(home: Path) -> Path:
    """Stable place for light-mode project state and worktrees. Inside a workspace it
    is `<home>/.sdlc`; for the plugin (whose directory is replaced on every update)
    it is `~/.sdlc`. SDLC_DATA overrides both."""
    if os.environ.get("SDLC_DATA"):
        return Path(os.environ["SDLC_DATA"]).expanduser()
    return (Path.home() / ".sdlc") if is_plugin(home) else (home / ".sdlc")


def constitution_path(home: Path) -> Path:
    for p in (home / "CLAUDE.md", home / "reference" / "constitution.md"):
        if p.is_file():
            return p
    return home / "CLAUDE.md"


def workspace_root(start: Path | None = None) -> Path:
    """Walk up from `start` (or cwd) until a directory holds an sdlc roster."""
    cur = (start or Path.cwd()).resolve()
    for d in (cur, *cur.parents):
        if (d / ".claude" / "agents").is_dir():
            return d
    return cur


# The claude binary. Point SDLC_CLAUDE_BIN at a full-featured CLI if `claude` on
# PATH is a restricted wrapper (the test suite points it at a fake).
CLAUDE_BIN = os.environ.get("SDLC_CLAUDE_BIN", "claude")

# Optional default sdlc home (the workspace holding `.claude/agents`). The sdlc-run
# wrapper exports this so the harness runs from anywhere.
DEFAULT_ROOT = os.environ.get("SDLC_ROOT", "")

# Legacy pipeline only: expand each senior step into real subagent processes.
SPAWN_SUBAGENTS = os.environ.get("SDLC_SPAWN_SUBAGENTS", "0") == "1"

# Headless output format: "stream-json" (live, parsed) or "text" (captured whole).
OUTPUT_FORMAT = os.environ.get("SDLC_OUTPUT_FORMAT", "stream-json")

# Legacy cap on turns per spawned agent; the loop uses MAX_TURNS_BY_ROLE.
MAX_TURNS = int(os.environ.get("SDLC_MAX_TURNS", "40"))

# Turn caps per role in the delivery loop. A senior that delegates spends one turn
# per delegation, so implementers need headroom.
MAX_TURNS_BY_ROLE = {
    "impl": int(os.environ.get("SDLC_MAX_TURNS_IMPL", "200")),
    "design": int(os.environ.get("SDLC_MAX_TURNS_DESIGN", "150")),
    "review": int(os.environ.get("SDLC_MAX_TURNS_REVIEW", "40")),
    "triage": int(os.environ.get("SDLC_MAX_TURNS_TRIAGE", "30")),
    "qa": int(os.environ.get("SDLC_MAX_TURNS_QA", "150")),
}

# Token economy. Every spawn is a fresh Claude Code process, and its fixed context (system
# prompt, tool definitions, skills, connectors, auto-memory) is paid again on every turn. Lean
# spawns load only what the role uses and keep the system prompt identical across worktrees,
# so spawns share the prompt cache. Measured: about 43k tokens of startup context per spawn
# drops to about 3k new plus cached reads. Set SDLC_LEAN_SPAWN=0 to restore full sessions.
LEAN_SPAWN = os.environ.get("SDLC_LEAN_SPAWN", "1") == "1"

# Reasoning effort per role (low | medium | high | xhigh | max; "" keeps the CLI default).
# Thinking tokens are output tokens, the most expensive kind. Projects override with
# `policy.effort` in project.yaml.
EFFORT_BY_ROLE = {
    "impl": os.environ.get("SDLC_EFFORT_IMPL", "medium"),
    "design": os.environ.get("SDLC_EFFORT_DESIGN", "high"),
    "review": os.environ.get("SDLC_EFFORT_REVIEW", "medium"),
    "triage": os.environ.get("SDLC_EFFORT_TRIAGE", "low"),
    "qa": os.environ.get("SDLC_EFFORT_QA", "medium"),
}

# Model per role, overriding the agent's own model ("" keeps the agent's). Reviewers default
# to Sonnet; Dayo's design work keeps its own model. `qa` is the independent user testing that
# `sdlc package` runs against the live app. Projects override with `policy.models`.
MODEL_BY_ROLE = {
    "impl": os.environ.get("SDLC_MODEL_IMPL", ""),
    "design": os.environ.get("SDLC_MODEL_DESIGN", ""),
    "review": os.environ.get("SDLC_MODEL_REVIEW", "sonnet"),
    "triage": os.environ.get("SDLC_MODEL_TRIAGE", "sonnet"),
    "qa": os.environ.get("SDLC_MODEL_QA", ""),
}

# Diffs up to this many characters are put straight into review prompts, so reviewers do not
# spend turns (each re-reading the whole context) opening files to find the change.
INLINE_DIFF_CHARS = int(os.environ.get("SDLC_INLINE_DIFF_CHARS", "30000"))

# Per-agent wall-clock timeout in seconds.
AGENT_TIMEOUT = int(os.environ.get("SDLC_AGENT_TIMEOUT", "3600"))

# Timeout for each mechanical gate command (lint, test, build).
COMMAND_TIMEOUT = int(os.environ.get("SDLC_COMMAND_TIMEOUT", "1800"))

# Permission posture for the legacy pipeline.
PERMISSION_MODE = {
    "advisory": os.environ.get("SDLC_PERM_ADVISORY", "dontAsk"),
    "impl": os.environ.get("SDLC_PERM_IMPL", "acceptEdits"),
}

# Plugins a spawned agent may load. Every other plugin enabled in the user's or the
# project's settings is switched off for spawned agents, so a run depends only on
# the sdlc roster, never on whatever happens to be installed. Comma-separated
# "name@marketplace" values.
ALLOWED_PLUGINS = [p.strip() for p in os.environ.get("SDLC_ALLOWED_PLUGINS", "").split(",") if p.strip()]

# The subagent-delegation tool name in headless sessions, plus the task list tool.
DELEGATION_TOOLS = ["Task", "TodoWrite"]

# Read-only shell commands advisory agents (reviewers, scanners, Dayo in planning)
# may run. Anything else is denied, because advisory agents run in dontAsk mode.
READONLY_BASH = [
    "git diff:*", "git log:*", "git show:*", "git status:*", "git ls-files:*",
    "git blame:*", "git rev-parse:*", "git merge-base:*", "git grep:*", "git branch:*",
    "ls:*", "cat:*", "head:*", "tail:*", "wc:*", "find:*", "rg:*", "grep:*", "jq:*",
    "tree:*", "file:*", "stat:*", "diff:*", "sort:*", "uniq:*",
    "trivy:*", "grype:*", "syft:*", "gitleaks:*", "trufflehog:*", "semgrep:*",
    "osv-scanner:*", "npm audit:*", "pnpm audit:*", "yarn audit:*", "pip-audit:*",
    "govulncheck:*", "cargo audit:*", "checkov:*", "tfsec:*", "kube-linter:*",
    "kube-score:*", "kubeconform:*", "conftest:*", "hadolint:*", "helm lint:*",
    "helm template:*", "kubectl kustomize:*", "terraform validate:*",
    "terraform fmt -check:*", "license-checker:*", "npx license-checker:*",
]

# Shell commands no spawned agent may run. The orchestrator owns git branch state
# and merges; live environments change only through a gated release, never from
# inside the build loop. Projects can add to this list in `policy.deny_commands`.
DENY_BASH = [
    "git push:*", "git checkout:*", "git switch:*", "git merge:*", "git rebase:*",
    "git reset --hard:*", "git clean:*", "git stash:*", "git tag:*", "git worktree:*",
    "git branch -D:*", "git branch -d:*", "git branch -m:*", "git remote:*",
    "git filter-branch:*", "git update-ref:*", "sudo:*",
    "glab mr merge:*", "glab mr create:*", "glab mr approve:*", "gh pr merge:*",
    "gh pr create:*", "gh release:*",
    "kubectl apply:*", "kubectl create:*", "kubectl delete:*", "kubectl patch:*",
    "kubectl replace:*", "kubectl scale:*", "kubectl edit:*", "kubectl rollout:*",
    "helm install:*", "helm upgrade:*", "helm uninstall:*", "helm rollback:*",
    "terraform apply:*", "terraform destroy:*", "terraform import:*", "terraform state:*",
    "tofu apply:*", "tofu destroy:*", "tofu import:*", "tofu state:*",
    "argocd app sync:*", "argocd app delete:*", "docker push:*", "podman push:*",
    # Shipping: hosting deploys, store uploads, and package publishes. `sdlc package` runs the
    # declared deploy command itself, only after a human approves the production release.
    "vercel", "vercel deploy:*", "vercel --prod:*", "vercel --yes:*", "vercel -y:*", "vercel promote:*",
    "vercel redeploy:*", "vercel rollback:*", "vercel alias:*", "netlify deploy:*", "fly deploy:*", "flyctl deploy:*", "firebase deploy:*",
    "firebase hosting:channel:deploy:*", "wrangler deploy:*", "wrangler publish:*", "wrangler pages deploy:*",
    "wrangler versions deploy:*", "railway up:*", "gcloud run deploy:*", "gcloud app deploy:*",
    "gcloud functions deploy:*", "gcloud builds submit:*", "aws s3 sync:*", "aws s3 cp:*",
    "aws cloudformation deploy:*", "aws amplify start-deployment:*", "eb deploy:*", "heroku:*",
    "git push heroku:*", "cdk deploy:*", "sam deploy:*", "serverless deploy:*", "sls deploy:*", "pulumi up:*",
    "pulumi destroy:*", "mvn deploy:*", "supabase db push:*",
    "supabase functions deploy:*", "gh workflow run:*", "eas build:*", "eas submit:*", "eas update:*",
    "fastlane:*", "bundle exec fastlane:*", "xcrun altool:*", "xcrun notarytool:*", "npm publish:*",
    "pnpm publish:*", "yarn publish:*", "yarn npm publish:*", "cargo publish:*", "twine upload:*", "gem push:*",
    # The harness itself: approvals and campaign changes come from a person, never from an agent.
    "sdlc:*", "sdlc-run:*", "./sdlc-run:*", "python3 -m sdlc:*", "python -m sdlc:*",
]

# Files no spawned agent may read or write: live secrets never pass through a model
# or land in a commit. Templates such as `.env.example` stay readable.
SECRET_PATHS = [
    "**/.env", "**/.env.local", "**/.env.*.local", "**/.env.production", "**/.env.prod",
    "**/.env.staging", "**/.env.development", "**/.env.dev", "**/.env.test",
    "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx", "**/id_rsa", "**/id_ed25519",
    "**/.claude/settings.local.json", "**/*.tfstate", "**/*.tfstate.backup",
    "**/package/release/*.log",       # sdlc package deploy, verify, and rollback output
]

# Completion-status vocabulary the constitution mandates.
STATUS_OK = {"DONE", "DONE_WITH_CONCERNS"}
STATUS_STOP = {"BLOCKED", "NEEDS_CONTEXT"}
ALL_STATUSES = STATUS_OK | STATUS_STOP

# Gate verdict vocabulary shared by every reviewer, scanner, and gatekeeper. Maps to
# the constitution's PASS / PASS WITH KNOWN (or ACCEPTED) RISKS / BLOCK.
VERDICTS = ("PASS", "PASS_WITH_RISKS", "BLOCK")

# Human gates the loop recognizes.
HUMAN_GATES_ALL = ("architecture", "architecture_change", "destructive_infra",
                   "irreversible_migration", "high_risk_security",
                   "accepted_security_risk", "launch_plan", "production_release")

# Senior agent per discipline (folder name -> senior agent name).
SENIORS = {
    "dayo": "dayo",
    "ope": "ope",
    "anu": "anu",
    "jummy": "jummy",
    "tayo": "tayo",
    "charles": "charles",
}

# Seniors that may own a buildable work item (Tayo only reports).
BUILD_OWNERS = ("ope", "anu", "jummy", "dayo", "charles")

# Keyword routing: discipline -> substrings that point a task at it. First and
# strongest match wins; the router can also spawn the orchestrator agent instead.
ROUTE_KEYWORDS = {
    "dayo": ["architecture", "architect", "design the", "requirements", "adr",
             "boundary", "boundaries", "data model", "trade-off", "system design",
             "should we use", "which database", "decompose", "bounded context"],
    "anu": ["deploy", "kubernetes", "k8s", "helm", "terraform", "infra",
            "infrastructure", "ci/cd", "pipeline", "dockerfile", "docker image",
            "gitops", "argo", "ingress", "observability", "cluster", "manifest",
            "rollout", "provision", "cloud"],
    "jummy": ["test the", "e2e", "end-to-end", "qa", "regression", "usability",
              "accessibility", "wcag", "release decision", "exploratory",
              "release quality", "test plan"],
    "tayo": ["scan", "cve", "vulnerability", "sast", "secret scan", "dependency scan",
             "license", "sbom", "supply chain", "audit dependencies"],
    "ope": ["implement", "build the", "add a", "add an", "fix the", "endpoint",
            "component", "api", "backend", "frontend", "migration", "refactor",
            "feature", "bug", "handler", "form", "route", "function"],
}

# Signals that a task needs an architecture decision before implementation.
ARCH_SIGNALS = ["new service", "new microservice", "redesign", "re-architect",
                "architecture", "new api", "new data model", "schema change",
                "greenfield", "from scratch", "replace the", "migrate to",
                "change the data model", "new integration"]

# Signals that a change is user-facing (forces a Jummy validation pass).
USER_FACING_SIGNALS = ["ui", "frontend", "page", "screen", "form", "button",
                       "navigation", "flow", "landing", "console", "dashboard",
                       "user", "customer"]

# Legacy per-feature pipeline order.
PIPELINE_ORDER = ["dayo", "ope", "anu", "tayo", "jummy"]

# Legacy human approval gates, keyed by the point at which they fire.
HUMAN_GATES = {
    "after_dayo_greenfield": "ARCHITECTURE_APPROVED",
    "before_release": "RELEASE_APPROVED",
}

# Legacy keyword signals used to decide which subagents apply to a task.
SIGNALS = {
    "backend": ["backend", "server", "service", "worker", "endpoint", "handler",
                "business logic", "persistence"],
    "api": ["api", "endpoint", "rest", "graphql", "grpc", "contract"],
    "data": ["database", "migration", "schema", "query", "orm", "persistence",
             "data model"],
    "k8s": ["kubernetes", "k8s", "helm", "manifest", "ingress", "cluster", "namespace"],
    "cicd": ["ci/cd", "pipeline", "gitlab", "github actions", "build", "deploy",
             "rollout"],
    "images": ["docker", "image", "container", "dockerfile", "base image"],
    "security": ["auth", "security", "secret", "token", "permission", "authorization",
                 "login", "password"],
}

# Legacy per-discipline subagent chains for `sdlc pipeline --spawn-subagents`.
TEAM_CHAINS = {
    "dayo": [
        ("dayo-system-discovery", "brownfield"),
        ("dayo-requirements-analyst", "always"),
        ("dayo-domain-modeler", "arch"),
        ("dayo-api-architect", "api"),
        ("dayo-data-architect", "data"),
        ("dayo-security-architect", "security"),
        ("dayo-requirements-reviewer", "always"),
        ("dayo-architecture-reviewer", "always_last"),
    ],
    "ope": [
        ("ope-repository-explorer", "always"),
        ("ope-backend-engineer", "backend"),
        ("ope-frontend-engineer", "user_facing"),
        ("ope-api-engineer", "api"),
        ("ope-database-engineer", "data"),
        ("ope-security-engineer", "security"),
        ("ope-unit-test-engineer", "always"),
        ("ope-code-reviewer", "always_last"),
    ],
    "anu": [
        ("anu-container-engineer", "images"),
        ("anu-cicd-engineer", "cicd"),
        ("anu-kubernetes-engineer", "k8s"),
        ("anu-release-engineer", "always"),
        ("anu-iac-reviewer", "always_last"),
    ],
    "jummy": [
        ("jummy-test-strategist", "always"),
        ("jummy-e2e-engineer", "user_facing"),
        ("jummy-api-tester", "api"),
        ("jummy-regression-engineer", "always"),
        ("jummy-accessibility-engineer", "user_facing"),
        ("jummy-release-gatekeeper", "always_last"),
    ],
    "tayo": [
        ("tayo-dependency-scanner", "always"),
        ("tayo-image-scanner", "images"),
        ("tayo-sast-engineer", "always"),
        ("tayo-secret-scanner", "always"),
        ("tayo-quality-gate-engineer", "always_last"),
    ],
}

# Defaults for a project's `git:` block in `.sdlc/project.yaml`.
DEFAULT_GIT = {
    "base_branch": "",           # detected at load; items branch from and merge into it
    "remote": "origin",
    "branch_pattern": "{type}/{id}-{slug}",
    "merge": "local",            # local | mr | none
    "auto_merge": True,          # mr mode: merge through the MR once gates pass
    "delete_branch": True,
    "worktrees": True,           # isolate every item in its own git worktree
    "worktree_root": "",         # default: <sdlc home>/.sdlc/worktrees/<project>
    "commit_trailers": [],       # extra trailers appended to every loop commit
}

# Defaults for a project's `policy:` block.
DEFAULT_POLICY = {
    "max_fix_rounds": 3,         # mechanical-gate fix attempts per item
    "max_review_rounds": 2,      # reviewer-blocker fix attempts per item
    "max_attempts": 3,           # builds of one item before it stays parked
    "max_consecutive_failures": 3,
    "run_budget_usd": 0,         # 0 means no cap; `sdlc run --budget` overrides
    "item_budget_usd": 0,
    "qa_validation": "user_facing",   # always | user_facing | never
    "review_profile": "lean",         # lean: one general reviewer plus specialists the diff calls for
                                      # standard: separate code review, QA on every user-facing item,
                                      # and Tayo on every code change
    "on_usage_limit": "wait",         # wait: sleep until the limit resets and resume; stop: end the run
    "max_limit_wait_hours": 12,
    "epic_acceptance": True,          # one real end-to-end acceptance run when an epic's last item merges
    "design": "auto",                 # auto: on for projects with a user interface; on | off to force it
    "models": {},                     # role -> model, e.g. {review: opus}; overrides MODEL_BY_ROLE
    "effort": {},                     # role -> effort, e.g. {impl: high}; overrides EFFORT_BY_ROLE
    "require_gate_commands": False,   # true: an item cannot merge with no gate configured
    "baseline_failures": "allow",     # allow: a check already red on the base branch does not block
    "accept_default_assumptions": True,
    "deny_commands": [],
    "human_gates": {
        "architecture": "ask",
        "architecture_change": "ask",
        "destructive_infra": "park",
        "irreversible_migration": "park",
        "high_risk_security": "park",
        "accepted_security_risk": "ask",
        "launch_plan": "ask",             # sdlc package: what to build and where to ship it
        "production_release": "park",     # sdlc package: always a person, `sdlc approve package --sha`
    },
    "package": {                      # sdlc package: test as a user, complete, package, and ship
        "depth": "standard",          # quick | standard | deep: how many independent test lenses run
        "max_rounds": 3,              # test -> fix -> retest rounds before the campaign parks
        "bringup_rounds": 2,          # attempts to get the app running from a clean checkout
        "ready_timeout": 240,         # seconds to wait for the started app to answer
        "env_file": "",               # a non-production env file to copy into the test checkout
        "pass_env": [],               # credential-like variables the test instance may still inherit
        "isolate_home": True,         # agent-authored commands run with a scratch HOME (no CLI logins)
        "auto_rollback": False,       # true: run the declared rollback when live validation fails
    },
    "extra_reviewers": [],       # e.g. [{agent: charles, when: user_facing}]
}
