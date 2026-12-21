"""One local, context-aware Codex review per authorized project, MR and head."""

import hashlib
import logging
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import PurePosixPath

from menderbug.paths import REPORTS
from menderbug.projects import Failure, is_draft
from menderbug.publication import delivery, feishu
from menderbug.publication.notes import preferred
from menderbug.review import acceptance, admission, checks, discussions
from menderbug.review.codex import (
    AGENT_PATCH_PREVIEW_LIMIT,
    EFFORT,
    SKILL_REV,
    ReviewError,
    run_agent_codex,
    run_codex,
)
from menderbug.review.context import STATIC_DIFF_LIMIT, Snapshot

log = logging.getLogger("menderbug")
ACK_EMOJI = "eyes"
jobs = admission.ReviewQueue()


def _valid_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value)


def comparison_versions(project, iid, sha, path):
    versions = list(project.versions(iid, sha))
    for row in versions:
        if (
            not isinstance(row, dict)
            or not re.fullmatch(r"[0-9]+", str(row.get("id")))
            or not _valid_sha(row.get("head_commit_sha"))
        ):
            raise ReviewError("invalid_review_version")
    versions.sort(key=lambda v: int(v["id"]), reverse=True)
    current = next((v for v in versions if v["head_commit_sha"] == sha), None)
    if not current or not _valid_sha(current.get("base_commit_sha")):
        raise ReviewError("version_not_ready")
    earlier = []
    for v in versions:
        old = v["head_commit_sha"]
        if int(v["id"]) >= int(current["id"]) or old == sha:
            continue
        report = preferred(path.parent / f"{old}.md")
        if report.is_file() and report.stat().st_size:
            if not _valid_sha(v.get("base_commit_sha")):
                raise ReviewError("version_not_ready")
            earlier.append((v, report))
    return current, earlier


def history(project, iid, sha, path):
    current, earlier = comparison_versions(project, iid, sha, path)
    issues = {}
    for version, current_report in reversed(earlier):
        # Rechecking the same SHA cannot prove that older findings were fixed.
        archived = current_report.with_suffix(".static.md")
        for prefix, report in (("S", archived), ("V", current_report)):
            if not report.is_file():
                continue
            body = report.read_text()
            # Existing Markdown reports predate the structured finding IDs.
            for index, part in enumerate(re.split(r"(?m)^### ", body)[1:], 1):
                heading, _, details = part.partition("\n")
                match = re.match(
                    r"(?:\d+\. )?\[(P[0-3])\] (?:\[([VS]\d+-\d+)\] )?(.+)", heading
                )
                if not match:
                    continue
                key = f"{prefix}{version['id']}-{index}"
                if prefix == "V" and match[2]:
                    key = match[2]
                issues[key] = {
                    "title": match[3],
                    "evidence": details.split("\n## ")[0].strip()[:800],
                }
    return current, earlier[0][0] if earlier else None, issues


def render(result, known, changed, version_id):
    titles = {
        re.sub(r"\W", "", item["title"]).lower(): key for key, item in known.items()
    }
    seen = set()
    sections = {"新增": [], "变化": []}
    for number, item in enumerate(result["issues"], 1):
        status = item["status"]
        title = " ".join(item["title"].split())
        ident = item["id"]
        normalized = re.sub(r"\W", "", title).lower()
        name = item["file"]
        if status == "unchanged" or name not in changed or not normalized:
            continue
        if status == "new":
            if ident in known or normalized in titles:
                continue
            ident = f"V{version_id}-{number}"
            titles[normalized] = ident
            label = "新增"
        else:
            if ident not in known:
                continue
            label = {"fixed": "已修复", "worse": "风险加重", "regressed": "复发"}[
                status
            ]
            title = known[ident]["title"]
        if ident in seen:
            continue
        seen.add(ident)
        section = "新增" if status == "new" else "变化"
        detail = " ".join(item["detail"].split())
        side = "（删除行）" if item.get("side") == "old" else ""
        sections[section].append(
            f"### [{item['priority']}] [{ident}] {title}\n\n"
            f"**{label}** · `{name}:{item['line']}`{side}\n\n{detail}"
        )
    new = "\n\n".join(sections["新增"]) or "未发现有充分证据的新增问题。"
    updates = "\n\n".join(sections["变化"]) or "没有确认的状态变化。"
    return f"## 新增问题\n\n{new}\n\n## 历史问题变化\n\n{updates}\n\n## 总体评估与验证边界\n\n{result['limits']}"


