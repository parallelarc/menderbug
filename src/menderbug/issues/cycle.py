"""Durable, one-turn-at-a-time handoff between Issue development and acceptance review."""

import logging
import subprocess
import time

from menderbug.github.client import read_batch as github_read_batch
from menderbug.issues import agent, feedback, worker, workspace
from menderbug.issues.messages import check_outbound_field, safe_outbound_text
from menderbug.projects import Failure, is_draft, row_assignees
from menderbug.review import acceptance, checks, codex, context

log = logging.getLogger("menderbug.issues")
ERRORS = (Failure, codex.ReviewError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)
TERMINAL = ("merged", "closed")


class Stale(Exception):
    """Eligibility or revision changed. Discard the turn without consuming a retry."""


class RequirementsChanged(Exception):
    pass


def _target(row):
    return (row.get("base") or {}).get("sha") or (row.get("diff_refs") or {}).get("base_sha")


def _request(project, iid, rec, bot):
    cycle = rec["cycle"]
    if (
        not project.policy.auto_issues or not project.policy.listen
        or cycle["project"] != project.id or cycle["issue"] != iid
        or cycle["bot_id"] != bot["id"]
    ):
        raise Stale
    number = rec["pr_number"]
    row = project.pull(number)
    head = project.policy.request_head(row)
    if (
        project.policy.author_id(row) != bot["id"]
        or not project.policy.trusted(number, head, row)
        or project.request_source(row) != (project.policy.project_id, rec["branch"], rec["default_branch"])
    ):
        raise Stale
    return row, head


def _terminal(row):
    if row.get("merged_at") or row.get("merged") is True or row.get("state") == "merged":
        return "merged"
    if row.get("state") == "closed":
        return "closed"
    return None


def _resume(project, iid, cycle):
    if cycle.get("watermark", 0) is None:
        return None
    for note in reversed(project.issue_comments(iid)):
        if (
            int(note["id"]) > cycle.get("watermark", 0)
            and worker.comment_body(note).strip().splitlines()[:1] == ["继续修复"]
            and (
                project.is_trusted_commenter(note, cycle["bot_id"])
                or (
                    project.policy.provider == "github"
                    and project.policy.author_id(note) == cycle["bot_id"]
                    and note.get("author_association") == "OWNER"
                )
            )
        ):
            return note
    return None


def poll(project, iid, rec, bot, assigned, issue=None):
    """Poll linked requests even after platform auto-close removes the assigned Issue."""
    cycle = rec["cycle"]
    phase = cycle["phase"]
    if phase in TERMINAL and not cycle.get("outbox"):
        return None
    try:
        row, head = _request(project, iid, rec, bot)
    except Stale:
        return None
    terminal = _terminal(row)
    expected = cycle.get("issue_fp") or rec.get("approved_issue_fp")
    changed_issue = issue and expected and worker.issue_fingerprint(issue) != expected
    changed_base = cycle.get("target") != _target(row)
    if terminal and phase == terminal and cycle.get("retry_after", 0) > time.time():
        return None
    if not terminal and phase == "ready" and (head != cycle["head"] or changed_base):
        # Revoke the decision during discovery, even if the queue is full or the PR is now a draft.
        def revoke(state):
            current = state["issues"].get(iid, {}).get("cycle")
            if current == cycle:
                _defer_replies(current)
                current.update(phase="superseded", outbox=[])

        worker.update_state(project, revoke)
    if not assigned:
        if terminal:
            def finish(state):
                current = state["issues"].get(iid, {}).get("cycle")
                if current == cycle:
                    current.update(phase=terminal, head=head, outbox=[])
            worker.update_state(project, finish)
        return None
    if not terminal:
        if row.get("state") != project.policy.open_state or is_draft(row):
            return None
        if phase not in ("assign", "assigning", "assignment_failed") and not project.is_assigned(row, bot=bot):
            return None
        if phase == "assignment_failed" and not cycle.get("outbox") and not project.is_assigned(row, bot=bot):
            return None
        if head == cycle["head"]:
            if phase == "ready" and not changed_base and not changed_issue and not cycle.get("outbox") and not project.conflicted(row):
                # Idle cycles own no worker. Serialize cursor updates with both
                # workers and reject snapshots taken before a concurrent turn.
                folder = worker.REPORTS / str(project.id) / f"issue-{iid}"
                with worker.issue_lock(folder, blocking=False) as acquired:
                    if not acquired or worker.load_state(project)["issues"].get(iid) != rec:
                        return None
                    if not Turn(project, iid, rec).discover():
                        return None
                    phase = cycle["phase"]
            if phase in ("paused", "assignment_failed") and not cycle.get("outbox") and not _resume(project, iid, cycle):
                return None
            if cycle.get("retry_after", 0) > time.time():
                return None
    return f"cycle:{phase}:{head}:{cycle['sequence']}"


