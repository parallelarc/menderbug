"""Review two committed revisions from any trusted local Git repository."""

import argparse
import fcntl
import os
import re
from pathlib import Path

from context import Snapshot
from notes import REPORTS
from review import write_report


class LocalSnapshot(Snapshot):
    def __init__(self, path, cards_dir):
        self.repo = path.resolve(strict=True)
        self.cards_prefix = cards_dir.rstrip("/") + "/"

    def commit(self, ref):
        value = self.git(
            "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"
        ).strip()
        if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", value):
            raise ValueError("Expected a commit")
        return value


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("base")
    parser.add_argument("head", nargs="?", default="HEAD")
    parser.add_argument("--cards-dir", default="docs/cards")
    args = parser.parse_args()
    repo = LocalSnapshot(args.repo, args.cards_dir)
    base, head = repo.commit(args.base), repo.commit(args.head)
    path = REPORTS / "git" / f"{base}-{head}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    version = {"id": 1, "head_commit_sha": head, "base_commit_sha": base}
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        write_report(
            repo, path, repo.repo.name, version, base, "首次全量", {}, None, "Git"
        )
    print(path)


if __name__ == "__main__":
    main()
