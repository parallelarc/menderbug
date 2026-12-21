"""Read public MR and issue discussions, preserving GitLab's thread roots."""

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
