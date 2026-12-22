"""Tests for CodexAppClient JSON-RPC 2.0 wire protocol, notifications, and interrupts."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import textwrap
import unittest

from menderbug.codex_rpc import CodexAppClient


MOCK_SERVER_CODE = textwrap.dedent(
    """
    import json
    import sys
    import time

    threads = {}
    for raw in sys.stdin:
        msg = json.loads(raw)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            # Emit an interleaved notification before replying, just like real codex app-server.
            sys.stdout.write(json.dumps({"method": "remoteControl/status/changed", "params": {"status": "disabled"}}) + "\\n")
            sys.stdout.flush()
            sys.stdout.write(json.dumps({"id": req_id, "result": {"codexHome": "/tmp/mock-codex"}}) + "\\n")
            sys.stdout.flush()
        elif method == "initialized":
            continue
        elif method == "thread/start":
            tid = f"thread-{len(threads) + 1}"
            threads[tid] = {"cwd": params.get("cwd"), "name": "", "instructions": params.get("developerInstructions")}
            sys.stdout.write(json.dumps({"id": req_id, "result": {"thread": {"id": tid}}}) + "\\n")
            sys.stdout.flush()
        elif method == "thread/name/set":
            tid = params["threadId"]
            threads[tid]["name"] = params["name"]
            sys.stdout.write(json.dumps({"id": req_id, "result": {}}) + "\\n")
            sys.stdout.flush()
        elif method == "thread/resume":
            tid = params["threadId"]
            if tid not in threads:
                sys.stdout.write(json.dumps({"id": req_id, "error": {"code": -32000, "message": "not found"}}) + "\\n")
            else:
                sys.stdout.write(json.dumps({"id": req_id, "result": {"thread": {"id": tid}}}) + "\\n")
            sys.stdout.flush()
        elif method == "turn/start":
            tid = params["threadId"]
            prompt = params["input"][0]["text"]
            turn_id = "turn-100"
            sys.stdout.write(json.dumps({"id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}}) + "\\n")
            sys.stdout.flush()

            # Simulate an unexpected server approval request that the client must auto-decline without hanging.
            sys.stdout.write(json.dumps({"id": 9001, "method": "item/commandExecution/requestApproval", "params": {}}) + "\\n")
            sys.stdout.flush()
            approval_reply = json.loads(sys.stdin.readline())
            assert approval_reply["id"] == 9001 and approval_reply["result"]["decision"] == "decline"

            if "WAIT_FOR_INTERRUPT" in prompt:
                int_msg = json.loads(sys.stdin.readline())
                assert int_msg["method"] == "turn/interrupt"
                sys.stdout.write(json.dumps({"id": int_msg["id"], "result": {}}) + "\\n")
                sys.stdout.write(json.dumps({
                    "method": "turn/completed",
                    "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted"}}
                }) + "\\n")
                sys.stdout.flush()
            else:
                # Write a marker file inside cwd so on_tick sees work during the turn.
                marker = f"{params['cwd']}/ran.txt"
                with open(marker, "w", encoding="utf-8") as f:
                    f.write(prompt)
                sys.stdout.write(json.dumps({
                    "method": "turn/completed",
                    "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}
                }) + "\\n")
                sys.stdout.flush()
        elif method == "thread/archive":
            sys.stdout.write(json.dumps({"id": req_id, "result": {}}) + "\\n")
            sys.stdout.flush()
    """
)


class CodexRpcTests(unittest.TestCase):
    def test_jsonrpc_lifecycle_approvals_and_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            client = CodexAppClient(command=[sys.executable, "-u", "-c", MOCK_SERVER_CODE])
            try:
                info = client.preflight()
                self.assertEqual(info["codexHome"], "/tmp/mock-codex")

                # Missing thread falls back to thread/start + thread/name/set.
                tid = client.ensure_thread("missing-id", title="[Dev] demo #1", cwd=cwd, instructions="Be concise")
                self.assertEqual(tid, "thread-1")

                # Existing thread resumes cleanly without creating thread-2.
                resumed = client.ensure_thread(tid, title="[Dev] demo #1", cwd=cwd, instructions="Be concise")
                self.assertEqual(resumed, "thread-1")

                ticks = []
                outcome = client.run_turn(
                    tid,
                    cwd=cwd,
                    prompt="Solve issue #1",
                    on_tick=lambda: ticks.append(1),
                )
                self.assertEqual(outcome.status, "completed")
                self.assertFalse(outcome.interrupted)
                self.assertTrue(len(ticks) >= 1)
                self.assertEqual((cwd / "ran.txt").read_text(encoding="utf-8"), "Solve issue #1")

                # Interrupt mid-turn when task is unassigned.
                outcome_int = client.run_turn(
                    tid,
                    cwd=cwd,
                    prompt="WAIT_FOR_INTERRUPT",
                    should_interrupt=lambda: True,
                )
                self.assertTrue(outcome_int.interrupted)
                self.assertEqual(outcome_int.status, "interrupted")

                client.archive_thread(tid)
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
