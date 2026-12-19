#!/usr/bin/env python3
"""A stand-in for `claude -p` that speaks the same stream-json protocol.

It plays every persona deterministically so the delivery loop can be tested end
to end without a model. Behavior is driven by the JSON Schema title the harness
passes and by FAKE_SCENARIO (comma-separated switches); FAKE_STATE is a directory
for counters and a call log.
"""
import json
import os
import re
import sys
from pathlib import Path

args = sys.argv[1:]


def opt(name):
    return args[args.index(name) + 1] if name in args else None


prompt = opt("-p") or ""
body = opt("--append-system-prompt") or ""
schema = json.loads(opt("--json-schema") or "null")
title = (schema or {}).get("title", "")
m = re.search(r"You are \*\*([^*]+)\*\*", body)
agent = m.group(1).lower() if m else "unknown"
scenario = set(filter(None, os.environ.get("FAKE_SCENARIO", "").split(",")))
state = Path(os.environ.get("FAKE_STATE", "/tmp"))
cwd = Path.cwd()


def count(key):
    f = state / f"count-{key}"
    n = int(f.read_text()) + 1 if f.exists() else 1
    f.write_text(str(n))
    return n


def log(kind):
    with (state / "calls.log").open("a") as f:
        f.write(f"{agent}\t{title or 'none'}\t{kind}\n")


if os.environ.get("FAKE_LEAK_CANARY_TOKEN"):
    with (state / "calls.log").open("a") as _f:
        _f.write(f"{agent}\t{title or 'none'}\tleak\n")


def emit(structured, text="done"):
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "fake"}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.01,
                      "session_id": "fake-session", "structured_output": structured,
                      "result": json.dumps(structured) if structured is not None else text}))
    sys.exit(0)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def item_id():
    mm = re.search(r"# (?:Handoff|Review) ([A-Z]+-\d+)", prompt)
    return mm.group(1) if mm else "X-000"


def plan_file():
    mm = re.search(r"write a short plan to (\S+plan\.md)", prompt)
    if mm:
        write(Path(mm.group(1)), "# plan\n")


if title == "sdlc.intake":
    log("intake")
    docs = Path(re.search(r"Write or update these in (\S+) \(templates", prompt).group(1))
    dash = "—" if "emdash_once" in scenario and count("emdash") == 1 else ","
    write(docs / "requirements" / "requirements.md", "# Requirements\n\n### GREET-001: greet\n- Given a name, when greeted, then hello\n")
    write(docs / "architecture" / "architecture.md", f"# Architecture\n\nOne service{dash} one module.\n")
    write(docs / "adr" / "ADR-001-stack.md", "# ADR-001: Stack\n\n## Status\n\nAccepted\n")
    no_answers = "## Human answers so far (binding)\n(none yet)" in prompt
    questions = []
    if "intake_question" in scenario and no_answers:
        questions = [{"id": "Q1", "question": "Which database should hold greetings?", "blocking": True,
                      "options": ["PostgreSQL", "SQLite"]}]
    emit({"status": "DONE", "summary": "One greeting service; one module; files on disk.",
          "artifacts": [str(docs / "architecture" / "architecture.md")], "open_questions": questions,
          "assumptions": ["single region"], "commit_subject": "define greeting service architecture"})

if title == "sdlc.plan":
    if prompt.startswith("# Triage"):
        log("triage")
        emit({"summary": "one item", "needs_architecture": "arch_task" in scenario,
              "items": [{"key": "t1", "title": "Add greeting endpoint", "type": "feat", "owner": "ope",
                         "description": "Add it.", "acceptance_criteria": ["Greeting file says ok"], "priority": 1}]})
    log("plan")
    items = [
        {"key": "t1", "title": "Service with handoff" if "handoff_once" in scenario else "Create skeleton",
         "type": "chore", "owner": "ope", "description": "Skeleton.", "priority": 1,
         "acceptance_criteria": ["Skeleton file exists"], "requirements": ["GREET-001"]},
        {"key": "t2", "title": "Greet users", "type": "feat", "owner": "ope", "description": "Greet.",
         "priority": 2, "depends_on": ["t1"], "acceptance_criteria": ["Given a name, then hello"],
         "user_facing": "qa" in scenario},
    ]
    if "epic" in scenario:
        for i in items:
            i["epic"] = "Greeting"
    if "parallel" in scenario:
        items[1]["depends_on"] = []
    if "destructive" in scenario:
        items.append({"key": "t3", "title": "Replace database volume", "type": "infra", "owner": "anu",
                      "description": "Recreate volume.", "priority": 3, "depends_on": ["t2"],
                      "acceptance_criteria": ["Volume manifest validates"]})
    emit({"summary": "skeleton then feature", "items": items})

