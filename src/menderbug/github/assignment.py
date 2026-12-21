"""One-shot self-assignment for new, in-scope GitHub pull requests."""

import logging
from datetime import datetime

from menderbug.projects import Failure, is_draft

log = logging.getLogger("menderbug.github")


def _eligible(policy, row, iid, head, bot):
    return (
        row.get("state") == "open"
        and not is_draft(row)
        and policy.allows(iid)
        and policy.trusted(iid, head, row)
        and row["head"]["repo"]["id"] == policy.project_id
        and type(bot.get("id")) is int
        and type(policy.author_id(row)) is int
        and policy.author_id(row) == bot["id"]
        and isinstance(row.get("assignees"), list)
    )


def assign_new(project, row, bot, *, since=None):
    """Return a verified live row on success. Never infer assignment from a write."""
    policy = project.policy
    iid = str(row["number"])
    head = policy.request_head(row)
    try:
        if not policy.auto_assign or not _eligible(policy, row, iid, head, bot):
            return row
        if since is not None:
            created = datetime.fromisoformat(row["created_at"])
            if created.tzinfo is None or created.timestamp() <= since:
                return row
        # Delivery and polling can discover the same PR concurrently. Keep the
        # claim across restarts, new commits, closure/reopen and manual removal.
        marker = project.state_file.parent / f"{project.id}-pr-{iid}.auto-assign"
        if marker.exists():
            return row
        if project.is_assigned(row, bot=bot):
            marker.touch()
            return row
        project.verify(bot_id=bot["id"])
        # A user may have assigned and then removed the account between polls.
        for event in project.pages(f"/issues/{iid}/events"):
            if not isinstance(event, dict):
                raise Failure("invalid_assignment_event")
            if event.get("event") != "unassigned":
                continue
            removed = event.get("assignee")
            if not isinstance(removed, dict) or removed.get("id") in (None, bot["id"]):
                marker.touch()
                return row
        live = project.pull(iid)
        if not _eligible(policy, live, iid, head, bot):
            return row
        if project.is_assigned(live, bot=bot):
            marker.touch()
            return live
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:
            return row
        # POST is additive. Do not resubmit after an ambiguous network failure.
        project.api(
            f"/issues/{iid}/assignees", {"assignees": [policy.github_bot_login]}, "POST"
        )
        verified = project.pull(iid)
        if not _eligible(policy, verified, iid, head, bot) or not project.is_assigned(
            verified, bot=bot
        ):
            raise Failure("assignment_not_verified")
        log.info("AUTO_ASSIGNED project=%s #%s", project.id, iid)
        return verified
    except (Failure, OSError, ValueError, TypeError, KeyError) as exc:
        # A failed assignment must not block Issue delivery or other requests.
        log.warning(
            "AUTO_ASSIGN_FAILED project=%s #%s reason=%s",
            project.id, iid, exc if isinstance(exc, Failure) else type(exc).__name__,
        )
        return row
