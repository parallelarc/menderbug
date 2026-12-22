#!/usr/bin/env python3
"""Zero-install standalone CLI for Codex agents to read purified context and submit actions.

Compatible with Python 3.9+ standard library only so it runs inside any repository environment
without polluting system packages or requiring global installation.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid


def _resolve_git_mailbox(git_dir: Path) -> Path:
    pointer = git_dir / "menderbug-mailbox"
    if pointer.is_file():
        target = Path(pointer.read_text(encoding="utf-8").strip()).resolve()
        if (target / "requests").is_dir():
            return target
    legacy = git_dir / "menderbug"
    if (legacy / "requests").is_dir():
        return legacy
    return Path()


def _find_mailbox() -> Path:
    override = os.environ.get("MENDERBUG_MAILBOX", "").strip()
    if override:
        box = Path(override).resolve()
        if (box / "requests").is_dir():
            return box
        raise SystemExit(f"MENDERBUG_MAILBOX is not initialized: {box}")

    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--git-dir"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        box = _resolve_git_mailbox(Path(out).resolve())
        if box != Path():
            return box
    except (OSError, subprocess.CalledProcessError):
        pass

    cur = Path.cwd().resolve()
    for parent in (cur, *cur.parents):
        git_entry = parent / ".git"
        if git_entry.is_dir():
            box = _resolve_git_mailbox(git_entry)
            if box != Path():
                return box
    raise SystemExit("Not inside an active Menderbug agent workspace (mailbox pointer not found).")


def _read_body(args: argparse.Namespace, *, required: bool = True) -> str:
    parts = []
    if getattr(args, "message", None):
        parts.append(args.message)
    body_file = getattr(args, "body_file", None)
    if body_file:
        if body_file == "-":
            parts.append(sys.stdin.read())
        else:
            parts.append(Path(body_file).read_text(encoding="utf-8"))
    elif not parts and not sys.stdin.isatty():
        piped = sys.stdin.read()
        if piped.strip():
            parts.append(piped)
    body = "\n\n".join(p.strip() for p in parts if p and p.strip()).strip()
    if required and not body:
        raise SystemExit("A non-empty message is required (pass -m '...' or --body-file -).")
    return body


def send_request(payload: dict, *, mailbox: Path = None, timeout: float = 120.0) -> dict:
    box = mailbox or _find_mailbox()
    req_dir = box / "requests"
    resp_dir = box / "responses"
    req_id = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:12]}"
    tmp_path = req_dir / f".{req_id}.tmp"
    req_path = req_dir / f"{req_id}.json"
    resp_path = resp_dir / f"{req_id}.json"

    request_doc = dict(payload, id=req_id)
    tmp_path.write_text(json.dumps(request_doc, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, req_path)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if resp_path.is_file():
            try:
                raw = resp_path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, ValueError):
                time.sleep(0.02)
                continue
            try:
                resp_path.unlink()
            except OSError:
                pass
            return data
        time.sleep(0.03)

    try:
        req_path.unlink()
    except OSError:
        pass
    raise SystemExit("Timed out waiting for Menderbug coordinator response.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mb.py",
        description="Menderbug agent I/O helper (read purified context, deliver code, post review, or ask human).",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    ctx = sub.add_parser("context", help="Read whitelisted Issue/PR control-thread context and current status.")
    ctx.add_argument("--full", action="store_true", help="Always print the entire control thread history.")

    deliver = sub.add_parser(
        "deliver",
        help="(Dev only) Commit/push feature-branch changes, create/update PR or MR, and hand off to Review.",
    )
    deliver.add_argument("--title", default="", help="PR/MR title (used when creating a new PR/MR).")
    deliver.add_argument(
        "-c",
        "--commit-message",
        default="",
        help="Git commit message if the working tree has uncommitted edits (Codex sandbox keeps .git read-only).",
    )
    deliver.add_argument("-m", "--message", default="", help="Summary comment posted to the control thread.")
    deliver.add_argument("--body-file", default="", help="Read comment markdown from file (use '-' for stdin).")

    rev = sub.add_parser(
        "review",
        help="(Review only) Publish review verdict to the PR/MR control thread.",
    )
    verdict = rev.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--approve", action="store_true", help="Approve current commit and wait for human merge.")
    verdict.add_argument("--request-changes", action="store_true", help="Send concrete defects back to Dev.")
    rev.add_argument("-m", "--message", default="", help="Review report markdown.")
    rev.add_argument("--body-file", default="", help="Read review report markdown from file (use '-' for stdin).")

    ask = sub.add_parser(
        "ask-human",
        help="Pause automatic agent handoff and ask the human maintainer to clarify or decide (Dev veto/hold).",
    )
    ask.add_argument(
        "--push",
        action="store_true",
        help="(Dev only) Commit/push partial fixes to the PR/MR branch before pausing for human decision.",
    )
    ask.add_argument("-c", "--commit-message", default="", help="Optional commit message when using --push.")
    ask.add_argument("--title", default="", help="Optional PR/MR title if --push creates the PR/MR.")
    ask.add_argument("-m", "--message", default="", help="Questions, dispute rationale, or blocker summary.")
    ask.add_argument("--body-file", default="", help="Read markdown from file (use '-' for stdin).")

    return parser


def main(argv: list = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.action == "context":
        payload = {"op": "context", "full": bool(args.full)}
    elif args.action == "deliver":
        payload = {
            "op": "deliver",
            "title": args.title.strip(),
            "commit_message": args.commit_message.strip(),
            "body": _read_body(args),
        }
    elif args.action == "review":
        payload = {
            "op": "review",
            "verdict": "approve" if args.approve else "changes",
            "body": _read_body(args),
        }
    elif args.action == "ask-human":
        payload = {
            "op": "ask_human",
            "push": bool(args.push),
            "commit_message": args.commit_message.strip(),
            "title": args.title.strip(),
            "body": _read_body(args),
        }
    else:
        parser.error(f"Unknown action: {args.action}")
        return 2

    resp = send_request(payload)
    if not resp.get("ok"):
        err = str(resp.get("error") or "Operation rejected by Menderbug coordinator.")
        sys.stderr.write(f"Error: {err}\n")
        return 1
    out = str(resp.get("output") or "").rstrip()
    if out:
        sys.stdout.write(out + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
