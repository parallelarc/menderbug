"""Read submitted PR feedback and platform-linked issues in the target repository."""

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
