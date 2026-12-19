"""JSON Schemas for the structured result every spawned agent must return.

Each schema is passed to `claude -p --json-schema`, so the CLI validates the
agent's final answer. The orchestrator branches on these fields, never on prose.
"""
from __future__ import annotations

from . import config

_STATUS = {"type": "string", "enum": sorted(config.ALL_STATUSES)}
_VERDICT = {"type": "string", "enum": list(config.VERDICTS)}
_GATE = {"type": "string", "enum": ["none", *config.HUMAN_GATES_ALL]}
_STR_LIST = {"type": "array", "items": {"type": "string"}}
_OWNER = {"type": "string", "enum": list(config.BUILD_OWNERS) + ["tayo", "human"]}

_HANDOFF = {
    "type": "object",
    "properties": {
        "to": {"type": "string", "enum": list(config.BUILD_OWNERS)},
        "title": {"type": "string"},
        "reason": {"type": "string"},
        "acceptance_criteria": _STR_LIST,
    },
    "required": ["to", "title", "reason"],
}

IMPLEMENT = {
    "title": "sdlc.implement",
    "type": "object",
    "properties": {
        "status": _STATUS,
        "summary": {"type": "string", "description": "What changed and why, for the commit body."},
        "commit_subject": {"type": "string", "description": "Imperative summary, 72 chars max, no type prefix."},
        "files_changed": _STR_LIST,
        "tests": {"type": "string", "description": "Tests added or run, and their result."},
        "ac_coverage": {"type": "array", "items": {
            "type": "object",
            "properties": {"ac": {"type": "string"}, "how": {"type": "string"}},
            "required": ["ac", "how"]}},
        "concerns": _STR_LIST,
        "question": {"type": "string", "description": "For NEEDS_CONTEXT or BLOCKED: the one question a human must answer."},
        "handoffs": {"type": "array", "items": _HANDOFF},
    },
    "required": ["status", "summary", "commit_subject"],
}

_FINDING = {
    "type": "object",
    "properties": {
        "severity": {"type": "string", "enum": ["blocker", "major", "minor", "info"]},
        "file": {"type": "string"},
        "line": {"type": "integer"},
        "issue": {"type": "string"},
        "fix": {"type": "string"},
        "owner": _OWNER,
    },
    "required": ["severity", "issue", "owner"],
}

REVIEW = {
    "title": "sdlc.review",
    "type": "object",
    "properties": {
        "verdict": _VERDICT,
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": _FINDING},
        "ac_checklist": {"type": "array", "items": {
            "type": "object",
            "properties": {"ac": {"type": "string"}, "met": {"type": "boolean"},
                           "evidence": {"type": "string"}},
            "required": ["ac", "met", "evidence"]}},
        "human_gate": _GATE,
        "question": {"type": "string", "description": "When human_gate is set: what the human must decide."},
        "risks": _STR_LIST,
        "files_changed": _STR_LIST,
    },
    "required": ["verdict", "summary", "findings", "human_gate"],
}

_QUESTION = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "question": {"type": "string"},
        "why": {"type": "string"},
        "options": _STR_LIST,
        "default": {"type": "string", "description": "The assumption you would proceed on."},
        "blocking": {"type": "boolean", "description": "True only if the answer materially changes the architecture."},
    },
    "required": ["id", "question", "blocking"],
}

INTAKE = {
    "title": "sdlc.intake",
    "type": "object",
    "properties": {
        "status": _STATUS,
        "summary": {"type": "string", "description": "Architecture summary for the approval gate."},
        "artifacts": _STR_LIST,
        "requirements": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
            "required": ["id", "title"]}},
        "decisions": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
            "required": ["id", "title"]}},
        "assumptions": _STR_LIST,
        "risks": _STR_LIST,
        "open_questions": {"type": "array", "items": _QUESTION},
        "commit_subject": {"type": "string"},
        "has_ui": {"type": "boolean", "description": "True if the application has a user interface."},
        "verification_commands": {"type": "object", "additionalProperties": {"type": "string"},
                                  "description": "name -> shell command the CI will run, once the stack exists."},
    },
    "required": ["status", "summary", "artifacts", "open_questions"],
}