def read_report(path):
    cached = preferred(path)
    return cached.read_text() if cached.is_file() else ""


def managed_request(project, iid, sha=None):
    if not project.policy.auto_issues:
        return False
    from menderbug.issues.worker import load_state

    row = None
    for rec in load_state(project)["issues"].values():
        if rec.get("cycle") and rec.get("pr_number") == str(iid):
            return True
        origin = rec.get("origin") or {}
        if not origin.get("creating") or (sha is not None and rec.get("commit_sha") != sha):
            continue
        if row is None:
            row = project.pull(iid)
        if (project.policy.author_id(row) == origin["bot_id"]
                and project.request_source(row) == (
                    project.policy.project_id, rec["branch"], rec["default_branch"])
                and project.policy.request_head(row) == rec["commit_sha"]
                and origin["marker"] in (row.get("body") or row.get("description") or "")):
            # A local delivery intent may be waiting for creation read-back.
            # Defer ordinary review, without granting write access.
            return True
    return False


def _rate_limited(exc):
    return bool(getattr(exc, "retry_seconds", 0)) or str(exc) == "gitlab_http_429"


class VersionChecks:
    """Share only comparison keys and rate limits for one scan of one project."""

    def __init__(self):
        self.limited = False
        self._keys = {}

    def blocked(self, project, iid, sha, path):
        if path not in self._keys:
            if self.limited:
                return True
            version, earlier = comparison_versions(project, iid, sha, path)
            start, _ = review_range(version, earlier[0][0] if earlier else None)
            self._keys[path] = static_key(version, start)
        # A worker may have updated this marker after planning.
        return path.with_suffix(".oversize").read_text() == self._keys[path]


def inspect_report(
    project, iid, sha, *, current=True, recovery=False, closed=False, since=None, versions=None
):
    """Keep an unreadable report intact for retry without stopping a scan."""
    versions = versions or VersionChecks()
    path = report_path(project, iid, sha)
    try:
        if closed:
            if path.with_suffix(".oversize").is_file():
                return "skip"
            if since is not None:
                if versions.limited:
                    return "deferred"
                if not project.recent_version(iid, sha, since):
                    return "skip"
        if managed_request(project, iid, sha):
            return "skip"
        if recovery:
            if (
                not project.policy.publishes(iid)
                or not path.with_suffix(".pending.md").is_file()
                or path.with_suffix(".sent.md").is_file()
            ):
                return "skip"
        else:
            status = work_status(project, iid, sha, current=current, versions=versions)
            if status != "ready":
                return status
        read_report(path)
        return "ready"
    except (Failure, ReviewError, OSError, ValueError, TypeError, KeyError, AttributeError,
            OverflowError, RecursionError) as exc:
        log.warning(
            "REVIEW_INSPECTION_DEFERRED project=%s mr=%s sha=%s reason=%s",
            project.id,
            iid,
            sha,
            type(exc).__name__,
        )
        if _rate_limited(exc):
            versions.limited = True
        return "deferred"


def _redact_verification_run(run):
    from menderbug.issues import agent

    cleaned = {
        key: value
        for key, value in run.items()
        if key not in ("runs", "comparison")
    }
    if "runs" in run:
        cleaned["runs"] = [
            {
                "command": agent.redact_sensitive(str(step.get("command") or ""))[:200],
                "exit": step.get("exit", 1),
                "seconds": step.get("seconds", 0),
                "output": agent.redact_sensitive(str(step.get("output") or ""))[-4000:],
            }
            for step in (run.get("runs") or [])
        ]
    if isinstance(run.get("comparison"), dict):
        cleaned["comparison"] = _redact_verification_run(run["comparison"])
    return cleaned


