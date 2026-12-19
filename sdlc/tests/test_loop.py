"""Tests for the sdlc delivery loop. Run from the sdlc home:

    python3 -m unittest discover -s sdlc/tests -v

End-to-end tests drive the real harness against throwaway git repositories with a
fake `claude` that plays every persona, so no model is called and nothing is
written outside a temporary directory.
"""
from __future__ import annotations

import contextlib
import sys
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from sdlc import config, gates, gitops, project as proj, runner, yamlish
from sdlc.__main__ import main, normalize_argv
from sdlc.backlog import Backlog
from sdlc.registry import Registry

HERE = Path(__file__).resolve().parent
HOME_SRC = HERE.parents[1]
FAKE = HERE / "fake_claude.py"
CHECK = 'for f in app/*.txt; do [ -e "$f" ] || continue; grep -q "^ok" "$f" || { echo "bad $f"; exit 1; }; done'


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sdlc-test-")).resolve()
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        os.symlink(HOME_SRC / ".claude" / "agents", self.home / ".claude" / "agents")
        (self.home / "CLAUDE.md").write_text("# constitution stub\n")
        self.fake_state = self.tmp / "fake"
        self.fake_state.mkdir()
        FAKE.chmod(0o755)
        self._env = {k: os.environ.get(k) for k in ("FAKE_STATE", "FAKE_SCENARIO", "GIT_AUTHOR_NAME",
                                                   "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                                                   "GIT_COMMITTER_EMAIL")}
        os.environ.update({"FAKE_STATE": str(self.fake_state), "FAKE_SCENARIO": "",
                           "GIT_AUTHOR_NAME": "sdlc test", "GIT_AUTHOR_EMAIL": "sdlc@example.invalid",
                           "GIT_COMMITTER_NAME": "sdlc test", "GIT_COMMITTER_EMAIL": "sdlc@example.invalid"})
        self._bin = config.CLAUDE_BIN
        config.CLAUDE_BIN = str(FAKE)
        self.app = self.tmp / "app"

    def tearDown(self):
        config.CLAUDE_BIN = self._bin
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sdlc(self, *argv: str) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main([*argv, "--root", str(self.home)])
        return rc, buf.getvalue()

    def scenario(self, *names: str) -> None:
        os.environ["FAKE_SCENARIO"] = ",".join(names)

    def greenfield(self) -> proj.Project:
        rc, out = self.sdlc("load", str(self.app), "--new", "--key", "DM", "--no-input")
        self.assertEqual(rc, 0, out)
        p = proj.resolve(self.home, str(self.app))
        p.config["commands"] = {"check": CHECK}
        p.config["commands_source"] = "manual"
        p.save()
        return p

    def items(self) -> dict:
        p = proj.resolve(self.home, str(self.app))
        return {it.id: it for it in Backlog(p).items()}

    def calls(self) -> str:
        f = self.fake_state / "calls.log"
        return f.read_text() if f.exists() else ""

    def phases_run(self, p: proj.Project) -> list[str]:
        out = []
        for f in (p.state_dir / "runs").glob("*/run.json"):
            out += [s.get("phase", "") for s in json.loads(f.read_text())]
        return out

    def git_log(self) -> str:
        return subprocess.run(["git", "log", "--format=%s%n%b", "main"], cwd=self.app, capture_output=True,
                              text=True).stdout


class UnitTests(Base):
    def test_yaml_round_trip(self):
        doc = {"a": {"b": [1, "two", "x: y"], "c": None, "d": "multi\nline\n"},
               "items": [{"id": "X-1", "deps": []}], "flag": True}
        self.assertEqual(yamlish.load(yamlish.dump(doc)), doc)

    def test_backlog_order_deps_and_lock(self):
        p = proj.scaffold(self.home, self.tmp / "repo", mode="light", key="BL")
        bl = Backlog(p)
        a = bl.create(title="first", owner="ope", acceptance_criteria=["one", "two"], priority=2)
        b = bl.create(title="second", owner="ope", depends_on=[a.id], priority=1)
        c = bl.create(title="urgent", owner="anu", priority=1)
        self.assertEqual([i.id for i in bl.ready()], [c.id, a.id])
        self.assertEqual(bl.get(a.id).acceptance_criteria, ["AC1: one", "AC2: two"])
        self.assertTrue(bl.claim(a))
        self.assertFalse(bl.claim(a))
        bl.release(a)
        a.set_status("done")
        self.assertIn(b.id, [i.id for i in bl.ready()])

    def test_permission_profiles(self):
        reg = Registry.load(self.home)
        rv = runner.build_command(reg.get("ope-code-reviewer"), "x", self.tmp, role="review",
                                  schema={"title": "t"}, disable_plugins=["p@m"],
                                  protected=runner.Runner(self.tmp, home=self.home).protected)
        allowed = rv[rv.index("--allowedTools") + 1]
        denied = rv[rv.index("--disallowedTools") + 1]
        self.assertEqual(rv[rv.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("Bash(git diff:*)", allowed)
        self.assertNotIn("Write", allowed.split(","))
        self.assertIn("Bash(git push:*)", denied)
        self.assertIn("Read(**/.env)", denied)
        self.assertIn("Edit(**/.env)", denied)
        self.assertIn("/templates/**)", denied)
        self.assertIn('"p@m": false', rv[rv.index("--settings") + 1])
        im = runner.build_command(reg.get("ope"), "x", self.tmp, role="impl",
                                  team_json=reg.team_json("ope"))
        self.assertEqual(im[im.index("--permission-mode") + 1], "acceptEdits")
        self.assertIn("ope-code-reviewer", json.loads(im[im.index("--agents") + 1]))

    def test_reviewer_selection(self):
        p = proj.scaffold(self.home, self.tmp / "repo2", mode="light")
        reg = Registry.load(self.home)
        prof = gates.classify(p, ["src/auth/login.ts", "Dockerfile", "package.json"])
        picks, final = gates.select_reviewers(p, "work", False, prof, reg.has)
        self.assertEqual(picks, ["ope-security-engineer", "anu-iac-reviewer", "tayo"])
        self.assertEqual(final, "jummy-merge-readiness-reviewer")
        plain = gates.classify(p, ["src/greet.py"])
        self.assertEqual(gates.select_reviewers(p, "work", False, plain, reg.has),
                         ([], "jummy-merge-readiness-reviewer"))
        p.config.setdefault("policy", {})["review_profile"] = "standard"
        picks, _ = gates.select_reviewers(p, "work", False, prof, reg.has)
        self.assertEqual(picks, ["ope-code-reviewer", "ope-security-engineer", "anu-iac-reviewer", "tayo"])
        docs = gates.classify(p, ["README.md"])
        self.assertEqual(gates.select_reviewers(p, "work", False, docs, reg.has)[0], [])

    def test_lean_spawn_flags_and_role_tuning(self):
        reg = Registry.load(self.home)
        r = runner.Runner(self.tmp, home=self.home, policy={"models": {"impl": "haiku"}, "effort": {"review": "low"}})
        self.assertEqual(r.models["review"], "sonnet")
        self.assertEqual(r.models["impl"], "haiku")
        self.assertEqual(r.effort["review"], "low")
        cmd = runner.build_command(reg.get("ope-code-reviewer"), "x", self.tmp, role="review",
                                   model=r.models["review"], effort=r.effort["review"],
                                   exclude_md=[self.home / "CLAUDE.md"], disable_plugins=["p@m"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")
        for flag in ("--disable-slash-commands", "--strict-mcp-config", "--exclude-dynamic-system-prompt-sections"):
            self.assertIn(flag, cmd)
        self.assertNotIn("Write", cmd[cmd.index("--tools") + 1].split(","))
        self.assertIn("Task", cmd[cmd.index("--tools") + 1].split(","))
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertFalse(settings["autoMemoryEnabled"])
        self.assertTrue(settings["disableClaudeAiConnectors"])
        self.assertEqual(settings["claudeMdExcludes"], [str(self.home / "CLAUDE.md")])
        self.assertFalse(settings["enabledPlugins"]["p@m"])
        legacy = runner.build_command(reg.get("ope"), "x", self.tmp)
        self.assertNotIn("--tools", legacy)

    def test_plugin_layout(self):
        plugin = self.tmp / "plugin"
        (plugin / ".claude-plugin").mkdir(parents=True)
        (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "sdlc"}')
        (plugin / "reference").mkdir()
        (plugin / "reference" / "constitution.md").write_text("# c\n")
        shutil.copytree(HOME_SRC / ".claude" / "agents", plugin / "agents")
        for f in list((plugin / "agents").rglob("*.md")):
            f.rename(plugin / "agents" / f.name)
        reg = Registry.load(plugin)
        self.assertEqual(reg.get("ope-code-reviewer").discipline, "ope")
        self.assertIn("ope-unit-test-engineer", json.loads(reg.team_json("ope")))
        self.assertEqual(config.data_home(plugin), Path.home() / ".sdlc")
        self.assertEqual(config.constitution_path(plugin), plugin / "reference" / "constitution.md")
        r = runner.Runner(self.tmp, home=plugin)
        cmd = runner.build_command(reg.get("ope"), "x", self.tmp, role="impl", add_dirs=r.read_dirs,
                                   protected=r.protected)
        self.assertIn(str((plugin / "reference").resolve()), cmd)
        self.assertIn(f"Edit(/{(plugin / 'reference').resolve()}/**)", cmd[cmd.index("--disallowedTools") + 1])

    def test_limit_and_reset_parsing(self):
        from sdlc import resilience
        self.assertEqual(resilience.classify("You've hit your session limit · resets 7:20pm (America/New_York)"),
                         "usage_limit")
        self.assertEqual(resilience.classify("API Error: Connection closed mid-response."), "transient")
        self.assertIsNone(resilience.classify("all good"))
        t = resilience.parse_reset("resets 1:20am (America/New_York)")
        self.assertEqual((t.hour, t.minute, str(t.tzinfo)), (1, 20, "America/New_York"))

    def test_memory_dedupes_and_rotates(self):
        from sdlc import memory
        p = proj.scaffold(self.home, self.tmp / "repo3", mode="light")
        memory.append(p, "risk", "Playback only tested against mocks", ref="A-1")
        memory.append(p, "risk", "Playback  only tested against mocks", ref="A-2")
        risks = (p.memory_dir / "risks.md").read_text()
        self.assertEqual(risks.count("only tested against mocks"), 1)
        for n in range(300):
            memory.append(p, "risk", f"distinct risk number {n} " + "x" * 120, ref=f"B-{n}")
        self.assertLess((p.memory_dir / "risks.md").stat().st_size, memory.MAX_REGISTER_BYTES + 400)
        self.assertIn("distinct risk number 0 ", (p.memory_dir / "archive" / "risks.md").read_text())
        self.assertEqual((p.memory_dir / "risks.md").read_text().count("(Older entries"), 1)

    def test_lean_spawns_carry_the_read_guard(self):
        reg = Registry.load(self.home)
        cmd = runner.build_command(reg.get("ope"), "x", self.tmp, role="impl")
        hooks = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]["PreToolUse"][0]
        self.assertEqual(hooks["matcher"], "Read")
        self.assertIn("read_guard.py", hooks["hooks"][0]["command"])
        big = self.tmp / "big.txt"
        big.write_text("x" * 300_000)
        out = subprocess.run([sys.executable, str(runner.READ_GUARD)], capture_output=True, text=True,
                             input=json.dumps({"tool_input": {"file_path": str(big)}})).stdout
        self.assertIn('"deny"', out)
        out = subprocess.run([sys.executable, str(runner.READ_GUARD)], capture_output=True, text=True,
                             input=json.dumps({"tool_input": {"file_path": str(big), "limit": 200}})).stdout
        self.assertEqual(out, "")
        out = subprocess.run([sys.executable, str(runner.READ_GUARD)], capture_output=True, text=True,
                             input=json.dumps({"tool_input": {"file_path": str(big), "limit": 10000}})).stdout
        self.assertIn('"deny"', out)

    def test_design_up_front_for_ui_projects(self):
        from sdlc import prompts
        ui = self.tmp / "web"
        ui.mkdir()
        (ui / "package.json").write_text('{"dependencies": {"react": "19.0.0"}}')
        self.assertTrue(proj.detect_ui(ui))
        self.assertFalse(proj.detect_ui(self.tmp / "repo-none"))
        p = proj.scaffold(self.home, ui, mode="light")
        self.assertTrue(p.config["ui"] and p.design_enabled)
        reg = Registry.load(self.home)
        prof = gates.classify(p, ["src/Home.tsx"])
        self.assertIn("charles", gates.select_reviewers(p, "work", True, prof, reg.has)[0])
        plan = prompts.plan(p, p.docs_dir, "", "", [], False)
        self.assertIn("owned by charles", plan)
        self.assertIn("Design brief", prompts.framework(p, ui))
        p.config.setdefault("policy", {})["design"] = "off"
        self.assertNotIn("charles", gates.select_reviewers(p, "work", True, prof, reg.has)[0])
        self.assertNotIn("owned by charles", prompts.plan(p, p.docs_dir, "", "", [], False))

    @unittest.skipUnless(shutil.which("gitleaks"), "gitleaks not installed")
    def test_gitleaks_blocks_a_committed_key(self):
        repo = self.tmp / "leaky"
        repo.mkdir()
        run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
        run("init", "-q", "-b", "main")
        (repo / "a.txt").write_text("hi\n")
        run("add", "-A"); run("commit", "-qm", "init"); run("checkout", "-qb", "feat")
        self.assertTrue(gates.gitleaks_check(repo, "main").ok)
        (repo / "k.js").write_text('const key = "ghp_' + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8" + '";\n')
        run("add", "-A"); run("commit", "-qm", "leak")
        r = gates.gitleaks_check(repo, "main")
        self.assertFalse(r.ok)
        self.assertIn("github-pat", r.output)
        self.assertIn("rotate", r.output)

    def test_security_signal_ignores_domain_words(self):
        p = proj.scaffold(self.home, self.tmp / "repo4", mode="light")
        music = gates.classify(p, ["src/session/PracticeSession.tsx"], "const sessionLength = 5; color.token.accent; const sessionId = crypto.randomUUID()")
        self.assertFalse(music.security)
        for code in ("const accessToken = req.headers.authorization", "bcrypt.hash(password)",
                     "res.cookie('session_cookie', id, { httpOnly: true })", "verifyJwt(jwt)"):
            self.assertTrue(gates.classify(p, ["src/api/x.ts"], code).security, code)
        self.assertTrue(gates.classify(p, ["src/auth/login.ts"]).security)

    def test_secret_backstop(self):
        # The fake key is split so repository secret scanners don't flag the fixture.
        self.assertFalse(gates.secret_check("key = AKIA" + "ABCDEFGHIJKLMNOP", []).ok)
        self.assertFalse(gates.secret_check("", ["config/.env"]).ok)
        self.assertTrue(gates.secret_check("hello", [".env.example"]).ok)

    def test_legacy_argv(self):
        self.assertEqual(normalize_argv(["add x", "--repo", "r"]), ["task", "add x", "--repo", "r"])
        self.assertEqual(normalize_argv(["add x", "--dry-run"]), ["pipeline", "add x", "--dry-run"])
        self.assertEqual(normalize_argv(["status"]), ["status"])


class LoopTests(Base):
    def test_greenfield_auto_end_to_end(self):
        self.greenfield()
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.assertEqual(rc, 0, out)
        items = self.items()
        self.assertEqual({i.status for i in items.values()}, {"done"}, out)
        self.assertEqual(items["DM-001"].kind, "intake")
        log = self.git_log()
        for iid in ("DM-001", "DM-002", "DM-003"):
            self.assertIn(f"Refs: {iid}", log)
        self.assertIn("Sdlc-Agent: ope", log)
        self.assertIn("jummy-merge-readiness-reviewer - PASS", log)
        p = proj.resolve(self.home, str(self.app))
        self.assertEqual(p.approvals["architecture"], "approved")
        self.assertEqual(list(gitops.worktrees(self.app)), ["main"])
        self.assertTrue((self.app / "docs" / "architecture" / "architecture.md").exists())
        self.assertTrue(list((p.state_dir / "handoffs" / "completed").glob("*.yaml")))
        self.assertFalse(list((p.state_dir / "handoffs" / "active").glob("*.yaml")))
        self.assertIn("dayo-requirements-reviewer", self.calls())

    def test_gate_and_review_fix_rounds(self):
        p = self.greenfield()
        self.scenario("gate_fail_once", "review_block_once")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)
        phases = self.phases_run(p)
        self.assertTrue(any(ph.startswith("fix-gate-1") for ph in phases), phases)
        self.assertTrue(any(ph.startswith("fix-review-1") for ph in phases), phases)
        self.assertRegex(self.git_log(), r"(ope-code-reviewer|jummy-merge-readiness-reviewer) - BLOCK")

    def test_destructive_infra_parks_then_approve_merges(self):
        self.greenfield()
        self.scenario("destructive")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.assertEqual(rc, 2, out)
        infra = self.items()["DM-004"]
        self.assertEqual(infra.status, "blocked")
        self.assertIn("destructive_infra", infra["pending_gates"])
        rc, out = self.sdlc("approve", "DM-004", "--project", str(self.app))
        self.assertEqual(rc, 0, out)
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.items()["DM-004"].status, "done")
        self.assertIn("Refs: DM-004", self.git_log())

    def test_intake_question_parks_then_answer_resumes(self):
        self.greenfield()
        self.scenario("intake_question")
        rc, out = self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input")
        self.assertEqual(rc, 2, out)
        intake = self.items()["DM-001"]
        self.assertEqual(intake.status, "blocked")
        self.assertIn("Which database", intake["question"])
        self.sdlc("answer", "DM-001", "SQLite", "--project", str(self.app))
        rc, out = self.sdlc("build", "DM-001", "--project", str(self.app), "--no-input", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.items()["DM-001"].status, "done")
        self.assertIn("SQLite", self.items()["DM-001"].answers)

    def test_architecture_gate_parks_without_yes(self):
        self.greenfield()
        rc, out = self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input")
        self.assertEqual(rc, 2, out)
        self.assertIn("architecture", self.items()["DM-001"]["pending_gates"])
        self.sdlc("approve", "architecture", "--project", str(self.app))
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual(self.items()["DM-001"].status, "done", out)

    def test_em_dash_is_rejected_and_fixed_by_dayo(self):
        self.greenfield()
        self.scenario("emdash_once")
        rc, out = self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("dayo\tsdlc.implement", self.calls())
        self.assertNotIn("—", (self.app / "docs" / "architecture" / "architecture.md").read_text())

    def test_handoff_becomes_backlog_item(self):
        self.greenfield()
        self.scenario("handoff_once")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        items = self.items()
        anu = [i for i in items.values() if i.owner == "anu"]
        self.assertEqual(len(anu), 1, out)
        self.assertEqual(anu[0].status, "done", out)
        self.assertIn("DM-002", anu[0].depends_on)
        # Lesson: follow-up packets stayed in pending/ after their item closed, so the count only grew.
        p = proj.resolve(self.home, str(self.app))
        hd = p.state_dir / "handoffs"
        self.assertEqual(list((hd / "pending").glob("*.yaml")), [], out)
        done = yamlish.load((hd / "completed" / f"{anu[0].id}-from-DM-002.yaml").read_text())["handoff"]
        self.assertEqual((done["status"], done["item"]), ("COMPLETED", anu[0].id))

    def test_reconcile_closes_finished_and_interrupted_handoffs(self):
        p = self.greenfield()
        bl = Backlog(p)
        done, gone, open_, busy = (bl.create(title=t, owner="ope") for t in ("one", "two", "three", "four"))
        done.set_status("done"); done.save()
        gone.set_status("cancelled"); gone.save()
        self.assertTrue(bl.claim(busy))
        hd = p.state_dir / "handoffs"

        def packet(bucket: str, name: str) -> None:
            # No `item` field: packets written before the fix must still be matched by name.
            (hd / bucket / f"{name}.yaml").write_text(yamlish.dump({"handoff": {"id": name, "status": "PENDING"}}))

        packet("pending", f"{done.id}-from-{open_.id}")
        packet("pending", f"{gone.id}-from-{open_.id}")
        packet("pending", f"{open_.id}-from-{done.id}")
        packet("active", f"{done.id}-007-ope-code-reviewer")
        packet("active", f"{open_.id}-001-ope")
        packet("active", f"{busy.id}-001-ope")
        rc, out = self.sdlc("status", "--project", str(self.app))
        self.assertEqual(rc, 0, out)
        self.assertIn("Pending Handoffs: 1", out)
        self.assertEqual({f.stem for f in (hd / "pending").glob("*.yaml")}, {f"{open_.id}-from-{done.id}"})
        self.assertEqual({f.stem for f in (hd / "active").glob("*.yaml")}, {f"{busy.id}-001-ope"})
        status = {f.stem: yamlish.load(f.read_text())["handoff"]["status"] for f in (hd / "completed").glob("*.yaml")}
        self.assertEqual(status[f"{done.id}-from-{open_.id}"], "COMPLETED")
        self.assertEqual(status[f"{gone.id}-from-{open_.id}"], "REJECTED")
        self.assertEqual(status[f"{done.id}-007-ope-code-reviewer"], "COMPLETED")
        self.assertEqual(status[f"{open_.id}-001-ope"], "BLOCKED")
        bl.release(busy)

    def test_brownfield_task_light_mode(self):
        self.app.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.app, check=True)
        (self.app / "README.md").write_text("existing\n")
        subprocess.run(["git", "add", "."], cwd=self.app, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.app, check=True)
        rc, out = self.sdlc("load", str(self.app), "--light", "--key", "BF", "--no-input")
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.app / ".sdlc").exists())
        p = proj.resolve(self.home, str(self.app))
        self.assertTrue(str(p.state_dir).startswith(str(self.home)))
        rc, out = self.sdlc("task", "add a greeting endpoint", "--project", str(self.app), "--no-input")
        self.assertEqual(rc, 0, out)
        self.assertEqual({i.status for i in self.items().values()}, {"done"})
        self.assertTrue((self.app / "app" / "BF-001.txt").exists())

    def test_lean_profile_skips_qa_without_interface_changes(self):
        self.greenfield()
        self.scenario("qa")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("qa:", self.calls())
        self.assertNotIn("ope-code-reviewer", self.calls())
        self.assertIn("jummy-merge-readiness-reviewer\tsdlc.review", self.calls())

    def test_qa_validation_for_user_facing_items(self):
        p = self.greenfield()
        p.config.setdefault("policy", {})["review_profile"] = "standard"
        p.save()
        self.scenario("qa")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("qa:DM-003", self.calls())
        self.assertTrue((self.app / "tests" / "e2e" / "DM-003.txt").exists())
        p = proj.resolve(self.home, str(self.app))
        self.assertIn("authored, not executed", (p.memory_dir / "risks.md").read_text())

    def test_approved_item_resumes_at_merge_without_rebuilding(self):
        self.greenfield()
        self.scenario("destructive")
        self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.sdlc("approve", "DM-004", "--project", str(self.app))
        self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual(self.calls().count("implement:DM-004:build"), 1)

    def test_parallel_items_merge_serially(self):
        self.greenfield()
        self.scenario("parallel")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes",
                            "--parallel", "2")
        self.assertEqual(rc, 0, out)
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)
        log = self.git_log()
        self.assertIn("Merge DM-002", log)
        self.assertIn("Merge DM-003", log)
        self.assertTrue((self.app / "app" / "DM-002.txt").exists() and (self.app / "app" / "DM-003.txt").exists())

    def test_dirty_base_defers_merge_until_sync(self):
        self.greenfield()
        self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input", "--yes")
        self.sdlc("plan", "--project", str(self.app), "--auto")
        arch = self.app / "docs" / "architecture" / "architecture.md"
        arch.write_text(arch.read_text() + "human edit in progress\n")
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual(self.items()["DM-002"].status, "in_review", out)
        self.assertIn("human edit in progress", arch.read_text())
        subprocess.run(["git", "checkout", "--", "docs"], cwd=self.app, check=True)
        self.sdlc("sync", "--project", str(self.app), "--no-input")
        self.assertEqual(self.items()["DM-002"].status, "done")
        self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual(self.items()["DM-003"].status, "done")

    def _brownfield(self, *load_args: str) -> proj.Project:
        self.app.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.app, check=True)
        (self.app / "README.md").write_text("existing\n")
        subprocess.run(["git", "add", "."], cwd=self.app, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.app, check=True)
        rc, out = self.sdlc("load", str(self.app), "--light", "--key", "BF", "--no-input", *load_args)
        self.assertEqual(rc, 0, out)
        return proj.resolve(self.home, str(self.app))

    def test_failure_already_on_base_does_not_block(self):
        p = self._brownfield()
        p.config["commands"] = {"legacy-lint": "test -f NEVER_THERE", "check": CHECK}
        p.config["commands_source"] = "manual"
        p.save()
        rc, out = self.sdlc("task", "add a greeting endpoint", "--project", str(self.app), "--no-input")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.items()["BF-001"].status, "done")
        self.assertIn("pre-existing failure", (p.state_dir / "work" / "BF-001" / "gate.md").read_text())

    def test_run_budget_stops_cleanly(self):
        self.greenfield()
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes",
                            "--budget", "0.08")
        self.assertIn("budget of $0.08 reached", out)
        self.assertNotIn("blocked", {i.status for i in self.items().values()})
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)

    def test_item_budget_pauses_mid_item_and_resumes(self):
        self.greenfield()
        self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input", "--yes")
        self.sdlc("plan", "--project", str(self.app), "--auto")
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input", "--item-budget", "0.055")
        first = self.items()["DM-002"]
        self.assertEqual(first.status, "todo", out)
        self.assertIn("paused: budget reached", first.path.read_text())
        self.assertEqual(first["checkpoint"], "verified")
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)
        self.assertEqual(self.calls().count("implement:DM-002:build"), 1)

    def test_merge_request_mode_pushes_branch(self):
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        self.app.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.app, check=True)
        (self.app / "README.md").write_text("existing\n")
        subprocess.run(["git", "add", "."], cwd=self.app, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.app, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=self.app, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.app, check=True)
        rc, out = self.sdlc("load", str(self.app), "--light", "--key", "MR", "--merge", "mr", "--no-input")
        self.assertEqual(rc, 0, out)
        rc, out = self.sdlc("task", "add a greeting endpoint", "--project", str(self.app), "--no-input")
        item = self.items()["MR-001"]
        self.assertEqual(item.status, "in_review", out)
        heads = subprocess.run(["git", "ls-remote", "--heads", str(remote)], capture_output=True, text=True).stdout
        self.assertIn(item["branch"], heads)

    def test_usage_limit_pauses_item_then_next_run_finishes(self):
        self.greenfield()
        self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input", "--yes")
        self.sdlc("plan", "--project", str(self.app), "--auto")
        self.scenario("limit_once")
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input", "--no-wait")
        first = self.items()["DM-002"]
        self.assertEqual(first.status, "todo", out)
        self.assertIn("paused: usage limit", first.path.read_text())
        self.assertIn("usage limit reached", out)
        self.assertEqual(self.calls().count("implement:limited"), 1)
        wt = Path(self.home / ".sdlc" / "worktrees" / "app" / "DM-002")
        self.assertIn("wip: DM-002 checkpoint", subprocess.run(["git", "log", "--format=%s"], cwd=wt,
                      capture_output=True, text=True).stdout)
        rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)

    def test_usage_limit_waits_for_reset_in_the_same_run(self):
        from sdlc import resilience
        self.greenfield()
        self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input", "--yes")
        self.sdlc("plan", "--project", str(self.app), "--auto")
        self.scenario("limit_once")
        waited = []
        original = resilience.wait_for_reset
        resilience.wait_for_reset = lambda msg, probe, echo=print, max_hours=12: waited.append(msg) or True
        try:
            rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        finally:
            resilience.wait_for_reset = original
        self.assertEqual(len(waited), 1)
        self.assertIn("resets 7:20pm", waited[0])
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)

    def test_transient_api_error_is_retried_not_parked(self):
        from sdlc import runner as r
        self.greenfield()
        self.sdlc("intake", "a greeting service", "--project", str(self.app), "--no-input", "--yes")
        self.sdlc("plan", "--project", str(self.app), "--auto")
        self.scenario("transient_once")
        sleep = r.time.sleep
        r.time.sleep = lambda s: None
        try:
            rc, out = self.sdlc("run", "--project", str(self.app), "--no-input")
        finally:
            r.time.sleep = sleep
        self.assertIn("transient API error; retrying once", out)
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)

    def test_epic_completion_queues_one_acceptance_run(self):
        self.greenfield()
        self.scenario("epic")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.assertEqual(rc, 0, out)
        acc = [i for i in self.items().values() if i["acceptance"]]
        self.assertEqual(len(acc), 1, out)
        self.assertEqual((acc[0].owner, acc[0].status, acc[0]["epic"]), ("jummy", "done", "Greeting"))
        self.assertEqual(len(acc[0].acceptance_criteria), 3)

    def test_accept_queues_runs_for_finished_epics(self):
        self.greenfield()
        self.scenario("epic")
        p = proj.resolve(self.home, str(self.app))
        p.config.setdefault("policy", {})["epic_acceptance"] = False
        p.save()
        self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        self.assertFalse([i for i in self.items().values() if i["acceptance"]])
        rc, out = self.sdlc("accept", "--project", str(self.app))
        self.assertIn("queued", out)
        rc, out = self.sdlc("accept", "Greeting", "--project", str(self.app))
        self.assertIn("already queued", out)
        acc = [i for i in self.items().values() if i["acceptance"]]
        self.assertEqual(len(acc), 1)
        self.assertEqual(acc[0].status, "todo")

    def test_duplicate_handoff_is_folded_into_the_open_item(self):
        self.greenfield()
        self.scenario("handoff_twice")
        rc, out = self.sdlc("auto", "a greeting service", "--project", str(self.app), "--auto", "--yes")
        anu = [i for i in self.items().values() if i.owner == "anu"]
        self.assertEqual(len(anu), 1, out)
        self.assertIn("Also raised by ope while building DM-003", anu[0].description)

    def test_legacy_pipeline_dry_run(self):
        rc, out = self.sdlc("add a password reset", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("DRY-RUN", out)


if __name__ == "__main__":
    unittest.main()
