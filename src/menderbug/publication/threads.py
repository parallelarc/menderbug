"""Shared diff coordinates and the lifecycle of a review discussion."""

import re

from menderbug.projects import Failure
from menderbug.publication.notes import checked, prose


def position(diff, refs, line, deleted):
    """Match a diff hunk exactly, including both coordinates for context."""
    old = new = None
    for row in diff["diff"].splitlines():
        if row.startswith("@@"):
            h = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
            if not h:
                return None
            old, new = int(h[1]), int(h[2])
            continue
        if old is None or not row or row[0] not in " +-":
            continue
        coords = {}
        if row[0] != "+":
            coords["old_line"] = old
            old += 1
        if row[0] != "-":
            coords["new_line"] = new
            new += 1
        if (deleted and row[0] == "-" and line == coords["old_line"]) or (
            not deleted and line == coords.get("new_line")
        ):
            return dict(
                position_type="text",
                old_path=diff["old_path"],
                new_path=diff["new_path"],
                **refs,
                **coords,
            )
    return None


class Publisher:
    def change_marker(self, f):
        return f"<!-- {self.plan.tag}:change:{f.key}:{f.sha} -->"

    def updated_body(self, f, root):
        marker = self.plan.thread_marker(f)
        old = root["body"].rstrip()
        if (
            root["author"]["id"] != self.account["id"]
            or root.get("type") != "DiffNote"
            or not old.endswith(marker)
        ):
            raise Failure("unexpected_discussion_root")
        if not f.detail.strip():
            raise Failure("missing_change_evidence")

        # Keep the original finding and replace only the section owned by this bot.
        divider = f"<!-- {self.plan.tag}:status:{f.key} -->"
        original = old.removesuffix(marker).partition(divider)[0].rstrip()
        original = self.plan.original_message(f.key, original)
        commit = f"[`{f.sha[:12]}`]({self.plan.root}/commit/{f.sha})"
        label = "✓ 已修复" if f.fixed else f"[{f.priority}] {f.kind}"
        reason = "修复依据" if f.fixed else "变更依据"
        return checked(
            f"{original}\n\n{divider}\n\n---\n\n"
            f"**{label}** · 提交 {commit} · [查看代码]({self.plan.link(f)})\n\n"
            f"**{reason}**　{prose(f.detail)}\n\n{self.change_marker(f)}\n{marker}",
            self.plan.project.policy.host,
        )

    def run(self):
        links = {}
        fallback = []
        unresolved = set()
        for f in self.plan.items:
            d = self.threads.get(f.key)
            if not d:
                if f.fixed:
                    continue
                pos = self.anchor(f)
                if not pos:
                    fallback.append(f)
                    continue
                d = self.create(f, pos)
            elif not self.update(f, d):
                unresolved.add(f.key)
            links[f.key] = int(d["notes"][0]["id"])
        body = self.plan.summary(links, fallback, unresolved)
        return self.finish(body)
