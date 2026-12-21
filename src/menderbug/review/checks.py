"""Run only fixed local checks in disposable containers. Nothing is mounted from the host."""

import hashlib
import json
import logging
import os
import queue
import select
import socket
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid

from menderbug.paths import APP
from menderbug import paths
from menderbug.projects import Failure
from menderbug.review.context import pack_commit

DOCKER = "docker"
BROKER = None
# Protect shared Docker tags during image selection/build, never during container runs.
IMAGE_LOCK = threading.Lock()
CONFIG = APP / "checks.toml"
ACTIVE_PROFILES = None


RECHECK = b"recheck"


def confirm_start(channel):
    channel.sendall(RECHECK)
    if channel.recv(16) != b"ok":
        raise Failure("cancelled_before_start")


def check_broker():
    if isinstance(BROKER, BrokerPool) and BROKER.supervised:
        BROKER.check_channels()


class BrokerPool:
    """Reserve a private request/response channel through the entire RPC."""

    def __init__(self, channels):
        self.supervised = False
        self.channels = tuple(channels)
        self.available = queue.Queue()
        for channel in self.channels:
            self.available.put(channel)

    def check_channels(self):
        # The broker shuts down all endpoints before draining Docker calls.
        # HUP/ERR are reported even without subscribing to readable data.
        poll = select.poll()
        for channel in self.channels:
            poll.register(channel, 0)
        if poll.poll(0):
            logging.getLogger("menderbug").error("BROKER_DRAINING suspending worker until supervisor exits")
            # Only enabled with the child monitor installed. It exits the
            # listener when cleanup finishes, without charging a task retry.
            threading.Event().wait()

    def request(self, request, fds=(), *, before_send=None, limit=65536):
        channel = self.available.get()
        try:
            if before_send is not None:
                before_send()
            socket.send_fds(channel, [request], fds)
            response = channel.recv(limit)
            while response == RECHECK:
                try:
                    if before_send is not None:
                        before_send()
                except BaseException:
                    channel.sendall(b"cancel")
                    channel.recv(limit)  # drain this RPC before reusing the channel
                    raise
                channel.sendall(b"ok")
                response = channel.recv(limit)
            if not response and self.supervised:
                self.check_channels()
            return response
        except OSError:
            if self.supervised:
                self.check_channels()
            raise
        finally:
            self.available.put(channel)

    def close(self):
        for channel in self.channels:
            channel.close()


def load_config():
    with CONFIG.open("rb") as file:
        config = tomllib.load(file)
    if not config:
        return {}
    enabled = config.get("enabled")
    project_keys = [k for k in config if k != "enabled"]
    if enabled is None:
        if project_keys:
            raise ValueError("legacy_checks_require_enabled_flag")
        return {}
    if type(enabled) is not bool:
        raise ValueError("invalid_checks_enabled_flag")
    if not enabled:
        return {}
    profiles = {}
    for key in project_keys:
        item = config[key]
        if (
            not isinstance(item, dict)
            or set(item) != {"use_uv_lock", "commands"}
            or type(item["use_uv_lock"]) is not bool
            or not isinstance(item["commands"], list)
            or not item["commands"]
            or not all(isinstance(c, str) and c.strip() for c in item["commands"])
        ):
            raise ValueError(f"Invalid checks for project {key}")
        profiles[key] = item
    return profiles


def set_profiles(profiles):
    global ACTIVE_PROFILES
    ACTIVE_PROFILES = (
        None if profiles is None else {str(k): v for k, v in profiles.items()}
    )


def local_checks(pid):
    if ACTIVE_PROFILES is not None:
        return ACTIVE_PROFILES.get(str(pid))
    if not CONFIG.is_file():
        return None
    return load_config().get(str(pid))


def verify_inputs(source, digest):
    # Enumerate the actual directory rather than following paths from the manifest.
    manifest = source / "manifest.json"
    if source.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise Failure("缺少可信的预备依赖清单")
    try:
        expected = json.loads(manifest.read_bytes())
    except ValueError as exc:
        raise Failure("预备依赖清单无效") from exc
    actual = {}
    for path in source.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise Failure("预备目录含不支持的文件")
        if path.is_file() and path != manifest:
            with path.open("rb") as stream:
                actual[str(path.relative_to(source))] = hashlib.file_digest(
                    stream, "sha256"
                ).hexdigest()
    if actual.get("uv.lock") != digest:
        raise Failure("预备依赖与锁摘要不匹配")
    if actual != expected:
        raise Failure("预备依赖与文件清单不匹配")


def prepare_image(pid, digest, tag):
    # Only the operator stages these inputs. Never build from a merge request tree.
    source = CONFIG.parent / "trusted-deps" / str(pid) / digest
    if not source.is_dir():
        raise Failure(f"未找到镜像或预备依赖 {tag}")
    verify_inputs(source, digest)
    base = subprocess.run(
        [DOCKER, "image", "inspect", "local/menderbug-test-build:1"],
        check=False,
        capture_output=True,
        timeout=30,
    )
    if base.returncode:
        raise Failure("缺少离线构建镜像 local/menderbug-test-build:1")
    # Use Docker's local builder and the checked tag. BuildKit treats a raw ID as a registry reference.
    recipe = APP / "docker" / "Deps.Dockerfile"
    built = subprocess.run(
        [
            DOCKER,
            "build",
            "--network=none",
            "--pull=false",
            "--label",
            f"lock.sha256={digest}",
            "-t",
            tag,
            "-f",
            str(recipe),
            str(source),
        ],
        env={k: v for k, v in os.environ.items() if k != "BUILDX_BUILDER"},
        capture_output=True,
        timeout=300,
        check=False,
    )
    if built.returncode:
        raise Failure(f"离线构建镜像失败 {tag}")


