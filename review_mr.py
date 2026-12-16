"""Manual route into the same locked review used by the listener."""

import argparse
import logging
import os

import publish
from notes import Plan
from projects import load
from review import report_path, review


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "project", help="configured GitLab path or unique repository name"
    )
    parser.add_argument("iid", type=int)
    parser.add_argument(
        "--replay",
        action="store_true",
        help="Use the two latest GitLab versions in a separate local report directory",
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--preview-note", action="store_true")
    actions.add_argument(
        "--publish",
        metavar="HEAD_SHA",
        help="Send the note for this exact SHA as the project bot",
    )
    args = parser.parse_args()
    matches = [
        p for p in load() if args.project in (p.label, p.path, p.path.split("/")[-1])
    ]
    if len(matches) != 1 or args.iid <= 0:
        parser.error("Use a single configured project and a positive MR number")
    project = matches[0].resolve()
    iid = str(args.iid)
    if not project.policy.allows(iid):
        parser.error("Review is disabled for this MR")
    sha, draft = project.target(iid)
    if draft and args.publish:
        parser.error("Cannot publish a review on a draft")
    path = report_path(project, iid, sha)
    if draft:
        # A local preview must not suppress the first review after the draft is ready.
        path = (
            path.parents[2] / "drafts" / str(project.id) / path.parent.name / path.name
        )
    if args.publish and args.publish != sha:
        parser.error("Requested SHA differs from the current MR head")
    if args.replay:
        versions = sorted(
            project.versions(iid), key=lambda v: int(v["id"]), reverse=True
        )
        if not versions or versions[0]["head_commit_sha"] != sha:
            parser.error("The latest MR version is not ready")
        path = (
            path.parents[2] / "replays" / str(project.id) / path.parent.name / path.name
        )
        previous = next(
            (v["head_commit_sha"] for v in versions if v["head_commit_sha"] != sha),
            None,
        )
        if previous:
            review(project, iid, previous, path.with_name(previous + ".md"))
    review(project, iid, sha, path)
    if project.target(iid) != (sha, draft):
        raise SystemExit("MR changed while reviewing. Run again for the current head.")
    report = path.read_text()
    print(path)
    if args.preview_note:
        print(Plan(project, iid, sha, path).preview())
    elif args.publish:
        print(publish.publish(project, iid, sha, path))
    else:
        print(report)


if __name__ == "__main__":
    main()
