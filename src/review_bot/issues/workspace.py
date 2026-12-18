"""Trusted Git workspace operations: pack base commit, apply verified patch, and push."""

import base64
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from review_bot.issues.agent import SENSITIVE_PATTERNS, validate_changed_paths
from review_bot.projects import Failure, bot_token
from review_bot.review.context import Snapshot


def auth_env(project):
    host = project.policy.host
    if project.policy.provider == "github":
        username, token = "x-access-token", project.token
    else:
        username, token = "oauth2", bot_token(project.id)
    extra = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.followRedirects",
        "GIT_CONFIG_VALUE_0": "false",
    }
    if token:
        auth = base64.b64encode(f"{username}:{token}".encode()).decode()
        extra.update(
            GIT_CONFIG_COUNT="2",
            GIT_CONFIG_KEY_1=f"http.https://{host}/.extraHeader",
            GIT_CONFIG_VALUE_1="Authorization: Basic " + auth,
        )
    return extra


def remote_url(project):
    return f"https://{project.policy.host}/{project.policy.path}.git"


def pack_commit(repo_wrapper, sha, out_file):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Failure("invalid_commit_sha")
    # Exclude mode 160000 submodule gitlinks whose objects do not live in the superproject.
    tree_entries = repo_wrapper.git(
        "ls-tree", "-r", "-t", "--format=%(objectmode) %(objectname)", sha
    )
    objects = "".join(
        line.split(" ", 1)[1] + "\n"
        for line in tree_entries.splitlines()
        if " " in line and not line.startswith("160000 ")
    )
    root = repo_wrapper.git("rev-parse", sha + "^{tree}")
    out_file.seek(0)
    out_file.truncate(0)
    subprocess.run(
        ["/usr/bin/git", "pack-objects", "--stdout", "--quiet"],
        input=(sha + "\n" + root + objects).encode("utf-8"),
        cwd=repo_wrapper.repo,
        stdout=out_file,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=90,
    )
    out_file.flush()
    out_file.seek(0)


def _resolve_within_root(root, rel_parts, max_hops=40):
    """Resolve a path inside root step-by-step, rejecting escapes, absolute targets, and cycles."""
    hops = 0
    stack = list(reversed(rel_parts))
    cur = root
    while stack:
        part = stack.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if cur == root:
                raise Failure("unsafe_symlink_in_workspace")
            cur = cur.parent
            continue
        nxt = cur / part
        if nxt.is_symlink():
            hops += 1
            if hops > max_hops:
                raise Failure("unsafe_symlink_in_workspace")
            target = os.readlink(nxt)
            if os.path.isabs(target) or "\\" in target:
                raise Failure("unsafe_symlink_in_workspace")
            for seg in reversed(target.split("/")):
                stack.append(seg)
        else:
            cur = nxt
    try:
        resolved = cur.resolve(strict=False)
    except OSError as exc:
        raise Failure("unsafe_symlink_in_workspace") from exc
    if not resolved.is_relative_to(root):
        raise Failure("unsafe_symlink_in_workspace")
    return resolved


def validate_workspace_symlinks(repo):
    root = Path(repo).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in (*dirnames, *filenames):
            entry = Path(dirpath) / name
            if entry.is_symlink():
                _resolve_within_root(root, list(entry.relative_to(root).parts))


