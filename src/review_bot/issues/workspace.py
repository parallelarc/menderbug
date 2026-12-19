"""Trusted Git workspace operations: pack base commit, apply verified patch, and push."""

import base64
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from review_bot.issues.agent import (
    CREDENTIAL_BYTE_PATTERNS,
    CREDENTIAL_PATTERNS,
    collect_live_secrets,
    decode_patch_bytes,
    validate_changed_paths,
)
from review_bot.projects import Failure
from review_bot.review import context

MAX_SINGLE_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_SCANNED_BYTES = 16 * 1024 * 1024
SCAN_CHUNK_BYTES = 65536
SCAN_OVERLAP_BYTES = 4096

auth_env = context.git_auth_env


def remote_url(project):
    return f"https://{project.policy.host}/{project.policy.path}.git"


def pack_commit(repo_wrapper, sha, out_file):
    """Delegate to shared Snapshot packing while preserving module seam for callers/tests."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Failure("invalid_commit_sha")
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


def _live_secret_byte_needles(live_secrets):
    needles = set()
    for secret in live_secrets:
        raw = secret.encode("utf-8")
        needles.add(raw)
        needles.add(secret.encode("utf-16le"))
        b64 = base64.b64encode(raw).rstrip(b"=")
        if len(b64) >= 16:
            needles.add(b64)
    return tuple(needles)


def _added_lines_from_diff(diff_text):
    """Extract added lines inside unified diff hunks without dropping '++...' content lines."""
    added = []
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk:
            if line.startswith("+") and not line.startswith("+++ "):
                added.append(line[1:])
            continue
        if line.startswith("+"):
            added.append(line[1:])
    return "\n".join(added)


def _scan_file_bounded(target, secret_needles, *, check_credential_patterns=False):
    """Stream a file in 64 KiB windows (4 KiB overlap) to detect live secrets and binary credentials."""
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise Failure("unreadable_changed_file") from exc
    if size > MAX_SINGLE_FILE_BYTES:
        raise Failure("patch_file_too_large")
    tail = b""
    is_binary = check_credential_patterns
    with target.open("rb") as stream:
        while True:
            chunk = stream.read(SCAN_CHUNK_BYTES)
            if not chunk:
                break
            if not is_binary and b"\x00" in chunk:
                is_binary = True
            window = tail + chunk
            for needle in secret_needles:
                if needle in window:
                    raise Failure("sensitive_content_in_patch")
            if is_binary:
                for pat in CREDENTIAL_BYTE_PATTERNS:
                    if pat.search(window):
                        raise Failure("sensitive_content_in_patch")
            tail = window[-SCAN_OVERLAP_BYTES:]
    return size


def _parse_binary_numstat(numstat_z):
    """Return paths Git classifies as binary (including NUL-delimited rename records)."""
    binary = set()
    records = numstat_z.split("\0")
    idx = 0
    while idx < len(records):
        entry = records[idx]
        idx += 1
        if not entry:
            continue
        parts = entry.split("\t", 2)
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        if path == "" and idx + 1 < len(records):
            dest = records[idx + 1]
            idx += 2
            if added == "-" and deleted == "-" and dest:
                binary.add(dest)
        elif added == "-" and deleted == "-" and path:
            binary.add(path)
    return binary


def validate_patch_and_files_safe(
    repo_root,
    patch_bytes,
    changed_names,
    *,
    staged_diff_text="",
    binary_names=frozenset(),
):
    """Reject credential patterns in added hunks/binary blobs and live secrets anywhere in changed files.

    Uses O(1) bounded sliding-window memory, linear-time credential patterns (without generic
    /Users or /home false positives), and scans raw bytes for all NUL-bearing or Git-classified
    binary files so neither binary patches nor .gitattributes can smuggle credentials.
    """
    live_secrets = collect_live_secrets()
    secret_needles = _live_secret_byte_needles(live_secrets)
    patch_preview = (
        patch_bytes.decode("utf-8", "replace")
        if isinstance(patch_bytes, (bytes, bytearray))
        else str(patch_bytes)
    )
    added_sample = "\n".join(
        part
        for part in (
            _added_lines_from_diff(patch_preview),
            _added_lines_from_diff(staged_diff_text),
        )
        if part
    )
    if added_sample:
        for pat in CREDENTIAL_PATTERNS:
            if pat.search(added_sample):
                raise Failure("sensitive_content_in_patch")
        for secret in live_secrets:
            if secret in added_sample:
                raise Failure("sensitive_content_in_patch")

    # If callers did not pass staged_diff_text (e.g. direct unit test call), scan all files for credential patterns too.
    force_all_patterns = not staged_diff_text and not added_sample
    root = Path(repo_root).resolve()
    total_scanned = 0
    for rel in changed_names:
        target = root / rel
        if not target.is_file() or target.is_symlink():
            continue
        total_scanned += _scan_file_bounded(
            target,
            secret_needles,
            check_credential_patterns=(force_all_patterns or rel in binary_names),
        )
        if total_scanned > MAX_TOTAL_SCANNED_BYTES:
            raise Failure("patch_file_too_large")


class CandidateRepo:
    """Minimal Git wrapper compatible with checks.verify() and trusted push."""

    def __init__(self, repo_path):
        self.repo = Path(repo_path)

    def git_bytes(self, *args, extra=None, stdin=subprocess.DEVNULL, input_bytes=None):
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
        ).stdout

    def git(self, *args, extra=None, stdin=subprocess.DEVNULL, input_bytes=None):
        return self.git_bytes(
            *args, extra=extra, stdin=stdin, input_bytes=input_bytes
        ).decode("utf-8", "replace")


@contextmanager
def candidate_commit(snapshot, base_sha, patch_text, commit_message, bot):
    """Apply a unified diff from the disposable agent container and create a verified commit."""
    patch_bytes = decode_patch_bytes(patch_text)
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
        # Release temporary pack storage before checking out the working tree in /tmp.
        pack.seek(0)
        pack.truncate(0)
        (Path(tmp_dir) / ".git" / "shallow").write_text(base_sha + "\n")
        repo.git("reset", "-q", "--hard", base_sha)
        try:
            repo.git("apply", "--check", "--binary", input_bytes=patch_bytes)
            repo.git("apply", "--index", "--binary", input_bytes=patch_bytes)
        except subprocess.CalledProcessError as exc:
            raise Failure("patch_apply_failed") from exc
        validate_workspace_symlinks(Path(tmp_dir))
        try:
            raw_names = repo.git_bytes(
                "diff", "--cached", "--no-renames", "--name-only", "-z", base_sha
            ).decode("utf-8")
            raw_present = repo.git_bytes(
                "diff",
                "--cached",
                "--no-renames",
                "--diff-filter=ACMR",
                "--name-only",
                "-z",
                base_sha,
            ).decode("utf-8")
            raw_numstat = repo.git_bytes(
                "diff",
                "--cached",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--numstat",
                "-z",
                base_sha,
            ).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Failure("invalid_changed_path") from exc
        names = [p for p in raw_names.split("\0") if p]
        validate_changed_paths(names)
        root_resolved = Path(tmp_dir).resolve()
        for present_rel in (p for p in raw_present.split("\0") if p):
            target = root_resolved / present_rel
            if not target.exists() and not target.is_symlink():
                raise Failure("invalid_changed_path")
        staged_diff = repo.git(
            "diff",
            "--cached",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "-U0",
            base_sha,
        )
        binary_names = _parse_binary_numstat(raw_numstat)
        validate_patch_and_files_safe(
            tmp_dir,
            patch_bytes,
            names,
            staged_diff_text=staged_diff,
            binary_names=binary_names,
        )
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
    return context.Snapshot(project, base_sha)
