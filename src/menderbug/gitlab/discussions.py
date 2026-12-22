"""Read public MR and issue discussions, preserving GitLab's thread roots."""

from menderbug.issues.feedback import comment_rows, version
from menderbug.review.discussions import number, visible


def add_thread(evidence, discussion, scope=None):
    notes = discussion["notes"]
    if not notes or not visible(discussion) or not visible(notes[0]):
        return
    root = notes[0]
    position = root.get("position") or {}
    scope = scope or (
        "行内讨论" if position or root.get("type") == "DiffNote" else "普通评论"
    )
    notes = [root, *(n for n in notes[1:] if visible(n))]
    if len(notes) > 16:
        evidence.limited.add(scope)
        notes = [root, *notes[-15:]]
    location = {
        key: position.get(key)
        for key in (
            "old_path",
            "new_path",
            "old_line",
            "new_line",
            "head_sha",
            "base_sha",
            "start_sha",
        )
    }
    for note in notes:
        evidence.add(
            scope,
            f"note-{number(note['id'])}",
            note,
            reply_to=None if note is root else f"note-{number(root['id'])}",
            thread=discussion["id"],
            resolved=note.get("resolved"),
            **(location if note is root else {}),
        )


def read(project, iid, evidence):
    # A requested change may have no accompanying text or approval.
    with evidence.source("审查者状态"):
        reviewers = project.pages(f"/{iid}/reviewers")
        for item in evidence.rows("审查者状态", reviewers):
            author = item["user"]
            evidence.add(
                "整体审查",
                f"reviewer-{number(author['id'])}",
                {"author": author, "created_at": item.get("created_at")},
                state=item["state"],
            )
    with evidence.source("整体审查"):
        approvals = project.get(f"/{iid}/approvals")
        for item in evidence.rows("整体审查", approvals["approved_by"]):
            author = item["user"]
            evidence.add(
                "整体审查",
                f"reviewer-{number(author['id'])}",
                {"author": author},
                state="APPROVED",
                approved_at=item.get("approved_at"),
            )
    with evidence.source("MR 讨论"):
        for discussion in evidence.rows(
            "MR 讨论", project.pages(f"/{iid}/discussions")
        ):
            add_thread(evidence, discussion)

    with evidence.source("关联 Issue"):
        for link in evidence.rows("关联 Issue", project.pages(f"/{iid}/closes_issues")):
            if link.get("project_id") != project.id or not visible(link):
                continue
            issue = number(link["iid"])
            if not evidence.include_issue(issue):
                continue
            scope = f"Issue #{issue}"
            with evidence.source(scope):
                row = project.issue(issue)
                if (
                    row.get("project_id") != project.id
                    or row.get("confidential") is not False
                    or not visible(row)
                ):
                    continue
                evidence.add(
                    scope,
                    f"issue-{issue}",
                    row,
                    body=row["title"] + "\n" + (row.get("description") or ""),
                )
                threads = project.pages("/discussions", issue=issue)
                try:
                    for thread in evidence.rows(scope, threads):
                        add_thread(evidence, thread, scope)
                finally:
                    # Discard even partial reads if visibility changed or
                    # the final issue lookup failed during pagination.
                    group = evidence.groups.pop(scope, None)
                    current = project.issue(issue)
                    if (current.get("project_id") == project.id
                            and current.get("confidential") is False and visible(current)):
                        if group:
                            evidence.groups[scope] = group
                    else:
                        evidence.missing.add(scope)


def changes(project, iid, inbox):
    """Read the updated tail and resolve new or still-queued discussions."""
    cursor = inbox.cursor
    reviewers = set()
    for item in project.pages(f"/{iid}/reviewers"):
        ref = f"reviewer-{number(item['user']['id'])}"
        reviewers.add(ref)
        state = item["state"].upper()
        if state == "REQUESTED_CHANGES":
            state = "CHANGES_REQUESTED"
        if inbox.take(ref, item, state):
            inbox.add(ref, item)
    for ref in list(inbox.versions):
        if ref.startswith("reviewer-") and ref not in reviewers:
            inbox.withdraw(ref)
            del inbox.versions[ref]

    last = cursor.get("notes", "")
    size = 10 if last else 100

    def read_notes():
        return project.pages(f"/{iid}/notes?order_by=updated_at&sort=desc", per_page=size)

    threaded = {}
    for note in comment_rows(read_notes, size, last):
        stamp = note.get("updated_at") or note.get("created_at")
        if stamp:
            cursor["notes"] = max(stamp, cursor.get("notes", ""))
        ident = number(note["id"])
        ref = f"note-{ident}"
        if not inbox.take(ref, note):
            continue
        if note.get("type") in ("DiffNote", "DiscussionNote") or note.get("position"):
            threaded[ident] = ref
        else:
            inbox.add(ref, note)
    # The stored discussion ID identifies the parent even when the reply
    # itself is older than this scan's notes cutoff.
    for ref, key in inbox.queued.items():
        if ref.startswith("note-") and key in inbox.cycle["threads"]:
            threaded[number(int(ref.removeprefix("note-")))] = ref
    if not threaded:
        return
    for discussion in project.pages(f"/{iid}/discussions"):
        notes = discussion["notes"]
        for note in notes:
            ref = threaded.pop(note["id"], None)
            if not ref:
                continue
            key = inbox.queued.get(ref)
            if key in inbox.cycle["threads"] and inbox.cycle["threads"][key] != discussion["id"]:
                raise ValueError("discussion mismatch")
            if version(note.get("body") or "") != inbox.versions[ref]:
                raise ValueError("discussion note changed during sync")
            if not all(map(visible, (discussion, notes[0], note))):
                inbox.withdraw(ref)
                continue
            position = notes[0].get("position") or {}
            inbox.add(
                ref, note, root=discussion["id"], parent=notes[0] if note is not notes[0] else None,
                path=position.get("new_path") or position.get("old_path"),
                line=position.get("new_line") or position.get("old_line"),
                side="old" if position.get("old_line") and not position.get("new_line") else "new",
            )
        if not threaded:
            return
    # A newly posted note may not yet be present in the discussions API.
    raise ValueError("missing discussion for new note")
