"""Merge requests on the project's forge: GitLab through `glab`, GitHub through `gh`.

Used only when a project sets `git.merge: mr`. The CLIs run as the developer, with
the developer's existing credentials; no token is read or printed here.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


def detect(url: str) -> str | None:
    u = url.lower()
    if "github" in u:
        return "github"
    if "gitlab" in u:
        return "gitlab"
    return None


def cli_available(kind: str) -> bool:
    return shutil.which({"gitlab": "glab", "github": "gh"}.get(kind, "")) is not None


@dataclass
class MR:
    id: str
    url: str


def _run(cmd: list[str], cwd: Path, stdin: str | None = None) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=str(cwd), input=stdin, capture_output=True, text=True)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


class Forge:
    def __init__(self, kind: str, cwd: Path):
        self.kind = kind
        self.cwd = cwd

    @classmethod
    def for_remote(cls, url: str, cwd: Path) -> "Forge | None":
        kind = detect(url)
        if kind and cli_available(kind):
            return cls(kind, cwd)
        return None

    def create(self, branch: str, base: str, title: str, body: str, remove_source: bool) -> tuple[MR | None, str]:
        if self.kind == "gitlab":
            cmd = ["glab", "mr", "create", "--source-branch", branch, "--target-branch", base,
                   "--title", title, "--description-file", "-", "--yes"]
            if remove_source:
                cmd.append("--remove-source-branch")
            rc, out = _run(cmd, self.cwd, stdin=body)
            m = re.search(r"https?://\S+/-/merge_requests/(\d+)", out)
        else:
            rc, out = _run(["gh", "pr", "create", "--head", branch, "--base", base, "--title", title,
                            "--body-file", "-"], self.cwd, stdin=body)
            m = re.search(r"https?://\S+/pull/(\d+)", out)
        if rc != 0 or not m:
            existing = self.find(branch)
            return (existing, out) if existing else (None, out)
        return MR(m.group(1), m.group(0)), out

    def find(self, branch: str) -> MR | None:
        if self.kind == "gitlab":
            rc, out = _run(["glab", "mr", "view", branch, "-F", "json"], self.cwd)
            if rc == 0:
                try:
                    d = json.loads(out)
                    return MR(str(d.get("iid")), d.get("web_url", ""))
                except ValueError:
                    return None
        else:
            rc, out = _run(["gh", "pr", "view", branch, "--json", "number,url"], self.cwd)
            if rc == 0:
                try:
                    d = json.loads(out)
                    return MR(str(d.get("number")), d.get("url", ""))
                except ValueError:
                    return None
        return None

    def comment(self, mr: MR, body: str) -> bool:
        if self.kind == "gitlab":
            rc, _ = _run(["glab", "mr", "note", "create", mr.id, "-m", body, "--resolvable=false"], self.cwd)
        else:
            rc, _ = _run(["gh", "pr", "comment", mr.id, "--body-file", "-"], self.cwd, stdin=body)
        return rc == 0

    def merge(self, mr: MR, sha: str, remove_source: bool) -> tuple[bool, str]:
        """Merge through the MR, pinned to the reviewed commit. Waits for CI where the
        forge supports auto-merge, so a pending pipeline leaves the MR queued."""
        if self.kind == "gitlab":
            cmd = ["glab", "mr", "merge", mr.id, "--yes", "--sha", sha, "--auto-merge"]
            if remove_source:
                cmd.append("--remove-source-branch")
        else:
            cmd = ["gh", "pr", "merge", mr.id, "--merge", "--auto", "--match-head-commit", sha]
            if remove_source:
                cmd.append("--delete-branch")
        rc, out = _run(cmd, self.cwd)
        return rc == 0, out

    def state(self, mr: MR) -> str:
        """Return merged | opened | closed | unknown."""
        if self.kind == "gitlab":
            rc, out = _run(["glab", "mr", "view", mr.id, "-F", "json"], self.cwd)
            key = "state"
        else:
            rc, out = _run(["gh", "pr", "view", mr.id, "--json", "state"], self.cwd)
            key = "state"
        if rc != 0:
            return "unknown"
        try:
            s = str(json.loads(out).get(key, "")).lower()
        except ValueError:
            return "unknown"
        return {"open": "opened", "opened": "opened", "merged": "merged", "closed": "closed"}.get(s, "unknown")
