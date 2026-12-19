"""Git operations the orchestrator performs on behalf of the loop.

Agents never switch branches, merge, or push (those commands are denied to them).
The orchestrator owns branch state: it cuts each item's branch in an isolated
worktree, commits the agents' changes, and merges only after the gates pass.
Nothing here touches a checkout that has uncommitted work.
"""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

# Serializes operations that mutate shared repository metadata (worktree add or
# remove, merges into the base branch) when items build in parallel.
REPO_LOCK = threading.RLock()


class GitError(RuntimeError):
    pass


def git(args: list[str], cwd: Path, check: bool = True, env: dict | None = None) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}:\n{proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def _ok(args: list[str], cwd: Path) -> bool:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True).returncode == 0


def is_repo(path: Path) -> bool:
    return path.is_dir() and _ok(["rev-parse", "--is-inside-work-tree"], path)


def toplevel(path: Path) -> Path | None:
    if not path.is_dir():
        return None
    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(path), capture_output=True, text=True)
    return Path(proc.stdout.strip()) if proc.returncode == 0 else None


def has_commits(path: Path) -> bool:
    return _ok(["rev-parse", "--verify", "HEAD"], path)


def current_branch(path: Path) -> str:
    return git(["rev-parse", "--abbrev-ref", "HEAD"], path, check=False)


def head_sha(path: Path) -> str:
    return git(["rev-parse", "HEAD"], path)


def branch_exists(root: Path, name: str) -> bool:
    return _ok(["show-ref", "--verify", "--quiet", f"refs/heads/{name}"], root)


def ref_exists(root: Path, ref: str) -> bool:
    return _ok(["rev-parse", "--verify", "--quiet", ref], root)


def remote_url(root: Path, remote: str) -> str:
    return git(["remote", "get-url", remote], root, check=False) if is_repo(root) else ""


def first_remote(root: Path) -> str:
    out = git(["remote"], root, check=False)
    return out.splitlines()[0] if out else ""


def default_branch(root: Path, remote: str) -> str:
    ref = git(["symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD"], root, check=False)
    return ref.split("/", 1)[1] if "/" in ref else ""


def is_clean(path: Path, include_untracked: bool = False) -> bool:
    args = ["status", "--porcelain"] + ([] if include_untracked else ["--untracked-files=no"])
    return git(args, path) == ""


def status_porcelain(path: Path) -> str:
    return git(["status", "--porcelain"], path)


def fetch(root: Path, remote: str, branch: str) -> bool:
    return _ok(["fetch", "--quiet", remote, branch], root)


def worktrees(root: Path) -> dict[str, Path]:
    """Map branch name -> worktree path for every checked-out branch."""
    out: dict[str, Path] = {}
    path: Path | None = None
    for line in git(["worktree", "list", "--porcelain"], root).splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line.startswith("branch ") and path is not None:
            out[line[len("branch refs/heads/"):]] = path
    return out


def worktree_add(root: Path, path: Path, branch: str, start: str) -> Path:
    """Check `branch` out at `path`, creating the branch from `start` if needed."""
    with REPO_LOCK:
        git(["worktree", "prune"], root, check=False)
        held = worktrees(root).get(branch)
        if held is not None:
            if held.resolve() == path.resolve():
                return held
            raise GitError(f"branch '{branch}' is already checked out at {held}; "
                           "the loop will not work inside someone else's checkout")
        path.parent.mkdir(parents=True, exist_ok=True)
        if branch_exists(root, branch):
            git(["worktree", "add", "--quiet", str(path), branch], root)
        else:
            git(["worktree", "add", "--quiet", "-b", branch, str(path), start], root)
        return path


def worktree_remove(root: Path, path: Path) -> None:
    with REPO_LOCK:
        if path.exists():
            git(["worktree", "remove", "--force", str(path)], root, check=False)
        git(["worktree", "prune"], root, check=False)


def delete_branch(root: Path, branch: str) -> None:
    with REPO_LOCK:
        git(["branch", "-D", branch], root, check=False)