def image_for(pid, digest):
    tag = "local/menderbug-test-base:1"
    if digest:
        tag = f"local/menderbug-test-{pid}:{digest[:16]}"
    inspect = [DOCKER, "image", "inspect", tag]
    result = subprocess.run(inspect, check=False, capture_output=True, timeout=30)
    if result.returncode and digest:
        prepare_image(pid, digest, tag)
        result = subprocess.run(inspect, check=False, capture_output=True, timeout=30)
    if result.returncode:
        raise Failure(f"无法访问 Docker 或缺少本地镜像 {tag}")
    info = json.loads(result.stdout)[0]
    if digest and (info["Config"].get("Labels") or {}).get("lock.sha256") != digest:
        raise Failure("镜像与依赖锁不匹配")
    return info["Id"]


def execute(image, archive, command, sha):
    name = "review-" + uuid.uuid4().hex
    archive.seek(0)
    start = time.monotonic()
    # The MR can affect test code, never the docker arguments or commands.
    cmd = [
        DOCKER,
        "run",
        "--pull=never",
        "--rm",
        "-i",
        "--name",
        name,
        "--network=none",
        "--read-only",
        "--user=65534:65534",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=256",
        "--cpus=3",
        "--memory=4g",
        "--log-driver=none",
        "--tmpfs=/work:rw,exec,nosuid,nodev,mode=1777,size=1g",
        "--tmpfs=/tmp:rw,exec,nosuid,nodev,mode=1777,size=1g",
        image,
        "sh",
        "-c",
        """set -e
        mkdir /work/repo
        cd /work/repo
        mkdir -p /tmp/home
        git init -q
        git unpack-objects -q
        echo "$1" > .git/shallow
        git reset -q --hard "$1"
        echo REVIEW_READY
        set +e
        timeout -k 8s 600s sh -ec "$2" >/tmp/check.log 2>&1
        code=$?
        tail -c 6000 /tmp/check.log
        exit "$code"
        """,
        "check",
        sha,
        command,
    ]
    try:
        res = subprocess.run(
            cmd,
            check=False,
            stdin=archive,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=640,
        )
        if not res.stdout.startswith(b"REVIEW_READY\n"):
            raise Failure(f"容器启动或 Git 检出失败，退出码 {res.returncode}")
        code = res.returncode
        tail = (
            res.stdout.removeprefix(b"REVIEW_READY\n")[-6000:]
            .decode("utf-8", "replace")
            .strip()
        )
    except subprocess.TimeoutExpired:
        subprocess.run(
            [DOCKER, "rm", "-f", name], check=False, capture_output=True, timeout=20
        )
        code, tail = 124, "容器运行超时"
    return {
        "command": command,
        "exit": code,
        "seconds": round(time.monotonic() - start, 1),
        "output": tail,
    }


def verify(repo, pid, sha, *, before_send=None):
    profile = local_checks(pid) if BROKER is not None else None
    if profile is None:
        return {"status": "未配置测试", "sha": sha}
    digest = None
    if profile["use_uv_lock"]:
        if not repo.git("ls-tree", sha, "--", "uv.lock").startswith(
            ("100644 ", "100755 ")
        ):
            return {"status": "环境不可用", "sha": sha, "reason": "缺少有效的 uv.lock"}
        digest = hashlib.sha256(repo.git("show", f"{sha}:uv.lock").encode()).hexdigest()
    with tempfile.TemporaryFile(dir=paths.SCRATCH) as archive:
        pack_commit(repo, sha, archive)
        request = json.dumps([pid, sha, digest]).encode()
        raw = BROKER.request(
            request, [archive.fileno()], before_send=before_send, limit=256 * 1024
        )
        result = json.loads(raw)
        if "failure" in result:
            raise Failure(result["failure"])
        if result.get("sha") != sha:
            raise Failure("broker_response_mismatch")
        return result


def run_checks(pid, sha, digest, profile, archive, *, recheck=None):
    try:
        with IMAGE_LOCK:
            image = image_for(pid, digest)
    except (Failure, OSError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        return {"status": "环境不可用", "sha": sha, "reason": reason}
    runs = []
    for cmd in profile["commands"]:
        if recheck:
            recheck()
        runs.append(execute(image, archive, cmd, sha))
    return {
        "sha": sha,
        "image": image,
        "status": "失败" if any(r["exit"] for r in runs) else "通过",
        "runs": runs,
    }


def evidence(repo, pid, sha, base, *, before_send=None):
    head = verify(repo, pid, sha, before_send=before_send)
    if head["status"] == "失败" and sha != base:
        try:
            head["comparison"] = verify(repo, pid, base, before_send=before_send)
        except (Failure, subprocess.SubprocessError, OSError):
            head["comparison"] = {"status": "基线验证不可用", "sha": base}
    return head


def section(result):
    lines = ["## Docker 验证", ""]
    for title, run in [("当前提交", result), ("比较基线", result.get("comparison"))]:
        if not run:
            continue
        lines.append(f"**{title} {run['sha'][:12]} · {run['status']}**")
        if run.get("reason"):
            lines.append(f"未执行测试。{run['reason']}")
        if run.get("image"):
            lines.append(f"镜像 `{run['image']}`")
        for step in run.get("runs", []):
            lines.append(
                f"- `{step['command']}` · 退出码 {step['exit']} · {step['seconds']} 秒"
            )
            if (
                step["exit"]
                or "pytest" in step["command"]
                or "unittest" in step["command"]
            ):
                lines.extend(
                    "    " + x
                    for x in step["output"].splitlines()[-(8 if step["exit"] else 3) :]
                )
        lines.append("")
    return "\n".join(lines)