_ITEM = {
    "type": "object",
    "properties": {
        "key": {"type": "string", "description": "Temporary key, e.g. t1, used by depends_on."},
        "title": {"type": "string"},
        "type": {"type": "string", "enum": ["feat", "fix", "chore", "docs", "refactor", "test", "infra", "ci", "spike"]},
        "owner": {"type": "string", "enum": list(config.BUILD_OWNERS)},
        "contributors": _STR_LIST,
        "epic": {"type": "string"},
        "priority": {"type": "integer", "minimum": 1, "maximum": 5},
        "depends_on": _STR_LIST,
        "requirements": {"type": "array", "items": {"type": "string", "maxLength": 40},
                         "description": "Requirement IDs this item traces to (e.g. AUTH-001). Empty when the "
                                        "project has no requirements document; never full sentences."},
        "user_facing": {"type": "boolean"},
        "description": {"type": "string"},
        "acceptance_criteria": _STR_LIST,
    },
    "required": ["key", "title", "type", "owner", "description", "acceptance_criteria"],
}

PLAN = {
    "title": "sdlc.plan",
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "needs_architecture": {"type": "boolean",
                               "description": "True if this needs an architecture decision before building."},
        "items": {"type": "array", "items": _ITEM},
        "amend": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "acceptance_criteria": _STR_LIST,
                           "description": {"type": "string"},
                           "cancel": {"type": "boolean"}, "reason": {"type": "string"}},
            "required": ["id", "reason"]}},
        "open_questions": {"type": "array", "items": _QUESTION},
    },
    "required": ["summary", "items"],
}

# ---------------------------------------------------------------------------
# sdlc package: survey, live test lenses, launch plan, and release manifest
# ---------------------------------------------------------------------------

TARGETS = ("web", "api", "ios", "android", "desktop")

_RUN = {
    "type": "object",
    "description": "How the orchestrator starts the app from a clean checkout so testers can use it.",
    "properties": {
        "surface": {"type": "string", "enum": ["web", "api", "ios-simulator", "android-emulator", "desktop", "cli"]},
        "setup": {**_STR_LIST, "description": "Commands run once, in order, before start (install, build, migrate)."},
        "start": {"type": "string", "description": "The long-running command that serves the app."},
        "url": {"type": "string", "description": "Where a user reaches it, for web and api surfaces."},
        "ready": {"type": "string", "enum": ["http", "log", "exit", "none"],
                  "description": "http: the url answers; log: ready_match appears in the output; exit: start exits 0."},
        "ready_match": {"type": "string"},
        "env": {"type": "object", "additionalProperties": {"type": "string"},
                "description": "Non-secret variables only (PORT, NODE_ENV). Never credentials."},
        "env_template": {"type": "string", "description": "A committed template such as .env.example to copy to .env."},
        "teardown": _STR_LIST,
        "notes": {"type": "string"},
    },
    "required": ["surface", "start"],
}

PACKAGE_SURVEY = {
    "title": "sdlc.package.survey",
    "type": "object",
    "properties": {
        "status": _STATUS,
        "summary": {"type": "string", "description": "What the app is, who uses it, and how ready it looks."},
        "app": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["web", "mobile", "desktop", "api", "cli", "library", "mixed", "none"]},
            "frameworks": _STR_LIST, "platforms": _STR_LIST,
            "has_ui": {"type": "boolean"}, "has_api": {"type": "boolean"}, "has_auth": {"type": "boolean"},
            "has_payments": {"type": "boolean"}, "personal_data": {"type": "boolean"}},
            "required": ["kind"]},
        "run": _RUN,
        "journeys": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "steps": _STR_LIST,
                           "why": {"type": "string"}},
            "required": ["id", "name"]}},
        "distribution": {"type": "object", "properties": {
            "existing": _STR_LIST,
            "recommended_targets": {"type": "array", "items": {"type": "string", "enum": list(TARGETS)}},
            "notes": {"type": "string"}}},
        "gaps": _STR_LIST,
        "assumptions": _STR_LIST,
        "open_questions": {"type": "array", "items": _QUESTION},
    },
    "required": ["status", "summary", "app", "run", "journeys"],
}

