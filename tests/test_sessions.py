"""Native session lifecycles independent of any real credentials or network."""

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from menderbug import paths, session_io, sessions
from menderbug.projects import Failure


def checkpoint(old=None, text="request"):
    now = "2026-03-05T11:45:52.346Z"
    sid = str(uuid.uuid4())
    name = old["name"] if old else f"rollout-2026-03-05T11-45-52-{sid}.jsonl"
    rows = list(old["rows"]) if old else [{
        "timestamp": now, "type": "session_meta",
        "payload": {"id": sid, "timestamp": now, "cli_version": session_io.VERSION},
    }]
    for role, kind, content in (("user", "input_text", text), ("assistant", "output_text", "answer")):
        rows.append({"timestamp": now, "type": "response_item",
                     "payload": {"type": "message", "role": role,
                                 "content": [{"type": kind, "text": content}]}})
    return session_io.compact(name, iter(rows))


class Sessions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, "DATA", self.root))
        self.guard = Mock()

    def step(self, pid, role, label, iid=9):
        with sessions.turn(pid, role, iid, self.guard) as packet:
            old = packet["checkpoint"]
            packet["saved"] = checkpoint(old, label)
            with tempfile.TemporaryDirectory() as tmp:
                sid = session_io.restore(Path(tmp), packet["saved"])
                self.assertEqual(session_io.capture(Path(tmp)), packet["saved"])
                self.assertEqual(len(list(Path(tmp).rglob("*.jsonl"))), 1)
        return old, sid

    def test_independent_rounds_across_disposable_homes_and_restart(self):
        ids = set()
        for pid in ("github-7", 7):
            for role in ("issue", "review"):
                prior, sid = self.step(pid, role, role)
                self.assertIsNone(prior)
                ids.add(sid)
            self.step(pid, "issue", "unrelated", 10)
            for role in ("issue", "review"):
                prior, sid = self.step(pid, role, "next")
                self.assertIn(sid, ids)
                self.assertTrue(prior["rows"][1]["payload"]["content"][0]["text"].startswith(role))
        self.assertEqual(len(ids), 4)
        self.assertEqual(self.guard.call_count, 20)

    def test_concurrent_duplicate_timeout_and_cancellation(self):
        _, sid = self.step(7, "issue", "first")
        with self.assertRaises(TimeoutError):
            with sessions.turn(7, "issue", 9, self.guard):
                with self.assertRaisesRegex(Failure, "already_running"):
                    self.step(7, "issue", "duplicate")
                raise TimeoutError
        with self.assertLogs("menderbug", "WARNING") as captured:
            old, recovered = self.step(7, "issue", "retry")
        self.assertEqual(recovered, sid)
        self.assertIn("SESSION_UNSAVED", str(captured.output))
        self.assertNotIn("duplicate", str(old))
        self.guard.side_effect = Failure("unassigned")
        with self.assertRaisesRegex(Failure, "unassigned"):
            self.step(7, "issue", "cancelled")

    def test_refuse_missing_corrupt_version_mismatch_and_secret(self):
        self.step(7, "review", "first")
        path = sessions.directory() / "7-review-9.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        body = path.read_text()
        for invalid in ("{", body.replace(session_io.VERSION, "0.0.1"), body.replace("7-review", "8-review")):
            path.write_text(invalid)
            with self.assertRaisesRegex(Failure, "manual_rebuild"):
                self.step(7, "review", "bad")
        path.unlink()
        with self.assertRaisesRegex(Failure, "missing"):
            self.step(7, "review", "lost")
        with self.assertRaisesRegex(Failure, "manual_rebuild"):
            self.step(7, "issue", "ghp_0123456789abcdef")
        self.assertNotIn("ghp_", (sessions.directory() / "7-issue-9.json").read_text())

    def test_previous_discussion_cannot_reappear_after_visibility_changes(self):
        self.step(7, "review", "removed sensitive discussion")
        prior, _ = self.step(7, "review", "next")
        self.assertNotIn("removed sensitive discussion", str(prior))
        self.assertNotIn("answer", str(prior))

    def test_legacy_discussions_removed_before_first_resume_and_after_crash(self):
        path = sessions.directory() / "7-review-9.json"
        path.parent.mkdir()
        old = checkpoint(text="now private")
        old["rows"][-1]["payload"]["content"][0]["text"] = json.dumps({
            "summary": "quotes now private", "verdict": "changes",
            "issues": [{"status": "new", "detail": "now private"}],
        })
        path.write_text(json.dumps({"key": path.stem, "checkpoint": old}))
        with self.assertRaises(TimeoutError), self.assertLogs("menderbug", "WARNING"):
            with sessions.turn(7, "review", 9, self.guard) as packet:
                self.assertNotIn("now private", str(packet["checkpoint"]))
                raise TimeoutError
        self.assertNotIn("now private", path.read_text())
        with self.assertLogs("menderbug", "WARNING"):
            prior, sid = self.step(7, "review", "second")
        self.assertEqual(prior["name"], old["name"])
        self.assertIn("changes", str(prior))
        self.assertIn("new", str(prior))
        again, same = self.step(7, "review", "third")
        self.assertEqual(sid, same)
        self.assertEqual(again["rows"][:3], prior["rows"])

    def test_failed_cleanup_does_not_starve_later_tasks(self):
        project = Mock(id=7)
        project.issue.side_effect = Failure("unavailable")
        project.pull.return_value = {"state": "closed"}
        for role in ("issue", "review"):
            self.step(7, role, role)
            os.utime(sessions.directory() / f"7-{role}-9.json", (0, 0))
        with self.assertLogs("menderbug", "WARNING"):
            sessions.sweep(project)
        sessions.sweep(project)
        self.assertFalse((sessions.directory() / "7-review-9.json").exists())

    def test_cleanup_only_terminal_tasks(self):
        project = Mock(id=7)
        project.pull.return_value = {"state": "merged"}
        project.issue.return_value = {"state": "opened"}
        for role in ("issue", "review"):
            self.step(7, role, role)
            path = sessions.directory() / f"7-{role}-9.json"
            os.utime(path, (0, 0))
        sessions.sweep(project)
        sessions.sweep(project)
        self.assertTrue((sessions.directory() / "7-issue-9.json").exists())
        self.assertFalse((sessions.directory() / "7-review-9.json").exists())
        self.assertIsNone(self.step(7, "review", "reopened")[0])