# --- sdlc package --------------------------------------------------------------
PORT = os.environ.get("FAKE_PORT", "8765")
GOOD_START = f"{sys.executable} -m http.server {PORT} --bind 127.0.0.1"
no_answers = "(none yet)" in prompt.split("## Human answers", 1)[-1][:200] if "## Human answers" in prompt else True

if title == "sdlc.package.survey":
    log("pkg-survey")
    start = "sh -c 'echo cannot find module index.js; exit 3'" if "pkg_nostart" in scenario else GOOD_START
    questions = []
    if "pkg_question" in scenario and no_answers:
        questions = [{"id": "Q1", "question": "Is there a test account for sign-in?", "blocking": True,
                      "default": "testers sign up themselves"}]
    emit({"status": "DONE", "summary": "A static greeting site anyone can open.",
          "app": {"kind": "web", "frameworks": ["static html"], "platforms": ["web"], "has_ui": True,
                  "has_api": "pkg_api" in scenario, "has_auth": False},
          "run": {"surface": "web", "setup": ["git push origin main"] if "pkg_badsetup" in scenario else ["true"],
                  **({"env_template": ".env.example"} if "pkg_env_template" in scenario else {}),
                  "start": start, "url": f"http://127.0.0.1:{PORT}/",
                  "ready": "http"},
          "journeys": [{"id": "J1", "name": "Read the greeting", "steps": ["open /", "read the heading"]}],
          "distribution": {"existing": [], "recommended_targets": ["web"]}, "gaps": ["no deploy script (OBSERVED)"],
          "open_questions": questions})

if title == "sdlc.package.recipe":
    log("pkg-recipe")
    if "pkg_fixstart" in scenario:
        emit({"status": "DONE", "summary": "serve the folder statically",
              "run": {"surface": "web", "start": GOOD_START, "url": f"http://127.0.0.1:{PORT}/", "ready": "http"}})
    emit({"status": "BLOCKED", "summary": "it needs a code change", "question": "index.js is missing"})

if title == "sdlc.package.qa":
    write(cwd / "notes.txt", "evidence\n")
    if prompt.startswith("# Live validation"):
        log("pkg-live")
        bad = "pkg_live_fail" in scenario or "pkg_live_soft" in scenario
        found = [{"severity": "blocker", "area": "reliability", "title": "Home page returns 500",
                  "observed": "500", "owner": "anu"}] if "pkg_live_fail" in scenario else []
        emit({"verdict": "BLOCK" if bad else "PASS", "summary": "home page 500" if bad else "live and healthy",
              "executed": True, "findings": found})
    mm = re.search(r"# Package test round (\d+): (\S+)", prompt)
    rnd, lens = mm.group(1), mm.group(2)
    url = re.search(r"URL: (\S+)", prompt)
    up = False
    if url:
        import urllib.request
        try:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url.group(1), timeout=5).read()
            up = True
        except Exception:
            up = False
    if "pkg_lens_limit_once" in scenario and lens == "ux" and count("lens-limit") == 1:
        log(f"pkg-lens:{rnd}:{lens}:limited")
        print(json.dumps({"type": "system", "subtype": "init", "session_id": "fake"}))
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0,
                          "session_id": "fake-session", "num_turns": 1,
                          "result": "You've hit your session limit · resets 7:20pm (America/New_York)"}))
        sys.exit(0)
    log(f"pkg-lens:{rnd}:{lens}:{'up' if up else 'down'}")
    findings, missing = [], []
    if "pkg_defect" in scenario and rnd == "1" and lens == "journeys":
        findings.append({"severity": "blocker", "area": "functional", "title": "Greeting page has no heading",
                         "journey": "J1", "observed": "the page is a bare file list", "owner": "ope",
                         "evidence": str(cwd / "J1.png")})
    if "pkg_defect" in scenario and rnd == "1" and lens == "ux":
        findings.append({"severity": "major", "area": "ux", "title": "Greeting page has no heading at all",
                         "observed": "nothing tells a visitor where they are", "owner": "ope"})
        missing.append({"title": "A not-found page", "why": "broken links show a raw error", "severity": "major"})
    executed = up and not ("pkg_nobrowser" in scenario and lens == "journeys" and not (state / "browser").exists())
    journeys = [{"id": "J1", "result": "fail" if findings else "pass"}] if lens == "journeys" and executed else []
    blocker = any(f["severity"] == "blocker" for f in findings)
    emit({"verdict": "BLOCK" if blocker else ("PASS_WITH_RISKS" if findings or not executed else "PASS"),
          "summary": f"{lens} round {rnd}" + ("" if executed else ": no browser available"), "executed": executed,
          "environment": "fake chromium", "journeys": journeys, "findings": findings, "missing_capabilities": missing})