def _collect_base_rules(repo, base_sha, changed):
    from menderbug.issues import agent

    base_files = repo.files(base_sha)
    candidates = {
        str(parent / "AGENTS.md")
        for file_path in changed
        for parent in PurePosixPath(file_path).parents
    }
    rules = {}
    budget = 30000
    for name in sorted(candidates, key=lambda n: (n.count("/"), n)):
        if budget <= 0 or name not in base_files:
            continue
        text = repo.read(base_sha, name)
        if not text:
            continue
        cleaned = agent.redact_sensitive(text)[: min(15000, budget)]
        rules[f"base/{name}"] = cleaned
        budget -= len(cleaned)
    return rules


def _agent_review_context(project, repo, sha):
    from menderbug.issues import agent

    digest = None
    commands = []
    try:
        profile = checks.local_checks(project.id) if checks.CONFIG.is_file() else None
    except (OSError, ValueError):
        profile = None
    if profile:
        commands = [
            agent.redact_sensitive(c)[:200] for c in profile.get("commands") or []
        ]
        if profile.get("use_uv_lock") and repo.git(
            "ls-tree", sha, "--", "uv.lock"
        ).startswith(("100644 ", "100755 ")):
            lock_bytes = repo.git("show", f"{sha}:uv.lock").encode("utf-8")
            digest = hashlib.sha256(lock_bytes).hexdigest()
    return digest, commands


def review_range(version, previous):
    base = version["base_commit_sha"]
    start = base
    mode = "首次全量"
    if previous:
        if previous["base_commit_sha"] == base:
            start = previous["head_commit_sha"]
            mode = "增量"
        else:
            mode = "合并基准变更，重新全量核对"
    return start, mode


def static_key(version, start):
    return f"{version['base_commit_sha']} {start} {STATIC_DIFF_LIMIT}"