def _open(findings):
    return {key: row for key, row in findings.items() if row["status"] != "fixed"}


def _defer_replies(c):
    """Keep replies with a known destination, including non-threaded feedback."""
    if not c.get("outbox") or "replies" in c or c["phase"] not in ("review", "repair", "ready", "paused"):
        return
    # Do not open stale review roots or replay an approval. A developer response
    # or a reply to a known source can still be delivered with the original SHA.
    destinations = c["threads"].keys() | c.get("sources", {}).keys()
    if c["phase"] == "review":
        destinations.update(c["findings"])
    keep = [row for row in c["outbox"] if row[0] in destinations]
    if keep:
        c["replies"] = {key: c[key] for key in ("head", "round", "sequence")}
        c["replies"]["outbox"] = keep
    # A pause stays in effect across revisions. Its notices must still be
    # delivered on both surfaces, unlike a superseded approval.
    c["outbox"] = [row for row in c["outbox"] if c["phase"] == "paused" and row[0] in ("issue", "request")]


def _verified(proof, sha):
    return (
        proof.get("sha") == sha and proof.get("status") == "通过"
        and bool(proof.get("runs")) and all(run.get("exit") == 0 for run in proof["runs"])
    )


class Turn:
    def __init__(self, project, iid, rec):
        self.project = project
        self.iid = iid
        self.rec = rec
        self.number = rec["pr_number"]
        self.c = rec["cycle"]
        self.bot = {"id": self.c["bot_id"]}
        if "issue_fp" not in self.c and rec.get("approved_issue_fp"):
            self.c["issue_fp"] = rec["approved_issue_fp"]
        if self.c["phase"] == "review" and "after_repair" not in self.c:
            latest = self.c["history"][-1] if self.c["history"] else {}
            self.c["after_repair"] = (
                latest.get("role") == "developer" and "responses" in latest
                and latest.get("sha") == self.c["head"]
                and isinstance(latest.get("checks"), str)
            )
        if self.c["phase"] == "pushing" and "count_on_confirmation" not in self.c:
            # Earlier versions differed on whether entering pushing consumed
            # a round. Reconstruct successful repairs since the last resume.
            completed = 0
            for event in reversed(self.c["history"]):
                if event["role"] == "maintainer":
                    break
                if event["role"] == "developer" and "responses" in event and isinstance(event.get("checks"), str):
                    completed += 1
            self.c["round"] = completed
            self.c["count_on_confirmation"] = True

    def save(self):
        worker._save_issue_record(self.project, self.iid, self.rec)

    def live(self, *, initial=False):
        p = self.project
        p.verify()
        self.bot = p.identity()
        row, head = _request(p, self.iid, self.rec, self.bot)
        issue = p.issue(self.iid)
        if not worker.is_open_and_assigned(p, issue, self.c["bot_id"]):
            raise Stale
        if not initial and head != self.c["head"]:
            raise Stale
        terminal = _terminal(row)
        if terminal:
            if initial or self.c["phase"] == terminal:
                return row, head
            raise Stale
        if (
            row.get("state") != p.policy.open_state or is_draft(row)
            or self.c["phase"] in TERMINAL
            or (self.c["phase"] not in ("assign", "assigning", "assignment_failed")
                and not p.is_assigned(row, bot=self.bot))
        ):
            raise Stale
        if self.c["phase"] not in ("paused", "assignment_failed"):
            reconciling = initial and self.c["phase"] == "pushing" and head != self.c["head"]
            if not reconciling and self.c.get("issue_fp") and worker.issue_fingerprint(issue) != self.c["issue_fp"]:
                raise RequirementsChanged
            if not initial and self.c.get("target") and self.c["target"] != _target(row):
                raise Stale
        if p.remote_branch_sha(self.rec["branch"]) != head:
            raise Stale
        if not initial and p.conflicted(row) and self.c["phase"] in ("sync", "review", "repair", "ready", "pushing"):
            raise Stale
        return row, head

    def text(self, value):
        return safe_outbound_text(value, self.project.policy.host)

    def transition(self, phase, notes=()):
        c = self.c
        # Rebuilding a candidate after a failed push is still the same repair step.
        rebuilding = (c["phase"], phase) in (("repair", "pushing"), ("pushing", "repair"))
        if not rebuilding:
            c["failures"] = 0
        if phase == "repair" and c["phase"] in ("ready", "sync"):
            c["held_pass"] = True
        else:
            c.pop("held_pass", None)
        c.pop("notice_head", None)
        c.update(phase=phase, sequence=c["sequence"] + 1, outbox=list(notes))
        c.pop("retry_after", None)
        self.save()

    def react(self, emoji):
        if emoji in self.c.get("reactions", []):
            return
        self.live()
        try:
            self.project.react_request(self.number, emoji)
        except ERRORS:
            log.warning("ISSUE_REACTION_FAILED project=%s #%s", self.project.id, self.iid)
            return
        self.c.setdefault("reactions", []).append(emoji)
        self.save()

    def discover(self):
        c = self.c
        before = c.get("feedback")
        queued = c.get("feedback_pending")
        try:
            added = feedback.sync(self.project, self.number, c)
        except feedback.FeedbackTooLarge as error:
            message = (
                f"本批审查意见和原讨论过长（超过 {feedback.MAX_FEEDBACK_BYTES // 1024} KiB），"
                f"无法完整核实 {error}。请暂缓合并。"
                "本批未标为已读。请精简原评论，再在 Issue 中确认继续修复。"
            )
            self.pause(message, discussions=[("request", message)])
            return True
        except feedback.IncompleteFeedback:
            if c["phase"] != "ready":
                raise
            # Keep the last complete cursor. Revoke approval durably before
            # retrying, and never send a partial batch to the developer.
            body = "审查意见尚未同步完整，旧版通过结论已失效。请暂缓合并，等待重新核实。"
            self.transition("sync", [("request", body), ("issue", body)])
            return True
        if c["phase"] == "repair" and queued and not c.get("feedback_pending"):
            # The author withdrew the last queued concern. Only an unchanged
            # prior pass may be restored without independent review.
            if c.get("held_pass") or c.get("after_repair") or not _open(c["findings"]):
                self.transition("sync" if c.get("held_pass") else "review")
                return True
        if (c["phase"] == "review" and c.get("feedback_pending")
                and self.project.policy.issue_repair_rounds == 0
                and c["history"] and c["history"][-1]["role"] == "maintainer"):
            # An authorized member took the developer's turn. Sync edits
            # first, then let acceptance verify every still-open finding.
            del c["feedback_pending"]
            c["after_repair"] = False
            self.save()
            return False
        if not added:
            if before != c["feedback"]:
                self.save()
            return False
        # Every new finding changes the set that the next repair must address.
        c["stalled"] = False
        if c["phase"] == "ready":
            body = "收到新的审查意见，旧版通过结论已失效。正在逐项核实，请暂缓合并。"
            self.transition("repair", [("request", body), ("issue", body)])
        elif c["phase"] in ("sync", "review"):
            self.transition("repair")
        else:
            self.save()
        return True

    @github_read_batch()
    def flush(self):
        """Persist the entire decision before posting. Reconcile lost responses by author and body."""
        c, p = self.c, self.project
        while True:
            # Check authorization against the current head, but keep the original
            # commit and marker for read-back and delivery of earlier evidence.
            batch = c.get("replies", c) if c["phase"] == "review" else c
            if not batch.get("outbox"):
                return
            target, message = batch["outbox"][0]
            source = c.get("sources", {}).get(target)
            if source:
                message = f"回应 {source}\n\n{message}"
            if target == "issue" and c.get("watermark", 0) is None:
                c["watermark"] = max((int(n["id"]) for n in p.issue_comments(self.iid)), default=0)
                self.save()
            marker = f"<!-- menderbug-cycle:{p.id}:{self.iid}:{self.number}:{batch['sequence']}:{target} -->"
            revision = batch.get("notice_head", batch["head"])
            body = check_outbound_field(
                f"{message}\n\n提交 `{revision}` · 第 {batch['round']} 轮\n\n{marker}", p.policy.host
            )
            self.live()
            github = p.policy.provider == "github"

            def before_post():
                if target != "issue":
                    feedback.posting(c, kind, target, body)
                    self.save()
                self.live()

            if target in ("issue", "request") or (source and target not in c["threads"]):
                issue = target == "issue"
                number = self.iid if issue else self.number
                read = p.issue_comments if issue else p.request_comments
                post = p.post_issue_comment if issue else p.post_request_comment
                found = next((
                    note["id"] for note in read(number)
                    if p.policy.author_id(note) == c["bot_id"] and note["body"].strip() == body
                ), None)
                kind = "comment" if github else "note"
                if found and not issue:
                    feedback.published(c, f"{kind}-{found}", body)
                # Check again after B and before each merge notice, including
                # retries where the previous POST may already have succeeded.
                if c["phase"] == "ready" and target in ("issue", "request") and self.discover():
                    continue
                if not found and not (target == "request" and feedback.confirmed(c, body)):
                    before_post()
                    ident, _ = post(number, body, bot_id=c["bot_id"])
                    if not issue:
                        feedback.published(c, f"{kind}-{ident}", body)
            else:
                root = c["threads"].get(target)
                kind = "inline" if github else "note"
                result = p.discuss(
                    self.number, c["bot_id"], body, before_post,
                    root=root, finding=c["findings"][target],
                    **({} if github else {"with_note_id": True}),
                )
                thread, note_id = (result, result) if github else result
                feedback.published(c, f"{kind}-{note_id}", body)
                if root is None:
                    c["threads"][target] = thread
            # Commit the receipt, any new thread root and dequeue together.
            # A retry must never turn a confirmed root into a reply to itself.
            c["failures"] = 0
            batch["outbox"].pop(0)
            if target == "request":
                feedback.delivered(c, body)
            if batch is not c and not batch["outbox"]:
                del c["replies"]
            self.save()
            self.live()
            if target != "issue":
                self.react("rocket")

    def pause(self, reason, *, assignment=False, discussions=()):
        c = self.c
        _defer_replies(c)
        try:
            notes = self.project.issue_comments(self.iid)
            c["watermark"] = max((int(note["id"]) for note in notes), default=0)
        except ERRORS:
            # Establish the reply watermark before delivering the notice once reads recover.
            c["watermark"] = None
        attempts = [
            f"- {item['sha'][:12]} · {self.text(item['summary'])[:400]}"
            for item in c["history"][-5:] if item["role"] != "maintainer"
        ]
        pending = "、".join(_open(c["findings"])) or "无"
        body = (
            f"### 已暂停自动修复\n\n{self.text(reason)}\n\n待核对项 {pending}。已尝试的工作如下。\n"
            + "\n".join(attempts)
            + "\n\n请确认处理方案、修复阻塞并保持两处指派，再由项目成员在本 Issue 新评论首行写“继续修复”，可在后续行补充决定。"
        )
        self.transition("assignment_failed" if assignment else "paused", [("issue", body), *discussions])

    def assign(self, row):
        p, c = self.project, self.c
        if not p.is_assigned(row, bot=self.bot):
            if c["phase"] == "assign" and p.policy.provider == "github":
                self.transition("assigning")
                def still_unassigned():
                    current, _ = self.live()
                    return not row_assignees(current)

                try:
                    p.assign_request(self.number, self.bot, guard=still_unassigned)
                except ERRORS:
                    # The server may have accepted the write even if the response was lost.
                    pass
                row, _ = self.live()
            if not p.is_assigned(row, bot=self.bot):
                self.pause("无法确认变更请求的机器人指派，请人工指派并检查权限。", assignment=True)
                return
        self.transition("review")

    def review(self, row):
        c, p, head = self.c, self.project, self.c["head"]
        c["target"] = _target(row)
        base = p.review_base(row)
        c["merge_base"] = base
        repo = context.Snapshot(p, base, head)
        self.live()
        proof = checks.verify(repo, p.id, head, before_send=self.live)
        self.live()
        if not _verified(proof, head):
            raise Failure("verification_unavailable_or_failed")
        result, changed = acceptance.review(repo, base, c, worker._redact_proof(proof), self.live, p, self.number, row)
        self.live()
        findings, updates = acceptance.reconcile(result, changed, c, p.policy.host)
        prior = _open(c["findings"])
        pending = _open(findings)
        unchanged = bool(prior) and prior.keys() == pending.keys()
        if unchanged and c.get("after_repair"):
            # A follow-up batch may have answered only the new findings
            # while the preceding replies were still awaiting review.
            latest = c["history"][-1] if c["history"] else {}
            unchanged = latest.get("responses", {}).keys() == pending.keys()
        notes = []
        for key, item in updates.items():
            label = "已核实解决" if item["status"] == "fixed" else "待处理"
            message = (
                f"**独立审查 {key} · {label}** {self.text(item['file'])} 第 {item['line']} 行"
                f"（{item['side']}）\n\n验收依据：{self.text(item['criterion'])}\n\n{self.text(item['detail'])}"
            )
            notes.append((key, message))
        c["findings"] = findings
        c["history"].append({
            "role": "reviewer", "sha": head, "summary": result["summary"], "updates": updates,
            "verdict": result["verdict"], "checks": proof["status"],
        })
        if result["verdict"] == "blocked" or (not pending and result["verdict"] != "approve"):
            self.pause("独立审查需要人工确认。" + result["summary"], discussions=notes)
        elif pending:
            if c.get("dispute") == head:
                self.pause("独立复核仍有争议，请决定是否接受反例或调整实现。", discussions=notes)
            elif c["round"] >= p.policy.issue_repair_rounds:
                self.pause("已达修复轮次上限，请决定剩余问题的处理方式。", discussions=notes)
            elif c.get("after_repair") and unchanged and c.get("stalled"):
                self.pause("连续两次修复未减少相同的待处理项，请确认修改方案。", discussions=notes)
            else:
                c["stalled"] = bool(unchanged and (c.get("after_repair") or c.get("stalled")))
                c["after_repair"] = False
                self.transition("repair", notes)
                return
        else:
            fixed = "\n".join(
                f"- {key} · {self.text(item['criterion'])[:200]} · `{item['sha'][:12]}`"
                for key, item in findings.items()
            ) or "首轮无待处理项。"
            body = (
                f"### 独立审查通过，待人工合并 {p.policy.mr_kind} {self.number}（Issue #{self.iid}）\n\n"
                f"{self.text(result['summary'])}\n\n断网验证通过（{len(proof['runs'])} 项）。已核实解决：\n{fixed}"
                "\n\n仅适用于下列提交。请人工核对并合并。"
            )
            self.transition("ready", [*notes, ("request", body), ("issue", body)])

    def complete_repair(self, proposal):
        c = self.c
        c.pop("feedback_pending", None)
        c.pop("proposal", None)
        c["head"] = proposal["sha"]
        c.pop("target", None)
        if c["phase"] != "pushing" or c.pop("count_on_confirmation", False):
            c["round"] += 1
        c["history"].append(proposal)
        c["after_repair"] = True
        notes = [
            (key, f"**开发回复 {key} · {proposal['checks']}**\n\n{self.text(evidence)}")
            for key, evidence in proposal["responses"].items()
        ]
        self.transition("review", notes)

    def repair(self):
        c, p, head = self.c, self.project, self.c["head"]
        if c["round"] >= p.policy.issue_repair_rounds:
            self.pause("已达修复轮次上限，请确认剩余问题的处理方案。")
            return
        pending = _open(c["findings"])
        if c.get("after_repair") and c.get("feedback_pending"):
            # Earlier answers still await B. Don't post them again when a
            # second batch arrives during development or push recovery.
            pending = {key: pending[key] for key in c["feedback_pending"]}
        payload = {
            **c["requirements"], "base_sha": head,
            "repair": {"request": self.number, "findings": pending, "history": c["history"]},
        }
        repo = workspace.fetch_snapshot(p, head)
        self.live()
        outcome = worker._run_agent(p, repo, head, payload, before_send=self.live)
        self.live()
        result = outcome["result"]
        decision = result["decision"]
        if decision in ("clarify", "blocked"):
            self.pause(result.get("blocked_reason") or " ".join(result.get("questions") or [result["summary"]]))
            return
        responses = {
            row["id"]: check_outbound_field(row["evidence"], p.policy.host)
            for row in result["responses"]
        }
        if (
            responses.keys() != pending.keys() or len(responses) != len(result["responses"])
            or not all(value.strip() for value in responses.values())
        ):
            raise Failure("incomplete_repair_evidence")
        proposal = {
            "role": "developer", "sha": head, "responses": responses,
            "summary": check_outbound_field(result["summary"], p.policy.host),
        }
        if decision == "dispute":
            if head in c.get("disputed_heads", []) or outcome.get("patch"):
                self.pause("同一提交已提出异议，请人工判定。")
                return
            c["dispute"] = head
            c.setdefault("disputed_heads", []).append(head)
            proposal["checks"] = "异议，未改代码"
            self.complete_repair(proposal)
            return
        if decision != "implement":
            raise Failure("invalid_repair_decision")
        message = check_outbound_field(result["commit_message"], p.policy.host)
        with workspace.candidate_commit(repo, head, outcome["patch"], message, self.bot) as candidate:
            git, sha, files = candidate
            self.live()
            proof = checks.verify(git, p.id, sha, before_send=self.live)
            self.live()
            if not _verified(proof, sha):
                c["history"].append({
                    **proposal, "sha": sha, "checks": worker._redact_proof(proof),
                    "summary": "修复候选未通过验证，未推送。" + proposal["summary"],
                })
                self.save()
                raise Failure("verification_unavailable_or_failed")
            proposal.update(sha=sha, files=files, checks="断网验证通过")
            c["count_on_confirmation"] = True
            c["proposal"] = proposal
            self.transition("pushing")
            self.live()
            workspace.append_commit(p, git, sha, self.rec["branch"], head)
            row, current = self.live(initial=True)
            if current != sha or _terminal(row):
                raise Stale
            self.complete_repair(proposal)

    def run(self, *, reviewing=False):
        c, p = self.c, self.project
        row, head = self.live(initial=True)
        if reviewing:
            # An acceptance worker must never advance a development turn.
            if head != c["head"] or _terminal(row) or c.get("retry_after", 0) > time.time():
                return
            self.react("eyes")
            latest, _ = self.live()
            if self.discover():
                return
            self.review(latest)
            self.flush()
            return
        terminal = _terminal(row)
        if terminal:
            if c["phase"] == terminal and c.get("retry_after", 0) > time.time():
                return
            if c["phase"] != terminal:
                c["head"] = head
                message = "已合并，后续关闭由平台关联机制处理。" if terminal == "merged" else "变更请求未合并即关闭，已停止自动修复。"
                self.transition(terminal, [("issue", f"{p.policy.mr_kind} {self.number} {message}")])
            self.flush()
            return
        if head == c["head"] and c.get("retry_after", 0) > time.time():
            return
        if c["phase"] == "pushing" and head == c["proposal"]["sha"]:
            self.complete_repair(c["proposal"])
        elif (head != c["head"] or c["phase"] == "superseded"
              or (c["phase"] in ("ready", "sync", "review", "repair") and c.get("target")
                  and _target(row) != c["target"])):
            _defer_replies(c)
            if c["phase"] == "pushing" and c.pop("count_on_confirmation", False):
                # The parent moved again before read-back. Count the attempt
                # conservatively but never claim that our candidate landed.
                c["round"] += 1
            c.pop("target", None)
            was_ready = c["phase"] in ("ready", "sync", "superseded")
            if head != c["head"]:
                c["stalled"] = False
                c["after_repair"] = False
            if c["phase"] in ("paused", "assignment_failed") and c.get("outbox"):
                # Preserve the exact body for read-back after a lost POST.
                c.setdefault("notice_head", c["head"])
            c["head"] = head
            c.pop("proposal", None)
            if c["phase"] in ("paused", "assignment_failed"):
                self.save()
            elif c["phase"] in ("assign", "assigning"):
                self.pause("指派前分支已有更新，请人工核对归属并指派。", assignment=True)
            else:
                notes = []
                if was_ready:
                    body = "检测到新提交，旧版通过结论已失效，正在重新审查。请暂缓合并。"
                    notes = [("request", body), ("issue", body)]
                self.transition("review", notes)
        elif c["phase"] == "pushing":
            # A crash before the push left the reviewed parent intact. Never replay a stale push.
            c.pop("proposal")
            if not c.pop("count_on_confirmation", False):
                c["round"] = max(0, c["round"] - 1)
            self.transition("repair")
        if c["phase"] in ("assign", "assigning"):
            self.assign(row)
        if c["phase"] in ("paused", "assignment_failed"):
            self.flush()
            note = _resume(p, self.iid, c)
            if not note or not p.is_assigned(row, bot=self.bot):
                return
            c["history"].append({
                "role": "maintainer", "sha": head, "comment_id": note["id"],
                "summary": agent.redact_sensitive(note["body"])[:worker.MAX_COMMENT_CHARS],
            })
            c["issue_fp"] = worker.issue_fingerprint(p.issue(self.iid))
            c.pop("target", None)
            c.pop("dispute", None)
            # Earlier answers awaiting review must not be sent to development
            # a second time when another batch was queued before the pause.
            if not c.get("feedback_pending"):
                c["after_repair"] = False
            c.update(round=0, stalled=False, watermark=int(note["id"]))
            self.transition("review")
        if p.conflicted(row):
            notices = [n for n in c.get("outbox", []) if n[0] == "request" and "旧版通过结论已失效" in n[1]]
            if notices:
                notices = [("request", "旧版通过结论已失效，分支冲突导致复审暂停。请先解决冲突。")]
            self.pause("源分支与目标分支冲突，请先解决冲突。", discussions=notices)
        self.flush()
        if c["phase"] in ("sync", "review", "repair"):
            self.live()
            self.discover()
            if c["phase"] == "sync":
                # We only enter sync from a verified pass. A changed head, base
                # or requirement took the normal review/pause path above.
                self.live()
                body = "### 独立审查通过，待人工合并\n\n讨论同步已恢复，未发现新问题。原提交和基准未改变，原审查结论仍有效。"
                self.transition("ready", [("request", body), ("issue", body)])
                self.flush()
                return
            if c["phase"] == "review" and c.get("feedback_pending"):
                self.transition("repair")
            if c["phase"] == "review":
                from menderbug.review import worker as reviews
                reviews.jobs.submit(p, self.number, c["head"], acceptance.Job(self.iid, c["sequence"]))
            elif c["phase"] == "repair":
                self.live()
                self.repair()
            self.flush()