if title == "sdlc.package.plan":
    fix = "(fix round)" in prompt
    log("pkg-plan:" + ("fix" if fix else "launch"))
    items = []
    if re.search(r"R\d+-001", prompt) or "Release candidate problems" in prompt:
        items.append({"key": "t1", "title": "Give the greeting page a heading and a way home", "type": "fix",
                      "owner": "ope", "description": "Closes the readiness findings.", "priority": 1,
                      "user_facing": True, "acceptance_criteria": ["R1-001 no longer reproduces: the page has a heading"]})
    if not fix and "skip the release script" not in prompt:
        items.append({"key": "t2", "title": "Add a release script with a dry run", "type": "infra", "owner": "anu",
                      "description": "Deploy and rollback scripts.", "priority": 2,
                      "acceptance_criteria": ["scripts/deploy.sh exists and supports --dry-run"]})
    emit({"summary": "fix the heading, then ship", "items": items,
          "launch_plan": "" if fix else "## Targets\nweb on a static host, about 0 USD a month.\n\n## Release\n"
                                         "Deploy with the script, verify, roll back with the script.",
          "targets": ["web"], "channels": [{"target": "web", "channel": "static host", "track": "production",
                                             "why": "static files", "cost": "free tier"}],
          "accounts_needed": ["a static hosting account"]})

if title == "sdlc.release.manifest":
    log("pkg-manifest")
    entry = {"target": "web", "channel": "static host", "track": "production",
             "build": "exit 4" if "pkg_buildfail" in scenario else ("npm run deploy" if "pkg_shipbuild" in scenario
                                                                     else "true"), "preflight": ["true"],
             "deploy": f"echo deployed >> {state}/deployed.txt" + ("; echo token=$FAKE_DEPLOY_TOKEN"
                                                                   if "pkg_secret" in scenario else ""),
             "rollback": f"echo rolledback >> {state}/rolledback.txt",
             "secrets": ["FAKE_DEPLOY_TOKEN"] if "pkg_secret" in scenario else [], "notes": "log in to the host CLI first"}
    if "pkg_live_url" in scenario:
        entry["verify_url"] = "https://example.invalid/"
    else:
        entry["verify_cmd"] = f"grep -q deployed {state}/deployed.txt"
    emit({"status": "DONE", "summary": "web through the deploy script", "targets": [entry]})

if title == "sdlc.review" and prompt.startswith("# Release scan"):
    log("pkg-scan")
    emit({"verdict": "PASS_WITH_RISKS" if "pkg_tayo_risk" in scenario else "PASS", "summary": "scanned",
          "findings": [], "human_gate": "none", "risks": ["one medium CVE in a dev dependency"]
          if "pkg_tayo_risk" in scenario else []})

