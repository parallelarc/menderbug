"""Stage, serialize and verify delivery of review comments."""

import logging
import time
from contextlib import contextmanager

from menderbug.github.publisher import GitHubPublisher
from menderbug.gitlab.publisher import GitLabPublisher
from menderbug.paths import REPORTS
from menderbug.projects import Failure
from menderbug.publication.notes import Plan

log = logging.getLogger("menderbug")
DONE_EMOJI = "rocket"


def stage_note(plan, pending):
    body = plan.preview()
    if pending.is_file():
        saved = pending.read_bytes()
        if saved.strip() == body.encode("utf-8"):
            return
        if not plan.matches_legacy_preview(saved):
            raise Failure("pending_note_changed")
    tmp = pending.with_suffix(".tmp")
    tmp.write_text(body + "\n")
    tmp.replace(pending)


@contextmanager
def publication_lock(home):
    # Docker Desktop and macOS may both acquire flock on the same bind mount.
    # mkdir is atomic across the two kernels. Never evict a slow publisher.
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = home / ".publishing"
    deadline = time.monotonic() + 180
    while True:
        try:
            lock.mkdir(mode=0o700)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise Failure("publication_busy") from None
            time.sleep(0.25)
    try:
        yield
    finally:
        lock.rmdir()


def publish(project, iid, sha, path):
    iid = str(int(iid))
    home = REPORTS / str(project.id) / f"mr-{iid}"
    pending = home / f"{sha}.pending.md"
    sent = home / f"{sha}.sent.md"
    with publication_lock(home):
        if sent.is_file():
            return
        plan = Plan(project, iid, sha, path)
        stage_note(plan, pending)
        if not project.policy.publishes(iid):
            log.info("NOTE_QUEUED project=%s mr=%s sha=%s", project.id, iid, sha)
            return
        try:
            if plan.github:
                publisher = GitHubPublisher(plan)
            else:
                publisher = GitLabPublisher(plan)
            result = publisher.run()
        except Failure as exc:
            if str(exc) in ("draft_mr", "unassigned_mr"):
                state_label = "draft" if str(exc) == "draft_mr" else "unassigned"
                log.info(
                    "NOTE_DEFERRED project=%s mr=%s sha=%s %s",
                    project.id,
                    iid,
                    sha,
                    state_label,
                )
                return
            if str(exc) != "stale_or_closed_mr":
                raise
            pending.replace(home / f"{sha}.stale.md")
            log.info(
                "NOTE_SKIPPED project=%s mr=%s sha=%s stale_or_closed",
                project.id,
                iid,
                sha,
            )
            return

        pending.replace(sent)
        react = getattr(project, "react_request", None)
        if callable(react):
            try:
                react(iid, DONE_EMOJI, expected_sha=sha)
            except (Failure, OSError, ValueError, KeyError, TypeError):
                pass
        log.info(
            "NOTE_VERIFIED project=%s mr=%s sha=%s url=%s", project.id, iid, sha, result
        )
        return result