def _collect_live_secrets():
    """Collect known local secret strings (>= 16 chars) so they can never be committed."""
    secrets = set()

    def _walk(obj):
        if isinstance(obj, str):
            val = obj.strip()
            if len(val) >= 16:
                secrets.add(val)
        elif isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk(v)

    auth_path = Path.home() / ".codex" / "auth.json"
    if auth_path.is_file():
        try:
            _walk(json.loads(auth_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    for key, val in os.environ.items():
        if any(
            word in key.upper()
            for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "AUTH")
        ):
            val = val.strip()
            if len(val) >= 16:
                secrets.add(val)
    return secrets


def validate_patch_and_files_safe(repo_root, patch_text, changed_names):
    """Reject known credential patterns or live local secrets in added lines or changed files."""
    live_secrets = _collect_live_secrets()
    added_lines = [
        line[1:]
        for line in patch_text.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    samples = ["\n".join(added_lines)]
    root = Path(repo_root).resolve()
    for rel in changed_names:
        target = root / rel
        if target.is_file() and not target.is_symlink():
            try:
                raw = target.read_bytes()
            except OSError:
                continue
            if b"\x00" not in raw[:4096]:
                samples.append(raw.decode("utf-8", "replace"))
    for text in samples:
        if not text:
            continue
        for pat in SENSITIVE_PATTERNS:
            if pat.search(text):
                raise Failure("sensitive_content_in_patch")
        for secret in live_secrets:
            if secret in text:
                raise Failure("sensitive_content_in_patch")


class CandidateRepo:
    """Minimal Git wrapper compatible with checks.verify() and trusted push."""

    def __init__(self, repo_path):
        self.repo = Path(repo_path)

    def git(self, *args, extra=None, stdin=subprocess.DEVNULL, input_bytes=None):
        env = {
            **os.environ,
            **(extra or {}),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "https",
        }
        return subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.quotePath=false",
                *args,
            ],
            cwd=self.repo,
            env=env,
            stdin=stdin if input_bytes is None else None,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=True,
        ).stdout.decode("utf-8", "replace")


@contextmanager
def candidate_commit(snapshot, base_sha, patch_text, commit_message, bot):
    """Apply a unified diff from the disposable agent container and create a verified commit."""
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise Failure("empty_implementation")
    author_name = (
        bot.get("name") or bot.get("login") or bot.get("username") or "review-bot"
    )
    author_login = bot.get("login") or bot.get("username") or "review-bot"
    author_email = f"{author_login}@users.noreply.local"
    with (
        tempfile.TemporaryDirectory(prefix="issue-apply-") as tmp_dir,
        tempfile.TemporaryFile() as pack,
    ):
        pack_commit(snapshot, base_sha, pack)
        repo = CandidateRepo(tmp_dir)
        repo.git("init", "-q")
        repo.git("unpack-objects", "-q", stdin=pack)
        (Path(tmp_dir) / ".git" / "shallow").write_text(base_sha + "\n")
        repo.git("reset", "-q", "--hard", base_sha)
        patch_bytes = patch_text.encode("utf-8")
        try:
            repo.git("apply", "--check", "--binary", input_bytes=patch_bytes)
            repo.git("apply", "--index", "--binary", input_bytes=patch_bytes)
        except subprocess.CalledProcessError as exc:
            raise Failure("patch_apply_failed") from exc
        validate_workspace_symlinks(Path(tmp_dir))
        names = [
            p
            for p in repo.git("diff", "--cached", "--name-only", "-z").split("\0")
            if p
        ]
        validate_changed_paths(names)
        validate_patch_and_files_safe(tmp_dir, patch_text, names)
        commit_env = {
            "GIT_AUTHOR_NAME": str(author_name),
            "GIT_AUTHOR_EMAIL": str(author_email),
            "GIT_COMMITTER_NAME": str(author_name),
            "GIT_COMMITTER_EMAIL": str(author_email),
        }
        repo.git(
            "commit",
            "-q",
            "--no-verify",
            "-m",
            commit_message,
            extra=commit_env,
        )
        commit_sha = repo.git("rev-parse", "HEAD").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            raise Failure("invalid_commit_sha")
        yield repo, commit_sha, names


def choose_branch(project, iid):
    iid = int(iid)
    base = f"bot/issue-{iid}"
    if not project.remote_branch_exists(base):
        return base
    for version in range(2, 11):
        candidate = f"{base}-v{version}"
        if not project.remote_branch_exists(candidate):
            return candidate
    raise Failure("issue_branch_exhausted")


def push_branch(project, repo, commit_sha, branch):
    if not re.fullmatch(r"bot/issue-[1-9][0-9]*(?:-v[2-9]|-v10)?", branch):
        raise Failure("invalid_issue_branch")
    try:
        repo.git(
            "push",
            "--quiet",
            f"--force-with-lease=refs/heads/{branch}:",
            remote_url(project),
            f"{commit_sha}:refs/heads/{branch}",
            extra=auth_env(project),
        )
    except subprocess.CalledProcessError as exc:
        raise Failure("git_push_failed") from exc


def fetch_snapshot(project, base_sha):
    return Snapshot(project, base_sha)
