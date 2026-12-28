"""Host-native Codex App-Server JSON-RPC client for persistent threads visible in Codex.app."""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from menderbug import __version__

try:
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import unix_connect
except ImportError:
    unix_connect = None
    _IO_ERRORS = (OSError, ValueError)
else:
    _IO_ERRORS = (OSError, ValueError, WebSocketException)

log = logging.getLogger("menderbug.codex")

PROFILE_ID = "menderbug"
_SCRUB_ENV_PREFIXES = ("GITHUB_", "GITLAB_", "GH_", "GLAB_", "MENDERBUG_", "FEISHU_")
_SCRUB_ENV_SUFFIXES = ("_TOKEN", "_SECRET", "_PASSWORD")
_PRESERVED_ENV_KEYS = frozenset({"OPENAI_API_KEY"})


def _normalize_policy_path(path: Path) -> str:
    """Resolve symlinks on existing parent components (e.g. /var -> /private/var on macOS)."""
    expanded = path.expanduser()
    try:
        if expanded.exists():
            return str(expanded.resolve())
    except OSError:
        pass
    try:
        return str(expanded.parent.resolve() / expanded.name)
    except OSError:
        return str(expanded.absolute())


def default_denied_paths(
    *,
    root: Path | None = None,
    data_dir: Path | None = None,
    logs_dir: Path | None = None,
    home: Path | None = None,
) -> tuple[Path, ...]:
    """Return host credential and daemon state paths denied inside Codex Seatbelt sandboxes."""
    user_home = (home or Path.home()).expanduser()
    paths: list[Path] = []
    if root is not None:
        paths.extend((root / ".env", root / ".env.tmp", root / "projects.toml"))
    if data_dir is not None:
        paths.append(data_dir)
    if logs_dir is not None:
        paths.append(logs_dir)
    paths.extend(
        (
            user_home / ".ssh",
            user_home / ".aws",
            user_home / ".gnupg",
            user_home / ".netrc",
            user_home / ".git-credentials",
            user_home / ".config" / "gh",
            user_home / ".config" / "glab-cli",
            user_home / ".codex" / "auth.json",
        )
    )
    deduped: list[Path] = []
    seen: set[str] = set()
    for item in paths:
        norm = _normalize_policy_path(item)
        if norm not in seen:
            seen.add(norm)
            deduped.append(Path(norm))
    return tuple(deduped)


def build_permission_config(
    *,
    writable_roots: list[Path] | tuple[Path, ...] | None = None,
    denied_paths: list[Path] | tuple[Path, ...] = (),
    network_access: bool = False,
) -> dict:
    """Build a Codex `[permissions.menderbug]` profile extending `:workspace` with read-denies."""
    filesystem: dict[str, str] = {}
    for denied in denied_paths:
        filesystem[_normalize_policy_path(denied)] = "deny"
    for writable in writable_roots or ():
        filesystem[_normalize_policy_path(writable)] = "write"
    return {
        "default_permissions": PROFILE_ID,
        "permissions": {
            PROFILE_ID: {
                "extends": ":workspace",
                "network": {"enabled": bool(network_access)},
                "filesystem": filesystem,
            }
        },
    }


def sanitize_subprocess_env(env: dict[str, str]) -> dict[str, str]:
    """Strip repository tokens, webhook secrets, and SSH agent sockets from child environment."""
    cleaned: dict[str, str] = {}
    for key, val in env.items():
        upper = key.upper()
        if upper == "SSH_AUTH_SOCK":
            continue
        if upper not in _PRESERVED_ENV_KEYS and not upper.startswith("CODEX_"):
            if upper.startswith(_SCRUB_ENV_PREFIXES) or upper.endswith(_SCRUB_ENV_SUFFIXES):
                continue
        cleaned[key] = val
    return cleaned


class CodexRpcError(RuntimeError):
    """Raised when codex app-server fails or returns a JSON-RPC error."""


class CodexThreadBusyError(CodexRpcError):
    """Another writer holds the persistent thread. Retry with the same ID."""

    def __init__(self, thread_id: str):
        self.thread_id = thread_id
        super().__init__(f"thread {thread_id} already has an active writer")


@dataclass(frozen=True)
class TurnOutcome:
    thread_id: str
    turn_id: str
    status: str
    interrupted: bool = False
    error: str = ""


def normalize_host_proxy(proxy: str) -> str:
    """Translate legacy container `host.docker.internal` proxy URLs to `127.0.0.1` on the host."""
    cleaned = (proxy or "").strip()
    if not cleaned:
        return ""
    return cleaned.replace("://host.docker.internal:", "://127.0.0.1:").replace(
        "://host.docker.internal/", "://127.0.0.1/"
    )


