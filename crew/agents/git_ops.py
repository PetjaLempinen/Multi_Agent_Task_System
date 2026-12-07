"""Git plumbing: one worktree + branch per task, merged into a per-job integration branch.

Layout:
    <workspace>                         your project (base branch, e.g. main) - never edited
    ~/.crew/worktrees/<job>/_integration  branch crew/<job>   (approved tasks merge here)
    ~/.crew/worktrees/<job>/<task>        branch crew/<task>  (one per task attempt)

The integration branch is merged into the base branch only after the user approves.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class GitError(RuntimeError):
    pass


class MergeConflict(GitError):
    def __init__(self, files: list[str]) -> None:
        super().__init__(f"merge conflict in: {', '.join(files) or 'unknown files'}")
        self.files = files


@dataclass(frozen=True)
class GitResult:
    code: int
    out: str
    err: str


async def git(cwd: Path, *args: str, check: bool = True, timeout: float = 120) -> GitResult:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise GitError(f"git {' '.join(args)} timed out") from None
    res = GitResult(
        proc.returncode or 0,
        out_b.decode("utf-8", "replace").strip(),
        err_b.decode("utf-8", "replace").strip(),
    )
    if check and res.code != 0:
        raise GitError(f"git {' '.join(args)} failed ({res.code}): {res.err or res.out}")
    return res


_IDENTITY = ("-c", "user.name=crew", "-c", "user.email=crew@localhost")


async def _has_identity(cwd: Path) -> bool:
    name = await git(cwd, "config", "user.name", check=False)
    email = await git(cwd, "config", "user.email", check=False)
    return bool(name.out and email.out)


async def commit_all(cwd: Path, message: str) -> str | None:
    """Stage and commit everything. Returns the new hash, or None if nothing changed."""
    await git(cwd, "add", "-A")
    status = await git(cwd, "status", "--porcelain")
    if not status.out:
        return None
    ident: tuple[str, ...] = () if await _has_identity(cwd) else _IDENTITY
    await git(cwd, *ident, "commit", "-m", message)
    return (await git(cwd, "rev-parse", "HEAD")).out


async def ensure_repo(path: Path) -> str:
    """Make `path` a git repo with at least one commit. Returns the current branch name."""
    path.mkdir(parents=True, exist_ok=True)
    inside = await git(path, "rev-parse", "--is-inside-work-tree", check=False)
    if inside.code != 0 or inside.out != "true":
        await git(path, "init", "-b", "main")
    head = await git(path, "rev-parse", "--verify", "HEAD", check=False)
    if head.code != 0:
        gi = path / ".gitignore"
        if not gi.exists():
            gi.write_text(".venv/\n__pycache__/\n.env\n", encoding="utf-8")
        ident: tuple[str, ...] = () if await _has_identity(path) else _IDENTITY
        await git(path, "add", "-A")
        await git(path, *ident, "commit", "--allow-empty", "-m", "Initial commit (crew)")
    await _exclude_scratch(path)
    branch = await git(path, "rev-parse", "--abbrev-ref", "HEAD")
    return branch.out


SCRATCH_DIR = ".crew-tmp/"


def remove_tree(path: Path) -> None:
    """Delete a folder even when git made files in it read-only (Windows)."""

    def _retry(func: Any, p: str, _exc: BaseException) -> None:
        with contextlib.suppress(OSError):
            os.chmod(p, stat.S_IWRITE)
            func(p)

    if path.exists():
        shutil.rmtree(path, onexc=_retry)


async def _exclude_scratch(path: Path) -> None:
    """Keep agents' scratch folder out of every commit, in all worktrees, without touching
    the user's .gitignore (uses the repo-local .git/info/exclude)."""
    common = (await git(path, "rev-parse", "--git-common-dir")).out
    exclude = (path / common).resolve() / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if SCRATCH_DIR not in text.splitlines():
        sep = "" if not text or text.endswith("\n") else "\n"
        exclude.write_text(f"{text}{sep}{SCRATCH_DIR}\n", encoding="utf-8")


