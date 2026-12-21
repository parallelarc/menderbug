"""Portable Codex history subset. Also runs in the disposable container."""

import json
import re
from pathlib import Path

VERSION = "0.167.0"
MAX_BYTES = 8 * 1024 * 1024
NAME = re.compile(
    r"rollout-(\d{4})-(\d\d)-(\d\d)T\d\d-\d\d-\d\d-"
    r"([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\.jsonl"
)


def location(name):
    match = NAME.fullmatch(name)
    if not match:
        raise ValueError("session_name")
    year, month, day, sid = match.groups()
    return Path("sessions", year, month, day, name), sid


def compact(name, rows):
    """Never export commands, tool output, private reasoning or auth files."""
    _, sid = location(name)
    first = next(rows)
    meta = first["payload"]
    if first["type"] != "session_meta" or meta["id"] != sid:
        raise ValueError("session_identity")
    if meta.get("session_id", sid) != sid:
        raise ValueError("session_identity")
    if meta["cli_version"] != VERSION:
        raise ValueError("session_version")
    keys = ("id", "session_id", "timestamp", "cwd", "originator", "cli_version",
            "source", "thread_source", "model_provider", "history_mode")
    result = [{"timestamp": first["timestamp"], "type": "session_meta",
               "payload": {key: meta[key] for key in keys if key in meta}}]
    for row in rows:
        if row["type"] != "response_item":
            continue
        item = row["payload"]
        role = item.get("role")
        if item.get("type") != "message" or role not in ("user", "assistant"):
            continue
        if item.get("phase") == "commentary":
            continue
        kind = "input_text" if role == "user" else "output_text"
        content = [{"type": kind, "text": part["text"]} for part in item["content"]
                   if part["type"] == kind and isinstance(part["text"], str)]
        if content:
            result.append({"timestamp": row["timestamp"], "type": "response_item",
                           "payload": {"type": "message", "role": role, "content": content}})
    if len(result) < 3 or result[-1]["payload"]["role"] != "assistant":
        raise ValueError("incomplete_session")
    for index, record in enumerate(result):
        record["ordinal"] = index
    state = {"name": name, "rows": result}
    if len(json.dumps(state, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValueError("oversized_session")
    return state


def restore(home, state):
    path, sid = location(state["name"])
    target = home / path
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with target.open("x", encoding="utf-8") as stream:
        for row in state["rows"]:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    return sid


def capture(home):
    path, = (home / "sessions").glob("*/*/*/rollout-*.jsonl")
    if path.is_symlink() or path.resolve() != home.resolve() / location(path.name)[0] or not path.is_file():
        raise ValueError("unsafe_session")
    if path.stat().st_size > 48 * 1024 * 1024:
        raise ValueError("oversized_rollout")
    with path.open(encoding="utf-8") as stream:
        return compact(path.name, (json.loads(line) for line in stream))


if __name__ == "__main__":
    import os
    import sys

    home = Path(os.environ["CODEX_HOME"])
    if sys.argv[1] == "restore":
        data = json.loads(Path("/tmp/in/checkpoint.json").read_text())
        if data:
            print(restore(home, data))
    else:
        print(json.dumps(capture(home), ensure_ascii=False))