def review(project, iid, sha, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if "## Docker 验证" in read_report(path):
        return
    if path.is_file():
        backup = path.with_suffix(".static.md")
        if not backup.exists():
            backup.write_bytes(path.read_bytes())
    label = project.policy.title(iid)
    version, previous, known = history(project, iid, sha, path)
    base = version["base_commit_sha"]
    start, mode = review_range(version, previous)
    platform = project.policy.platform
    is_fork = str(iid) in project.policy.fork_approvals
    use_agent = project.policy.review_mode == "agent" and not is_fork
    marker = path.with_suffix(".oversize")
    # The base or previous reviewed revision can change while this head waits.
    # Check the actual range before fetching objects or generating a static diff.
    if not use_agent and marker.is_file() and marker.read_text() == static_key(version, start):
        raise Failure("static_diff_too_large")
    repo = Snapshot(project, base, start, sha)
    try:
        changed, patch = repo.changes(
            start, sha, preview=AGENT_PATCH_PREVIEW_LIMIT if use_agent else None
        )
    except Failure as exc:
        if str(exc) == "static_diff_too_large" and not use_agent:
            marker.write_text(static_key(version, start))
        raise
    marker.unlink(missing_ok=True)
    binary = (
        repo.has_binary(start, sha)
        if use_agent and len(patch) > AGENT_PATCH_PREVIEW_LIMIT
        else "Binary files " in patch
    )
    if project.policy.review_mode == "agent" and is_fork:
        log.info("REVIEW_AGENT_FORK_FALLBACK %s sha=%s", label, sha)
    docs, omitted = ({}, []) if use_agent else repo.context(base, sha, changed)
    effective_mode = "agent" if use_agent else "static"
    project.require_head(iid, sha)
    acknowledge_review(project, iid, sha)
    log.info(
        "REVIEW_START %s sha=%s mode=%s review_mode=%s from=%s files=%d context=%d history=%d",
        label,
        sha,
        mode,
        effective_mode,
        start,
        len(changed),
        len(docs),
        len(known),
    )
    # A fork grant covers one head. Never execute an earlier fork revision
    # when a failed check needs a comparison against a known baseline.
    comparison = base if project.policy.fork_approvals.get(iid) == sha else start
    proof = checks.evidence(
        repo,
        project.id,
        sha,
        comparison,
        before_send=lambda: project.require_head(iid, sha),
    )
    log.info("DOCKER_CHECKS %s sha=%s status=%s", label, sha, proof["status"])
    verification = proof.copy()
    if "comparison" in proof:
        verification["comparison"] = proof["comparison"].copy()
    for run in (verification, verification.get("comparison")):
        if run and run["status"] in ("环境不可用", "基线验证不可用"):
            reason = run.pop("reason", run["status"])
            log.error(
                "CHECKS_UNAVAILABLE %s sha=%s reason=%s", label, run["sha"], reason
            )
    discussion_header = ""
    if changed:
        # Docker checks may finish long after the job was dequeued.
        request = project.require_head(iid, sha)
        discussion = discussions.collect(project, iid, request)
        if use_agent:
            digest, check_commands = _agent_review_context(project, repo, sha)
            patch_truncated = len(patch) > AGENT_PATCH_PREVIEW_LIMIT
            agent_data = {
                "verification": _redact_verification_run(verification),
                "mr": label,
                "mode": mode,
                "base_sha": base,
                "start_sha": start,
                "head_sha": sha,
                "cards_dir": project.policy.cards_dir,
                "base_rules": _collect_base_rules(repo, base, changed),
                "changed": changed,
                "patch": patch[:AGENT_PATCH_PREVIEW_LIMIT],
                "patch_truncated": patch_truncated,
                "history": known,
                "discussion": discussion,
            }
            if check_commands:
                agent_data["check_commands"] = check_commands
            result = run_agent_codex(
                repo,
                project.id,
                base,
                start,
                sha,
                digest,
                agent_data,
                iid=iid,
                before_send=lambda: project.require_head(iid, sha),
            )
            engine = (
                f"OpenAI Codex review-agent · {SKILL_REV[:12]} · "
                f"effort={EFFORT} · mode=agent"
            )
            refs_line = "容器内完整工作区自由检索 (refs/review/base..head)"
        else:
            data = {
                "verification": verification,
                "mr": label,
                "mode": mode,
                "changed": changed,
                "patch": patch,
                "context": docs,
                "limited_context": omitted,
                "history": known,
                "head_sha": sha,
                "discussion": discussion,
            }
            project.require_head(iid, sha)
            result = run_codex(
                data,
                session=None if is_fork else (project.id, "review", iid),
                guard=lambda: project.require_head(iid, sha),
            )
            engine = f"OpenAI Codex review-agent · {SKILL_REV[:12]} · effort={EFFORT}"
            refs_line = ", ".join(docs) or "无"
        body = render(result, known, changed, version["id"])
        discussion_header = discussions.report_header(discussion, result)
    else:
        if previous:
            old = previous["head_commit_sha"]
            prior = read_report(path.parent / f"{old}.md").partition("\n- 参考文件 ")[0]
            prior = prior.partition("\n\n## ")[0]
            discussion_header = "".join(
                line + "\n" for line in prior.splitlines()
                if line.startswith(("- 待核实讨论 ", "- 讨论范围 "))
            )
        engine = "无净变化，未调用模型"
        body = "两个提交间无文件净变化，未调用模型。"
        refs_line = "无" if use_agent else (", ".join(docs) or "无")
    kind = "PR" if platform == "GitHub" else "MR"
    header = (
        f"# {label} · {sha[:12]}\n\n"
        f"- 生成时间 {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
        f"- {mode} · {platform} 版本 {version['id']} · {len(changed)} 个文件\n"
        f"- 比较 `{start}` → `{sha}`，{kind} 基准 `{base}`\n"
        f"- 审查方式 {engine}\n"
        f"- 关联历史问题 {len(known)} 项。Docker 验证{proof['status']}。\n"
        f"{discussion_header}"
        f"- 参考文件 {refs_line}\n"
    )
    if omitted:
        header += f"- 受上下文长度限制，截取或略过 {', '.join(omitted)}\n"
    if binary:
        header += "- 二进制文件未做内容审查。\n"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(header + "\n" + body + "\n\n" + checks.section(proof) + "\n")
    tmp.replace(path)
    log.info("REVIEW_DONE %s sha=%s report=%s", label, sha, path)


def report_path(project, iid, sha):
    return REPORTS / str(project.id) / f"mr-{int(iid)}" / f"{sha}.md"


def acknowledge_review(project, iid, sha):
    """Verify live PR/MR eligibility and post an idempotent eyes pickup reaction."""
    path = report_path(project, iid, sha)
    ack = path.with_suffix(".ack")
    if ack.is_file() or preferred(path).is_file() or path.with_suffix(".sent.md").is_file():
        return False
    react = getattr(project, "react_request", None)
    if not callable(react):
        return False
    try:
        reacted = react(iid, ACK_EMOJI, expected_sha=sha)
    except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, Failure) and str(exc) in (
            "stale_or_closed_mr",
            "draft_mr",
            "unassigned_mr",
            "superseded_head",
            "untrusted_source",
        ):
            return False
        log.warning(
            "REVIEW_ACK_FAILED project=%s mr=%s sha=%s reason=%s",
            project.id,
            iid,
            sha,
            exc if isinstance(exc, Failure) else type(exc).__name__,
        )
        return False
    if not reacted:
        return False
    try:
        ack.parent.mkdir(parents=True, exist_ok=True)
        tmp = ack.with_suffix(".ack.tmp")
        tmp.write_text(f"{ACK_EMOJI}\n", encoding="utf-8")
        tmp.replace(ack)
    except OSError:
        pass
    log.info(
        "REVIEW_ACK project=%s mr=%s sha=%s emoji=%s",
        project.id,
        iid,
        sha,
        ACK_EMOJI,
    )
    return True


