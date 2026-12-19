"""Tests for `sdlc package`: survey, live user testing, launch plan, build, release, deploy.

The fake `claude` plays every persona; the orchestrator really starts the "app" (a static
file server on a free port), so these tests prove testers ran against a live process and
that nothing is left running afterwards.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import threading
import time
import unittest
from pathlib import Path

from sdlc import config, package, project as proj, runner, yamlish
from sdlc.registry import Registry
from sdlc.tests.test_loop import CHECK, Base


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class PackageBase(Base):
    def setUp(self):
        super().setUp()
        self.port = free_port()
        self._pkg_env = {k: os.environ.get(k) for k in ("FAKE_PORT", "FAKE_DEPLOY_TOKEN")}
        os.environ["FAKE_PORT"] = str(self.port)
        os.environ.pop("FAKE_DEPLOY_TOKEN", None)
        self._delay = package.VERIFY_RETRY_DELAY
        package.VERIFY_RETRY_DELAY = 0

    def tearDown(self):
        package.VERIFY_RETRY_DELAY = self._delay
        for k, v in self._pkg_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def brownfield(self, *load_args: str, git: bool = True) -> proj.Project:
        self.app.mkdir()
        (self.app / "index.html").write_text("<p>hello</p>\n")
        if git:
            run = lambda *a: subprocess.run(["git", *a], cwd=self.app, check=True, capture_output=True)
            run("init", "-q", "-b", "main")
            run("add", ".")
            run("commit", "-qm", "init")
        rc, out = self.sdlc("load", str(self.app), "--light", "--key", "PK", "--no-input", *load_args)
        self.assertEqual(rc, 0, out)
        p = proj.resolve(self.home, str(self.app))
        p.config["commands"] = {"check": CHECK}
        p.config["commands_source"] = "manual"
        p.save()
        return p

    def policy(self, **package_policy) -> None:
        p = proj.resolve(self.home, str(self.app))
        p.config.setdefault("policy", {}).setdefault("package", {}).update(package_policy)
        p.save()

    def state(self) -> package.State:
        return package.State(proj.resolve(self.home, str(self.app)))

    def pkg(self, *argv: str) -> tuple[int, str]:
        return self.sdlc("package", *argv, "--project", str(self.app))

    def approve(self, *extra: str) -> str:
        return self.sdlc("approve", "package", *extra, "--project", str(self.app))[1]

    def approve_release(self) -> str:
        return self.approve("--sha", str(self.state()["candidate_sha"])[:10])

    def ship(self, *argv: str) -> tuple[int, str]:
        """Run to the release gate, approve the release, and run again."""
        self.pkg("--target", "web", "--no-input", "--yes", *argv)
        self.approve_release()
        return self.pkg("--no-input")

    def commit(self, name: str) -> None:
        (self.app / name).write_text("change\n")
        subprocess.run(["git", "add", "."], cwd=self.app, check=True)
        subprocess.run(["git", "commit", "-qm", f"add {name}"], cwd=self.app, check=True)


class PackageUnitTests(PackageBase):
    def test_parse_targets(self):
        self.assertEqual(package.parse_targets(["web,ios", "Play"]), (["web", "ios", "android"], []))
        self.assertEqual(package.parse_targets(["web", "tv"]), (["web"], ["tv"]))

    def test_lens_selection_by_depth_profile_and_round(self):
        has = lambda name: True
        web = {"kind": "web", "has_ui": True}
        names = lambda picks: [n for n, _ in picks]
        self.assertEqual(names(package.select_lenses(web, ["web"], "standard", 1, {}, has)),
                         ["journeys", "first-use", "ux", "ui", "accessibility"])
        full = {**web, "has_api": True, "has_auth": True}
        self.assertEqual(names(package.select_lenses(full, ["web", "ios"], "deep", 1, {}, has)),
                         [n for n, _ in package.LENSES])
        self.assertEqual(names(package.select_lenses(full, ["ios"], "quick", 1, {}, has)),
                         ["journeys", "first-use", "ux", "store"])
        api = {"kind": "api", "has_ui": False, "has_api": True}
        self.assertEqual(names(package.select_lenses(api, ["api"], "standard", 1, {}, has)),
                         ["journeys", "first-use", "api"])
        history = {"ui": {"clean": True}, "accessibility": {"clean": False}, "first-use": {"clean": True}}
        self.assertEqual(names(package.select_lenses(web, ["web"], "standard", 2, history, has)),
                         ["journeys", "ux", "accessibility"])
        self.assertNotIn("ux", names(package.select_lenses(web, ["web"], "standard", 1, {},
                                                           lambda n: n != "jummy-ux-reviewer")))

    def test_aggregate_dedupes_and_keeps_the_worst(self):
        rep = package.aggregate(2, {"up": True}, {
            "journeys": {"executed": True, "verdict": "BLOCK",
                         "journeys": [{"id": "J1", "result": "pass"}, {"id": "J2", "result": "fail"}],
                         "findings": [{"severity": "major", "area": "functional", "title": "Checkout button does nothing",
                                       "observed": "x", "owner": "ope", "evidence": "a.png"}]},
            "ux": {"executed": True, "verdict": "BLOCK", "journeys": [{"id": "J1", "result": "fail"}],
                   "findings": [{"severity": "blocker", "area": "ux", "title": "Checkout button does nothing at all",
                                 "observed": "y", "owner": "ope", "evidence": "b.png"},
                                {"severity": "minor", "area": "ui", "title": "Footer overlaps", "observed": "z",
                                 "owner": "charles"}],
                   "missing_capabilities": [{"title": "Password reset", "why": "locked out"}]},
        })
        self.assertEqual([f["id"] for f in rep["findings"]], ["R2-001", "R2-002"])
        top = rep["findings"][0]
        self.assertEqual((top["severity"], top["lenses"]), ("blocker", ["journeys", "ux"]))
        self.assertIn("a.png", top["evidence"])
        self.assertIn("b.png", top["evidence"])
        self.assertEqual({j["id"]: j["result"] for j in rep["journeys"]}, {"J1": "fail", "J2": "fail"})
        down = package.aggregate(1, {"up": False, "error": "exit 3", "log": "/x.log"}, {})
        self.assertEqual(down["findings"][0]["title"], "The app does not start from a clean checkout")
        self.assertIn("App start: FAIL", package.render_report("demo", "abc1234567", down))

    def test_state_round_trips_nested_values(self):
        p = self.brownfield()
        st = package.State(p)
        st.data.update({"stage": "release_gate", "approvals": {"launch_plan": "yes", "production_release": "abc:12"},
                        "waiting": {"kind": "gate", "question": 'Ship? Deploy: web `./deploy.sh --prod` # "now"',
                                    "gates": ["production_release"]},
                        "questions": [{"id": "Q1", "question": "Test account: yes?", "options": ["a", "b: c"]}],
                        "lens_history": {"ux": {"clean": True, "round": 2}},
                        "deployed": {"web": {"sha": "abc", "fp": "abc:12", "entry": {"target": "web", "secrets": [],
                                                                                    "deploy": "echo 'a: b' # c"}}},
                        "answers": ["Q1: Which host? -> Fly.io: cheapest"]})
        st.note("deploy `x` failed: exit 3 # see log")
        st.save()
        again = package.State(p)
        for k in ("approvals", "waiting", "questions", "lens_history", "answers", "deployed"):
            self.assertEqual(again[k], st[k], k)

    def test_agents_can_never_ship_or_drive_the_harness(self):
        reg = Registry.load(self.home)
        for role in ("impl", "qa", "review"):
            cmd = runner.build_command(reg.get("anu-app-store-engineer"), "x", self.tmp, role=role)
            denied = cmd[cmd.index("--disallowedTools") + 1]
            for rule in ("Bash(eas submit:*)", "Bash(fastlane:*)", "Bash(vercel deploy:*)", "Bash(vercel --prod:*)",
                         "Bash(fly deploy:*)", "Bash(npm publish:*)", "Bash(git push:*)", "Bash(sdlc:*)",
                         "Bash(supabase db push:*)", "Read(**/package/release/*.log)"):
                self.assertIn(rule, denied, (role, rule))
        qa = runner.build_command(reg.get("jummy-ux-reviewer"), "x", self.tmp, role="qa")
        self.assertEqual(qa[qa.index("--permission-mode") + 1], "acceptEdits")
        self.assertIn("Bash", qa[qa.index("--allowedTools") + 1].split(","))
        self.assertIn("launch_plan", config.HUMAN_GATES_ALL)

    def test_new_specialists_are_on_the_roster(self):
        reg = Registry.load(self.home)
        self.assertEqual(reg.get("anu-app-store-engineer").discipline, "anu")
        self.assertFalse(reg.get("anu-app-store-engineer").advisory)
        self.assertTrue(reg.get("jummy-store-readiness-reviewer").advisory)
        self.assertIn("jummy-store-readiness-reviewer", json.loads(reg.team_json("jummy")))

    def test_agent_authored_commands_that_ship_are_refused(self):
        refused = {
            "git push origin main": "git push", "FOO=1 kubectl apply -f k8s/": "kubectl apply",
            "npx vercel --prod": "vercel", "npx -y vercel --prod": "vercel", "/usr/local/bin/vercel deploy --prod": "vercel",
            "./node_modules/.bin/vercel --prod": "vercel", "v'ercel' deploy": "vercel",
            "docker build . && docker push app": "docker push", "docker build --push -t app .": "docker push",
            "echo $(fly deploy)": "fly deploy", 'sh -c "vercel --prod"': "vercel", "true & vercel --prod": "vercel",
            "bash -lc 'cd app && eas submit -p ios'": "eas submit", "eas build --local": "eas build",
            "kubectl --context prod apply -f k8s/": "kubectl apply", "terraform -chdir=infra apply": "terraform apply",
            "git -C . push": "git push", "xargs vercel": "vercel", "env -S 'vercel deploy'": "vercel",
            "eval vercel": "vercel", "timeout 600 eas submit": "eas submit", "pnpm dlx vercel deploy": "vercel",
            "sdlc approve package --sha abc1234": "sdlc", "vercel --cwd web": "vercel", "vercel": "vercel",
            "kubectl apply -f k8s/": "kubectl apply", "npm publish": "a deploy or release script",
            "npm run deploy:verify-and-ship": "a deploy or release script",
            "npm run deploy-production": "a deploy or release script",
            "npm run deploy": "a deploy or release script", "pnpm release:web": "a deploy or release script",
            "npm run deploy --validate": "a deploy or release script",
            "npm run deploy # --dry-run": "a deploy or release script",
            "./deploy.sh --plan-only": "a deploy or release script", "bash scripts/deploy.sh": "a deploy or release script",
            "make deploy": "a deploy or release script", "./gradlew publishBundle": "a deploy or release script",
            "cat <<EOF | sh": "an inline here-document script",
            "make deploy --check": "a deploy or release script", 'bash -e -c "vercel --prod"': "vercel",
            'bash --norc -c "fly deploy"': "fly deploy", "kubectl --context p -n p apply -f x": "kubectl apply",
            "aws --profile p --region r s3 sync . s3://b": "aws s3 sync", "git -C . -c a=b push": "git push",
            'env "X= #" vercel deploy --prod': "vercel", "npm --prefix web run deploy": "a deploy or release script",
            "pnpm --filter web deploy": "a deploy or release script",
            "docker buildx build -o type=registry .": "docker push",
            "HOME=/Users/someone ./build.sh": "a credential location override",
            "env KUBECONFIG=/x/config npm run build": "a credential location override",
            "echo a#b; vercel deploy": "vercel", 'echo "$(fly deploy)"': "fly deploy",
            "make release": "a deploy or release script", 'echo "unbalanced': "a command the orchestrator cannot parse",
        }
        allowed = ["npm ci && npm run build", "./gradlew bundleRelease", "docker build -t app .", "npx expo export",
                   "npm run build:release", "./scripts/release/deploy-web.sh --dry-run", "npm run deploy -- --dry-run",
                   "terraform plan", "git log --oneline", "xcodebuild -configuration Release archive",
                   "npm publish --dry-run", "pnpm publish --dry-run", "npm run deploy:dry-run", "pnpm run deploy --dry-run",
                   "./gradlew publishToMavenLocal", "vercel build", "npx prisma migrate deploy",
                   "kubectl apply --dry-run=client -f k8s/", "wrangler deploy --dry-run", "npm run build &> build.log",
                   "npm run release:build", 'node -e "1<<2"', "make -n deploy", "(cd web && npm run build)"]
        self.assertEqual({c: package.refused(c) for c in refused}, refused)
        self.assertEqual({c: package.refused(c) for c in allowed}, {c: "" for c in allowed})
        self.assertEqual(package.refused("internal-sync --all", ["internal-sync:*"]), "internal-sync")

    def test_commands_run_on_an_agents_word_get_no_credentials(self):
        secrets = {"AWS_SECRET_ACCESS_KEY": "a", "STRIPE_SECRET_KEY": "b", "DATABASE_URL": "postgres://prod",
                   "CLERK_SECRET_KEY": "c", "RAILS_MASTER_KEY": "d", "SSH_AUTH_SOCK": "/tmp/s", "NPM_TOKEN": "e",
                   "VERCEL_TOKEN": "f", "SDLC_PKG_PLAIN": "g", "ANTHROPIC_API_KEY": "h"}
        os.environ.update(secrets)
        try:
            env, dropped = package.command_env(self.tmp / "scratch", {"PORT": "3000", "AWS_PROFILE": "production",
                                                                     "API_URL": "https://u:p@api.example.com"},
                                               ["NPM_TOKEN"])
            agents = package.agent_env()
        finally:
            for k in secrets:
                os.environ.pop(k, None)
        for gone in secrets.keys() - {"NPM_TOKEN"}:
            self.assertNotIn(gone, env, gone)
        self.assertEqual((env["NPM_TOKEN"], env["PORT"]), ("e", "3000"))
        self.assertEqual(sorted(dropped), ["API_URL", "AWS_PROFILE"])
        home = os.environ.get("HOME", "")
        _, dropped = package.command_env(self.tmp / "scratch", {"NPM_CONFIG_USERCONFIG": f"{home}/.npmrc",
                                                               "GH_CONFIG_DIR": "/x", "CARGO_HOME": "/y",
                                                               "CACHE_DIR": f"{home}/Library/Caches/x",
                                                               "NODE_ENV": "test"})
        self.assertEqual(sorted(dropped), ["CACHE_DIR", "CARGO_HOME", "GH_CONFIG_DIR", "NPM_CONFIG_USERCONFIG"])
        self.assertEqual(env["HOME"], str(self.tmp / "scratch"))
        self.assertTrue(env["KUBECONFIG"].startswith(str(self.tmp / "scratch")))
        self.assertIn("PATH", env)
        self.assertEqual(agents.get("ANTHROPIC_API_KEY"), "h")
        self.assertEqual(agents.get("SDLC_PKG_PLAIN"), "g")
        for gone in ("VERCEL_TOKEN", "AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "STRIPE_SECRET_KEY"):
            self.assertNotIn(gone, agents)

    def test_start_app_refuses_an_occupied_port(self):
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            recipe = {"surface": "web", "start": "sleep 30", "url": f"http://127.0.0.1:{self.port}/", "ready": "http"}
            proc, app = package.start_app(self.tmp, recipe, self.tmp / "app.log", 10, self.tmp / "scratch")
        finally:
            server.shutdown()
            server.server_close()
        self.assertIsNone(proc)
        self.assertIn("already answering", app["error"])

    def test_start_app_reports_a_crash_with_its_output(self):
        recipe = {"surface": "web", "start": "echo cannot find module; exit 3", "url": f"http://127.0.0.1:{self.port}/"}
        proc, app = package.start_app(self.tmp, recipe, self.tmp / "app.log", 10, self.tmp / "scratch")
        self.assertIsNone(proc)
        self.assertIn("exited (3)", app["error"])
        self.assertIn("cannot find module", app["error"])

    def test_start_app_rejects_unsafe_recipes(self):
        def err(recipe):
            return package.start_app(self.tmp / "ws", recipe, self.tmp / "app.log", 5, self.tmp / "scratch")[1]["error"]
        (self.tmp / "ws").mkdir()
        (self.tmp / "outside.env").write_text("REAL=1\n")
        base = {"surface": "web", "start": "sleep 30"}
        self.assertIn("not on this machine", err({**base, "url": "https://shop.example.com/"}))
        self.assertIn("not a valid pattern", err({**base, "ready": "log", "ready_match": "(unclosed"}))
        self.assertIn("not a file inside the checkout", err({**base, "ready": "none", "env_template": "../outside.env"}))
        self.assertIn("not a file inside the checkout", err({**base, "ready": "none",
                                                             "env_template": str(self.tmp / "outside.env")}))
        os.symlink(self.tmp / "outside.env", self.tmp / "ws" / ".env")
        self.assertIn("symbolic link", err({**base, "ready": "none"}))
        self.assertIn("`git push`", err({**base, "ready": "none", "teardown": ["git push"]}))

    def test_an_interrupted_bring_up_stops_the_app(self):
        pidfile = self.tmp / "pid"
        recipe = {"surface": "web", "start": f"echo $$ > {pidfile}; exec sleep 60",
                  "url": f"http://127.0.0.1:{self.port}/", "ready": "http"}
        calls = []
        original = package._answers_http

        def probe(url):
            calls.append(url)
            if len(calls) > 1 and pidfile.exists():
                raise KeyboardInterrupt
            return False
        package._answers_http = probe
        try:
            with self.assertRaises(KeyboardInterrupt):
                package.start_app(self.tmp, recipe, self.tmp / "app.log", 30, self.tmp / "scratch")
        finally:
            package._answers_http = original
        pid = int(pidfile.read_text())
        deadline = time.time() + 5
        while alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(alive(pid), "the app outlived an interrupted bring-up")

    def test_lock_is_held_by_a_live_process_however_old(self):
        p = self.brownfield()
        lock = p.path("locks", "package.lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(yamlish.dump({"pid": os.getpid(), "host": socket.gethostname(), "epoch": 1}))
        self.assertFalse(package._lock_stale(lock))
        rc, out = self.pkg("--target", "web", "--no-input")
        self.assertEqual(rc, 1, out)
        self.assertIn("another `sdlc package` run", out)
        self.assertIn("another `sdlc package` run", self.approve())
        self.assertNotIn("pkg-survey", self.calls())
        lock.write_text(yamlish.dump({"pid": 999999, "host": socket.gethostname(), "epoch": time.time()}))
        self.assertTrue(package._lock_stale(lock))
        lock.write_text("")
        self.assertFalse(package._lock_stale(lock), "a lock being written must not look abandoned")


class PackageLoopTests(PackageBase):
    def test_end_to_end_web_launch(self):
        p = self.brownfield()
        self.scenario("pkg_defect")
        rc, out = self.pkg("--target", "web", "--no-input", "--yes")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual(st.stage, "release_gate", out)
        self.assertEqual(st["waiting"]["gates"], ["production_release"], out)
        self.assertIn(f"--sha {st['candidate_sha'][:10]}", st["waiting"]["question"])
        self.assertIn("rollback `echo rolledback", st["waiting"]["question"])
        calls = self.calls()
        # Every applicable lens drove the live app in round 1; round 2 reran only the journeys and UX.
        for lens in ("journeys", "first-use", "ux", "ui", "accessibility"):
            self.assertIn(f"pkg-lens:1:{lens}:up", calls)
        self.assertIn("pkg-lens:2:journeys:up", calls)
        self.assertIn("pkg-lens:2:ux:up", calls)
        self.assertNotIn("pkg-lens:2:ui", calls)
        self.assertFalse(port_open(self.port), "the app was left running")
        report = (st.dir / "qa" / "round-1" / "report.md").read_text()
        self.assertIn("R1-001 [blocker/functional] Greeting page has no heading", report)
        self.assertIn("found by journeys, ux", report)
        self.assertIn("A not-found page", report)
        self.assertTrue((st.dir / "qa" / "round-1" / "journeys" / "notes.txt").exists())
        self.assertIn("Approved", (st.dir / "launch-plan.md").read_text())
        items = [i for i in self.items().values() if i["package"]]
        self.assertEqual({(i.owner, i.status) for i in items}, {("ope", "done"), ("anu", "done")}, out)
        self.assertFalse([i for i in self.items().values() if i["acceptance"]])
        self.assertIn("Refs: PK-001", self.git_log())
        self.assertFalse((self.fake_state / "deployed.txt").exists(), "deployed before the human approved")
        self.assertIn("pkg-scan", calls)
        self.assertIn("pkg-decision", calls)
        self.assertEqual(list(Path(p.worktree_root).glob("_package*")), [])

        self.assertIn("takes the commit it ships", self.approve())
        self.assertIn("takes the commit it ships", self.approve("--sha", "0000000"))
        self.assertIn("approved", self.approve_release())
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.fake_state / "deployed.txt").read_text(), "deployed\n")
        st = self.state()
        self.assertEqual(st.stage, "done")
        self.assertEqual(st["deployed"]["web"]["sha"], st["candidate_sha"])
        launch = (st.dir / "launch-report.md").read_text()
        self.assertIn("| web | static host | production | yes |", launch)
        self.assertIn("log in to the host CLI first", launch)
        rc, out = self.sdlc("status", "--project", str(self.app))
        self.assertIn("Package: campaign 1, stage done", out)
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 0, out)
        self.assertIn("campaign complete", out)

    def test_policy_and_yes_never_approve_a_production_release(self):
        self.brownfield()
        p = proj.resolve(self.home, str(self.app))
        p.config.setdefault("policy", {}).setdefault("human_gates", {}).update(
            {"production_release": "auto", "accepted_security_risk": "auto"})
        p.save()
        self.scenario("pkg_tayo_risk")
        rc, out = self.pkg("--target", "web", "--no-input", "--yes")
        st = self.state()
        self.assertEqual(st["waiting"]["gates"], ["production_release", "accepted_security_risk"], out)
        self.assertIn("one medium CVE", st["waiting"]["question"])
        self.assertFalse((self.fake_state / "deployed.txt").exists())
        self.approve_release()
        self.assertEqual(self.pkg("--no-input")[0], 0)

    def test_a_changed_release_record_is_not_covered_by_the_approval(self):
        self.brownfield()
        self.pkg("--target", "web", "--no-input", "--yes")
        self.approve_release()
        cand_path = self.state().dir / "release" / "candidate.json"
        cand = json.loads(cand_path.read_text())
        cand["manifest"]["targets"][0]["rollback"] = "echo swapped >> /tmp/sdlc-never"
        cand_path.write_text(json.dumps(cand))
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual(st.stage, "release_gate")
        self.assertNotIn("production_release", st.approvals)
        self.assertFalse((self.fake_state / "deployed.txt").exists())

    def test_launch_plan_waits_for_a_human_and_an_answer_replans(self):
        self.brownfield()
        self.scenario("pkg_defect")
        rc, out = self.pkg("--target", "web", "--no-input")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("launch_gate", "gate"))
        self.assertEqual(self.items(), {}, "items were created before the launch plan was approved")
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.calls().count("pkg-plan"), 1, "a rerun without a decision must not replan")
        self.sdlc("answer", "package", "skip the release script for now", "--project", str(self.app))
        rc, out = self.pkg("--no-input")
        self.assertEqual(self.state().stage, "launch_gate", out)
        self.assertEqual(self.calls().count("pkg-plan:launch"), 2)
        self.approve()
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.state().stage, "release_gate", out)
        self.assertEqual([i.owner for i in self.items().values()], ["ope"])

    def test_survey_question_waits_then_answer_skips_a_second_survey(self):
        self.brownfield()
        self.scenario("pkg_question")
        rc, out = self.pkg("--target", "web", "--no-input")
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.state()["waiting"]["kind"], "question")
        self.sdlc("answer", "package", "sign up with any email", "--project", str(self.app))
        self.assertEqual(self.state().stage, "test")
        rc, out = self.pkg("--no-input")
        self.assertEqual(self.calls().count("pkg-survey"), 1, out)
        self.assertIn("pkg-lens:1:journeys:up", self.calls())

    def test_app_that_will_not_start_becomes_the_top_finding(self):
        self.brownfield()
        self.scenario("pkg_nostart")
        rc, out = self.pkg("--target", "web", "--no-input")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual(st.stage, "launch_gate")
        self.assertEqual(self.calls().count("pkg-recipe"), 1, "anu said a code change is needed; no more retries")
        self.assertNotIn("pkg-lens", self.calls())
        report = (st.dir / "qa" / "round-1" / "report.md").read_text()
        self.assertIn("App start: FAIL", report)
        self.assertIn("R1-001 [blocker/reliability] The app does not start from a clean checkout", report)
        self.assertIn("index.js is missing", report)
        plan = json.loads((st.dir / "plan-proposed.json").read_text())
        self.assertEqual(plan["items"][0]["owner"], "ope")

    def test_anu_corrects_the_bring_up_recipe(self):
        self.brownfield()
        self.scenario("pkg_nostart", "pkg_fixstart")
        rc, out = self.pkg("--target", "web", "--no-input")
        st = self.state()
        self.assertIn("pkg-lens:1:journeys:up", self.calls(), out)
        self.assertIn("http.server", json.loads((st.dir / "survey.json").read_text())["run"]["start"])
        self.assertFalse(port_open(self.port))

    def test_a_recipe_cannot_ship_while_starting_the_app(self):
        self.brownfield()
        self.scenario("pkg_badsetup")
        self.pkg("--target", "web", "--no-input")
        report = (self.state().dir / "qa" / "round-1" / "report.md").read_text()
        self.assertIn("`git push` is only ever run by a human-approved release", report)
        self.assertNotIn("pkg-lens", self.calls())

    def test_the_environment_wait_clears_once_the_environment_is_fixed(self):
        self.brownfield()
        self.scenario("pkg_nobrowser")
        rc, out = self.pkg("--target", "web", "--no-input", "--yes")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("test", "env"))
        self.assertIn("could not be driven", st["waiting"]["question"])
        (self.fake_state / "browser").write_text("installed\n")
        rc, out = self.pkg("--no-input")
        self.assertEqual(self.calls().count("pkg-lens:1:journeys"), 2, out)
        self.assertEqual(self.calls().count("pkg-lens:1:ux"), 1, "a finished, executed tester must not rerun")
        self.assertNotEqual(self.state().stage, "test")

    def test_a_usage_limit_mid_round_resumes_without_repeating_finished_testers(self):
        self.brownfield()
        self.scenario("pkg_lens_limit_once")
        rc, out = self.pkg("--target", "web", "--no-input", "--no-wait")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.state().stage, "test")
        self.assertFalse(port_open(self.port))
        rc, out = self.pkg("--no-input")
        calls = self.calls()
        self.assertEqual(calls.count("pkg-lens:1:journeys"), 1, out)
        self.assertEqual(calls.count("pkg-lens:1:ux:up"), 1)
        self.assertEqual(self.state().stage, "launch_gate")

    def test_deploy_waits_for_missing_credentials_and_redacts_them(self):
        self.brownfield()
        self.scenario("pkg_secret")
        rc, out = self.ship()
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("deploy", "env"))
        self.assertIn("FAKE_DEPLOY_TOKEN", st["waiting"]["question"])
        os.environ["FAKE_DEPLOY_TOKEN"] = "tok-set-in-the-shell-1234"
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 0, out)
        log = (st.dir / "release" / "deploy-web.log")
        self.assertIn("token=[REDACTED]", log.read_text())
        self.assertNotIn("tok-set-in-the-shell", log.read_text())
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_failed_build_loops_back_and_cannot_be_approved_through(self):
        self.brownfield()
        self.policy(max_rounds=1)
        self.scenario("pkg_buildfail")
        rc, out = self.pkg("--target", "web", "--no-input", "--yes")
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("release", "known_issues"), out)
        self.assertTrue(st["waiting"].get("hard"))
        self.assertIn("cannot be shipped", self.approve())
        self.assertEqual(self.state()["waiting"]["kind"], "known_issues")

    def test_a_build_that_deploys_is_refused_before_approval(self):
        self.brownfield()
        self.policy(max_rounds=1)
        self.scenario("pkg_shipbuild")
        self.pkg("--target", "web", "--no-input", "--yes")
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("release", "known_issues"))
        self.assertIn("belongs in `deploy`", st["waiting"]["question"])
        self.assertTrue(st["waiting"].get("hard"))

    def test_a_blocked_release_decision_can_ship_as_known_risk(self):
        self.brownfield()
        self.policy(max_rounds=1)
        self.scenario("pkg_gk_block")
        rc, out = self.pkg("--target", "web", "--no-input", "--yes")
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("release", "known_issues"), out)
        self.assertFalse(st["waiting"].get("hard"))
        self.assertIn("approved", self.approve())
        rc, out = self.pkg("--no-input")
        st = self.state()
        self.assertEqual(st.stage, "release_gate", out)
        self.assertIn("checkout copy is confusing", st["waiting"]["question"])

    def test_live_failure_offers_rollback_and_clears_the_approval(self):
        self.brownfield()
        self.scenario("pkg_live_url", "pkg_live_soft")
        rc, out = self.ship()
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("verify", "live"))
        rc, out = self.pkg("rollback", "ios")
        self.assertEqual(rc, 1)
        self.assertIn("not deployed", out)
        self.assertEqual(self.state().stage, "verify")
        rc, out = self.pkg("rollback", "web")
        self.assertEqual(rc, 0, out)
        self.assertIn("rolled back web", out)
        self.assertTrue((self.fake_state / "rolledback.txt").exists())
        st = self.state()
        self.assertEqual((st.stage, st["deployed"]), ("plan", {}))
        self.assertNotIn("production_release", st.approvals)

    def test_auto_rollback_needs_confirmed_failure(self):
        self.brownfield()
        self.policy(auto_rollback=True)
        self.scenario("pkg_live_url", "pkg_live_soft")
        self.ship()
        self.assertFalse((self.fake_state / "rolledback.txt").exists(), "rolled back on a tester's word alone")
        self.assertEqual(self.state().stage, "verify")

    def test_auto_rollback_on_a_confirmed_outage(self):
        self.brownfield()
        self.policy(auto_rollback=True)
        self.scenario("pkg_live_url", "pkg_live_fail")
        rc, out = self.ship()
        self.assertTrue((self.fake_state / "rolledback.txt").exists(), out)
        st = self.state()
        self.assertEqual((st.stage, st["deployed"]), ("plan", {}))

    def test_release_approval_is_bound_to_the_commit(self):
        self.brownfield()
        self.pkg("--target", "web", "--no-input", "--yes")
        first = self.state()["candidate_sha"]
        self.approve_release()
        self.commit("late-change.txt")
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual(st.stage, "release_gate")
        self.assertNotEqual(st["candidate_sha"], first)
        self.assertFalse((self.fake_state / "deployed.txt").exists(), "an approval of another commit shipped this one")

    def test_release_flag_ships_an_update_with_a_fresh_budget_and_every_tester(self):
        self.brownfield()
        self.policy(max_rounds=1)
        self.assertEqual(self.ship()[0], 0)
        self.commit("feature.txt")
        rc, out = self.pkg("--release", "--no-input", "--yes")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual(st.stage, "release_gate", out)
        self.assertNotIn("production_release", st.approvals)
        first = st["release_start_round"]
        self.assertGreater(first, 1)
        for lens in ("journeys", "first-use", "ux", "ui", "accessibility"):
            self.assertIn(f"pkg-lens:{first}:{lens}:up", self.calls(), lens)
        self.assertEqual(self.calls().count("pkg-plan:launch"), 1, "an update must not redo the launch plan")
        self.approve_release()
        self.assertEqual(self.pkg("--no-input")[0], 0)
        self.assertEqual((self.fake_state / "deployed.txt").read_text(), "deployed\ndeployed\n")

    def test_merge_none_waits_for_the_human_merge_then_continues(self):
        p = self.brownfield("--merge", "none")
        self.scenario("pkg_defect")
        rc, out = self.pkg("--target", "web", "--no-input", "--yes")
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("build", "merge"), out)
        first, second = sorted(self.items().values(), key=lambda i: i.id)
        git = lambda *a: subprocess.run(["git", *a], cwd=self.app, check=True, capture_output=True)
        git("merge", "-q", "--no-ff", "--no-edit", first["branch"])
        git("merge", "-q", "--squash", second["branch"])
        git("commit", "-qm", "squash the release script")
        rc, out = self.pkg("--no-input")
        self.assertEqual(self.state().stage, "release_gate", out)
        self.assertEqual({i.status for i in self.items().values()}, {"done"})
        self.assertFalse((Path(p.worktree_root) / second.id).exists(), "a merged item's worktree was left behind")

    def test_a_project_without_git_is_tested_in_a_copy(self):
        self.brownfield(git=False)
        (self.app / ".env").write_text("REAL_SECRET=1\n")
        rc, out = self.pkg("--target", "web", "--no-input")
        self.assertIn("pkg-lens:1:journeys:up", self.calls(), out)
        self.assertEqual((self.app / ".env").read_text(), "REAL_SECRET=1\n")
        p = proj.resolve(self.home, str(self.app))
        self.assertEqual(list(Path(p.worktree_root).glob("_package*")), [])

    def test_a_project_without_git_ships_only_what_was_approved(self):
        self.brownfield(git=False)
        self.pkg("--target", "web", "--no-input", "--yes")
        st = self.state()
        self.assertEqual(st.stage, "release_gate")
        self.assertIn("takes the commit", self.approve("--sha", "working-tr"))
        self.approve_release()
        (self.app / "index.html").write_text("<p>changed after approval</p>\n")
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual(st.stage, "release_gate", out)
        self.assertFalse((self.fake_state / "deployed.txt").exists(), "an edit made after approval shipped")
        self.approve_release()
        self.assertEqual(self.pkg("--no-input")[0], 0)

    def test_a_target_change_after_launch_starts_a_fresh_budget(self):
        self.brownfield()
        self.policy(max_rounds=1)
        self.assertEqual(self.ship()[0], 0)
        before = self.state().round
        rc, out = self.pkg("--target", "web,android", "--no-input")
        st = self.state()
        self.assertEqual((st.stage, st["waiting"]["kind"]), ("launch_gate", "gate"), out)
        self.assertEqual(st["release_start_round"], before)
        self.assertNotIn("production_release", st.approvals)
        self.assertEqual(st.targets, ["web", "android"])

    def test_no_campaign_agent_sees_the_humans_credentials(self):
        p = self.brownfield()
        # The gate runs project scripts agents changed; it must not see the token either.
        p.config["commands"] = {"check": CHECK, "canary": 'test -z "$FAKE_LEAK_CANARY_TOKEN"'}
        p.save()
        os.environ["FAKE_LEAK_CANARY_TOKEN"] = "exported-for-the-deploy"
        try:
            self.scenario("pkg_defect")
            rc, out = self.pkg("--target", "web", "--no-input", "--yes")
        finally:
            os.environ.pop("FAKE_LEAK_CANARY_TOKEN", None)
        calls = self.calls()
        self.assertIn("implement:PK-001:build", calls, out)
        self.assertIn("dayo-requirements-reviewer", calls)
        self.assertNotIn("leak", calls)
        self.assertEqual({i.status for i in self.items().values()}, {"done"}, out)

    def test_a_quiet_change_to_the_safety_settings_parks_the_campaign(self):
        self.brownfield()
        self.pkg("--target", "web", "--no-input")
        self.policy(isolate_home=False)
        rc, out = self.pkg("--no-input")
        self.assertEqual(rc, 2, out)
        st = self.state()
        self.assertEqual(st["waiting"]["kind"], "policy")
        self.assertIn("approved", self.approve())
        rc, out = self.pkg("--no-input")
        self.assertNotEqual(self.state()["waiting"]["kind"], "policy", out)

    def test_testers_are_warned_about_remote_endpoints(self):
        self.brownfield()
        (self.app / ".env.example").write_text("API_URL=https://api.example.com\nLOCAL=http://localhost:1/\n")
        subprocess.run(["git", "add", "."], cwd=self.app, check=True)
        subprocess.run(["git", "commit", "-qm", "env template"], cwd=self.app, check=True)
        self.scenario("pkg_env_template")
        self.pkg("--target", "web", "--no-input")
        report = (self.state().dir / "qa" / "round-1" / "report.md").read_text()
        self.assertIn("calls services that are not on this machine", report)
        self.assertIn("api.example.com", report)
        self.assertNotIn("localhost", report.split("not on this machine", 1)[1].split("\n###", 1)[0])

    def test_restart_archives_the_campaign(self):
        p = self.brownfield()
        self.pkg("--target", "web", "--no-input")
        rc, out = self.pkg("--restart", "--target", "web", "--no-input")
        st = self.state()
        self.assertEqual(st["campaign"], 2, out)
        self.assertEqual(len(list(p.path("package-archive").iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
