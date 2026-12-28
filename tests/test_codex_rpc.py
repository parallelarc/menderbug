"""Tests for CodexAppClient JSON-RPC 2.0 wire protocol, notifications, and interrupts."""

from __future__ import annotations

from pathlib import Path
import json
import queue
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import MagicMock, patch

from menderbug.codex_rpc import (
    PROFILE_ID,
    CodexAppClient,
    CodexRpcError,
    CodexThreadBusyError,
    build_permission_config,
    default_denied_paths,
    sanitize_subprocess_env,
)
from menderbug.config import RuntimePaths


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
            assert (params.get("capabilities") or {}).get("experimentalApi") is True
            # Emit an interleaved notification before replying, just like real codex app-server.
            sys.stdout.write(json.dumps({"method": "remoteControl/status/changed", "params": {"status": "disabled"}}) + "\\n")
            sys.stdout.flush()
            sys.stdout.write(json.dumps({"id": req_id, "result": {"codexHome": "/tmp/mock-codex"}}) + "\\n")
            sys.stdout.flush()
        elif method == "initialized":
            continue
        elif method == "thread/start":
            assert params.get("permissions") == "menderbug"
            assert "sandbox" not in params
            assert params["config"]["default_permissions"] == "menderbug"
            tid = f"thread-{len(threads) + 1}"
            threads[tid] = {
                "cwd": params.get("cwd"),
                "name": "",
                "instructions": params.get("developerInstructions"),
                "config": params.get("config"),
            }
            sys.stdout.write(json.dumps({"id": req_id, "result": {"thread": {"id": tid}}}) + "\\n")
            sys.stdout.flush()
        elif method == "thread/name/set":
            tid = params["threadId"]
            threads[tid]["name"] = params["name"]
            sys.stdout.write(json.dumps({"id": req_id, "result": {}}) + "\\n")
            sys.stdout.flush()
        elif method == "thread/resume":
            assert params.get("permissions") == "menderbug"
            assert "sandbox" not in params
            tid = params["threadId"]
            if tid not in threads:
                sys.stdout.write(json.dumps({"id": req_id, "error": {"code": -32000, "message": "not found"}}) + "\\n")
            else:
                sys.stdout.write(json.dumps({"id": req_id, "result": {"thread": {"id": tid}}}) + "\\n")
            sys.stdout.flush()
        elif method == "turn/start":
            assert params.get("permissions") == "menderbug"
            assert "sandboxPolicy" not in params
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
    def test_shared_socket_uses_websocket_frames_and_reuses_connection(self) -> None:
        incoming = queue.Queue()
        ws = MagicMock()
        ws.__iter__.return_value = iter(incoming.get, None)
        ws.close.side_effect = lambda: incoming.put(None)

        def respond(frame):
            request = json.loads(frame)
            if "id" in request:
                incoming.put(json.dumps({"id": request["id"], "result": {"method": request["method"]}}))

        ws.send.side_effect = respond
        with patch("menderbug.codex_rpc.unix_connect", return_value=ws) as connect, patch.object(
            Path, "exists", return_value=True
        ):
            client = CodexAppClient(codex_bin="unused")
            try:
                self.assertEqual(client.preflight(), {"method": "initialize"})
                self.assertEqual(client.call("thread/loaded/list", {}), {"method": "thread/loaded/list"})
                connect.assert_called_once()
                self.assertEqual(connect.call_args.args[1], "ws://localhost/")
                frames = [call.args[0] for call in ws.send.call_args_list]
                self.assertEqual(
                    [json.loads(f)["method"] for f in frames], ["initialize", "initialized", "thread/loaded/list"]
                )
                self.assertTrue(all(not f.endswith("\n") for f in frames))
            finally:
                client.close()
            ws.close.assert_called_once()

    def test_failed_shared_initialize_closes_socket_and_falls_back_once(self) -> None:
        ws = MagicMock()
        incoming = queue.Queue()
        ws.__iter__.return_value = iter(incoming.get, None)
        ws.send.side_effect = lambda frame: incoming.put(
            json.dumps({"id": json.loads(frame)["id"], "error": {"message": "rejected"}})
        )
        ws.close.side_effect = lambda: incoming.put(None)
        client = CodexAppClient(codex_bin=sys.executable)
        with patch("menderbug.codex_rpc.unix_connect", return_value=ws), patch.object(
            Path, "exists", return_value=True
        ), patch.object(client, "_connect_stdio", side_effect=CodexRpcError("stdio failed")) as stdio:
            with self.assertRaisesRegex(CodexRpcError, "stdio failed"):
                client.preflight()
            ws.close.assert_called_once()
            stdio.assert_called_once_with([sys.executable, "app-server", "--stdio"])
            self.assertIsNone(client._reader)
            self.assertIsNone(client._ws)

    def test_resume_only_replaces_missing_threads(self) -> None:
        client = CodexAppClient()

        def resume() -> str:
            return client.ensure_thread("saved", title="test", cwd=Path.cwd(), instructions="test")

        for message in ("No Rollout Found for saved", "Rollout not found", "Thread saved NOT FOUND", "Not Found"):
            with self.subTest(message=message), patch.object(
                client, "call", side_effect=[CodexRpcError(message), {"thread": {"id": "fresh"}}, {}]
            ) as rpc:
                self.assertEqual(resume(), "fresh")
                self.assertEqual(
                    [call.args[0] for call in rpc.call_args_list],
                    ["thread/resume", "thread/start", "thread/name/set"],
                )

        busy = CodexRpcError("codex thread/resume error: thread saved already has an active writer")
        with patch.object(client, "call", side_effect=busy) as rpc:
            with self.assertRaises(CodexThreadBusyError) as raised:
                resume()
            self.assertEqual(raised.exception.thread_id, "saved")
            self.assertEqual(rpc.call_count, 1)

        for message in (
            "Timed out",
            "connection closed",
            "codex thread/resume error: Method not found",
            "Codex CLI binary 'codex' not found on PATH",
        ):
            error = CodexRpcError(message)
            with self.subTest(message=message), patch.object(client, "call", side_effect=error) as rpc:
                with self.assertRaises(CodexRpcError) as raised:
                    resume()
                self.assertIs(raised.exception, error)
                self.assertEqual(rpc.call_count, 1)

    def test_unsubscribe_is_best_effort(self) -> None:
        client = CodexAppClient()
        with patch.object(client, "call") as rpc:
            client.unsubscribe_thread(None)
            rpc.assert_not_called()
            client.unsubscribe_thread("saved")
            rpc.assert_called_once_with("thread/unsubscribe", {"threadId": "saved"}, timeout=10.0)
            for message in ("not loaded", "not subscribed", "connection closed"):
                rpc.side_effect = CodexRpcError(message)
                client.unsubscribe_thread("saved")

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

    def test_credential_isolation_env_scrubbing_and_seatbelt_deny_for_dev_and_review(self) -> None:
        raw_env = {
            "PATH": "/usr/bin:/bin",
            "OPENAI_API_KEY": "sk-allowedForCodexAuth",
            "CODEX_HOME": "/tmp/codex",
            "GITHUB_TOKEN_42": "dummy-github-token",
            "GITLAB_SERVICE_TOKEN_9": "dummy-gitlab-token",
            "GITHUB_WEBHOOK_SECRET_42": "fake_webhook_secret_0000",
            "FEISHU_APP_SECRET_42": "fake_app_secret_0000",
            "FEISHU_RECEIVE_ID": "ou_example",
            "CUSTOM_API_TOKEN": "fake_custom_token_0000",
            "MENDERBUG_DATA": "/tmp/mb-data",
            "SSH_AUTH_SOCK": "/tmp/agent.sock",
        }
        scrubbed = sanitize_subprocess_env(raw_env)
        self.assertEqual(scrubbed["OPENAI_API_KEY"], "sk-allowedForCodexAuth")
        self.assertEqual(scrubbed["CODEX_HOME"], "/tmp/codex")
        for forbidden in (
            "GITHUB_TOKEN_42",
            "GITLAB_SERVICE_TOKEN_9",
            "GITHUB_WEBHOOK_SECRET_42",
            "FEISHU_APP_SECRET_42",
            "FEISHU_RECEIVE_ID",
            "CUSTOM_API_TOKEN",
            "MENDERBUG_DATA",
            "SSH_AUTH_SOCK",
        ):
            self.assertNotIn(forbidden, scrubbed)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_env = root / ".env"
            fake_env.write_text("FAKE_TOKEN=fake_secret_for_sandbox_test\n", encoding="utf-8")
            (root / "projects.toml").write_text("[[projects]]\n", encoding="utf-8")
            paths = RuntimePaths.resolve(root)
            paths.ensure_dirs()
            fake_state = paths.state_dir / "github-1.json"
            fake_state.write_text('{"secret":"state"}\n', encoding="utf-8")

            denied = default_denied_paths(root=paths.root, data_dir=paths.data_dir, logs_dir=paths.logs_dir)
            can_run_seatbelt = (
                sys.platform == "darwin"
                and shutil.which("codex") is not None
                and shutil.which("sandbox-exec") is not None
                and subprocess.run(
                    ["sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
                    capture_output=True,
                    check=False,
                ).returncode
                == 0
            )

            for role_name in ("dev", "review"):
                ws = paths.worktrees_dir / f"proj-{role_name}"
                mb = paths.mailboxes_dir / f"proj-{role_name}"
                ws.mkdir(parents=True, exist_ok=True)
                mb.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", str(ws)], check=True, capture_output=True)

                cfg = build_permission_config(
                    writable_roots=[mb],
                    denied_paths=denied,
                    network_access=False,
                )
                profile = cfg["permissions"][PROFILE_ID]
                self.assertEqual(profile["extends"], ":workspace")
                self.assertEqual(profile["network"]["enabled"], False)
                fs = profile["filesystem"]
                self.assertEqual(fs[str(fake_env)], "deny")
                self.assertEqual(fs[str(paths.data_dir)], "deny")
                self.assertEqual(fs[str(paths.logs_dir)], "deny")
                self.assertEqual(fs[str(mb)], "write")

                if can_run_seatbelt:
                    entries = ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in fs.items())
                    toml_inline = (
                        f'{{ extends = ":workspace", network = {{ enabled = false }}, '
                        f"filesystem = {{ {entries} }} }}"
                    )
                    probe = subprocess.run(
                        [
                            "codex",
                            "sandbox",
                            "-C",
                            str(ws),
                            "-c",
                            f"permissions.{PROFILE_ID}={toml_inline}",
                            "-P",
                            PROFILE_ID,
                            "--",
                            "/bin/sh",
                            "-c",
                            f"echo ok > {mb}/ping && "
                            f"(! cat {fake_env} >/dev/null 2>&1) && "
                            f"(! cat {fake_state} >/dev/null 2>&1) && "
                            f"(! sh -c 'echo x > {ws}/.git/pwn' >/dev/null 2>&1)",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(probe.returncode, 0, f"{role_name} seatbelt failed: {probe.stderr}")
                    self.assertEqual((mb / "ping").read_text(encoding="utf-8").strip(), "ok")


if __name__ == "__main__":
    unittest.main()