def commit_all(path: Path, message: str, exclude: list[str] | None = None) -> str | None:
    """Stage everything in the worktree and commit. Returns the sha, or None if clean."""
    git(["add", "-A"], path)
    for pat in exclude or []:
        git(["reset", "-q", "--", pat], path, check=False)
    if _ok(["diff", "--cached", "--quiet"], path):
        return None
    proc = subprocess.run(["git", "commit", "-q", "-F", "-"], cwd=str(path), input=message,
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise GitError(f"commit failed in {path}:\n{proc.stderr.strip() or proc.stdout.strip()}")
    return head_sha(path)


def restore_clean(path: Path) -> list[str]:
    """Discard uncommitted changes in a worktree. Returns what was discarded."""
    dirty = [ln for ln in status_porcelain(path).splitlines() if ln.strip()]
    if dirty:
        git(["reset", "-q", "--hard"], path, check=False)
        git(["clean", "-q", "-fd"], path, check=False)
    return dirty


def commits_since(path: Path, base: str) -> list[str]:
    out = git(["log", "--format=%h %s", f"{base}..HEAD"], path, check=False)
    return [ln for ln in out.splitlines() if ln.strip()]


def changed_files(path: Path, base: str) -> list[str]:
    out = git(["diff", "--name-only", f"{base}...HEAD"], path, check=False)
    return [ln for ln in out.splitlines() if ln.strip()]


def diff(path: Path, base: str) -> str:
    return git(["diff", "--stat", "--patch", f"{base}...HEAD"], path, check=False)


def added_lines(path: Path, base: str) -> str:
    out = git(["diff", "-U0", f"{base}...HEAD"], path, check=False)
    return "\n".join(ln[1:] for ln in out.splitlines() if ln.startswith("+") and not ln.startswith("+++"))


def merge_in(path: Path, ref: str, message: str) -> tuple[bool, list[str]]:
    """Merge `ref` into the branch checked out at `path`. Returns (ok, conflicted files)."""
    proc = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "-m", message, ref], cwd=str(path),
                          capture_output=True, text=True)
    if proc.returncode == 0:
        return True, []
    conflicted = git(["diff", "--name-only", "--diff-filter=U"], path, check=False).splitlines()
    return False, [c for c in conflicted if c.strip()]


def abort_merge(path: Path) -> None:
    git(["merge", "--abort"], path, check=False)


def in_merge(path: Path) -> bool:
    return _ok(["rev-parse", "--verify", "--quiet", "MERGE_HEAD"], path)


def is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return _ok(["merge-base", "--is-ancestor", ancestor, descendant], root)


def merge_into_base(root: Path, base: str, branch: str, message: str, integration: Path) -> tuple[bool, str]:
    """Merge `branch` into `base` locally without disturbing anyone's work.

    If `base` is checked out somewhere (usually the main checkout), the merge
    happens there only when that checkout has no uncommitted tracked changes. If
    it is not checked out, an orchestrator-owned integration worktree is used.
    """
    with REPO_LOCK:
        holder = worktrees(root).get(base)
        if holder is None:
            if integration.exists() and current_branch(integration) != base:
                worktree_remove(root, integration)
            if not integration.exists():
                integration.parent.mkdir(parents=True, exist_ok=True)
                git(["worktree", "add", "--quiet", str(integration), base], root)
            holder = integration
        if not is_clean(holder):
            return False, (f"the checkout holding '{base}' at {holder} has uncommitted changes; "
                           "commit or stash them, then run `sdlc merge` for this item")
        proc = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "-m", message, branch],
                              cwd=str(holder), capture_output=True, text=True)
        if proc.returncode != 0:
            git(["merge", "--abort"], holder, check=False)
            return False, (proc.stderr.strip() or proc.stdout.strip() or "merge failed")
        return True, head_sha(holder)


def push(path: Path, remote: str, branch: str) -> tuple[bool, str]:
    proc = subprocess.run(["git", "push", "-u", remote, f"HEAD:refs/heads/{branch}"], cwd=str(path),
                          capture_output=True, text=True)
    return proc.returncode == 0, (proc.stderr.strip() or proc.stdout.strip())