def needs_work(project, iid, sha, *, current=True):
    return work_status(project, iid, sha, current=current) == "ready"


def work_status(project, iid, sha, *, current, versions=None):
    """Keep blocked comparisons in the scan checkpoint without taking queue slots."""
    path = report_path(project, iid, sha)
    policy = project.policy
    if (
        current
        and policy.notifies_feishu(iid)
        and path.with_suffix(".feishu.deferred").is_file()
        and not path.with_suffix(".feishu.json").is_file()
    ):
        return "ready"
    if path.with_suffix(".sent.md").is_file():
        return "skip"
    marker = path.with_suffix(".oversize")
    if marker.is_file() and (
        policy.review_mode != "agent" or str(iid) in policy.fork_approvals
    ):
        if (versions or VersionChecks()).blocked(project, iid, sha, path):
            return "deferred"
    if not preferred(path).is_file():
        return "ready"
    if policy.provider != "github" or not current:
        return "skip"
    publish = (
        policy.publish == "queue" or policy.publishes(iid)
    ) and not path.with_suffix(".pending.md").is_file()
    return "ready" if publish else "skip"


def recheck_missing(project, pending, observed, skipped, after, terminal, locked, versions):
    # Most of these requests have already closed. Limit detail requests per
    # scan and remember progress even if the provider asks us to back off.
    missing = sorted(pending.keys() - observed, key=lambda i: (int(i) <= after, int(i)))
    unchecked = {iid: pending[iid] for iid in missing}
    for iid in missing[: project.policy.queue_limit]:
        after = int(iid)
        try:
            row = project.pull(iid)
            closed = (
                row["state"] in ("closed", "merged")
                or row.get("merged_at")
                or row.get("merged") is True
            )
            if project.policy.provider == "gitlab" and row["state"] == "locked":
                locked.add(iid)
            elif not closed and row["state"] != project.policy.open_state:
                raise Failure("unknown_request_state")
            head = project.policy.request_head(row)
            # GitLab can close between scans after one last push. Only the
            # actual final head matters, not the previous deferred revision.
            if closed:
                if project.policy.provider == "github" or not _valid_sha(head):
                    unchecked.pop(iid)
                    skipped.add(iid)
                    continue
                terminal.add(iid)
            if not _valid_sha(head):
                raise Failure("invalid_request_head")
            allowed = (
                not is_draft(row)
                and project.is_assigned(row)
                and project.policy.trusted(iid, head, row)
            )
        except (Failure, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if isinstance(exc, Failure) and str(exc) in (
                "github_http_404",
                "gitlab_http_404",
            ):
                unchecked.pop(iid)
                skipped.add(iid)
                continue
            log.warning(
                "RECHECK_DEFERRED project=%s mr=%s reason=%s",
                project.id,
                iid,
                str(exc) if isinstance(exc, Failure) else type(exc).__name__,
            )
            if _rate_limited(exc):
                versions.limited = True
                break
            continue
        unchecked.pop(iid)
        if allowed:
            pending[iid] = head
        else:
            skipped.add(iid)
    return unchecked, after


def plan(
    project, pending, observed, skipped, *, checkpoint, closed=(), locked=(),
    recent_since=None, versions=None,
):
    """Build the next checkpoint, including a bounded batch for the worker."""
    pending = {i: h for i, h in pending.items() if project.policy.allows(i)}
    terminal = set(closed)
    locked = set(locked)
    cutoffs = recent_since or {}
    versions = versions or VersionChecks()
    unchecked, after = recheck_missing(
        project, pending, observed, skipped, checkpoint.get("recheck_after", 0),
        terminal, locked, versions,
    )
    for iid in skipped:
        jobs.discard(project, iid, ordinary_only=True)
    candidates, blocked = [], {}
    for iid, sha in pending.items():
        if iid in skipped or iid in unchecked or not sha:
            continue
        # A GitLab merge lock is transient. Keep the observed head and
        # original eligibility window without reviewing it mid-transition.
        status = "deferred" if iid in locked else inspect_report(
            project, iid, sha, current=iid in observed, closed=iid in terminal,
            since=cutoffs.get(iid), versions=versions,
        )
        if status != "ready":
            jobs.discard(project, iid, ordinary_only=True)
            if status == "deferred":
                blocked[iid] = sha
            continue
        candidates.append([iid, sha])
    waiting, deferred = jobs.batch(
        project, candidates, unchecked, checkpoint.get("pending", ())
    )
    state = {"pending": waiting}
    if unchecked:
        skipped.update(unchecked)
        state["recheck_after"] = after
        deferred.update(unchecked)
    deferred.update(blocked)
    if deferred:
        state["deferred"] = deferred
    unresolved = {
        iid: cutoff for iid, cutoff in cutoffs.items()
        if iid in unchecked or (iid in blocked and (iid in terminal or iid in locked))
    }
    if unresolved:
        state["recent_since"] = unresolved
    # Pause pending notes too, but retain the locked head for the next scan.
    skipped.update(locked)
    return state


def enqueue(project, iid, sha, *, recovery=False, versions=None):
    iid = str(iid)
    if (
        not re.fullmatch("[1-9][0-9]*", iid)
        or not project.policy.allows(iid)
        or not isinstance(sha, str)
        or not re.fullmatch("[a-f0-9]{40}", sha)
    ):
        return
    path = report_path(project, iid, sha)
    status = inspect_report(project, iid, sha, recovery=recovery, versions=versions)
    if status != "ready":
        if not recovery:
            jobs.discard(project, iid, ordinary_only=True)
        return
    accepted = jobs.submit(project, iid, sha, path, recovery=recovery)
    if accepted and not recovery:
        acknowledge_review(project, iid, sha)


def resume_notes(project, skipped):
    if not project.policy.publish or project.policy.publish == "queue":
        return
    for path in (REPORTS / str(project.id)).glob("mr-*/*.pending.md"):
        iid = path.parent.name.removeprefix("mr-")
        if iid.isdecimal() and iid not in skipped and project.policy.publishes(iid):
            enqueue(project, iid, path.name.removesuffix(".pending.md"), recovery=True)


def worker():
    while True:
        checks.check_broker()
        project, iid, sha, path = jobs.get()
        checks.check_broker()
        try:
            if isinstance(path, acceptance.Job):
                try:
                    path.run(project, iid, sha)
                except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
                    log.error("ACCEPTANCE_FAILED project=%s request=%s reason=%s",
                              project.id, iid, type(exc).__name__)
                continue
            for attempt in range(1, 4):
                retry_delay = 0
                step = "REVIEW"
                try:
                    if managed_request(project, iid, sha):
                        break
                    # The author can switch back to draft while a job is waiting or retrying.
                    project.require_head(iid, sha)
                    review(project, iid, sha, path)
                    if managed_request(project, iid, sha):
                        break
                    comment_url = None
                    can_notify = True
                    if project.policy.publish == "queue" or project.policy.publishes(iid):
                        step = "NOTE"
                        comment_url = delivery.publish(project, iid, sha, path)
                        if (
                            project.policy.publishes(iid)
                            and not path.with_suffix(".sent.md").is_file()
                        ):
                            can_notify = False
                    if can_notify and project.policy.notifies_feishu(iid):
                        step = "FEISHU"
                        feishu.notify(project, iid, sha, path, comment_url=comment_url)
                    break
                except (
                    Failure,
                    OSError,
                    subprocess.SubprocessError,
                    ReviewError,
                    ValueError,
                    KeyError,
                    TypeError,
                ) as exc:
                    reason = (
                        str(exc)
                        if isinstance(exc, (ReviewError, Failure))
                        else type(exc).__name__
                    )
                    if reason == "static_diff_too_large":
                        log.error("REVIEW_OVERSIZE %s sha=%s", project.policy.title(iid), sha)
                        break
                    if reason == "draft_mr":
                        log.info("DRAFT_SKIPPED %s sha=%s", project.policy.title(iid), sha)
                        break
                    if reason == "unassigned_mr":
                        log.info(
                            "UNASSIGNED_SKIPPED %s sha=%s",
                            project.policy.title(iid),
                            sha,
                        )
                        break
                    if reason in ("untrusted_source", "superseded_head"):
                        if reason == "superseded_head":
                            pending = path.with_suffix(".pending.md")
                            try:
                                if pending.is_file():
                                    pending.replace(path.with_suffix(".stale.md"))
                            except OSError:
                                log.error(
                                    "NOTE_STALE_FAILED %s sha=%s",
                                    project.policy.title(iid),
                                    sha,
                                )
                        log.info(
                            "REVIEW_DEFERRED %s sha=%s reason=%s",
                            project.policy.title(iid),
                            sha,
                            reason,
                        )
                        break
                    if step == "NOTE":
                        log.error(
                            "NOTE_%s project=%s mr=%s sha=%s reason=%s",
                            "PENDING"
                            if path.with_suffix(".pending.md").exists()
                            else "FAILED",
                            project.id,
                            iid,
                            sha,
                            reason,
                        )
                        break
                    if step == "FEISHU":
                        log.error(
                            "FEISHU_FAILED project=%s mr=%s sha=%s reason=%s",
                            project.id,
                            iid,
                            sha,
                            reason,
                        )
                        break
                    if getattr(exc, "retry_seconds", 0):
                        log.warning(
                            "REVIEW_DEFERRED %s sha=%s reason=%s",
                            project.policy.title(iid),
                            sha,
                            reason,
                        )
                        break
                    log.log(
                        logging.WARNING if attempt < 3 else logging.ERROR,
                        "REVIEW_%s %s sha=%s attempt=%d reason=%s",
                        "RETRY" if attempt < 3 else "FAILED",
                        project.policy.title(iid),
                        sha,
                        attempt,
                        reason,
                    )
                    if attempt < 3:
                        retry_delay = 10 * attempt
                if retry_delay:
                    time.sleep(retry_delay)
        finally:
            jobs.task_done(project, iid)


def start():
    REPORTS.mkdir(parents=True, exist_ok=True)
    threads = [
        threading.Thread(target=worker, daemon=True, name=f"review-{index}")
        for index in range(admission.REVIEW_WORKERS)
    ]
    for thread in threads:
        thread.start()
    log.info("REVIEW_WORKERS_STARTED count=%d", len(threads))
    return threads