class CodexAppClient:
    """Thread-safe JSON-RPC 2.0 client talking to `codex app-server` over Unix WebSocket or stdio."""

    def __init__(
        self,
        *,
        codex_bin: str = "codex",
        command: list[str] | None = None,
        prefer_daemon_proxy: bool = True,
        https_proxy: str = "",
        denied_paths: list[Path] | tuple[Path, ...] = (),
    ):
        self.codex_bin = codex_bin
        self._explicit_command = list(command) if command is not None else None
        self._prefer_daemon_proxy = prefer_daemon_proxy
        self._https_proxy = normalize_host_proxy(https_proxy)
        self._denied_paths = tuple(denied_paths)
        self._proc: subprocess.Popen[str] | None = None
        self._ws = None
        self._reader: threading.Thread | None = None
        self._conn_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, queue.Queue[dict]] = {}
        self._turn_events: dict[str, queue.Queue[dict]] = {}
        self._server_info: dict = {}

    def _ensure_connected(self) -> None:
        with self._conn_lock:
            if self._reader is not None and self._reader.is_alive():
                return
            self._close_locked()
            cmd = self._explicit_command
            if cmd is None:
                control_sock = Path.home() / ".codex" / "app-server-control" / "app-server-control.sock"
                if self._prefer_daemon_proxy and control_sock.exists() and self._connect_shared(control_sock):
                    return
                binary = shutil.which(self.codex_bin)
                if not binary:
                    raise CodexRpcError(f"Codex CLI binary {self.codex_bin!r} not found on PATH")
                cmd = [binary, "app-server", "--stdio"]
            try:
                self._connect_stdio(cmd)
            except CodexRpcError:
                self._close_locked()
                raise

    def _connect_shared(self, control_sock: Path) -> bool:
        if unix_connect is None:
            log.warning("Codex shared socket requires websockets.sync, using --stdio")
            return False
        # app-server proxy forwards bytes verbatim. The daemon expects a WebSocket upgrade and framed JSON.
        try:
            self._ws = unix_connect(
                str(control_sock), "ws://localhost/", open_timeout=5, close_timeout=2, max_size=32 * 1024 * 1024
            )
            self._initialize(self._ws)
        except (*_IO_ERRORS, CodexRpcError) as exc:
            self._close_locked()
            log.warning("Codex shared handshake failed (%s), retrying with --stdio", exc)
            return False
        log.info("Codex transport=unix-websocket")
        return True

    def _connect_stdio(self, cmd: list[str]) -> None:
        sub_env = sanitize_subprocess_env(dict(os.environ))
        if self._https_proxy:
            sub_env.setdefault("HTTPS_PROXY", self._https_proxy)
            sub_env.setdefault("HTTP_PROXY", self._https_proxy)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=sub_env,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise CodexRpcError(f"Failed to start {' '.join(cmd)}: {exc}") from None
        self._proc = proc
        threading.Thread(
            target=self._stderr_loop, args=(proc,), name="codex-rpc-stderr", daemon=True
        ).start()
        assert proc.stdout is not None
        self._initialize(proc.stdout)
        log.info("Codex transport=stdio")

    def _initialize(self, messages: Iterable[str | bytes]) -> None:
        self._reader = threading.Thread(
            target=self._reader_loop, args=(messages,), name="codex-rpc-reader", daemon=True
        )
        self._reader.start()
        info = self._call_unlocked(
            "initialize",
            {
                "clientInfo": {"name": "menderbug", "version": __version__},
                "capabilities": {"experimentalApi": True},
            },
            timeout=15.0,
        )
        self._server_info = info if isinstance(info, dict) else {}
        self._notify_unlocked("initialized", {})

    def _stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.strip()
                if text:
                    log.debug("codex app-server: %s", text[:300])
        except (OSError, ValueError):
            return

    def _reader_loop(self, messages: Iterable[str | bytes]) -> None:
        try:
            for raw_line in messages:
                if self._reader is not threading.current_thread():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    req_id = msg["id"]
                    with self._state_lock:
                        waiter = self._pending.get(req_id)
                    if waiter is not None:
                        waiter.put(msg)
                elif "id" in msg and "method" in msg:
                    self._handle_server_request(msg)
                elif "method" in msg:
                    self._handle_notification(msg)
        except (*_IO_ERRORS, CodexRpcError) as exc:
            log.debug("Codex reader stopped: %s", exc)
        finally:
            with self._state_lock:
                # A late EOF must not cancel a new handshake.
                if self._reader is threading.current_thread():
                    for waiter in self._pending.values():
                        try:
                            waiter.put_nowait({"error": {"message": "codex app-server connection closed"}})
                        except queue.Full:
                            pass
                    for turn_q in self._turn_events.values():
                        turn_q.put({"_closed": True})

    def _handle_server_request(self, msg: dict) -> None:
        """Auto-decline unexpected interactive approval prompts so headless turns never deadlock."""
        req_id = msg["id"]
        method = str(msg.get("method") or "")
        if "Approval" in method or "requestApproval" in method:
            result: dict = {"decision": "decline"}
        elif method == "item/tool/requestUserInput":
            result = {"answers": {}}
        else:
            self._send_raw(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported: {method}"}}
            )
            return
        self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _handle_notification(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params")
        if method == "turn/completed" and isinstance(params, dict):
            thread_id = str(params.get("threadId") or "")
            with self._state_lock:
                turn_q = self._turn_events.get(thread_id)
            if turn_q is not None:
                turn_q.put(params)

    def _send_raw(self, payload: dict) -> None:
        with self._write_lock:
            proc, ws = self._proc, self._ws
            data = json.dumps(payload, ensure_ascii=False)
            try:
                if ws is not None:
                    ws.send(data)
                elif proc is not None and proc.stdin is not None and proc.poll() is None:
                    proc.stdin.write(data + "\n")
                    proc.stdin.flush()
                else:
                    raise CodexRpcError("codex app-server is not connected")
            except _IO_ERRORS as exc:
                raise CodexRpcError(f"Failed writing to codex app-server: {exc}") from None

    def _notify_unlocked(self, method: str, params: dict) -> None:
        self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})

    def _call_unlocked(self, method: str, params: dict, *, timeout: float = 30.0) -> dict:
        with self._state_lock:
            self._next_id += 1
            req_id = self._next_id
            waiter: queue.Queue[dict] = queue.Queue(maxsize=1)
            self._pending[req_id] = waiter
        try:
            self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            try:
                response = waiter.get(timeout=timeout)
            except queue.Empty:
                raise CodexRpcError(f"Timed out waiting for codex {method}") from None
        finally:
            with self._state_lock:
                self._pending.pop(req_id, None)
        if "error" in response:
            err = response["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            raise CodexRpcError(f"codex {method} error: {detail}")
        res = response.get("result")
        return res if isinstance(res, dict) else {}

    def call(self, method: str, params: dict, *, timeout: float = 30.0) -> dict:
        self._ensure_connected()
        return self._call_unlocked(method, params, timeout=timeout)

    def preflight(self) -> dict:
        """Verify local Codex App-Server connectivity without invoking a model."""
        self._ensure_connected()
        return dict(self._server_info)

    def ensure_thread(
        self,
        thread_id: str | None,
        *,
        title: str,
        cwd: Path,
        instructions: str,
        writable_roots: list[Path] | None = None,
        network_access: bool = False,
    ) -> str:
        """Resume an existing persistent thread or create and title a new one."""
        cwd_str = _normalize_policy_path(cwd)
        perm_cfg = build_permission_config(
            writable_roots=writable_roots,
            denied_paths=self._denied_paths,
            network_access=network_access,
        )
        if thread_id:
            try:
                self.call(
                    "thread/resume",
                    {
                        "threadId": thread_id,
                        "cwd": cwd_str,
                        "approvalPolicy": "never",
                        "permissions": PROFILE_ID,
                        "config": perm_cfg,
                        "excludeTurns": True,
                    },
                    timeout=30.0,
                )
                return thread_id
            except CodexRpcError as exc:
                detail = str(exc).lower().removeprefix("codex thread/resume error: ").strip()
                if "already has an active writer" in detail:
                    raise CodexThreadBusyError(thread_id) from exc
                # A missing RPC method or CLI binary does not imply a missing thread.
                if not (
                    "no rollout found" in detail
                    or detail.startswith("not found")
                    or "rollout not found" in detail
                    or "thread not found" in detail
                    or f"thread {thread_id.lower()} not found" in detail
                ):
                    raise
                log.warning("Thread %s missing (%s); creating fresh thread", thread_id, exc)

        started = self.call(
            "thread/start",
            {
                "cwd": cwd_str,
                "approvalPolicy": "never",
                "permissions": PROFILE_ID,
                "config": perm_cfg,
                "developerInstructions": instructions,
                "ephemeral": False,
                "serviceName": "Menderbug",
            },
            timeout=30.0,
        )
        thread_obj = started.get("thread")
        if not isinstance(thread_obj, dict) or not thread_obj.get("id"):
            raise CodexRpcError("thread/start did not return a thread.id")
        new_id = str(thread_obj["id"])
        try:
            self.call("thread/name/set", {"threadId": new_id, "name": title}, timeout=10.0)
        except CodexRpcError as exc:
            log.debug("Setting thread name failed for %s: %s", new_id, exc)
        return new_id

    def run_turn(
        self,
        thread_id: str,
        *,
        cwd: Path,
        prompt: str,
        network_access: bool = False,
        writable_roots: list[Path] | None = None,
        on_tick: Callable[[], None] | None = None,
        should_interrupt: Callable[[], bool] | None = None,
        timeout: float = 1800.0,
    ) -> TurnOutcome:
        """Start a turn on a persistent thread and service mailbox callbacks until completion."""
        turn_q: queue.Queue[dict] = queue.Queue()
        with self._state_lock:
            self._turn_events[thread_id] = turn_q

        interrupted = False
        try:
            started = self.call(
                "turn/start",
                {
                    "threadId": thread_id,
                    "cwd": _normalize_policy_path(cwd),
                    "approvalPolicy": "never",
                    "permissions": PROFILE_ID,
                    "input": [{"type": "text", "text": prompt, "text_elements": []}],
                },
                timeout=30.0,
            )
            turn_obj = started.get("turn") if isinstance(started, dict) else None
            if not isinstance(turn_obj, dict) or not turn_obj.get("id"):
                raise CodexRpcError("turn/start did not return turn.id")
            turn_id = str(turn_obj["id"])
            initial_status = str(turn_obj.get("status") or "")
            if initial_status in ("completed", "failed", "interrupted", "cancelled"):
                if on_tick is not None:
                    on_tick()
                init_err_obj = turn_obj.get("error")
                init_err = (
                    str(init_err_obj.get("message") or "")
                    if isinstance(init_err_obj, dict)
                    else (str(init_err_obj) if init_err_obj else "")
                )
                return TurnOutcome(thread_id=thread_id, turn_id=turn_id, status=initial_status, error=init_err)

            deadline = time.monotonic() + timeout
            last_interrupt_check = 0.0
            while time.monotonic() < deadline:
                if on_tick is not None:
                    on_tick()
                now = time.monotonic()
                if not interrupted and should_interrupt is not None and now - last_interrupt_check >= 2.0:
                    last_interrupt_check = now
                    try:
                        if should_interrupt():
                            interrupted = True
                            self.call("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=10.0)
                    except Exception as exc:
                        log.debug("Interrupt check warning on %s: %s", thread_id, exc)
                try:
                    event = turn_q.get(timeout=0.05)
                except queue.Empty:
                    continue
                if event.get("_closed"):
                    raise CodexRpcError("codex app-server disconnected during active turn")
                done_turn = event.get("turn")
                if isinstance(done_turn, dict) and str(done_turn.get("id") or "") == turn_id:
                    if on_tick is not None:
                        on_tick()
                    status = str(done_turn.get("status") or "completed")
                    err_obj = done_turn.get("error")
                    err_msg = ""
                    if isinstance(err_obj, dict):
                        err_msg = str(err_obj.get("message") or "")
                    elif err_obj:
                        err_msg = str(err_obj)
                    return TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status=status,
                        interrupted=interrupted,
                        error=err_msg,
                    )

            # Timeout reached: request interruption before raising.
            try:
                self.call("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=5.0)
            except CodexRpcError:
                pass
            raise CodexRpcError(f"Turn {turn_id} on thread {thread_id} timed out after {timeout}s")
        finally:
            with self._state_lock:
                if self._turn_events.get(thread_id) is turn_q:
                    self._turn_events.pop(thread_id, None)

    def unsubscribe_thread(self, thread_id: str | None) -> None:
        """Release this client's subscription without archiving the thread."""
        if not thread_id:
            return
        try:
            self.call("thread/unsubscribe", {"threadId": thread_id}, timeout=10.0)
        except CodexRpcError as exc:
            log.debug("Unsubscribing from thread %s skipped: %s", thread_id, exc)

    def archive_thread(self, thread_id: str | None) -> None:
        if not thread_id:
            return
        try:
            self.call("thread/archive", {"threadId": thread_id}, timeout=10.0)
        except CodexRpcError as exc:
            log.debug("Archiving thread %s skipped: %s", thread_id, exc)

    def _close_locked(self) -> None:
        ws, self._ws = self._ws, None
        proc, self._proc = self._proc, None
        if ws is not None:
            ws.close()
        if proc is not None:
            # Closing stdout first can wait forever for a blocked reader's lock.
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        if self._reader is not None:
            self._reader.join(timeout=1)
            self._reader = None

    def close(self) -> None:
        with self._conn_lock:
            self._close_locked()
