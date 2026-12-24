"""Single-flight dual-agent coordinator, whitelisted control-thread filter, and mailbox server."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
from typing import Callable, Literal

from menderbug import mb as mb_module
from menderbug.codex_rpc import CodexAppClient, CodexRpcError, CodexThreadBusyError, TurnOutcome
from menderbug.config import ProjectConfig, RuntimePaths
from menderbug.feishu import FeishuClient, FeishuMention
from menderbug.providers import Actor, BaseProvider, ChangeRequest, Comment, Issue, ProviderError
from menderbug.worktrees import (
    GitWorkspaceError,
    ensure_mailbox_dirs,
    prepare_dev_workspace,
    prepare_review_workspace,
    push_dev_commit,
    remove_workspace,
    workspace_head_sha,
)

log = logging.getLogger("menderbug.coordinator")

DEV_PREFIX = "**[Dev Agent"
REVIEW_PREFIX = "**[Review Agent"
SYSTEM_PREFIX = "**[Menderbug"
MB_SCRIPT_PATH = Path(mb_module.__file__).resolve()


@dataclass
class FilteredMessage:
    source: str  # e.g. "Issue #28" or "PR #30"
    comment_id: int
    role: str  # "human" | "dev" | "review" | "system"
    author: str
    created_at: str
    body: str
    author_name: str = ""


@dataclass
class _TaskSlot:
    lock: threading.Lock = field(default_factory=threading.Lock)
    running: bool = False
    dirty: bool = False


def _clear_thread_busy(rec: dict) -> None:
    rec.pop("busy_thread_id", None)
    rec.pop("busy_since", None)
    rec.pop("busy_count", None)
    rec.pop("busy_notified", None)


def _is_bot_author(author: Actor, bot: Actor) -> bool:
    if bot.id and author.id and str(author.id) == str(bot.id):
        return True
    if bot.login and author.login and author.login.casefold() == bot.login.casefold():
        return True
    return False


def classify_comment(
    comment: Comment,
    bot_actor: Actor,
    is_trusted_fn: Callable[[str], bool],
    agent_comments: dict[str, str],
) -> str | None:
    """Return 'dev', 'review', 'system', 'human', or None (untrusted stranger -> dropped).

    Agent roles are accepted ONLY when the comment was actually authored by `bot_actor`,
    preventing non-whitelisted users from spoofing agent headers.
    """
    if _is_bot_author(comment.author, bot_actor):
        recorded = agent_comments.get(str(comment.id))
        if recorded in ("dev", "review", "system"):
            return recorded
        stripped = comment.body.lstrip()
        if stripped.startswith(DEV_PREFIX):
            return "dev"
        if stripped.startswith(REVIEW_PREFIX):
            return "review"
        if stripped.startswith(SYSTEM_PREFIX):
            return "system"

    if is_trusted_fn(comment.author.login):
        return "human"
    return None


def dev_instructions(config: ProjectConfig) -> str:
    test_line = f"项目测试命令参考：`{config.test_command}`。" if config.test_command else ""
    return (
        f"你是 `{config.path}` 的 Dev Agent，在独立本地 Git 工作区中解决 Issue 并维护 {config.mr_kind}。\n"
        f"所有平台交互请统一调用免安装脚本 `python3 {MB_SCRIPT_PATH}`（不要直接运行 git push 或 gh/glab）：\n"
        f"1. 获取需求与白名单主控串上下文：`python3 {MB_SCRIPT_PATH} context`\n"
        f"2. 完成代码修改与测试后交付审查：`python3 {MB_SCRIPT_PATH} deliver -c 'git提交信息' [--title '标题'] -m '修改与验证说明'`（长文可用 `--body-file -`；沙箱内 `.git` 只读时守护进程会自动按 `-c` 代为提交并推送）\n"
        f"3. 提问澄清、环境受阻、或拒绝修改不合理/过度设计/吹毛求疵的审查意见：`python3 {MB_SCRIPT_PATH} ask-human [--push -c '提交信息'] -m '说明'`\n"
        f"{test_line}\n"
        "反扯皮原则：你对审查意见拥有否决与挂起裁决权。认同的实质缺陷请修复；"
        "遇到偏离原需求、低概率极端假想反例或过度工程要求时，请直接用 `ask-human`（若同批已修完真缺陷可加 `--push`）停机交由维护者拍板，切勿盲目堆砌复杂补丁。"
        "若维护者最新留言仅是致谢或确认无需再改，读完 `context` 后无需调用输出命令，直接结束本轮即可。"
    ).strip()


def review_instructions(config: ProjectConfig) -> str:
    test_line = f"项目测试命令参考：`{config.test_command}`。" if config.test_command else ""
    return (
        f"你是 `{config.path}` 的独立 Review Agent，在独立检出的 Git 工作区中审查 {config.mr_kind}（只读审查与运行测试，不要修改或提交代码）。\n"
        f"所有平台交互请统一调用免安装脚本 `python3 {MB_SCRIPT_PATH}`（不要直接运行 gh/glab）：\n"
        f"1. 获取关联需求与白名单主控串讨论：`python3 {MB_SCRIPT_PATH} context`\n"
        f"2. 审查通过（交由维护者手动合并）：`python3 {MB_SCRIPT_PATH} review --approve -m '结论与测试依据'`（长文可用 `--body-file -`）\n"
        f"3. 发现必须修复的实质缺陷打回开发：`python3 {MB_SCRIPT_PATH} review --request-changes -m '问题清单'`\n"
        f"4. 存在争议或阻塞需维护者裁决：`python3 {MB_SCRIPT_PATH} ask-human -m '说明'`\n"
        f"{test_line}\n"
        "收敛原则：充分利用本机代码审查技能、全仓检索与测试命令核实真实代码；"
        "复审轮次只要上一轮实质缺陷已解决且未引入新功能/安全回归，即应 `--approve` 放行（边缘小建议可附在通过备注供维护者参考），严禁为微瑕或假想极端组合反复打回。"
    ).strip()


class ProjectCoordinator:
    """Manage durable state, single-flight scheduling, and mailbox RPC for one repository."""

    def __init__(
        self,
        config: ProjectConfig,
        provider: BaseProvider,
        codex: CodexAppClient,
        paths: RuntimePaths,
        *,
        executor: ThreadPoolExecutor | None = None,
    ):
        self.config = config
        self.provider = provider
        self.codex = codex
        self.paths = paths
        self.state_file = paths.state_dir / f"{config.key}.json"
        self._state_lock = threading.Lock()
        self._slots_lock = threading.Lock()
        self._slots: dict[str, _TaskSlot] = {}
        self._pr_locks_guard = threading.Lock()
        self._pr_locks: dict[int, threading.Lock] = {}
        self._own_executor = executor is None
        self._executor = executor or ThreadPoolExecutor(max_workers=4, thread_name_prefix=f"mb-{config.key}")
        self._feishu = FeishuClient(config)
        self._notifications = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"feishu-{config.key}")
        self._state = self._load_state()

    def close(self) -> None:
        if self._own_executor:
            self._executor.shutdown(wait=True)
        self._notifications.shutdown(wait=True)

    def _load_state(self) -> dict:
        if not self.state_file.is_file():
            return {"issues": {}, "reviews": {}}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("issues", {})
                data.setdefault("reviews", {})
                return data
        except (OSError, ValueError) as exc:
            log.warning("Failed reading state %s (%s); starting clean", self.state_file, exc)
        return {"issues": {}, "reviews": {}}

    def _save_state_locked(self) -> None:
        self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.state_file.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            os.replace(tmp_name, self.state_file)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _update_task(self, bucket: str, key: str, mutator: Callable[[dict], None]) -> dict:
        with self._state_lock:
            table = self._state.setdefault(bucket, {})
            rec = table.setdefault(key, {})
            mutator(rec)
            self._save_state_locked()
            return json.loads(json.dumps(rec))

    def _get_task(self, bucket: str, key: str) -> dict:
        with self._state_lock:
            rec = self._state.get(bucket, {}).get(key, {})
            return json.loads(json.dumps(rec))

    def _pr_lock(self, pr_number: int) -> threading.Lock:
        with self._pr_locks_guard:
            lock = self._pr_locks.get(pr_number)
            if lock is None:
                lock = threading.Lock()
                self._pr_locks[pr_number] = lock
            return lock

    def _is_issue_managed_pr(self, pr_number: int, head_ref: str = "") -> bool:
        """Return True when a PR number or in-flight issue branch belongs to an Issue task."""
        with self._state_lock:
            for rec in self._state.get("issues", {}).values():
                if int(rec.get("pr_number") or 0) == pr_number:
                    return True
                if (
                    head_ref
                    and rec.get("status") not in ("merged", "closed")
                    and str(rec.get("branch") or "") == head_ref
                ):
                    return True
        return False

    def _slot_for(self, slot_key: str) -> _TaskSlot:
        with self._slots_lock:
            slot = self._slots.get(slot_key)
            if slot is None:
                slot = _TaskSlot()
                self._slots[slot_key] = slot
            return slot

    def schedule(self, slot_key: str, runner: Callable[[], bool]) -> bool:
        """Single-flight scheduler with dirty-flag coalescing."""
        slot = self._slot_for(slot_key)
        with slot.lock:
            if slot.running:
                slot.dirty = True
                return False
            slot.running = True
            slot.dirty = False

        self._executor.submit(self._drain_slot, slot_key, slot, runner)
        return True

    def _drain_slot(self, slot_key: str, slot: _TaskSlot, runner: Callable[[], bool]) -> None:
        while True:
            keep_going = False
            try:
                keep_going = bool(runner())
            except ProviderError as exc:
                log.warning("Task %s transient provider error: %s", slot_key, self._clean(str(exc)))
            except Exception:
                log.exception("Task %s raised unexpected error", slot_key)
            with slot.lock:
                if keep_going or slot.dirty:
                    slot.dirty = False
                    continue
                slot.running = False
                return

    def run_task_sync(self, slot_key: str, runner: Callable[[], bool]) -> None:
        """Synchronous single-flight drain (convenient for deterministic offline tests)."""
        slot = self._slot_for(slot_key)
        with slot.lock:
            if slot.running:
                slot.dirty = True
                return
            slot.running = True
            slot.dirty = False
        self._drain_slot(slot_key, slot, runner)

    def poll_once(self, *, sync: bool = False) -> int:
        """Scan assigned Issues and standalone PRs/MRs, scheduling eligible tasks and terminal cleanups."""
        scheduled = 0
        managed_prs: set[int] = set()

        if self.config.enable_issues:
            assigned_issues = self.provider.assigned_issues()
            active_iids = {str(issue.iid) for issue in assigned_issues}
            with self._state_lock:
                known_iids = set(self._state.get("issues", {}).keys())
                for rec in self._state.get("issues", {}).values():
                    if rec.get("pr_number"):
                        managed_prs.add(int(rec["pr_number"]))

            for iid_str in sorted(active_iids | known_iids, key=lambda x: int(x)):
                rec = self._get_task("issues", iid_str)
                if rec.get("status") in ("merged", "closed") and iid_str not in active_iids:
                    continue
                slot_key = f"{self.config.key}:issue:{iid_str}"
                runner = lambda i=int(iid_str): self._step_issue(i)
                if sync:
                    self.run_task_sync(slot_key, runner)
                else:
                    self.schedule(slot_key, runner)
                scheduled += 1

            with self._state_lock:
                for rec in self._state.get("issues", {}).values():
                    if rec.get("pr_number"):
                        managed_prs.add(int(rec["pr_number"]))

        if self.config.enable_review:
            assigned_reqs = self.provider.assigned_requests()
            open_eligible = {
                req.number
                for req in assigned_reqs
                if req.number not in managed_prs
                and not self._is_issue_managed_pr(req.number, req.head_ref)
                and not req.draft
                and req.same_repo
            }
            with self._state_lock:
                tracked_open_reviews = {
                    int(num_str)
                    for num_str, rec in self._state.get("reviews", {}).items()
                    if int(num_str) not in managed_prs and rec.get("status") not in ("merged", "closed")
                }
            tracked_open_reviews = {n for n in tracked_open_reviews if not self._is_issue_managed_pr(n)}

            for pr_num in sorted(open_eligible | tracked_open_reviews):
                slot_key = f"{self.config.key}:review:{pr_num}"
                runner = lambda n=pr_num: self._step_standalone_review(n)
                if sync:
                    self.run_task_sync(slot_key, runner)
                else:
                    self.schedule(slot_key, runner)
                scheduled += 1

        return scheduled

    def _collect_control_thread(
        self,
        *,
        issue: Issue | None,
        pr: ChangeRequest | None,
        agent_comments: dict[str, str],
        issue_handoff_comment_id: int | None = None,
    ) -> list[FilteredMessage]:
        bot = self.provider.bot_actor()
        messages: list[FilteredMessage] = []
        if issue is not None and not issue.confidential:
            for c in self.provider.list_issue_comments(issue.iid):
                if pr is not None and issue_handoff_comment_id is not None and c.id > issue_handoff_comment_id:
                    continue
                role = classify_comment(c, bot, self.provider.is_trusted_login, agent_comments)
                if role is not None:
                    messages.append(
                        FilteredMessage(
                            source=f"Issue #{issue.iid}",
                            comment_id=c.id,
                            role=role,
                            author=c.author.login,
                            created_at=c.created_at,
                            body=self._clean(c.body),
                            author_name=c.author.name,
                        )
                    )
        if pr is not None:
            label = f"{self.config.mr_kind} #{pr.number}"
            for c in self.provider.list_request_comments(pr.number):
                role = classify_comment(c, bot, self.provider.is_trusted_login, agent_comments)
                if role is not None:
                    messages.append(
                        FilteredMessage(
                            source=label,
                            comment_id=c.id,
                            role=role,
                            author=c.author.login,
                            created_at=c.created_at,
                            body=self._clean(c.body),
                            author_name=c.author.name,
                        )
                    )
        messages.sort(key=lambda m: (m.created_at, m.comment_id))
        return messages

    def _clean(self, text: str) -> str:
        return self._feishu.redact(text)

    def _eligible_mentions(self, *actors: Actor) -> tuple[FeishuMention, ...]:
        seen: set[str] = set()
        result: list[FeishuMention] = []
        for actor in actors:
            login = actor.login.strip()
            if not login:
                continue
            if login.startswith("project_") and "_bot_" in login:
                continue
            if not self.provider.is_trusted_login(login):
                continue
            key = login.casefold()
            if key in seen:
                continue
            seen.add(key)
            result.append(FeishuMention(login=login, name=actor.name.strip()))
        return tuple(result)

    def _notify(
        self,
        title: str,
        target: Issue | ChangeRequest,
        summary: str,
        *,
        busy_since: str = "",
        mentions: Sequence[Actor] | None = None,
        task_ref: tuple[str, str] | None = None,
        commit_sha: str = "",
    ) -> None:
        if not self.config.feishu_notify:
            return
        summary = self._clean(summary)
        if isinstance(target, Issue):
            default_ref = ("issues", str(target.iid))
            label = f"Issue #{target.iid}"
        else:
            default_ref = ("reviews", str(target.number))
            label = f"{self.config.mr_kind} #{target.number}"
        bucket, key = task_ref if task_ref is not None else default_ref
        sha = commit_sha or (target.head_sha[:12] if isinstance(target, ChangeRequest) and target.head_sha else "")
        author_trusted = self.provider.is_trusted_login(target.author.login) or (
            isinstance(target, ChangeRequest) and _is_bot_author(target.author, self.provider.bot_actor())
        )
        subject = target.title if author_trusted else ""
        resolved_mentions = self._eligible_mentions(*(mentions if mentions is not None else (target.author,)))

        def send() -> None:
            current = self._get_task(bucket, key)
            if busy_since and (current.get("busy_since") != busy_since or current.get("busy_notified")):
                return
            existing_threads = dict(current.get("feishu_threads") or {})
            ok, updated_threads = self._feishu.send_with_threads(
                title,
                label,
                target.url,
                summary,
                subject=subject,
                commit_sha=sha,
                mentions=resolved_mentions,
                thread_roots=existing_threads,
            )
            if (ok and busy_since) or updated_threads != existing_threads:
                def save_notify(record: dict) -> None:
                    if record.get("status") in ("closed", "merged"):
                        return
                    if ok and busy_since and record.get("busy_since") == busy_since:
                        record["busy_notified"] = True
                    if updated_threads:
                        record["feishu_threads"] = updated_threads
                    else:
                        record.pop("feishu_threads", None)

                self._update_task(bucket, key, save_notify)

        self._notifications.submit(send)

    def _record_thread_busy(self, bucket: str, key: str, thread_id: str, target: Issue | ChangeRequest) -> None:
        now = datetime.now(UTC)

        def _busy(r: dict) -> None:
            if r.get("busy_thread_id") != thread_id:
                _clear_thread_busy(r)
                r["busy_thread_id"] = thread_id
                r["busy_since"] = now.isoformat()
                r["busy_count"] = 0
            r["busy_count"] += 1

        rec = self._update_task(bucket, key, _busy)
        if not self.config.feishu_notify or rec.get("busy_notified"):
            return
        elapsed = (now - datetime.fromisoformat(rec["busy_since"])).total_seconds()
        if elapsed >= self.config.busy_notify_seconds:
            self._notify(
                "Codex.app 写锁等待超时",
                target,
                f"会话 {thread_id} 已连续占用 {int(elapsed)} 秒，请释放写锁以恢复任务。",
                busy_since=rec["busy_since"],
                task_ref=(bucket, key),
            )

    def _archive_and_cleanup_issue(self, iid: int, terminal_status: str) -> None:
        key = str(iid)
        rec = self._get_task("issues", key)
        # An assigned Issue may still be open on every poll after its PR closes.
        if rec.get("status") == terminal_status:
            return
        self.codex.archive_thread(rec.get("dev_thread_id"))
        self.codex.archive_thread(rec.get("review_thread_id"))
        remove_workspace(self.paths.worktrees_dir / f"{self.config.key}-issue-{iid}-dev", self.paths)
        if rec.get("pr_number"):
            remove_workspace(self.paths.worktrees_dir / f"{self.config.key}-pr-{rec['pr_number']}-review", self.paths)

        def _finish(r: dict) -> None:
            _clear_thread_busy(r)
            r.pop("feishu_threads", None)
            r.update(status=terminal_status, next_actor="none")

        self._update_task("issues", key, _finish)
        self.provider.delete_branch(f"menderbug/issue-{iid}")

    def _decide_issue_actor(
        self,
        rec: dict,
        issue: Issue,
        pr: ChangeRequest | None,
        messages: list[FilteredMessage],
    ) -> str | None:
        """Determine whether 'dev', 'review', or None should run next."""
        issue_human_msgs = [m for m in messages if m.role == "human" and m.source.startswith("Issue #")]
        pr_human_msgs = [m for m in messages if m.role == "human" and not m.source.startswith("Issue #")]
        human_msgs = [m for m in messages if m.role == "human"]

        latest_issue_human_id = max((m.comment_id for m in issue_human_msgs), default=0)
        latest_pr_human_id = max((m.comment_id for m in pr_human_msgs), default=0)
        latest_human_id = max(latest_issue_human_id, latest_pr_human_id)

        legacy_seen = int(rec.get("seen_human_comment_id", 0))
        seen_issue_id = int(rec.get("seen_issue_human_id", legacy_seen))
        seen_pr_id = int(rec.get("seen_pr_human_id", legacy_seen if pr is not None else 0))

        trusted_issue_author = self.provider.is_trusted_login(issue.author.login)
        if not trusted_issue_author and not human_msgs:
            return None

        # 1. Initial pickup when Issue is first eligible.
        if not rec.get("initialized"):
            self.provider.react_issue(issue.iid, "eyes")

            def _init(r: dict) -> None:
                r["initialized"] = True
                r["branch"] = f"menderbug/issue-{issue.iid}"
                r["round"] = 0
                r["status"] = "active"
                r["next_actor"] = "dev"
                r["seen_issue_human_id"] = latest_issue_human_id
                r["seen_pr_human_id"] = latest_pr_human_id
                r["seen_human_comment_id"] = latest_human_id
                r.setdefault("agent_comments", {})

            self._update_task("issues", str(issue.iid), _init)
            return "dev"

        # 2. A new whitelisted human comment on the active control thread (or unread pre-handoff Issue comment)
        #    takes precedence, resets round budget, and wakes Dev (or @review).
        unread_issue = [m for m in issue_human_msgs if m.comment_id > seen_issue_id]
        unread_pr = [m for m in pr_human_msgs if m.comment_id > seen_pr_id]
        if unread_issue or unread_pr:
            newest_human = unread_pr[-1] if unread_pr else unread_issue[-1]
            wants_review = pr is not None and newest_human.body.lstrip().lower().startswith("@review")
            new_seen_issue = max(seen_issue_id, latest_issue_human_id)
            new_seen_pr = max(seen_pr_id, latest_pr_human_id)

            def _on_human(r: dict) -> None:
                r["seen_issue_human_id"] = new_seen_issue
                r["seen_pr_human_id"] = new_seen_pr
                r["seen_human_comment_id"] = max(new_seen_issue, new_seen_pr)
                r["round"] = 0
                r["errors"] = 0
                r["status"] = "active"
                r["next_actor"] = "review" if wants_review else "dev"

            self._update_task("issues", str(issue.iid), _on_human)
            return "review" if wants_review else "dev"

        # 3. A manual commit pushed directly to the PR branch wakes Review.
        if pr is not None and pr.head_sha and pr.head_sha != rec.get("last_known_sha", ""):
            if pr.head_sha != rec.get("last_bot_pushed_sha", ""):
                def _on_manual_push(r: dict) -> None:
                    r["last_known_sha"] = pr.head_sha
                    r["round"] = 0
                    r["status"] = "active"
                    r["next_actor"] = "review"

                self._update_task("issues", str(issue.iid), _on_manual_push)
                return "review"

        nxt = rec.get("next_actor")
        if nxt in ("dev", "review"):
            return nxt
        return None

    def _pr_is_eligible(self, pr: ChangeRequest) -> bool:
        return (
            pr.state == "open"
            and not pr.draft
            and pr.same_repo
            and self.provider.is_assigned_to_bot(pr.assignees)
        )

    def _step_issue(self, iid: int) -> bool:
        """Run at most one agent turn for Issue #iid. Return True if an immediate follow-up turn is queued."""
        key = str(iid)
        rec = self._get_task("issues", key)
        issue = self.provider.get_issue(iid)
        if issue.confidential:
            return False

        pr_number = rec.get("pr_number")
        pr: ChangeRequest | None = self.provider.get_request(int(pr_number)) if pr_number else None

        if pr is not None and pr.state in ("merged", "closed"):
            self._archive_and_cleanup_issue(iid, pr.state)
            return False

        if issue.state != "open":
            if pr is None:
                self._archive_and_cleanup_issue(iid, "closed")
            return False

        if not self.provider.is_assigned_to_bot(issue.assignees):
            return False
        if pr is not None and not self._pr_is_eligible(pr):
            return False

        handoff_id: int | None = None
        if pr is not None:
            if "issue_handoff_comment_id" in rec:
                handoff_id = int(rec["issue_handoff_comment_id"])
            else:
                handoff_id = int(rec.get("seen_issue_human_id", rec.get("seen_human_comment_id", 0)))
                rec = self._update_task(
                    "issues", key, lambda r, h=handoff_id: r.update(issue_handoff_comment_id=h)
                )

        messages = self._collect_control_thread(
            issue=issue,
            pr=pr,
            agent_comments=rec.get("agent_comments", {}),
            issue_handoff_comment_id=handoff_id,
        )
        actor = self._decide_issue_actor(rec, issue, pr, messages)
        if actor is None:
            return False

        rec = self._get_task("issues", key)
        try:
            if actor == "dev":
                cont = self._run_issue_dev_turn(iid, issue, pr, rec)
            elif actor == "review" and pr is not None:
                cont = self._run_issue_review_turn(iid, issue, pr, rec)
            else:
                cont = False
            self._update_task("issues", key, lambda r: r.pop("errors", None))
            return cont
        except CodexThreadBusyError as exc:
            self._record_thread_busy("issues", key, exc.thread_id, issue)
            return False
        except (CodexRpcError, GitWorkspaceError, ProviderError) as exc:
            updated = self._update_task(
                "issues", key, lambda r: r.update(errors=int(r.get("errors", 0)) + 1)
            )
            if int(updated.get("errors", 0)) >= 3:
                log.error("Task issue #%d failed 3 times (%s); pausing for human", iid, self._clean(str(exc)))
                self._update_task(
                    "issues", key, lambda r: r.update(status="hold", next_actor="human")
                )
                cur_pr_num = updated.get("pr_number") or (pr.number if pr is not None else None)
                self._notify(
                    "执行异常已挂起",
                    pr or issue,
                    f"Issue #{iid} 连续 3 次执行失败，请在主控串回复后继续。",
                    mentions=(issue.author,),
                    task_ref=("issues", key),
                )
                try:
                    self._post_control_comment(
                        bucket="issues",
                        task_key=key,
                        role="system",
                        header="**[Menderbug · 执行异常已挂起]**",
                        body="连续 3 次执行未成功完成，已暂停自动重试并等待维护者在主控串回复后继续。",
                        issue_iid=iid,
                        pr_number=int(cur_pr_num) if cur_pr_num is not None else None,
                    )
                except ProviderError as post_exc:
                    log.warning("Could not post hold notice for issue #%d: %s", iid, self._clean(str(post_exc)))
            else:
                log.warning("Task issue #%d transient error (%s); will retry on next poll", iid, self._clean(str(exc)))
            return False

    def _format_context_markdown(
        self,
        *,
        role: str,
        issue: Issue | None,
        pr: ChangeRequest | None,
        branch: str,
        round_num: int,
        seen_cursor: int,
        messages: list[FilteredMessage],
        full: bool,
    ) -> str:
        lines = [
            f"# Menderbug 任务上下文（当前身份：{role.upper()}）",
            f"- 仓库：`{self.config.path}` ({self.config.provider})",
            f"- 默认基准分支：`{self.provider.default_branch}`",
            f"- 工作分支：`{branch}`",
            f"- 自动交手轮次：`{round_num}/{self.config.max_rounds}`",
        ]
        if self.config.test_command:
            lines.append(f"- 测试命令：`{self.config.test_command}`")
        if pr is not None:
            lines.append(
                f"- 关联 {self.config.mr_kind}：`#{pr.number}` | 头提交：`{pr.head_sha}` | 状态：`{pr.state}`"
            )

        if issue is not None and not issue.confidential:
            lines.append("")
            if self.provider.is_trusted_login(issue.author.login):
                lines.append(f"## Issue #{issue.iid}：{self._clean(issue.title)}")
                lines.append(f"作者：`@{issue.author.login}`（白名单信任成员）\n")
                lines.append(self._clean(issue.body) or "（无正文）")
            else:
                lines.append(f"## Issue #{issue.iid}：（非白名单作者标题已隐藏）")
                lines.append("（非白名单作者创建的 Issue 原始标题与正文已隐藏，仅以白名单成员评论指令为准）")
        elif pr is not None:
            lines.append("")
            if self.provider.is_trusted_login(pr.author.login):
                lines.append(f"## {self.config.mr_kind} #{pr.number}：{self._clean(pr.title)}")
                lines.append(self._clean(pr.body) or "（无描述）")
            else:
                lines.append(f"## {self.config.mr_kind} #{pr.number}")

        lines.append("")
        if full or seen_cursor <= 0:
            visible = messages
            heading = "## 主控串白名单全部讨论"
        else:
            # Show all messages newer than seen_cursor except this agent's own earlier outbound posts.
            visible = [m for m in messages if m.comment_id > seen_cursor and m.role != role]
            heading = "## 主控串新增白名单发言"
        lines.append(heading)
        if not visible:
            lines.append("（暂无新增发言；如需查看完整历史可运行 `mb.py context --full`）")
        else:
            for msg in visible:
                tag = "[NEW] " if msg.comment_id > seen_cursor else ""
                lines.append(
                    f"\n### {tag}{msg.source} · 评论 #{msg.comment_id} · role={msg.role} (`@{msg.author}` · {msg.created_at})"
                )
                lines.append(msg.body or "（空）")
        return "\n".join(lines).strip()

    def _service_mailbox_once(
        self,
        mailbox_dir: Path,
        handler: Callable[[dict], dict],
    ) -> None:
        req_dir = mailbox_dir / "requests"
        resp_dir = mailbox_dir / "responses"
        if not req_dir.is_dir():
            return
        for req_file in sorted(req_dir.glob("*.json")):
            try:
                req = json.loads(req_file.read_text(encoding="utf-8"))
                req_file.unlink(missing_ok=True)
            except (OSError, ValueError):
                continue
            req_id = str(req.get("id") or "")
            if not req_id:
                continue
            try:
                response = handler(req)
            except (ProviderError, GitWorkspaceError, ValueError) as exc:
                response = {"ok": False, "error": self._clean(str(exc))}
            except Exception as exc:
                log.exception("Mailbox handler failed for %s", req_id)
                response = {"ok": False, "error": f"Internal coordinator error: {type(exc).__name__}"}

            tmp_resp = resp_dir / f".{req_id}.tmp"
            final_resp = resp_dir / f"{req_id}.json"
            tmp_resp.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_resp, final_resp)

    def _post_control_comment(
        self,
        *,
        bucket: str,
        task_key: str,
        role: str,
        header: str,
        body: str,
        issue_iid: int | None,
        pr_number: int | None,
    ) -> Comment:
        clean_body = self._clean(body.strip())
        formatted = f"{header}\n\n{clean_body}"
        if pr_number is not None:
            comment = self.provider.post_request_comment(pr_number, formatted)
            self.provider.react_request(pr_number, "rocket")
        elif issue_iid is not None:
            comment = self.provider.post_issue_comment(issue_iid, formatted)
            self.provider.react_issue(issue_iid, "rocket")
        else:
            raise ValueError("Neither pr_number nor issue_iid available for comment")

        def _record(r: dict) -> None:
            r.setdefault("agent_comments", {})[str(comment.id)] = role

        self._update_task(bucket, task_key, _record)
        return comment

    def _default_pr_title(self, issue: Issue, requested_title: object) -> str:
        explicit = str(requested_title or "").strip()
        if explicit:
            return self._clean(explicit)
        if self.provider.is_trusted_login(issue.author.login) and issue.title.strip():
            return f"fix: resolve #{issue.iid} {self._clean(issue.title.strip())[:80]}"
        return f"fix: resolve #{issue.iid}"

    def _default_commit_msg(self, req: dict, fallback: str) -> str:
        explicit = str(req.get("commit_message") or "").strip()
        if explicit:
            return self._clean(explicit)
        title = str(req.get("title") or "").strip()
        if title:
            return self._clean(title)
        body_first = (str(req.get("body") or "").strip().splitlines() or [""])[0].strip(" #*-")
        return self._clean(body_first)[:120] or fallback

    def _run_agent_turn(
        self,
        bucket: str,
        key: str,
        *,
        role: Literal["dev", "review"],
        title: str,
        workspace: Path,
        prompt: str,
        handle_rpc: Callable[[dict], dict],
        should_interrupt: Callable[[], bool],
    ) -> TurnOutcome:
        """Hold the thread subscription only while preparing and running this turn."""
        rec = self._get_task(bucket, key)
        mailbox = ensure_mailbox_dirs(self.paths, workspace)
        thread_field = f"{role}_thread_id"
        thread_id = self.codex.ensure_thread(
            rec.get(thread_field),
            title=title,
            cwd=workspace,
            instructions=dev_instructions(self.config) if role == "dev" else review_instructions(self.config),
            writable_roots=[mailbox],
            network_access=self.config.network_access,
        )
        try:
            def _ready(r: dict) -> None:
                r[thread_field] = thread_id
                _clear_thread_busy(r)
                if bucket == "reviews":
                    r["status"] = "active"

            if thread_id != rec.get(thread_field) or "busy_thread_id" in rec or bucket == "reviews":
                self._update_task(bucket, key, _ready)
            return self.codex.run_turn(
                thread_id,
                cwd=workspace,
                prompt=prompt,
                network_access=self.config.network_access,
                writable_roots=[mailbox],
                on_tick=lambda: self._service_mailbox_once(mailbox, handle_rpc),
                should_interrupt=should_interrupt,
            )
        finally:
            self.codex.unsubscribe_thread(thread_id)

    def _run_issue_dev_turn(self, iid: int, issue: Issue, pr: ChangeRequest | None, rec: dict) -> bool:
        key = str(iid)
        base_branch = pr.base_ref if pr is not None and pr.base_ref else self.provider.default_branch
        feature_branch = str(rec.get("branch") or f"menderbug/issue-{iid}")
        bot_login = self.provider.bot_actor().login

        workspace = prepare_dev_workspace(
            self.paths,
            self.config.key,
            self.provider.git_remote_url(),
            self.provider.git_auth_header(),
            issue_iid=iid,
            base_branch=base_branch,
            feature_branch=feature_branch,
            bot_login=bot_login,
        )

        # Only `context` reads advance `max_comment_seen`—never our own outbound comment IDs!
        turn_state = {"acted": False, "max_comment_seen": int(rec.get("dev_seen_comment_id", 0))}

        def handle_rpc(req: dict) -> dict:
            nonlocal pr
            op = req.get("op")
            cur = self._get_task("issues", key)
            live_issue = self.provider.get_issue(iid)
            live_pr = self.provider.get_request(int(cur["pr_number"])) if cur.get("pr_number") else pr
            if (
                live_issue.confidential
                or live_issue.state != "open"
                or not self.provider.is_assigned_to_bot(live_issue.assignees)
            ):
                return {"ok": False, "error": "Issue is no longer open, non-confidential, and assigned to bot."}
            if live_pr is not None and not self._pr_is_eligible(live_pr):
                return {"ok": False, "error": f"Linked {self.config.mr_kind} #{live_pr.number} is no longer open/assigned."}

            if op == "context":
                cur_handoff = (
                    int(cur["issue_handoff_comment_id"])
                    if live_pr is not None and "issue_handoff_comment_id" in cur
                    else None
                )
                msgs = self._collect_control_thread(
                    issue=live_issue,
                    pr=live_pr,
                    agent_comments=cur.get("agent_comments", {}),
                    issue_handoff_comment_id=cur_handoff,
                )
                if msgs:
                    turn_state["max_comment_seen"] = max(
                        turn_state["max_comment_seen"], max(m.comment_id for m in msgs)
                    )
                text = self._format_context_markdown(
                    role="dev",
                    issue=live_issue,
                    pr=live_pr,
                    branch=feature_branch,
                    round_num=int(cur.get("round", 0)),
                    seen_cursor=int(cur.get("dev_seen_comment_id", 0)),
                    messages=msgs,
                    full=bool(req.get("full")),
                )
                return {"ok": True, "output": text}

            if op == "deliver":
                self._update_task("issues", key, lambda r: r.update(branch=feature_branch))
                pushed_sha = push_dev_commit(
                    self.paths,
                    self.config.key,
                    workspace,
                    self.provider.git_remote_url(),
                    self.provider.git_auth_header(),
                    feature_branch=feature_branch,
                    default_branch=base_branch,
                    commit_message=self._clean(str(req.get("commit_message") or "")),
                )
                first_pr = live_pr is None
                pre_handoff_max = (
                    max((c.id for c in self.provider.list_issue_comments(iid)), default=0) if first_pr else None
                )
                pr_title = self._default_pr_title(live_issue, req.get("title"))
                pr_desc = f"Closes #{iid}\n\n{self._clean(str(req.get('body') or ''))}".strip()
                live_pr = self.provider.find_or_create_request(
                    feature_branch,
                    base_branch,
                    pr_title,
                    pr_desc,
                    assign_bot=self.config.auto_assign,
                )
                if not live_pr.same_repo:
                    raise ProviderError(
                        f"Refusing non-same-repository {self.config.mr_kind} #{live_pr.number}"
                    )
                pr = live_pr

                def _claim_pr_immediately(r: dict) -> None:
                    r["pr_number"] = live_pr.number
                    r["branch"] = feature_branch
                    r["last_bot_pushed_sha"] = pushed_sha
                    r["last_known_sha"] = pushed_sha
                    if first_pr and pre_handoff_max is not None:
                        r.setdefault("issue_handoff_comment_id", pre_handoff_max)

                self._update_task("issues", key, _claim_pr_immediately)

                if first_pr:
                    handoff_comment = self._post_control_comment(
                        bucket="issues",
                        task_key=key,
                        role="system",
                        header="**[Menderbug]**",
                        body=f"已创建 {self.config.mr_kind} #{live_pr.number}（分支 `{feature_branch}`），后续开发与审查讨论集中在该 {self.config.mr_kind} 主控串。",
                        issue_iid=iid,
                        pr_number=None,
                    )
                    self._update_task(
                        "issues",
                        key,
                        lambda r, hid=handoff_comment.id: r.update(issue_handoff_comment_id=hid),
                    )
                self._post_control_comment(
                    bucket="issues",
                    task_key=key,
                    role="dev",
                    header=f"**[Dev Agent]**（提交 `{pushed_sha[:12]}`）",
                    body=str(req.get("body") or ""),
                    issue_iid=iid,
                    pr_number=live_pr.number,
                )
                turn_state["acted"] = True

                def _after_deliver(r: dict) -> None:
                    r["pr_number"] = live_pr.number
                    r["last_bot_pushed_sha"] = pushed_sha
                    r["last_known_sha"] = pushed_sha
                    r["dev_seen_comment_id"] = turn_state["max_comment_seen"]
                    r["status"] = "active"
                    r["next_actor"] = "review"

                self._update_task("issues", key, _after_deliver)
                return {
                    "ok": True,
                    "output": f"Pushed {pushed_sha[:12]} to {feature_branch} and handed off {self.config.mr_kind} #{live_pr.number} to Review Agent.",
                }

            if op == "ask_human":
                pushed_note = ""
                if req.get("push"):
                    self._update_task("issues", key, lambda r: r.update(branch=feature_branch))
                    pushed_sha = push_dev_commit(
                        self.paths,
                        self.config.key,
                        workspace,
                        self.provider.git_remote_url(),
                        self.provider.git_auth_header(),
                        feature_branch=feature_branch,
                        default_branch=base_branch,
                        commit_message=self._default_commit_msg(req, f"fix: partial update for #{iid}"),
                    )
                    pr_title = self._default_pr_title(live_issue, req.get("title"))
                    first_pr = live_pr is None
                    pre_handoff_max = (
                        max((c.id for c in self.provider.list_issue_comments(iid)), default=0) if first_pr else None
                    )
                    live_pr = self.provider.find_or_create_request(
                        feature_branch,
                        base_branch,
                        pr_title,
                        f"Closes #{iid}\n\n{self._clean(str(req.get('body') or ''))}",
                        assign_bot=self.config.auto_assign,
                    )
                    if not live_pr.same_repo:
                        raise ProviderError(
                            f"Refusing non-same-repository {self.config.mr_kind} #{live_pr.number}"
                        )
                    pr = live_pr

                    def _claim_hold_pr_immediately(r: dict) -> None:
                        r["pr_number"] = live_pr.number
                        r["branch"] = feature_branch
                        r["last_bot_pushed_sha"] = pushed_sha
                        r["last_known_sha"] = pushed_sha
                        if first_pr and pre_handoff_max is not None:
                            r.setdefault("issue_handoff_comment_id", pre_handoff_max)

                    self._update_task("issues", key, _claim_hold_pr_immediately)
                    pushed_note = f"（已推送部分修改 `{pushed_sha[:12]}`）"
                    if first_pr:
                        handoff_comment = self._post_control_comment(
                            bucket="issues",
                            task_key=key,
                            role="system",
                            header="**[Menderbug]**",
                            body=f"已创建 {self.config.mr_kind} #{live_pr.number}（分支 `{feature_branch}`），正在等待维护者裁决。",
                            issue_iid=iid,
                            pr_number=None,
                        )
                        self._update_task(
                            "issues",
                            key,
                            lambda r, hid=handoff_comment.id: r.update(issue_handoff_comment_id=hid),
                        )

                self._post_control_comment(
                    bucket="issues",
                    task_key=key,
                    role="dev",
                    header=f"**[Dev Agent · 等待人工裁决]**{pushed_note}",
                    body=str(req.get("body") or ""),
                    issue_iid=iid,
                    pr_number=live_pr.number if live_pr is not None else None,
                )
                turn_state["acted"] = True

                def _after_hold(r: dict) -> None:
                    r["dev_seen_comment_id"] = turn_state["max_comment_seen"]
                    r["status"] = "hold"
                    r["next_actor"] = "human"

                self._update_task("issues", key, _after_hold)
                self._notify(
                    "Dev 请求人工裁决",
                    live_pr or live_issue,
                    str(req.get("body") or ""),
                    mentions=(live_issue.author,),
                    task_ref=("issues", key),
                )
                return {"ok": True, "output": "Paused automatic handoff and requested maintainer decision."}

            return {"ok": False, "error": f"Action {op!r} is not permitted for Dev Agent."}

        def check_unassigned() -> bool:
            live = self.provider.get_issue(iid)
            if live.confidential or live.state != "open" or not self.provider.is_assigned_to_bot(live.assignees):
                return True
            cur_pr_num = self._get_task("issues", key).get("pr_number")
            if cur_pr_num:
                live_req = self.provider.get_request(int(cur_pr_num))
                if not self._pr_is_eligible(live_req):
                    return True
            return False

        round_num = int(rec.get("round", 0))
        prompt = (
            f"Issue #{iid} 主控串有新动态（当前自动交手轮次 {round_num}/{self.config.max_rounds}）。\n"
            f"请先运行 `python3 {MB_SCRIPT_PATH} context` 获取净化后的最新需求与讨论，完成后通过同一脚本提交结果（若维护者仅致谢或无需改动，直接结束即可）。"
        )
        outcome = self._run_agent_turn(
            "issues",
            key,
            role="dev",
            title=f"[Dev] {self.config.path} #{iid}",
            workspace=workspace,
            prompt=prompt,
            handle_rpc=handle_rpc,
            should_interrupt=check_unassigned,
        )

        if not turn_state["acted"] and not outcome.interrupted:
            if outcome.status != "completed":
                raise CodexRpcError(
                    f"Dev turn {outcome.turn_id} failed with status={outcome.status}: {outcome.error or 'no output'}"
                )

            def _idle(r: dict) -> None:
                r["dev_seen_comment_id"] = turn_state["max_comment_seen"]
                r["next_actor"] = "human"

            self._update_task("issues", key, _idle)

        updated = self._get_task("issues", key)
        return updated.get("next_actor") == "review"

    def _run_issue_review_turn(self, iid: int, issue: Issue, pr: ChangeRequest, rec: dict) -> bool:
        with self._pr_lock(pr.number):
            return self._run_issue_review_turn_locked(iid, issue, pr, rec)

    def _run_issue_review_turn_locked(self, iid: int, issue: Issue, pr: ChangeRequest, rec: dict) -> bool:
        key = str(iid)
        head_sha = pr.head_sha
        base_branch = pr.base_ref or self.provider.default_branch
        bot_login = self.provider.bot_actor().login

        workspace = prepare_review_workspace(
            self.paths,
            self.config.key,
            self.provider.git_remote_url(),
            self.provider.git_auth_header(),
            provider_name=self.config.provider,
            pr_number=pr.number,
            head_sha=head_sha,
            base_branch=base_branch,
            bot_login=bot_login,
        )

        turn_state = {"acted": False, "max_comment_seen": int(rec.get("review_seen_comment_id", 0))}

        def handle_rpc(req: dict) -> dict:
            op = req.get("op")
            cur = self._get_task("issues", key)
            live_issue = self.provider.get_issue(iid)
            live_pr = self.provider.get_request(pr.number)
            if (
                live_issue.confidential
                or live_issue.state != "open"
                or not self.provider.is_assigned_to_bot(live_issue.assignees)
                or not self._pr_is_eligible(live_pr)
            ):
                return {"ok": False, "error": f"{self.config.mr_kind} or Issue is no longer open/assigned."}
            if live_pr.head_sha != head_sha:
                return {"ok": False, "error": f"{self.config.mr_kind} head moved to {live_pr.head_sha[:12]} during review."}

            if op == "context":
                cur_handoff = (
                    int(cur["issue_handoff_comment_id"]) if "issue_handoff_comment_id" in cur else None
                )
                msgs = self._collect_control_thread(
                    issue=live_issue,
                    pr=live_pr,
                    agent_comments=cur.get("agent_comments", {}),
                    issue_handoff_comment_id=cur_handoff,
                )
                if msgs:
                    turn_state["max_comment_seen"] = max(
                        turn_state["max_comment_seen"], max(m.comment_id for m in msgs)
                    )
                text = self._format_context_markdown(
                    role="review",
                    issue=live_issue,
                    pr=live_pr,
                    branch=live_pr.head_ref,
                    round_num=int(cur.get("round", 0)),
                    seen_cursor=int(cur.get("review_seen_comment_id", 0)),
                    messages=msgs,
                    full=bool(req.get("full")),
                )
                return {"ok": True, "output": text}

            if op == "review":
                checked_out = workspace_head_sha(workspace)
                if checked_out != head_sha:
                    return {
                        "ok": False,
                        "error": f"Review workspace HEAD ({checked_out[:12]}) does not match target ({head_sha[:12]}).",
                    }
                verdict = req.get("verdict")
                if verdict == "approve":
                    self._post_control_comment(
                        bucket="issues",
                        task_key=key,
                        role="review",
                        header=f"**[Review Agent · 审查通过]**（提交 `{head_sha[:12]}` · 待人工合并）",
                        body=str(req.get("body") or ""),
                        issue_iid=iid,
                        pr_number=pr.number,
                    )
                    turn_state["acted"] = True

                    def _on_approve(r: dict) -> None:
                        r["review_seen_comment_id"] = turn_state["max_comment_seen"]
                        r["last_reviewed_sha"] = head_sha
                        r["last_known_sha"] = head_sha
                        r["status"] = "approved"
                        r["next_actor"] = "human"

                    self._update_task("issues", key, _on_approve)
                    self._notify(
                        "审查通过，待人工合并",
                        live_pr,
                        str(req.get("body") or ""),
                        mentions=(issue.author,),
                        task_ref=("issues", key),
                        commit_sha=head_sha[:12],
                    )
                    return {"ok": True, "output": f"Approved {self.config.mr_kind} #{pr.number}; waiting for human merge."}

                new_round = int(cur.get("round", 0)) + 1
                hit_limit = new_round >= self.config.max_rounds
                self._post_control_comment(
                    bucket="issues",
                    task_key=key,
                    role="review",
                    header=f"**[Review Agent · 需修改]**（提交 `{head_sha[:12]}` · 第 {new_round}/{self.config.max_rounds} 轮）",
                    body=str(req.get("body") or ""),
                    issue_iid=iid,
                    pr_number=pr.number,
                )
                if hit_limit:
                    self._post_control_comment(
                        bucket="issues",
                        task_key=key,
                        role="system",
                        header="**[Menderbug · 已达轮次上限]**",
                        body=(
                            f"已连续自动交手 {new_round} 轮仍未收敛，已自动挂起防止反复拉锯。"
                            "请维护者在本串直接回复拍板（指示继续按哪些意见修改，或直接人工合并）。"
                        ),
                        issue_iid=iid,
                        pr_number=pr.number,
                    )

                turn_state["acted"] = True

                def _on_changes(r: dict) -> None:
                    r["round"] = new_round
                    r["review_seen_comment_id"] = turn_state["max_comment_seen"]
                    r["last_reviewed_sha"] = head_sha
                    r["last_known_sha"] = head_sha
                    r["status"] = "hold" if hit_limit else "active"
                    r["next_actor"] = "human" if hit_limit else "dev"

                self._update_task("issues", key, _on_changes)
                if hit_limit:
                    self._notify(
                        "已达轮次上限",
                        live_pr,
                        f"第 {new_round} 轮后已挂起，请裁决：\n{req.get('body') or ''}".strip(),
                        mentions=(issue.author,),
                        task_ref=("issues", key),
                        commit_sha=head_sha[:12],
                    )
                    return {"ok": True, "output": f"Max rounds ({new_round}) reached; paused for maintainer decision."}
                return {"ok": True, "output": f"Requested changes on {self.config.mr_kind} #{pr.number}; handed back to Dev Agent."}

            if op == "ask_human":
                if req.get("push"):
                    return {"ok": False, "error": "Review Agent is read-only and cannot use --push."}
                self._post_control_comment(
                    bucket="issues",
                    task_key=key,
                    role="review",
                    header=f"**[Review Agent · 等待人工确认]**（提交 `{head_sha[:12]}`）",
                    body=str(req.get("body") or ""),
                    issue_iid=iid,
                    pr_number=pr.number,
                )
                turn_state["acted"] = True

                def _on_hold(r: dict) -> None:
                    r["review_seen_comment_id"] = turn_state["max_comment_seen"]
                    r["last_known_sha"] = head_sha
                    r["status"] = "hold"
                    r["next_actor"] = "human"

                self._update_task("issues", key, _on_hold)
                self._notify(
                    "Review 请求人工裁决",
                    live_pr,
                    str(req.get("body") or ""),
                    mentions=(issue.author,),
                    task_ref=("issues", key),
                    commit_sha=head_sha[:12],
                )
                return {"ok": True, "output": "Paused and requested human maintainer input."}

            return {"ok": False, "error": f"Action {op!r} is not permitted for Review Agent (read-only)."}

        def check_stale() -> bool:
            live_issue = self.provider.get_issue(iid)
            live_pr = self.provider.get_request(pr.number)
            return (
                live_issue.confidential
                or live_issue.state != "open"
                or not self.provider.is_assigned_to_bot(live_issue.assignees)
                or not self._pr_is_eligible(live_pr)
                or live_pr.head_sha != head_sha
            )

        next_round = int(rec.get("round", 0)) + 1
        prompt = (
            f"请审查 {self.config.mr_kind} #{pr.number}（待审提交 `{head_sha[:12]}`，第 {next_round}/{self.config.max_rounds} 轮）。\n"
            f"请先运行 `python3 {MB_SCRIPT_PATH} context` 获取需求与主控串讨论，核查代码与测试后通过该脚本提交审查结论。"
        )
        outcome = self._run_agent_turn(
            "issues",
            key,
            role="review",
            title=f"[Review] {self.config.path} {self.config.mr_kind} #{pr.number}",
            workspace=workspace,
            prompt=prompt,
            handle_rpc=handle_rpc,
            should_interrupt=check_stale,
        )

        if not turn_state["acted"] and not outcome.interrupted:
            raise CodexRpcError(
                f"Review turn {outcome.turn_id} exited ({outcome.status}) without verdict: {outcome.error or 'no output'}"
            )

        updated = self._get_task("issues", key)
        return updated.get("next_actor") == "dev"

    def _step_standalone_review(self, number: int) -> bool:
        """Review a standalone assigned same-repo PR/MR authored by a trusted user."""
        with self._pr_lock(number):
            return self._step_standalone_review_locked(number)

    def _step_standalone_review_locked(self, number: int) -> bool:
        if self._is_issue_managed_pr(number):
            return False
        key = str(number)
        rec = self._get_task("reviews", key)
        pr = self.provider.get_request(number)
        if self._is_issue_managed_pr(number, pr.head_ref):
            return False

        if pr.state in ("merged", "closed"):
            self.codex.archive_thread(rec.get("review_thread_id"))
            remove_workspace(self.paths.worktrees_dir / f"{self.config.key}-pr-{number}-review", self.paths)

            def _finish(r: dict) -> None:
                _clear_thread_busy(r)
                r.pop("feishu_threads", None)
                r.update(status=pr.state)

            self._update_task("reviews", key, _finish)
            return False

        if not self._pr_is_eligible(pr) or not self.provider.is_trusted_login(pr.author.login):
            return False

        messages = self._collect_control_thread(
            issue=None, pr=pr, agent_comments=rec.get("agent_comments", {})
        )
        human_msgs = [m for m in messages if m.role == "human"]
        latest_human_id = max((m.comment_id for m in human_msgs), default=0)
        seen_human_id = int(rec.get("seen_human_comment_id", 0))

        new_commit = pr.head_sha != rec.get("last_reviewed_sha", "")
        new_human = latest_human_id > seen_human_id
        if not new_commit and not new_human:
            return False

        # If previous attempts on the exact same (head_sha, latest_human_id) failed 3 times, wait for new activity.
        failed_sig = f"{pr.head_sha}:{latest_human_id}"
        if rec.get("failed_signature") == failed_sig and int(rec.get("errors", 0)) >= 3:
            return False

        if not rec.get("acknowledged"):
            self.provider.react_request(number, "eyes")
            self._update_task("reviews", key, lambda r: r.update(acknowledged=True, status="active"))

        head_sha = pr.head_sha
        base_branch = pr.base_ref or self.provider.default_branch

        def record_failure() -> None:
            updated = self._update_task(
                "reviews",
                key,
                lambda r: r.update(
                    failed_signature=failed_sig,
                    errors=(int(r.get("errors", 0)) + 1 if r.get("failed_signature") == failed_sig else 1),
                ),
            )
            if updated["errors"] == 3:
                self._notify(
                    "独立审查异常已挂起",
                    pr,
                    "连续 3 次审查失败，等待新提交或主控串回复。",
                    commit_sha=head_sha[:12],
                )

        try:
            workspace = prepare_review_workspace(
                self.paths,
                self.config.key,
                self.provider.git_remote_url(),
                self.provider.git_auth_header(),
                provider_name=self.config.provider,
                pr_number=number,
                head_sha=head_sha,
                base_branch=base_branch,
                bot_login=self.provider.bot_actor().login,
            )
            turn_state = {
                "acted": False,
                "max_comment_seen": int(rec.get("review_seen_comment_id", 0)),
                "max_human_seen": latest_human_id,
            }

            def handle_rpc(req: dict) -> dict:
                op = req.get("op")
                cur = self._get_task("reviews", key)
                live_pr = self.provider.get_request(number)
                if self._is_issue_managed_pr(number, live_pr.head_ref):
                    return {"ok": False, "error": f"{self.config.mr_kind} #{number} is managed by an Issue task."}
                if not self._pr_is_eligible(live_pr) or not self.provider.is_trusted_login(live_pr.author.login):
                    return {"ok": False, "error": f"{self.config.mr_kind} is no longer open/assigned."}
                if live_pr.head_sha != head_sha:
                    return {
                        "ok": False,
                        "error": f"{self.config.mr_kind} head moved to {live_pr.head_sha[:12]} during review.",
                    }
                if op == "context":
                    msgs = self._collect_control_thread(
                        issue=None, pr=live_pr, agent_comments=cur.get("agent_comments", {})
                    )
                    if msgs:
                        turn_state["max_comment_seen"] = max(
                            turn_state["max_comment_seen"], max(m.comment_id for m in msgs)
                        )
                        human_in_ctx = [m.comment_id for m in msgs if m.role == "human"]
                        if human_in_ctx:
                            turn_state["max_human_seen"] = max(turn_state["max_human_seen"], max(human_in_ctx))
                    text = self._format_context_markdown(
                        role="review",
                        issue=None,
                        pr=live_pr,
                        branch=live_pr.head_ref,
                        round_num=0,
                        seen_cursor=int(cur.get("review_seen_comment_id", 0)),
                        messages=msgs,
                        full=bool(req.get("full")),
                    )
                    return {"ok": True, "output": text}
                if op in ("review", "ask_human"):
                    if req.get("push"):
                        return {"ok": False, "error": "Review Agent is read-only."}
                    checked_out = workspace_head_sha(workspace)
                    if checked_out != head_sha:
                        return {
                            "ok": False,
                            "error": f"Review workspace HEAD ({checked_out[:12]}) does not match target ({head_sha[:12]}).",
                        }
                    verdict = req.get("verdict", "hold")
                    label = (
                        "审查通过"
                        if verdict == "approve"
                        else ("需修改" if verdict == "changes" else "等待人工确认")
                    )
                    self._post_control_comment(
                        bucket="reviews",
                        task_key=key,
                        role="review",
                        header=f"**[Review Agent · {label}]**（提交 `{head_sha[:12]}`）",
                        body=str(req.get("body") or ""),
                        issue_iid=None,
                        pr_number=number,
                    )
                    turn_state["acted"] = True
                    latest_humans = (
                        (Actor(0, human_msgs[-1].author, human_msgs[-1].author_name),) if human_msgs else ()
                    )
                    if op == "ask_human":
                        self._notify(
                            "Review 请求人工裁决",
                            live_pr,
                            str(req.get("body") or ""),
                            mentions=(live_pr.author, *latest_humans),
                            commit_sha=head_sha[:12],
                        )
                    elif verdict == "approve":
                        self._notify(
                            "审查通过，待人工合并",
                            live_pr,
                            str(req.get("body") or ""),
                            mentions=(live_pr.author,),
                            commit_sha=head_sha[:12],
                        )
                    elif verdict == "changes":
                        self._notify(
                            "审查需修改",
                            live_pr,
                            str(req.get("body") or ""),
                            mentions=(live_pr.author,),
                            commit_sha=head_sha[:12],
                        )
                    else:
                        self._notify(
                            "Review 请求人工裁决",
                            live_pr,
                            str(req.get("body") or ""),
                            mentions=(live_pr.author, *latest_humans),
                            commit_sha=head_sha[:12],
                        )
                    return {"ok": True, "output": f"Published {label} on {self.config.mr_kind} #{number}."}
                return {"ok": False, "error": f"Action {op!r} is not permitted for Review Agent."}

            def check_stale() -> bool:
                live_pr = self.provider.get_request(number)
                return (
                    self._is_issue_managed_pr(number, live_pr.head_ref)
                    or not self._pr_is_eligible(live_pr)
                    or not self.provider.is_trusted_login(live_pr.author.login)
                    or live_pr.head_sha != head_sha
                )

            prompt = (
                f"请审查独立指派的 {self.config.mr_kind} #{number}（提交 `{head_sha[:12]}`）。\n"
                f"请先运行 `python3 {MB_SCRIPT_PATH} context` 查看上下文，完成后通过该脚本发布审查结论。"
            )
            outcome = self._run_agent_turn(
                "reviews",
                key,
                role="review",
                title=f"[Review] {self.config.path} {self.config.mr_kind} #{number}",
                workspace=workspace,
                prompt=prompt,
                handle_rpc=handle_rpc,
                should_interrupt=check_stale,
            )
        except CodexThreadBusyError as exc:
            self._record_thread_busy("reviews", key, exc.thread_id, pr)
            return False
        except (CodexRpcError, GitWorkspaceError, ProviderError) as exc:
            log.warning("Standalone review #%d transient failure (%s)", number, self._clean(str(exc)))
            record_failure()
            return False

        if turn_state["acted"]:
            self._update_task(
                "reviews",
                key,
                lambda r: r.update(
                    last_reviewed_sha=head_sha,
                    seen_human_comment_id=turn_state["max_human_seen"],
                    review_seen_comment_id=turn_state["max_comment_seen"],
                    errors=0,
                    failed_signature="",
                ),
            )
        elif not outcome.interrupted:
            log.warning("Standalone review #%d exited without publishing a verdict", number)
            record_failure()
        return False
