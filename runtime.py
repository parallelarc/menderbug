"""Linux container entry point. Only a dedicated test broker has the Docker group."""

import argparse
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

import admission
import checks
import listener
import projects
import review
from projects import Failure


def serve(channel, profiles):
    while True:
        data, fds, flags, _ = socket.recv_fds(channel, 256, 1)
        if not data:
            return
        try:
            if flags or len(fds) != 1:
                raise Failure("invalid test request")
            pid, sha, digest = json.loads(data)
            if (
                type(pid) not in (int, str)
                or pid not in profiles
                or not re.fullmatch("[0-9a-f]{40}", sha)
            ):
                raise Failure("unconfigured project or invalid SHA")
            profile = profiles[pid]
            if (
                profile["use_uv_lock"] and not re.fullmatch("[0-9a-f]{64}", digest)
            ) or (not profile["use_uv_lock"] and digest is not None):
                raise Failure("invalid lock digest")
            if not stat.S_ISREG(os.fstat(fds[0]).st_mode):
                raise Failure("invalid pack")
            with os.fdopen(fds[0], "rb", closefd=False) as pack:
                result = checks.run_checks(pid, sha, digest, profile, pack)
        except Failure as exc:
            result = {"failure": str(exc)}
        except (
            TypeError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
            KeyError,
            IndexError,
        ) as exc:
            result = {"failure": "test broker: " + type(exc).__name__}
        finally:
            for fd in fds:
                os.close(fd)
        channel.sendall(json.dumps(result, ensure_ascii=False).encode())


def monitor(pid):
    os.waitpid(pid, 0)
    print("Test broker exited, stopping listener", file=sys.stderr, flush=True)
    os._exit(1)


def start_broker(group, profiles):
    client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
    pid = os.fork()
    if not pid:
        client.close()
        # Native volumes retain the staging UID. On UID-mapping mounts use a
        # dedicated non-root user. Neither case gets the listener's home group.
        owner = (checks.CONFIG.parent / "trusted-deps").stat().st_uid
        os.setgid(group)
        os.setuid(owner or 65532)
        if os.access(projects.ENV_FILE.parent, os.X_OK):
            raise Failure("test broker must not have access to listener credentials")
        os.environ.clear()
        os.environ.update(HOME="/nonexistent", PATH="/usr/local/bin:/usr/bin:/bin")
        serve(server, profiles)
        raise SystemExit(0)
    server.close()
    checks.BROKER = client
    return pid


def start():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "--check", action="store_true", help="check connections and exit"
    )
    args = parser.parse_args()
    if not Path("/.dockerenv").exists():
        parser.error("Run Review Bot with Docker Compose")
    os.umask(0o077)
    home = projects.ENV_FILE.parent.stat()
    if home.st_uid or not home.st_gid or stat.S_IMODE(home.st_mode) != 0o710:
        raise Failure("require a private listener home in the image")
    config = projects.CONFIG.stat()
    # OrbStack reports host-owned bind mounts as the current effective user.
    uid, gid = config.st_uid or 10001, config.st_gid or 10001
    os.setgroups([])
    os.setegid(gid)
    os.seteuid(uid)
    policies = projects.load()
    engine_path = Path("/var/run/docker.sock")
    enhanced = os.environ.get("REVIEW_BOT_CHECKS") == "1"
    profiles = {}
    if enhanced:
        engine = engine_path.stat()
        if (
            not stat.S_ISSOCK(engine.st_mode)
            or uid == engine.st_uid
            or engine.st_gid in (gid, home.st_gid)
            or engine.st_mode & 0o002
        ):
            raise Failure(
                "require a non-root config owner without Docker socket access"
            )
        if not checks.CONFIG.is_file():
            raise Failure("checks.toml required in checks mode")
        profiles = {
            p.key: profile
            for p in policies
            if p.auto_review and (profile := checks.local_checks(p.key))
        }
    elif engine_path.exists():
        raise Failure("unexpected Docker socket in static mode")

    os.seteuid(0)
    broker = (
        start_broker(engine.st_gid, profiles) if profiles and not args.check else None
    )
    # Grant traversal only after the broker has forked, even if the broker
    # shares the host UID needed to read private dependencies.
    os.setgroups([home.st_gid])
    os.setgid(gid)
    os.setuid(uid)
    if os.access(engine_path, os.W_OK):
        raise Failure("listener must not have Docker socket access")
    if broker is not None:
        threading.Thread(target=monitor, args=(broker,), daemon=True).start()

    if any(p.auto_review for p in policies):
        review.review_prompt({})
        subprocess.run(["codex", "login", "status"], check=True, timeout=30)
    if args.check:
        for policy in policies:
            project = policy.resolve()
            project.check()
            print(
                f"{policy.path} id={project.id} review={policy.review_mrs if policy.auto_review else 'off'} "
                f"publish={policy.publish or 'off'} checks={policy.key in profiles} "
                f"daily={admission.usage(policy)}/{policy.daily_limit} queue_limit={policy.queue_limit} "
                f"fork_approvals={len(policy.fork_approvals)}"
            )
        return
    listener.main(policies)


if __name__ == "__main__":
    start()