def job_branch(job_id: str) -> str:
    return f"crew/{job_id}"


def task_branch(task_id: str) -> str:
    return f"crew/{task_id}"


async def _branch_exists(repo: Path, branch: str) -> bool:
    res = await git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    return res.code == 0


async def _add_worktree(repo: Path, wt: Path, branch: str, start: str) -> Path:
    if wt.exists() and (wt / ".git").exists():
        return wt
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    await git(repo, "worktree", "prune")
    wt.parent.mkdir(parents=True, exist_ok=True)
    if await _branch_exists(repo, branch):
        await git(repo, "worktree", "add", str(wt), branch)
    else:
        await git(repo, "worktree", "add", "-b", branch, str(wt), start)
    return wt


async def ensure_integration(repo: Path, worktrees: Path, job_id: str, base: str) -> Path:
    return await _add_worktree(repo, worktrees / job_id / "_integration", job_branch(job_id), base)


async def ensure_task_worktree(repo: Path, worktrees: Path, job_id: str, task_id: str) -> Path:
    return await _add_worktree(
        repo, worktrees / job_id / task_id, task_branch(task_id), job_branch(job_id)
    )


async def sync_task_with_integration(task_wt: Path, job_id: str) -> None:
    """Bring a retried task's branch up to date with work merged since it was created."""
    res = await git(task_wt, "merge", "--no-edit", job_branch(job_id), check=False)
    if res.code != 0:
        await git(task_wt, "merge", "--abort", check=False)


async def diff_vs_integration(repo: Path, job_id: str, task_id: str, stat: bool = False) -> str:
    args = ["diff", "--stat"] if stat else ["diff"]
    res = await git(repo, *args, f"{job_branch(job_id)}...{task_branch(task_id)}", check=False)
    return res.out


async def commits_ahead(repo: Path, job_id: str, task_id: str) -> int:
    res = await git(
        repo, "rev-list", "--count", f"{job_branch(job_id)}..{task_branch(task_id)}", check=False
    )
    return int(res.out or 0) if res.code == 0 else 0


async def merge_task(integration_wt: Path, task_id: str, title: str) -> str:
    """Merge a task branch into the integration branch. Raises MergeConflict."""
    ident: tuple[str, ...] = () if await _has_identity(integration_wt) else _IDENTITY
    res = await git(
        integration_wt,
        *ident,
        "merge",
        "--no-ff",
        "-m",
        f"crew: {title} ({task_id})",
        task_branch(task_id),
        check=False,
    )
    if res.code != 0:
        conflicts = await git(integration_wt, "diff", "--name-only", "--diff-filter=U", check=False)
        await git(integration_wt, "merge", "--abort", check=False)
        raise MergeConflict([f for f in conflicts.out.splitlines() if f])
    return (await git(integration_wt, "rev-parse", "HEAD")).out


async def remove_worktree(repo: Path, wt: Path) -> None:
    await git(repo, "worktree", "remove", "--force", str(wt), check=False)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    await git(repo, "worktree", "prune", check=False)


async def merge_job_into_base(repo: Path, job_id: str, base: str, summary: str) -> str:
    """Merge the integration branch into the user's base branch (after approval)."""
    current = (await git(repo, "rev-parse", "--abbrev-ref", "HEAD")).out
    if current != base:
        raise GitError(f"workspace is on branch {current!r}, expected {base!r}; switch first")
    dirty = await git(repo, "status", "--porcelain", "--untracked-files=no")
    if dirty.out:
        raise GitError("workspace has uncommitted changes; commit or stash them first")
    ident: tuple[str, ...] = () if await _has_identity(repo) else _IDENTITY
    res = await git(
        repo,
        *ident,
        "merge",
        "--no-ff",
        "-m",
        f"crew: {summary} ({job_id})",
        job_branch(job_id),
        check=False,
    )
    if res.code != 0:
        await git(repo, "merge", "--abort", check=False)
        raise GitError(f"merge into {base} failed: {res.err or res.out}")
    return (await git(repo, "rev-parse", "HEAD")).out
