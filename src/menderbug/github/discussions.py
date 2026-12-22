"""Read submitted PR feedback and platform-linked issues in the target repository."""

from datetime import UTC, datetime, timedelta
from itertools import islice

from menderbug.issues.feedback import IncompleteFeedback, comment_rows, version
from menderbug.projects import Failure
from menderbug.review.discussions import MAX_PAGES, number, visible

THREADS = """
query Threads($owner:String!, $name:String!, $number:Int!, $after:String) {
  repository(owner:$owner,name:$name) {
    pullRequest(number:$number) {
      reviewThreads(first:100,after:$after) {
        pageInfo { hasNextPage endCursor }
        nodes { id isResolved isOutdated comments(first:1) { nodes { id } } }
      }
    }
  }
}"""

LINKS = """
query Links($owner:String!, $name:String!, $number:Int!, $after:String) {
  repository(owner:$owner,name:$name) {
    pullRequest(number:$number) {
      closingIssuesReferences(first:100,after:$after) {
        pageInfo { hasNextPage endCursor }
        nodes { number repository { databaseId } }
      }
    }
  }
}"""


def connection(project, iid, query, key, evidence, scope):
    owner, name = project.policy.path.split("/")
    after = None
    for _ in range(MAX_PAGES):
        data = project.graphql(
            query, {"owner": owner, "name": name, "number": iid, "after": after}
        )
        page = data["repository"]["pullRequest"][key]
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        after = page["pageInfo"]["endCursor"]
    evidence.limited.add(scope)


def recent(project, endpoint, evidence, scope):
    # Reviews and issue comments are ascending-only. Discover the tail
    # from the first response, then spend the remaining budget there.
    def page(n):
        rows = project.api(f"{endpoint}?per_page=100&page={n}")
        if not isinstance(rows, list):
            raise ValueError("invalid page")
        return rows

    first = page(1)
    last = getattr(first, "last", None)
    if last and last > MAX_PAGES:
        evidence.limited.add(scope)
        yield from first
        for index in range(last, last - MAX_PAGES + 1, -1):
            yield from page(index)
        return
    yield from first
    for index in range(2, MAX_PAGES + 1):
        if (last and index > last) or len(first) < 100:
            return
        first = page(index)
        yield from first
    if len(first) == 100 and not last:
        evidence.limited.add(scope)


def read(project, iid, evidence):
    submitted = set()
    with evidence.source("整体审查"):
        for row in recent(project, f"/pulls/{iid}/reviews", evidence, "整体审查"):
            if row.get("state") not in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"):
                continue
            submitted.add(number(row["id"]))
            evidence.add(
                "整体审查",
                f"review-{number(row['id'])}",
                row,
                state=row["state"],
                commit=row.get("commit_id"),
            )
    with evidence.source("普通评论"):
        for row in comments(project, iid, evidence, "普通评论"):
            evidence.add("普通评论", f"comment-{number(row['id'])}", row)

    states = {}
    with evidence.source("行内讨论状态"):
        for thread in connection(
            project, iid, THREADS, "reviewThreads", evidence, "行内讨论状态"
        ):
            root = thread["comments"]["nodes"][0]["id"]
            states[root] = {
                "resolved": thread["isResolved"],
                "outdated": thread["isOutdated"],
            }
    with evidence.source("行内讨论"):
        rows = project.pages(f"/pulls/{iid}/comments?sort=created&direction=desc")
        for row in evidence.rows("行内讨论", rows):
            if row.get("pull_request_review_id") not in submitted:
                evidence.missing.add("行内讨论")
                continue
            parent = row.get("in_reply_to_id")
            evidence.add(
                "行内讨论",
                f"inline-{number(row['id'])}",
                row,
                reply_to=f"inline-{number(parent)}" if parent else None,
                review_id=row.get("pull_request_review_id"),
                path=row.get("path"),
                side=row.get("side"),
                line=row.get("line"),
                original_line=row.get("original_line"),
                commit=row.get("commit_id"),
                original_commit=row.get("original_commit_id"),
                **states.get(row.get("node_id"), {}),
            )

    with evidence.source("关联 Issue"):
        for link in connection(
            project, iid, LINKS, "closingIssuesReferences", evidence, "关联 Issue"
        ):
            repository = link["repository"]["databaseId"]
            if repository != project.policy.project_id or not visible(link):
                continue
            issue = number(link["number"])
            if not evidence.include_issue(issue):
                continue
            scope = f"Issue #{issue}"
            with evidence.source(scope):
                row = project.issue(issue)
                if not visible(row):
                    continue
                evidence.add(
                    scope,
                    f"issue-{issue}",
                    row,
                    body=row["title"] + "\n" + (row.get("body") or ""),
                )
                for note in comments(project, issue, evidence, scope):
                    evidence.add(scope, f"comment-{number(note['id'])}", note)


def comments(project, iid, evidence, scope):
    return recent(project, f"/issues/{iid}/comments", evidence, scope)


def _review_rows(project, iid, cursor, cache):
    # Reviews have no since filter. Recheck one older page per scan for
    # body edits while continuing to read new submissions from the tail.
    endpoint = f"/pulls/{iid}/reviews"
    start = cursor.get("review_page", 1)
    if start > 1:
        page = min(cursor.get("review_recheck", 1), start - 1)
        for row in islice(project.pages(endpoint, cache=cache, page=page), 100):
            yield None, row  # A historical read must not rewind the tail.
        cursor["review_recheck"] = page + 1 if page + 1 < start else 1
    for index, row in enumerate(project.pages(endpoint, cache=cache, page=start)):
        yield start + index // 100, row


