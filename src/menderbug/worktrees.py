"""Git bare-cache synchronization and isolated per-agent local workspaces."""

from __future__ import annotations

from pathlib import Path
import os
import re
import shutil
import subprocess
import threading
import uuid

from menderbug.config import RuntimePaths

_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_FORBIDDEN_BASENAMES = frozenset({".env", "auth.json", "credentials.json", "id_rsa", "id_ed25519"})
_FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".token")
_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.Lock] = {}


def _repo_lock(bare_dir: Path) -> threading.Lock:
    key = str(bare_dir.resolve())
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[key] = lock
        return lock


class GitWorkspaceError(RuntimeError):
    """Raised when git fetch, workspace checkout, or branch push fails."""


def _validate_branch(branch: str) -> None:
    if (
        not branch
        or not _SAFE_BRANCH_RE.fullmatch(branch)
        or branch.startswith(("-", "/"))
        or branch.endswith(("/", ".lock"))
        or ".." in branch
        or "//" in branch
    ):
        raise GitWorkspaceError(f"Unsafe git branch name: {branch!r}")


def _git_env() -> dict[str, str]:
    import os

    env = {
        "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    auth_header: str = "",
    remote_url: str = "",
    timeout: float = 120.0,
) -> str:
    env = _git_env()
    config_pairs = [("core.hooksPath", "/dev/null")]
    if auth_header and remote_url.startswith(("http://", "https://")):
        config_pairs.append(("http.extraHeader", auth_header))
    env["GIT_CONFIG_COUNT"] = str(len(config_pairs))
    for idx, (cfg_key, cfg_val) in enumerate(config_pairs):
        env[f"GIT_CONFIG_KEY_{idx}"] = cfg_key
        env[f"GIT_CONFIG_VALUE_{idx}"] = cfg_val

    cmd = ["git", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitWorkspaceError(f"git {args[0]} failed: {type(exc).__name__}") from None
    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        # Never include auth headers in error output.
        if auth_header:
            stderr = stderr.replace(auth_header, "[REDACTED]")
        raise GitWorkspaceError(f"git {' '.join(args[:3])} exited {proc.returncode}: {stderr[:300]}")
    return proc.stdout


def ensure_mailbox_dirs(paths: RuntimePaths, workspace: Path) -> Path:
    """Create an external mailbox directory writable inside Codex workspace-write sandbox.

    Codex marks `<workspace>/.git` read-only inside the sandbox, so we store a read-only
    pointer file `<workspace>/.git/menderbug-mailbox` pointing to `paths.mailboxes_dir/<name>`
    and grant `writableRoots=[str(mailbox)]` during `turn/start`.
    """
    mailbox = (paths.mailboxes_dir / workspace.name).resolve()
    (mailbox / "requests").mkdir(mode=0o700, parents=True, exist_ok=True)
    (mailbox / "responses").mkdir(mode=0o700, parents=True, exist_ok=True)
    pointer = workspace / ".git" / "menderbug-mailbox"
    pointer.write_text(str(mailbox) + "\n", encoding="utf-8")
    return mailbox


def _ensure_bare_origin_locked(bare_dir: Path, remote_url: str) -> None:
    if not (bare_dir / "HEAD").is_file():
        bare_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_git(["init", "--bare", str(bare_dir)])
    remotes = run_git(["remote"], cwd=bare_dir).splitlines()
    if "origin" in remotes:
        run_git(["remote", "set-url", "origin", remote_url], cwd=bare_dir)
    else:
        run_git(["remote", "add", "origin", remote_url], cwd=bare_dir)


def _sync_bare_repo_locked(
    bare_dir: Path,
    remote_url: str,
    auth_header: str = "",
    *,
    extra_ref: str = "",
) -> Path:
    _ensure_bare_origin_locked(bare_dir, remote_url)
    refspecs = ["+refs/heads/*:refs/heads/*"]
    if extra_ref:
        refspecs.append(extra_ref)
    run_git(
        ["fetch", "--prune", "origin", *refspecs],
        cwd=bare_dir,
        auth_header=auth_header,
        remote_url=remote_url,
    )
    return bare_dir


def sync_bare_repo(
    paths: RuntimePaths,
    project_key: str,
    remote_url: str,
    auth_header: str = "",
    *,
    extra_ref: str = "",
) -> Path:
    """Ensure local bare cache exists and fetch latest branch heads without storing tokens on disk."""
    bare_dir = paths.repos_dir / f"{project_key}.git"
    with _repo_lock(bare_dir):
        return _sync_bare_repo_locked(bare_dir, remote_url, auth_header, extra_ref=extra_ref)


def _configure_clone_identity(workspace: Path, bot_login: str) -> None:
    name = bot_login or "menderbug"
    run_git(["config", "core.hooksPath", "/dev/null"], cwd=workspace)
    run_git(["config", "user.name", name], cwd=workspace)
    run_git(["config", "user.email", f"{name}@users.noreply.local"], cwd=workspace)


def _branch_exists_on_origin(workspace: Path, branch: str) -> bool:
    try:
        run_git(["rev-parse", "--verify", f"refs/remotes/origin/{branch}"], cwd=workspace)
        return True
    except GitWorkspaceError:
        return False


def prepare_dev_workspace(
    paths: RuntimePaths,
    project_key: str,
    remote_url: str,
    auth_header: str,
    *,
    issue_iid: int,
    base_branch: str,
    feature_branch: str,
    bot_login: str,
) -> Path:
    """Create or refresh the isolated developer workspace for an Issue."""
    _validate_branch(base_branch)
    _validate_branch(feature_branch)
    bare_dir = paths.repos_dir / f"{project_key}.git"
    workspace = paths.worktrees_dir / f"{project_key}-issue-{issue_iid}-dev"

    with _repo_lock(bare_dir):
        _sync_bare_repo_locked(bare_dir, remote_url, auth_header)
        if not (workspace / ".git").exists():
            if workspace.exists():
                shutil.rmtree(workspace)
            run_git(["clone", "--local", str(bare_dir), str(workspace)])
            _configure_clone_identity(workspace, bot_login)
            if _branch_exists_on_origin(workspace, feature_branch):
                run_git(["checkout", "-B", feature_branch, f"refs/remotes/origin/{feature_branch}"], cwd=workspace)
            else:
                run_git(["checkout", "-B", feature_branch, f"refs/remotes/origin/{base_branch}"], cwd=workspace)
        else:
            _configure_clone_identity(workspace, bot_login)
            run_git(["remote", "set-url", "origin", str(bare_dir)], cwd=workspace)
            run_git(["fetch", "--prune", "origin"], cwd=workspace)
            try:
                current_branch = run_git(["symbolic-ref", "--short", "HEAD"], cwd=workspace).strip()
            except GitWorkspaceError:
                current_branch = ""
            dirty = bool(run_git(["status", "--porcelain"], cwd=workspace).strip())
            if current_branch != feature_branch and not dirty:
                target = (
                    f"refs/remotes/origin/{feature_branch}"
                    if _branch_exists_on_origin(workspace, feature_branch)
                    else f"refs/remotes/origin/{base_branch}"
                )
                run_git(["checkout", "-B", feature_branch, target], cwd=workspace)
            elif not dirty and _branch_exists_on_origin(workspace, feature_branch):
                # If a human pushed a commit onto the PR branch, fast-forward cleanly.
                try:
                    run_git(["merge", "--ff-only", f"refs/remotes/origin/{feature_branch}"], cwd=workspace)
                except GitWorkspaceError:
                    pass

    ensure_mailbox_dirs(paths, workspace)
    return workspace


def prepare_review_workspace(
    paths: RuntimePaths,
    project_key: str,
    remote_url: str,
    auth_header: str,
    *,
    provider_name: str,
    pr_number: int,
    head_sha: str,
    base_branch: str,
    bot_login: str,
) -> Path:
    """Create or refresh the isolated detached-HEAD review workspace for a PR/MR."""
    if not _SHA_RE.fullmatch(head_sha):
        raise GitWorkspaceError(f"Invalid commit SHA for review: {head_sha!r}")
    _validate_branch(base_branch)
    extra_ref = (
        f"+refs/pull/{pr_number}/head:refs/remotes/pr/{pr_number}"
        if provider_name == "github"
        else f"+refs/merge-requests/{pr_number}/head:refs/remotes/pr/{pr_number}"
    )
    bare_dir = paths.repos_dir / f"{project_key}.git"
    workspace = paths.worktrees_dir / f"{project_key}-pr-{pr_number}-review"

    with _repo_lock(bare_dir):
        try:
            _sync_bare_repo_locked(bare_dir, remote_url, auth_header, extra_ref=extra_ref)
        except GitWorkspaceError:
            _sync_bare_repo_locked(bare_dir, remote_url, auth_header)

        if not (workspace / ".git").exists():
            if workspace.exists():
                shutil.rmtree(workspace)
            run_git(["clone", "--local", str(bare_dir), str(workspace)])
            _configure_clone_identity(workspace, bot_login)
        else:
            _configure_clone_identity(workspace, bot_login)
            run_git(["remote", "set-url", "origin", str(bare_dir)], cwd=workspace)

        run_git(["fetch", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*"], cwd=workspace)
        try:
            run_git(["cat-file", "-e", f"{head_sha}^{{commit}}"], cwd=workspace)
        except GitWorkspaceError:
            run_git(["fetch", "origin", head_sha], cwd=workspace)

    run_git(["checkout", "--force", "--detach", head_sha], cwd=workspace)
    run_git(["clean", "-fd"], cwd=workspace)
    ensure_mailbox_dirs(paths, workspace)
    return workspace


def workspace_head_sha(workspace: Path) -> str:
    return run_git(["rev-parse", "HEAD"], cwd=workspace).strip()


def _validate_worktree_files_for_autocommit(workspace: Path) -> None:
    root = workspace.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for entry_name in (*dirnames, *filenames):
            full = Path(dirpath) / entry_name
            low = entry_name.lower()
            if low in _FORBIDDEN_BASENAMES or low.endswith(_FORBIDDEN_SUFFIXES):
                raise GitWorkspaceError(f"Refusing to commit sensitive file: {full.relative_to(root)}")
            if full.is_symlink():
                target = os.readlink(full)
                if os.path.isabs(target) or not (full.parent / target).resolve().is_relative_to(root):
                    raise GitWorkspaceError(f"Refusing unsafe symlink outside workspace: {full.relative_to(root)}")


def push_dev_commit(
    paths: RuntimePaths,
    project_key: str,
    workspace: Path,
    remote_url: str,
    auth_header: str,
    *,
    feature_branch: str,
    default_branch: str,
    commit_message: str = "",
) -> str:
    """Commit working-tree edits on host if needed (since sandbox keeps .git read-only) and push via bare cache."""
    _validate_branch(feature_branch)
    _validate_branch(default_branch)
    if feature_branch == default_branch:
        raise GitWorkspaceError(f"Refusing to push directly to default branch {default_branch!r}")

    status = run_git(["status", "--porcelain"], cwd=workspace).strip()
    if status:
        msg = " ".join((commit_message or "").splitlines()).strip()
        if not msg:
            raise GitWorkspaceError(
                "Working tree has uncommitted changes; pass --commit-message '...' (or commit first) when calling deliver."
            )
        _validate_worktree_files_for_autocommit(workspace)
        run_git(["add", "-A"], cwd=workspace)
        run_git(["commit", "-m", msg[:200]], cwd=workspace)

    head_sha = workspace_head_sha(workspace)
    try:
        base_sha = run_git(["rev-parse", f"refs/remotes/origin/{default_branch}"], cwd=workspace).strip()
    except GitWorkspaceError:
        base_sha = ""
    if head_sha == base_sha:
        raise GitWorkspaceError(
            f"HEAD ({head_sha[:8]}) has no changes ahead of {default_branch}. Edit files before calling deliver."
        )

    bare_dir = paths.repos_dir / f"{project_key}.git"
    push_ref = f"refs/menderbug/push/{uuid.uuid4().hex}"
    with _repo_lock(bare_dir):
        _ensure_bare_origin_locked(bare_dir, remote_url)
        try:
            run_git(["fetch", str(workspace), f"HEAD:{push_ref}"], cwd=bare_dir)
            fetched_sha = run_git(["rev-parse", push_ref], cwd=bare_dir).strip()
            if fetched_sha != head_sha:
                raise GitWorkspaceError(
                    f"Workspace HEAD changed during push ({fetched_sha[:12]} != {head_sha[:12]})"
                )
            run_git(
                ["push", "origin", f"{head_sha}:refs/heads/{feature_branch}"],
                cwd=bare_dir,
                auth_header=auth_header,
                remote_url=remote_url,
            )
            run_git(["update-ref", f"refs/heads/{feature_branch}", head_sha], cwd=bare_dir)
        finally:
            try:
                run_git(["update-ref", "-d", push_ref], cwd=bare_dir)
            except GitWorkspaceError:
                pass
    run_git(["update-ref", f"refs/remotes/origin/{feature_branch}", head_sha], cwd=workspace)
    return head_sha


def remove_workspace(workspace: Path | None, paths: RuntimePaths | None = None) -> None:
    if workspace is not None:
        if paths is not None:
            shutil.rmtree(paths.mailboxes_dir / workspace.name, ignore_errors=True)
        if workspace.exists():
            shutil.rmtree(workspace, ignore_errors=True)