def advance(project, iid, record, *, reviewing=False):
    turn = Turn(project, iid, record)
    try:
        turn.run(reviewing=reviewing)
    except RequirementsChanged:
        saved = worker.load_state(project)["issues"][iid]
        turn = Turn(project, iid, saved)
        turn.pause("Issue 正文已改变。请核对原验收条件，确认仍按原需求执行后再继续。",
                   assignment=turn.c["phase"] in ("assign", "assigning", "assignment_failed"))
        return
    except Stale:
        return
    except ERRORS as error:
        # Reload the last committed transition, never a partial model decision.
        rec = worker.load_state(project)["issues"][iid]
        turn = Turn(project, iid, rec)
        c = turn.c
        c["failures"] = c.get("failures", 0) + 1
        reason = str(error) if isinstance(error, Failure) else type(error).__name__
        log.warning("ISSUE_CYCLE_FAILED project=%s #%s phase=%s reason=%s", project.id, iid, c["phase"], reason)
        # A lost push response or a superseding human commit must be reconciled
        # before charging the retry budget or pausing a different revision.
        try:
            row, head = turn.live(initial=True)
            if head != c["head"] or (_terminal(row) and c["phase"] not in TERMINAL):
                return
        except (Stale, RequirementsChanged):
            return
        except ERRORS:
            pass
        if c["failures"] <= project.policy.issue_retry_limit:
            delay = worker.RETRY_BACKOFF_SECONDS[min(c["failures"] - 1, len(worker.RETRY_BACKOFF_SECONDS) - 1)]
            c["retry_after"] = time.time() + delay
            turn.save()
            return
        if c["phase"] in (*TERMINAL, "paused", "assignment_failed"):
            failed = c["outbox"][0] if c.get("outbox") else None
            _defer_replies(c)
            if failed and failed[0] == "issue" and c.get("watermark", 0) is None:
                # An unreadable comment stream must not permanently remove
                # the only way to resume. Deliver the request hold first.
                if len(c["outbox"]) > 1:
                    c["outbox"].append(c["outbox"].pop(0))
                    c["failures"] = 0
                else:
                    c["retry_after"] = time.time() + 3600
            elif c.get("outbox") and c["outbox"][0] == failed:
                # Only the first delivery exhausted its retry budget.
                c["outbox"].pop(0)
                c["failures"] = 0
            turn.save()
            return
        message = (
            "断网验证未通过或测试环境不可用，请检查测试配置及失败原因。"
            if reason == "verification_unavailable_or_failed"
            else "审查、修复或发布未能完成，请核对平台权限、分支和验证环境。"
        )
        try:
            turn.pause(message, assignment=c["phase"] in ("assign", "assigning"))
            turn.flush()
        except (Stale, *ERRORS):
            log.warning("ISSUE_CYCLE_NOTICE_PENDING project=%s #%s", project.id, iid)