def changes(project, iid, inbox):
    """Resume ascending review pages and overlap the last second of both comment feeds."""
    started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    cursor = inbox.cursor
    cache = project.cache if project._use_read_cache else None
    drafts = set(cursor.get("pending_reviews", []))
    pending = set()
    submitted = set()
    newly_submitted = set()

    def review(row):
        ident = number(row["id"])
        state = row.get("state")
        if state == "PENDING":
            pending.add(ident)
            return
        if state not in ("CHANGES_REQUESTED", "COMMENTED", "APPROVED", "DISMISSED"):
            raise IncompleteFeedback("unconfirmed review state")
        pending.discard(ident)
        submitted.add(ident)
        ref = f"review-{ident}"
        if not inbox.baseline and ref not in inbox.versions and visible(row):
            inbox.observed = True  # Inline backfill may be the only copy of a hidden draft.
            newly_submitted.add(ident)
        if inbox.take(ref, row, state):
            inbox.add(ref, row)

    def lookup(ident):
        row = project.api(f"/pulls/{iid}/reviews/{ident}")
        if number(row["id"]) != ident:
            raise ValueError("review mismatch")
        review(row)

    for page, row in _review_rows(project, iid, cursor, cache):
        if page is not None:
            cursor["review_page"] = page
        review(row)

    # A failed batch rolls back the rotating page too. A queued review on
    # another page must still be editable before we charge its original size.
    for ref in list(inbox.queued):
        if ref.startswith("review-"):
            ident = number(int(ref.removeprefix("review-")))
            if ident not in submitted and ident not in pending:
                lookup(ident)

    def comments(kind, path):
        last = cursor.get(kind)
        latest = last or ""
        if last:
            since = datetime.fromisoformat(last) - timedelta(seconds=1)
            path += "?since=" + since.strftime("%Y-%m-%dT%H:%M:%SZ")
        for note in comment_rows(lambda: project.pages(path, cache=cache), 100):
            stamp = note.get("updated_at") or note.get("created_at")
            if stamp:
                latest = max(latest, stamp)
            yield note
        if latest:
            # A later page can be newer than an edit to an already read page.
            cursor[kind] = min(latest, started)

    for note in comments("comment", f"/issues/{iid}/comments"):
        ref = f"comment-{number(note['id'])}"
        if inbox.take(ref, note):
            inbox.add(ref, note)

    seen = {}

    def inline(note):
        ref = f"inline-{number(note['id'])}"
        if ref in seen:
            # The review backfill and the delta must agree before we can
            # discard either copy, even if the first was an acknowledgement.
            digest = version(note.get("body") or "") if visible(note) else None
            if seen[ref] != digest:
                raise IncompleteFeedback("inline comment changed during sync")
            return
        take = inbox.take(ref, note)
        seen[ref] = inbox.versions[ref] if visible(note) else None
        parent = note.get("in_reply_to_id")
        if not take and not (parent and ref in inbox.queued and visible(note)):
            return
        root = number(parent or note["id"])
        original = project.api(f"/pulls/comments/{root}") if parent else None
        if parent and number(original["id"]) != root:
            raise ValueError("inline parent mismatch")
        location = original or note
        inbox.add(
            ref, note, root=root, parent=original, path=location.get("path"),
            line=location.get("line") or location.get("original_line"),
            side="old" if location.get("side") == "LEFT" else "new",
        )

    deferred = {}
    for note in comments("inline", f"/pulls/{iid}/comments"):
        ident = note.get("pull_request_review_id")
        if ident is not None:
            ident = number(ident)
            if ident in pending or (ident not in submitted and f"review-{ident}" not in inbox.versions):
                # A failed lookup must not leave a previous pass in effect.
                # Do not advance the cursor or treat a draft as published.
                inbox.observed = True
                deferred.setdefault(ident, []).append(note)
                continue
        inline(note)

    # A draft can be submitted between the review and inline reads. Confirm
    # each uncertain review once, after the delta, even if its notes predate it.
    for ident in sorted((drafts | pending | deferred.keys()) - submitted):
        try:
            lookup(ident)
        except Failure as error:
            # Only a previously tracked draft absent from both feeds may have been deleted.
            if str(error) != "github_http_404" or ident in pending or ident in deferred:
                raise
        if ident in submitted:
            for note in deferred.get(ident, ()):
                inline(note)

    # Other reviewers' drafts are invisible until submission. Their comments
    # can predate the inline cursor even on a review we have never seen.
    for ident in sorted(newly_submitted):
        path = f"/pulls/{iid}/reviews/{ident}/comments"
        for note in comment_rows(lambda: project.pages(path), 100):
            inline(note)
    # An edit to the root need not advance the timestamp of a pending reply.
    for ref, key in list(inbox.queued.items()):
        if not ref.startswith("inline-") or ref in seen:
            continue
        root = inbox.cycle["threads"][key]
        ident = number(int(ref.removeprefix("inline-")))
        if root != ident:
            note = project.api(f"/pulls/comments/{ident}")
            if number(note["id"]) != ident or note.get("in_reply_to_id") != root:
                raise ValueError("inline reply mismatch")
            inline(note)
    cursor["pending_reviews"] = sorted(pending)
