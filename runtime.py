"""Linux container entry point. Only a dedicated test broker has the Docker group."""

import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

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


def start():
    os.umask(0o077)
    config = projects.CONFIG.stat()
    engine = Path("/var/run/docker.sock").stat()
    # OrbStack reports host-owned bind mounts as the current effective user.
    uid, gid = config.st_uid or 10001, config.st_gid or 10001
    if (
        not stat.S_ISSOCK(engine.st_mode)
        or uid == engine.st_uid
        or gid == engine.st_gid
        or engine.st_mode & 0o002
    ):
        raise Failure("require a non-root config owner without Docker socket access")
    os.setgroups([])
    os.setegid(gid)
    os.seteuid(uid)
    policies = projects.load()
    if any(p.project_id is None for p in policies):
        raise Failure("set project_id for each Compose project")
    profiles = {
        p.key: profile
        for p in policies
        if p.auto_review and (profile := checks.local_checks(p.key))
    }
    os.seteuid(0)
    client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
    pid = os.fork()
    if not pid:
        client.close()
        os.setgid(engine.st_gid)
        os.setuid(65532 if uid != 65532 else 65533)
        os.environ.clear()
        os.environ.update(HOME="/nonexistent", PATH="/usr/local/bin:/usr/bin:/bin")
        serve(server, profiles)
        return
    server.close()
    os.setgid(gid)
    os.setuid(uid)
    if os.access("/var/run/docker.sock", os.W_OK):
        raise Failure("listener must not have Docker socket access")
    threading.Thread(target=monitor, args=(pid,), daemon=True).start()
    checks.BROKER = client
    if sys.argv[1:] == ["--check"] and any(p.auto_review for p in policies):
        review.review_prompt({})
        subprocess.run(["codex", "login", "status"], check=True)
    if sys.argv[1:2] == ["git"]:
        import review_git

        del sys.argv[1]
        review_git.main()
    elif sys.argv[1:2] == ["review"]:
        import review_mr

        del sys.argv[1]
        review_mr.main()
    else:
        listener.main()


if __name__ == "__main__":
    start()
