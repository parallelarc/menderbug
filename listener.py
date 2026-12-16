"""GitLab and GitHub event listeners for configured projects."""

import argparse
import fcntl
import json
import logging
import os
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

import checks
import github_hooks
import review
from projects import DATA, HOST, Failure, bot_token, glab, is_draft, load

LOG = Path.home() / "Library/Logs/gitlab-review-bot/events.log"
PIPELINES = """subscription {ciPipelineStatusesUpdated(projectId:"gid://gitlab/Project/%d")
    {id source sha mergeRequest {iid}}}"""
DIFF = """subscription {mergeRequestDiffGenerated(issuableId:"gid://gitlab/MergeRequest/%d")
    {... on MergeRequest {iid diffHeadSha}}}"""
log = logging.getLogger("review")
READY = {}


def save(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.replace(path)


def sync_notes(project, iid, mr, source):
    log = logging.getLogger(f"review.{project.id}")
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
        self.log = logging.getLogger(f"review.{project.id}")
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
        self.started = datetime.now(UTC)
        self.last_push = None

    def reconcile(self):
        # There is no project-wide MR-created subscription. Include MRs that
        # merged or closed between two scans, and intermediate push versions.
        path = DATA / f"{self.project.id}-sync.json"
        snapshot = (
            json.loads(path.read_text())
            if path.exists()
            else {"since": self.started.isoformat(), "pending": []}
        )
        since = datetime.fromisoformat(snapshot["since"])
        cutoff = datetime.now(UTC) - timedelta(seconds=30)
        pending = dict.fromkeys(tuple(item) for item in snapshot["pending"])
        previous = pending.copy()
        updated = list(
            self.project.pages(
                "?scope=all&state=all&order_by=updated_at&sort=asc&updated_after="
                + quote(since.isoformat())
            )
        )
        drafts = {iid for iid, mr in self.state.items() if mr.get("draft")}
        # A reconnect can remove a closed draft from the open-MR cache first.
        previous_drafts = set(snapshot.get("drafts", [])) - self.state.keys()
        closed_after_draft = set()
        # Version order determines the review base. Preserve it across restarts.
        for row in updated:
            iid = str(row["iid"])
            if is_draft(row):
                drafts.add(iid)
                continue
            if iid in drafts or iid in previous_drafts:
                # The MR may already be closed and absent from refresh().
                drafts.discard(iid)
                if row.get("state") in ("closed", "merged"):
                    closed_after_draft.add(iid)
                if row["sha"]:
                    pending[iid, row["sha"]] = None
                continue
            earliest = since
            if ready_at := self.state.get(iid, {}).get("ready_at"):
                earliest = max(since, datetime.fromisoformat(ready_at))
            versions = sorted(
                self.project.pages(f"/{iid}/versions"), key=lambda v: int(v["id"])
            )
            for version in versions:
                if datetime.fromisoformat(version["created_at"]) >= earliest:
                    pending[iid, version["head_commit_sha"]] = None
        pending = [
            (iid, sha)
            for iid, sha in pending
            if iid not in drafts
            and sha
            and not review.report_path(self.project, iid, sha).exists()
        ]
        save(
            path,
            {
                "since": max(cutoff, since).isoformat(),
                "pending": pending,
                "drafts": sorted(drafts | closed_after_draft),
            },
        )
        for iid, sha in pending:
            if not self.next_sync or (iid, sha) not in previous:
                review.enqueue(self.project, iid, sha)
        if updated or drafts:
            self.refresh("reconcile")
        if not self.next_sync:
            for iid, mr in self.state.items():
                if not mr.get("draft") and mr["sha"] != mr["baseline"]:
                    review.enqueue(self.project, iid, mr["sha"])
        review.resume_notes(
            self.project, {iid for iid, mr in self.state.items() if mr.get("draft")}
        )
        self.log.info("RECONCILED updated=%d pending=%d", len(updated), len(pending))
        self.next_sync = time.monotonic() + 300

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
        for iid in self.state.keys() - opened.keys():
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
        save(self.project.state_file, self.state)

    def head(self, iid, row, source):
        mr = self.state[iid]
        sha = row["sha"]
        old = mr["sha"]
        was_draft = mr.get("draft", False)
        mr["draft"] = is_draft(row)
        if sha and sha != old:
            self.log.info(
                "HEAD_CHANGED !%s old=%s sha=%s via=%s", iid, old, sha, source
            )
            mr["sha"] = sha
        if mr["draft"]:
            if not was_draft or sha != old:
                self.log.info("DRAFT_SKIPPED !%s sha=%s", iid, sha)
            return
        if was_draft:
            # Overlapping version scans must not replay commits made while drafting.
            mr["ready_at"] = datetime.now(UTC).isoformat()
            mr["baseline"] = None
            self.log.info("MR_READY !%s sha=%s", iid, sha)
        if not self.project.policy.allows(iid):
            mr["baseline"] = sha
        elif was_draft and sha:
            review.enqueue(self.project, iid, sha)
        elif sha and sha != mr["baseline"]:
            if self.full_review and source != "reconcile":
                if sha != old or source == "pipeline":
                    self.next_sync = 0
            elif sha != old or source in ("connect", "pipeline", "reconcile", "status"):
                review.enqueue(self.project, iid, sha)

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

    def run(self):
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
                    self.next_sync = now + 300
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
                READY[self.project.policy.label] = time.monotonic()


def listen(policy, wake):
    delay = 3
    while True:
        start = time.monotonic()
        try:
            project = policy.resolve()
            log.info(
                "CONNECT path=%s project=%s review=%s",
                policy.label,
                project.id,
                policy.review_mrs if policy.auto_review else "off",
            )
            if policy.provider == "github":
                project.listen(review, READY, wake)
                return
            token = (
                bot_token(project.id)
                if policy.project_id
                else glab("config", "get", "token", "--host", HOST)
            )
            if not token:
                raise Failure("missing glab token")
            with (
                connect(
                    "wss://" + HOST + "/-/cable",
                    origin="https://" + HOST,
                    subprotocols=["actioncable-v1-json"],
                    proxy=None,
                    additional_headers={"Authorization": "Bearer " + token},
                    open_timeout=12,
                    ping_interval=None,  # Action Cable already sends heartbeats monitored by recv().
                    close_timeout=3,
                ) as ws
            ):
                Listener(ws, project).run()
        except (
            OSError,
            WebSocketException,
            subprocess.SubprocessError,
            Failure,
            json.JSONDecodeError,
        ) as exc:
            READY.pop(policy.label, None)
            if time.monotonic() - start > 120:
                delay = 3
            reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            wait = max(delay, getattr(exc, "retry_seconds", 0))
            log.warning(
                "RECONNECT path=%s reason=%s retry_seconds=%d",
                policy.label,
                reason,
                wait,
            )
            time.sleep(wait)
            delay = min(120, delay * 2)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--check", action="store_true")
    actions.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    policies = load()
    if args.reload and checks.BROKER is not None:
        parser.error("use docker compose up -d --force-recreate")
    if args.check or args.reload:
        for policy in policies:
            project = policy.resolve()
            project.check()
            print(
                f"{policy.path} id={project.id} review={policy.review_mrs if policy.auto_review else 'off'} publish={policy.publish or 'off'}"
            )
        if args.reload:
            subprocess.run(
                [
                    "/bin/launchctl",
                    "kickstart",
                    "-k",
                    f"gui/{os.getuid()}/local.gitlab-review-bot",
                ],
                check=True,
            )
        return
    DATA.mkdir(parents=True, exist_ok=True)
    # Both native and Compose deployments share this state and publication queue.
    with (DATA / "listener.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another listener owns the state directory") from None
        run(policies)


def run(policies):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG, maxBytes=2_000_000, backupCount=4)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    log.addHandler(handler)
    alerts = RotatingFileHandler(
        LOG.with_name("alerts.log"), maxBytes=512_000, backupCount=2
    )
    alerts.setLevel(logging.ERROR)
    alerts.setFormatter(handler.formatter)
    log.addHandler(alerts)
    if checks.BROKER is not None:
        console = logging.StreamHandler()
        console.setFormatter(handler.formatter)
        log.addHandler(console)
    log.setLevel(logging.INFO)
    log.info(
        "START projects=%d queue_only=%d publishing_projects=%d",
        len(policies),
        sum(p.publish == "queue" for p in policies),
        sum(bool(p.publish) and p.publish != "queue" for p in policies),
    )
    wakes = {p.label: threading.Event() for p in policies}
    github_hooks.start(policies, wakes, container=checks.BROKER is not None)
    review.start()
    threads = [
        threading.Thread(
            target=listen,
            args=(policy, wakes[policy.label]),
            name=policy.label,
            daemon=True,
        )
        for policy in policies
    ]
    for thread in threads:
        thread.start()
    # A crashed listener must not leave a silently half-running service.
    while all(t.is_alive() for t in threads):
        if checks.BROKER is not None and all(
            time.monotonic() - READY.get(p.label, float("-inf"))
            < (375 if p.provider == "github" else 75)
            for p in policies
        ):
            Path("/tmp/subscriptions-ready").touch()
        time.sleep(5)
    raise SystemExit("listener thread stopped")


if __name__ == "__main__":
    main()