RUN_RECIPE = {
    "title": "sdlc.package.recipe",
    "type": "object",
    "properties": {
        "status": _STATUS,
        "summary": {"type": "string"},
        "run": _RUN,
        "question": {"type": "string", "description": "For BLOCKED: what must change before the app can start."},
    },
    "required": ["status", "summary"],
}

_PKG_FINDING = {
    "type": "object",
    "properties": {
        "severity": {"type": "string", "enum": ["blocker", "major", "minor", "info"]},
        "area": {"type": "string", "enum": ["functional", "ux", "ui", "accessibility", "performance", "security",
                                            "api", "store", "content", "reliability", "packaging"]},
        "title": {"type": "string"},
        "journey": {"type": "string"},
        "steps": {"type": "string"},
        "expected": {"type": "string"},
        "observed": {"type": "string"},
        "evidence": {"type": "string", "description": "Screenshot, script, or log path that shows it."},
        "owner": _OWNER,
    },
    "required": ["severity", "area", "title", "observed", "owner"],
}

PACKAGE_QA = {
    "title": "sdlc.package.qa",
    "type": "object",
    "properties": {
        "verdict": _VERDICT,
        "summary": {"type": "string"},
        "executed": {"type": "boolean", "description": "True only if you drove the running app yourself."},
        "environment": {"type": "string", "description": "Browser, device, viewport, tools used."},
        "journeys": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "name": {"type": "string"},
                           "result": {"type": "string", "enum": ["pass", "fail", "blocked", "not_run"]},
                           "evidence": {"type": "string"}, "notes": {"type": "string"}},
            "required": ["id", "result"]}},
        "findings": {"type": "array", "items": _PKG_FINDING},
        "missing_capabilities": {"type": "array", "items": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "why": {"type": "string"},
                           "severity": {"type": "string", "enum": ["blocker", "major", "minor"]}},
            "required": ["title", "why"]}},
        "risks": _STR_LIST,
    },
    "required": ["verdict", "summary", "executed", "findings"],
}

PACKAGE_PLAN = {
    **PLAN,
    "title": "sdlc.package.plan",
    "properties": {
        **PLAN["properties"],
        "launch_plan": {"type": "string", "description": "Markdown: targets, channels, cost, what the human "
                                                          "provides, release strategy, rollback, risks."},
        "targets": {"type": "array", "items": {"type": "string", "enum": list(TARGETS)}},
        "channels": {"type": "array", "items": {
            "type": "object",
            "properties": {"target": {"type": "string"}, "channel": {"type": "string"},
                           "track": {"type": "string"}, "why": {"type": "string"}, "cost": {"type": "string"}},
            "required": ["target", "channel"]}},
        "accounts_needed": _STR_LIST,
    },
}

RELEASE_MANIFEST = {
    "title": "sdlc.release.manifest",
    "type": "object",
    "properties": {
        "status": _STATUS,
        "summary": {"type": "string"},
        "targets": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": list(TARGETS)},
                "channel": {"type": "string"},
                "track": {"type": "string", "description": "production, staging, testflight, internal, ..."},
                "build": {"type": "string", "description": "Builds the release artifact locally; no side effects."},
                "preflight": {**_STR_LIST, "description": "Offline validation and dry runs."},
                "deploy": {"type": "string", "description": "Ships it; run by the orchestrator after approval."},
                "verify_url": {"type": "string"},
                "verify_cmd": {"type": "string", "description": "Read-only command that proves the release is live."},
                "rollback": {"type": "string"},
                "secrets": {**_STR_LIST, "description": "Environment variable names the deploy needs; never values."},
                "notes": {"type": "string"}},
            "required": ["target", "channel", "deploy"]}},
        "question": {"type": "string"},
    },
    "required": ["status", "summary", "targets"],
}
