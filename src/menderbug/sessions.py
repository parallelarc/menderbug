"""Listener-owned, task-scoped native session checkpoints, separate from reports."""

import fcntl
import json
import logging
import os
import re
import tempfile
import time
from contextlib import contextmanager

from menderbug import paths, session_io
from menderbug.projects import Failure

log = logging.getLogger("menderbug")
RETENTION = 30 * 86400
KEY = re.compile(r"(?:github-)?[1-9]\d*-(?:issue|review)-[1-9]\d*")


def directory():
    return paths.DATA / "sessions"


def validate(state):
    from menderbug.issues import agent
    try:
        if session_io.compact(state["name"], iter(state["rows"])) != state:
            raise ValueError("unexpected_fields")
        agent.assert_no_live_credentials(json.dumps(state, ensure_ascii=False))
    except (KeyError, ValueError, TypeError, AttributeError, StopIteration, RecursionError, Failure) as exc:
        reason = "incompatible" if str(exc) == "session_version" else "unsafe_or_corrupt"
        raise Failure("session_" + reason + "_manual_rebuild_required") from None


def save(path, record):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        try:
            json.dump(record, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            if os.path.exists(out.name):
                os.unlink(out.name)


@contextmanager
def locked(key):
    if not KEY.fullmatch(key):
        raise Failure("invalid_session_key")
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink():
        raise Failure("unsafe_session_directory")
    with (root / (key + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure("session_already_running") from None
        yield root / (key + ".json")


def _review_summary(raw, revision):
    try:
        answer = json.loads(raw)
    except (ValueError, RecursionError):
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if revision is None:
        saved = answer.get("revision")
        revision = saved if isinstance(saved, str) and re.fullmatch("[a-f0-9]{40}", saved) else ""
    summary = {"revision": revision}
    if answer.get("verdict") in ("approve", "changes", "blocked"):
        summary["verdict"] = answer["verdict"]
    issues = answer.get("issues")
    statuses = answer.get("statuses")
    if isinstance(issues, list):
        statuses = [r.get("status") for r in issues if isinstance(r, dict)]
    if isinstance(statuses, list):
        safe = [s for s in statuses if s in ("new", "unchanged", "fixed", "worse", "regressed")]
        summary.update(findings=len(safe), statuses=safe)
    return json.dumps(summary)


def review_history(state, start, revision=None):
    """Reduce new and legacy turns to versioned decisions before any replay.
    Reapplying this projection preserves earlier summaries and drops quotations.
    """
    for row in state["rows"][start:]:
        item = row["payload"]
        raw = item["content"][-1]["text"]
        if item["role"] == "user":
            kind = "input_text"
            previous = re.fullmatch(r"review ([a-f0-9]{40}) \(historical evidence omitted\)", raw)
            sha = previous[1] if revision is None and previous else revision or ""
            text = "review " + sha + " (historical evidence omitted)"
        else:
            kind = "output_text"
            text = _review_summary(raw, revision)
        item["content"] = [{"type": kind, "text": text}]


@contextmanager
def turn(pid, role, iid, guard, revision=""):
    key = f"{pid}-{role}-{iid}"
    with locked(key) as path:
        if guard:
            guard()
        marker = path.with_suffix(".started")
        if path.is_symlink() or marker.is_symlink():
            raise Failure("session_unsafe_path_manual_rebuild_required")
        if marker.exists() and not path.exists():
            raise Failure("session_missing_manual_rebuild_required")
        try:
            if path.exists() and (not path.is_file() or path.stat().st_size > session_io.MAX_BYTES + 4096):
                raise ValueError
            record = json.loads(path.read_bytes()) if path.exists() else {"key": key}
            if not isinstance(record, dict) or record["key"] != key:
                raise ValueError
        except (ValueError, KeyError, RecursionError):
            raise Failure("session_corrupt_manual_rebuild_required") from None
        old = record.get("checkpoint")
        if old is not None:
            validate(old)
            if role == "review":
                review_history(old, 1)
                validate(old)
        elif marker.exists() and not record.get("dirty"):
            raise Failure("session_missing_manual_rebuild_required")
        if record.get("dirty"):
            log.warning("SESSION_UNSAVED task=%s resume=%s workspace_discarded", key, bool(old))
        record.update(dirty=True)
        save(path, record)
        marker.touch(mode=0o600)
        packet = {"checkpoint": old}
        try:
            yield packet
        except BaseException:
            log.warning("SESSION_UNSAVED task=%s workspace_discarded", key)
            raise
        if guard:
            guard()
        new = packet.get("saved")
        validate(new)
        if old and (new["name"] != old["name"] or len(new["rows"]) <= len(old["rows"])
                    or new["rows"][:len(old["rows"])] != old["rows"]):
            raise Failure("session_resume_mismatch_manual_rebuild_required")
        if role == "review":
            if revision and not re.fullmatch("[a-f0-9]{40}", revision):
                raise Failure("invalid_session_revision")
            review_history(new, len(old["rows"]) if old else 1, revision)
            validate(new)
        save(path, {"key": key, "checkpoint": new})
        log.info("SESSION_SAVED task=%s resumed=%s", key, bool(old))


def sweep(project):
    """Probe at most one inactive task per scan. Retain paused/open work."""
    now = time.time()
    root = directory()
    if not root.is_dir() or root.is_symlink():
        return
    try:
        candidates = sorted((p.stat().st_mtime, p) for p in root.glob(f"{project.id}-*.json")
                            if KEY.fullmatch(p.stem) and not p.is_symlink())
        if not candidates or candidates[0][0] > now - RETENTION:
            return
        _, path = candidates[0]
        with locked(path.stem):
            if not path.exists() or path.stat().st_mtime > now - RETENTION:
                return
            _, role, number = path.stem.rsplit("-", 2)
            try:
                row = project.issue(number) if role == "issue" else project.pull(number)
            except (Failure, OSError, ValueError, TypeError, KeyError):
                # Give other expired records a turn. Retry in one day.
                retry = now - RETENTION + 86400
                os.utime(path, (retry, retry))
                raise
            if row.get("state") in ("closed", "merged"):
                path.unlink()
                path.with_suffix(".started").unlink(missing_ok=True)
                log.info("SESSION_RETIRED task=%s", path.stem)
            else:
                path.touch()
    except (Failure, OSError, ValueError, TypeError, KeyError) as exc:
        log.warning("SESSION_SWEEP_DEFERRED reason=%s", type(exc).__name__)
