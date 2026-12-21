"""Subscribe to GitLab events and reconcile open and recently updated MRs."""

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from websockets.sync.client import connect

from menderbug.paths import DATA
from menderbug.projects import HOST, Failure, is_draft
from menderbug.review import worker

PIPELINES = """subscription {ciPipelineStatusesUpdated(projectId:"gid://gitlab/Project/%d")
    {id source sha mergeRequest {iid}}}"""
DIFF = """subscription {mergeRequestDiffGenerated(issuableId:"gid://gitlab/MergeRequest/%d")
    {... on MergeRequest {iid diffHeadSha}}}"""
MR_SYNC_INTERVAL = 20
ISSUE_SYNC_INTERVAL = 20
HEARTBEAT_INTERVAL = 300


def save(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.replace(path)


def sync_notes(project, iid, mr, source):
    log = logging.getLogger(f"menderbug.{project.id}")
    before = mr["notes"]
    notes = {}
    for note in project.pages(f"/{iid}/notes?order_by=created_at&sort=asc"):
        if note["system"]:
            continue
        notes[str(note["id"])] = {
            "updated": note["updated_at"],
            "author": note["author"]["username"],
            "kind": note.get("type") or "Note",
        }
    if before is not None:
        for key, info in notes.items():
            if before.get(key) == info:
                continue
            event = "COMMENT_EDIT" if key in before else "COMMENT_NEW"
            log.info(
                "%s !%s note=%s author=%s kind=%s updated=%s via=%s",
                event,
                iid,
                key,
                info["author"],
                info["kind"],
                info["updated"],
                source,
            )
        for key in before.keys() - notes.keys():
            log.info("COMMENT_REMOVED !%s note=%s via=%s", iid, key, source)
    else:
        log.info("BASELINE !%s sha=%s comments=%d", iid, mr["sha"], len(notes))
    mr["notes"] = notes


class Listener:
    def __init__(self, ws, project):
        self.project = project
        self.log = logging.getLogger(f"menderbug.{project.id}")
        path = project.state_file
        self.ws = ws
        self.state = json.loads(path.read_text()) if path.exists() else {}
        self.initial = not path.exists()
        self.channels = {}
        self.pending = set()
        self.authenticated = False
        self.ready = False
        self.last_status = time.monotonic()
        self.full_review = (
            project.policy.auto_review and project.policy.review_mrs == "all"
        )
        self.next_sync = 0
        self.next_issue_sync = 0
        self.last_reconcile_log = 0.0
        self.started = datetime.now(UTC)
        self.last_push = None

    def reconcile(self, departed=None):
        # There is no project-wide MR-created subscription. Include the latest
        # revision even for MRs that merged or closed between two scans.
        path = DATA / f"{self.project.id}-sync.json"
        snapshot = json.loads(path.read_text()) if path.exists() else {}
        since = datetime.fromisoformat(snapshot.get("since", self.started.isoformat()))
        cutoff = datetime.now(UTC) - timedelta(seconds=30)
        pending = dict(snapshot.get("pending", []))
        pending.update(snapshot.get("deferred", {}))
        # Keep the original eligibility window for a failed final-version
        # lookup even after the project-wide synchronization cursor advances.
        recent_since = dict(snapshot.get("recent_since", {}))
        provisional = {i: pending.pop(i) for i in recent_since if i in pending}
        pending.update(departed or {})
        updated = []
        if self.full_review:
            updated = list(
                self.project.pages(
                    "?scope=all&state=all&order_by=updated_at&sort=asc&updated_after="
                    + quote(since.isoformat())
                )
            )
        bot = self.project.bot_account() if self.project.policy.auto_review else None
        drafts = {iid for iid, mr in self.state.items() if mr.get("draft")}
        unassigned = {iid for iid, mr in self.state.items() if mr.get("unassigned")}
        # A reconnect can remove a closed draft/unassigned MR from the open-MR cache first.
        previous_drafts = set(snapshot.get("drafts", [])) - self.state.keys()
        previous_unassigned = set(snapshot.get("unassigned", [])) - self.state.keys()
        closed_after_draft = set()
        closed_after_unassigned = set()
        blocked = set()
        closed = set()
        locked = set()
        for row in updated:
            iid = str(row["iid"])
            if is_draft(row):
                drafts.add(iid)
                continue
            if self.project.policy.auto_review and not self.project.is_assigned(
                row, bot=bot
            ):
                unassigned.add(iid)
                continue
            if not self.project.policy.trusted(iid, row.get("sha"), row):
                blocked.add(iid)
                continue
            if row.get("state") in ("closed", "merged"):
                closed.add(iid)
            elif row.get("state") == "locked":
                locked.add(iid)
            if (
                iid in drafts
                or iid in previous_drafts
                or iid in unassigned
                or iid in previous_unassigned
            ):
                # The MR may already be closed and absent from refresh().
                was_draft = iid in drafts or iid in previous_drafts
                drafts.discard(iid)
                unassigned.discard(iid)
                if row.get("state") in ("closed", "merged"):
                    if was_draft:
                        closed_after_draft.add(iid)
                    else:
                        closed_after_unassigned.add(iid)
                pending[iid] = row["sha"]
                continue
            if row.get("state") == "opened":
                # The request may close between this response and refresh().
                # Retain its observed head before advancing the sync cutoff.
                baseline = self.state.get(iid, {}).get("baseline")
                if iid in pending or row["sha"] != baseline:
                    pending[iid] = row["sha"]
                continue
            if iid not in closed and iid not in locked:
                continue
            if iid in pending:
                pending[iid] = row["sha"]
            else:
                recent_since.setdefault(iid, since.isoformat())
                provisional[iid] = row["sha"]
        if self.full_review and (updated or drafts or unassigned):
            self.refresh("reconcile")
        # The open-MR refresh may be newer than the updated-since response.
        for iid, mr in self.state.items():
            drafts.discard(iid)
            unassigned.discard(iid)
            blocked.discard(iid)
            if mr.get("draft"):
                drafts.add(iid)
            elif mr.get("unassigned"):
                unassigned.add(iid)
            elif mr.get("blocked"):
                blocked.add(iid)
            elif iid in pending or mr["sha"] != mr["baseline"]:
                pending[iid] = mr["sha"]
        # An open refresh can supersede the recent closed/locked response.
        # Do not let an unverified version bypass an unchanged open baseline.
        cutoffs = {}
        for iid, head in provisional.items():
            if iid not in self.state and iid not in pending:
                pending[iid] = head
                cutoffs[iid] = recent_since[iid]
        skipped = drafts | unassigned | blocked
        observed = self.state.keys() | {str(row["iid"]) for row in updated}
        versions = worker.VersionChecks()
        state = worker.plan(
            self.project,
            pending,
            observed,
            skipped,
            checkpoint=snapshot,
            closed=closed - self.state.keys(),
            locked=locked - self.state.keys(),
            recent_since=cutoffs,
            versions=versions,
        )
        # Keep in-scope draft/unassigned transitions even if the MR leaves the open list
        # before the first project-wide scan. Only that scan advances "since".
        state["drafts"] = sorted(
            iid
            for iid in drafts | closed_after_draft
            if self.project.policy.allows(iid)
        )
        state["unassigned"] = sorted(
            iid
            for iid in unassigned | closed_after_unassigned
            if self.project.policy.allows(iid)
        )
        if self.full_review:
            state["since"] = max(cutoff, since).isoformat()
        save(path, state)
        from menderbug import sessions
        sessions.sweep(self.project)
        for iid, sha in state["pending"]:
            worker.enqueue(self.project, iid, sha, versions=versions)
        worker.resume_notes(self.project, skipped)
        now = time.monotonic()
        if (
            updated
            or state["pending"]
            or state.get("deferred")
            or now - self.last_reconcile_log >= HEARTBEAT_INTERVAL
        ):
            self.log.info(
                "RECONCILED updated=%d pending=%d deferred=%d",
                len(updated),
                len(state["pending"]),
                len(state.get("deferred", {})),
            )
            self.last_reconcile_log = now
        self.next_sync = now + MR_SYNC_INTERVAL

    def reconcile_issues(self):
        from menderbug.issues import worker as issue_worker

        try:
            issue_worker.scan(self.project)
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            self.log.warning(
                "ISSUE_SCAN_FAILED project=%s reason=%s", self.project.id, reason
            )
        self.next_issue_sync = time.monotonic() + ISSUE_SYNC_INTERVAL

    def subscribe(self, kind, query, iid=None):
        channel = (
            query
            if isinstance(query, dict)
            else {"channel": "GraphqlChannel", "query": query, "variables": {}}
        )
        ident = json.dumps(channel)
        if ident in self.channels:
            return
        self.channels[ident] = (kind, iid)
        self.pending.add(ident)
        self.ws.send(json.dumps({"command": "subscribe", "identifier": ident}))

    def refresh(self, source):
        opened = {
            str(x["iid"]): x for x in self.project.pages("?state=opened&scope=all")
        }
        departed = {}
        for iid in self.state.keys() - opened.keys():
            mr = self.state[iid]
            if (
                mr["sha"] != mr["baseline"]
                and not mr.get("draft")
                and not mr.get("unassigned")
                and not mr.get("blocked")
            ):
                departed[iid] = mr["sha"]
            self.log.info("MR_NO_LONGER_OPEN !%s", iid)
            for ident, (_, target) in list(self.channels.items()):
                if target == iid:
                    self.ws.send(
                        json.dumps({"command": "unsubscribe", "identifier": ident})
                    )
                    self.channels.pop(ident)
                    self.pending.discard(ident)
            del self.state[iid]
        for iid, row in opened.items():
            if iid not in self.state:
                self.state[iid] = {
                    "sha": row["sha"],
                    "notes": None if self.initial else {},
                    "baseline": row["sha"] if self.initial else None,
                }
                if not self.initial:
                    self.log.info(
                        "MR_NEW !%s sha=%s draft=%s via=%s",
                        iid,
                        row["sha"],
                        is_draft(row),
                        source,
                    )
            self.head(iid, row, source)
            self.subscribe("diff", DIFF % row["id"], iid)
            self.subscribe(
                "notes",
                {
                    "channel": "Noteable::NotesChannel",
                    "project_id": self.project.id,
                    "noteable_type": "merge_request",
                    "noteable_id": row["id"],
                },
                iid,
            )
        self.initial = False
        if self.project.policy.auto_review and not self.full_review:
            # A diff may have arrived just before this MR left the open list.
            self.reconcile(departed)
        save(self.project.state_file, self.state)

    def head(self, iid, row, source):
        mr = self.state[iid]
        sha = row["sha"]
        old = mr["sha"]
        was_draft = mr.get("draft", False)
        was_unassigned = mr.pop("unassigned", False)
        was_blocked = mr.pop("blocked", False)
        mr["draft"] = is_draft(row)
        assigned = (
            self.project.is_assigned(row)
            if self.project.policy.auto_review
            else True
        )
        if sha and sha != old:
            self.log.info(
                "HEAD_CHANGED !%s old=%s sha=%s via=%s", iid, old, sha, source
            )
            mr["sha"] = sha
            mr["baseline"] = None
        if mr["draft"]:
            worker.jobs.discard(self.project, iid)
            if not was_draft or sha != old:
                self.log.info("DRAFT_SKIPPED !%s sha=%s", iid, sha)
            return
        if not assigned:
            mr["unassigned"] = True
            worker.jobs.discard(self.project, iid)
            if not was_unassigned or sha != old:
                self.log.info("UNASSIGNED_SKIPPED !%s sha=%s", iid, sha)
            return
        if not self.project.policy.trusted(iid, sha, row):
            mr["blocked"] = True
            worker.jobs.discard(self.project, iid)
            if not was_blocked or sha != old:
                self.log.info("SOURCE_SKIPPED !%s sha=%s", iid, sha)
            return
        if was_draft:
            self.log.info("MR_READY !%s sha=%s", iid, sha)
        elif was_unassigned:
            self.log.info("MR_ASSIGNED !%s sha=%s", iid, sha)
        if (
            was_draft
            or was_unassigned
            or was_blocked
            or self.project.policy.fork_approvals.get(iid) == sha
        ):
            mr["baseline"] = None
        if not self.project.policy.allows(iid):
            mr["baseline"] = sha
        elif (
            sha != mr["baseline"]
            and source != "reconcile"
            and (
                sha != old
                or was_draft
                or was_unassigned
                or was_blocked
                or source == "pipeline"
            )
        ):
            self.next_sync = 0

    def handle(self, frame):
        typ = frame.get("type")
        if typ == "ping":
            return
        if typ == "disconnect":
            raise Failure("server disconnected")
        ident = frame.get("identifier")
        if ident not in self.channels:
            return
        kind, iid = self.channels[ident]
        if typ == "reject_subscription":
            raise Failure(f"rejected {kind} {iid}")
        confirmed = typ == "confirm_subscription"
        if confirmed:
            self.pending.discard(ident)
            self.log.info("SUBSCRIBED channel=%s mr=%s", kind, iid or "-")
        msg = frame.get("message") or {}
        result = msg.get("result") or {}
        if msg.get("errors") or result.get("errors"):
            raise Failure(f"GraphQL error {kind} {iid}")
        data = result.get("data") or {}
        if kind == "auth" and not confirmed:
            if (
                not data.get("currentUser")
                or (data.get("project") or {}).get("id")
                != f"gid://gitlab/Project/{self.project.id}"
            ):
                raise Failure("authentication or project access failed")
            self.authenticated = True
            if self.project.policy.auto_review or not self.project.policy.auto_issues:
                self.subscribe("pipelines", PIPELINES % self.project.id)
        elif kind == "pipelines":
            if confirmed:
                self.refresh("connect")
            else:
                pipeline = data.get("ciPipelineStatusesUpdated") or {}
                if (
                    self.full_review
                    and pipeline.get("source") == "push"
                    and pipeline.get("sha") != self.last_push
                ):
                    self.last_push = pipeline.get("sha")
                    self.next_sync = min(self.next_sync, time.monotonic() + 20)
                if pipeline.get("source") == "merge_request_event":
                    target = str((pipeline.get("mergeRequest") or {}).get("iid") or "")
                    if target not in self.state or self.state[target][
                        "sha"
                    ] != pipeline.get("sha"):
                        self.refresh("pipeline")
        elif kind == "notes":
            if not confirmed:
                self.log.info("NOTES_SIGNAL !%s", iid)
            sync_notes(
                self.project, iid, self.state[iid], "sync" if confirmed else "notes"
            )
            if not confirmed and self.project.policy.auto_review:
                # Assignment and status updates emit system notes over NotesChannel immediately.
                row = self.project.get(f"/{iid}")
                if row["state"] != "opened":
                    self.refresh("closed")
                    return
                self.head(iid, row, "notes")
            save(self.project.state_file, self.state)
        elif kind == "diff":
            # Re-read the current head to close the subscription race and ignore stale frames.
            if not confirmed:
                self.log.info("DIFF_SIGNAL !%s", iid)
            row = self.project.get(f"/{iid}")
            if row["state"] != "opened":
                self.refresh("closed")
            else:
                self.head(iid, row, "sync" if confirmed else "diff")
                save(self.project.state_file, self.state)

    def run(self, ready):
        if json.loads(self.ws.recv(timeout=10)).get("type") != "welcome":
            raise Failure("expected Action Cable welcome")
        self.subscribe(
            "auth",
            "query {currentUser {id} project(fullPath:"
            + json.dumps(self.project.policy.path)
            + "){id}}",
        )
        waiting = 0.0
        while True:
            # Count socket wait time only. GitLab GETs during setup may take longer than the handshake.
            before = time.monotonic()
            frame = json.loads(self.ws.recv(timeout=30))
            waiting += time.monotonic() - before
            self.handle(frame)
            if not self.pending or frame.get("type") == "confirm_subscription":
                waiting = 0.0
            now = time.monotonic()
            if waiting > 90 or (not self.authenticated and now - self.last_status > 20):
                raise Failure("subscription handshake timed out")
            if (
                self.project.policy.auto_review
                and self.authenticated
                and not self.pending
                and now >= self.next_sync
            ):
                if self.full_review:
                    self.reconcile()
                else:
                    # A status-only change need not produce a diff or pipeline event.
                    self.refresh("status")
                    self.next_sync = now + MR_SYNC_INTERVAL
            if (
                self.project.policy.auto_issues
                and self.authenticated
                and not self.pending
                and now >= self.next_issue_sync
            ):
                self.reconcile_issues()
            if (
                self.authenticated
                and not self.pending
                and (not self.ready or now - self.last_status >= 900)
            ):
                self.log.info(
                    "%s project=%s mrs=%s subscriptions=%d",
                    "ALIVE" if self.ready else "READY",
                    self.project.id,
                    ",".join(sorted(self.state, key=int)),
                    len(self.channels) - 1,
                )
                self.last_status = now
                self.ready = True
            if self.ready and not self.pending:
                ready[self.project.policy.label] = time.monotonic()


def listen(project, ready):
    with connect(
        "wss://" + HOST + "/-/cable",
        origin="https://" + HOST,
        subprotocols=["actioncable-v1-json"],
        proxy=None,
        additional_headers={"Authorization": "Bearer " + project.token},
        open_timeout=12,
        ping_interval=None,  # Action Cable already sends heartbeats monitored by recv().
        close_timeout=3,
    ) as ws:
        Listener(ws, project).run(ready)