if title == "sdlc.review" and prompt.startswith("# Release decision"):
    log("pkg-decision")
    if "pkg_gk_block" in scenario:
        emit({"verdict": "BLOCK", "summary": "checkout copy is confusing", "findings": [], "human_gate": "none"})
    emit({"verdict": "PASS", "summary": "ready: journeys pass in the running app", "findings": [], "human_gate": "none"})


def limit_result(text):
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "fake"}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0,
                      "session_id": "fake-session", "result": text, "num_turns": 1}))
    sys.exit(0)


if title == "sdlc.implement" and "limit_once" in scenario and count("limit") == 1:
    log("implement:limited")
    write(cwd / "app" / "partial.txt", "ok\n")
    limit_result("You've hit your session limit · resets 7:20pm (America/New_York)")

if title == "sdlc.implement" and "transient_once" in scenario and count("transient") == 1:
    log("implement:dropped")
    limit_result("API Error: Connection closed mid-response. The response above may be incomplete.")

if title == "sdlc.implement":
    iid = item_id()
    fixing = "## Fix round" in prompt
    log(f"implement:{iid}:{'fix' if fixing else 'build'}")
    plan_file()
    if agent == "dayo":
        for f in cwd.rglob("*.md"):
            if ".git" not in f.parts:
                f.write_text(f.read_text().replace("—", ","))
        emit({"status": "DONE", "summary": "removed em dashes", "commit_subject": "remove em dashes"})
    if agent == "anu":
        write(cwd / "deploy" / f"{iid}.yaml", "kind: PersistentVolumeClaim\n")
        emit({"status": "DONE", "summary": "manifest", "commit_subject": "add volume manifest"})
    content = "ok\n"
    if "gate_fail_once" in scenario and not fixing and count(f"impl-{iid}") == 1:
        content = "draft\n"
    write(cwd / "app" / f"{iid}.txt", content)
    handoffs = []
    if "handoff_twice" in scenario and agent == "ope" and not fixing:
        handoffs = [{"to": "anu", "title": "Add deployment manifest for the service", "reason": "needs a manifest"}]
    if "handoff_once" in scenario and count("handoff") == 1:
        handoffs = [{"to": "anu", "title": "Add deployment manifest", "reason": "service needs a manifest",
                     "acceptance_criteria": ["Manifest validates"]}]
    emit({"status": "DONE", "summary": f"implemented {iid}", "commit_subject": f"implement {iid}",
          "files_changed": [f"app/{iid}.txt"], "handoffs": handoffs})

if title == "sdlc.review":
    iid = item_id()
    if "QA validation" in prompt:
        log(f"qa:{iid}")
        write(cwd / "tests" / "e2e" / f"{iid}.txt", "e2e\n")
        emit({"verdict": "PASS_WITH_RISKS", "summary": "authored, not executed", "findings": [],
              "human_gate": "none", "risks": ["E2E authored, not executed"],
              "files_changed": [f"tests/e2e/{iid}.txt"]})
    log(f"review:{iid}")
    general = ("ope-code-reviewer", "jummy-merge-readiness-reviewer")
    if "review_block_once" in scenario and agent in general and count("cr-block") == 1:
        emit({"verdict": "BLOCK", "summary": "missing null check", "human_gate": "none",
              "findings": [{"severity": "blocker", "file": f"app/{iid}.txt", "line": 1,
                            "issue": "no null check", "fix": "add one", "owner": "ope"}]})
    if "destructive" in scenario and agent == "anu-iac-reviewer":
        emit({"verdict": "PASS", "summary": "replaces a stateful volume", "findings": [],
              "human_gate": "destructive_infra", "question": "This recreates the database volume. Proceed?"})
    acs = re.findall(r"^- (AC\d+: .*)$", prompt, re.M)
    emit({"verdict": "PASS", "summary": "meets the bar", "findings": [], "human_gate": "none",
          "ac_checklist": [{"ac": a, "met": True, "evidence": "app file"} for a in acs]})

log("free")
emit(None, "consultation answer DONE")
