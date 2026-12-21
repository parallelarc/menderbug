"""Initialize private configuration files and import credentials from stdin without exposing secrets."""

import os
import re
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from menderbug.projects import WEBHOOK_SECRET_PATTERN

FEISHU_RULES = {
    "app-id": ("FEISHU_APP_ID", r"[A-Za-z0-9_.-]{6,128}"),
    "app-secret": ("FEISHU_APP_SECRET", r"[A-Za-z0-9_.-]{16,512}"),
    "receive-id": ("FEISHU_RECEIVE_ID", r"[A-Za-z0-9_.@+-]{1,254}"),
}


class SecretError(Exception):
    """Safe, secret-free configuration error message."""


def drop_to_workspace_owner(root: Path):
    if os.getuid() != 0:
        return
    info = root.stat()
    uid, gid = info.st_uid or 10001, info.st_gid or 10001
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def verify_private_file(path: Path):
    if path.is_symlink() or not path.exists():
        raise SecretError(f"{path.name} 应为普通文件，请先初始化配置。")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise SecretError(f"{path.name} 应为普通文件，拒绝符号链接。") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or (info.st_mode & 0o077) != 0
        or stat.S_IMODE(info.st_mode) not in (0o600, 0o400)
    ):
        raise SecretError(
            f"{path.name} 需归当前用户独占（无硬链接，权限 600 或 400）。"
        )


def initialize_file(path: Path):
    if os.path.lexists(path):
        verify_private_file(path)
        return f"保留 {path.name}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    verify_private_file(path)
    return f"已创建 {path.name}"


def initialize_dir(path: Path):
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_dir():
            raise SecretError(f"{path.name} 应为普通目录。")
        return f"保留 {path.name}/"
    path.mkdir(mode=0o700)
    return f"已创建 {path.name}/"


def init_workspace(root: Path):
    lines = [
        initialize_file(root / ".env"),
        initialize_file(root / "projects.toml"),
        initialize_file(root / "checks.toml"),
        initialize_dir(root / "trusted-deps"),
    ]
    return "\n".join(lines)


@contextmanager
def env_lock(root: Path):
    lock_dir = root / ".env.token.lock"
    try:
        lock_dir.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise SecretError("密钥导入锁正被占用，请稍后重试。") from exc
    try:
        yield
    finally:
        try:
            lock_dir.rmdir()
        except OSError:
            pass


def _key_line_pattern(key: str):
    return re.compile(
        rf"^\ufeff?[ \t]*(?:export[ \t]+)?{re.escape(key)}(?:[ \t:=]|$)"
    )


def _validate_positive_id(raw_id: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]*", raw_id):
        raise SecretError("项目编号必须是正整数。")
    return raw_id


def _parse_secret_stdin(raw_bytes: bytes, pattern: str) -> str:
    if b"\x00" in raw_bytes:
        raise SecretError("输入包含非法空字节。")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretError("输入必须是有效的 UTF-8 单行文本。") from exc
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    if "\n" in text or "\r" in text or not re.fullmatch(pattern, text):
        raise SecretError("值必须是符合长度与字符要求的单行内容。")
    return text


def write_secret(
    root: Path,
    key: str,
    raw_bytes: bytes,
    pattern: str,
    *,
    replace: bool = False,
) -> str:
    env_path = root / ".env"
    verify_private_file(env_path)
    value = _parse_secret_stdin(raw_bytes, pattern)
    key_re = _key_line_pattern(key)
    with env_lock(root):
        verify_private_file(env_path)
        existing_text = env_path.read_text(encoding="utf-8")
        lines = existing_text.splitlines()
        has_key = any(key_re.match(line) for line in lines)
        if has_key and not replace:
            raise SecretError(f"{key} 已存在，未覆盖（如需轮换请加 --replace）。")
        if replace and has_key:
            kept = [line for line in lines if not key_re.match(line)]
            new_body = ("\n".join(kept) + f"\n{key}={value}\n").lstrip("\n")
            if existing_text.startswith("\n"):
                new_body = "\n" + new_body
            fd, tmp_name = tempfile.mkstemp(
                dir=root, prefix=".env.replace.", suffix=".tmp"
            )
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(new_body)
                verify_private_file(env_path)
                os.replace(tmp_name, env_path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            verify_private_file(env_path)
            return f"已更新 {key}"

        with env_path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n{key}={value}\n")
        verify_private_file(env_path)
        return f"已添加 {key}"


def run_cli(argv, *, root: Path | None = None, stdin_bytes: bytes | None = None) -> str:
    os.umask(0o077)
    workspace = (root or Path.cwd()).resolve()
    drop_to_workspace_owner(workspace)
    if not argv or argv[0] in ("help", "-h", "--help"):
        return (
            "用法（仅从标准输入读取密钥，绝不在命令行参数传递明文）：\n"
            "  docker compose run --rm secret init\n"
            "  docker compose run --rm -T secret token [--replace] github|gitlab|gitlab-service ID < /private/token\n"
            "  docker compose run --rm -T secret webhook [--replace] github ID < /private/secret\n"
            "  docker compose run --rm -T secret feishu [--replace] app-id|app-secret|receive-id github|gitlab ID < /private/val"
        )
    cmd = argv[0]
    rest = list(argv[1:])
    if cmd == "init":
        if rest:
            raise SecretError("init 不接受额外参数。")
        return init_workspace(workspace)

    replace = False
    if rest and rest[0] == "--replace":
        replace = True
        rest.pop(0)

    if stdin_bytes is None:
        if sys.stdin.isatty():
            raise SecretError("仅支持通过标准输入重定向导入密钥。")
        raw = sys.stdin.buffer.read()
    else:
        raw = stdin_bytes

    if cmd == "token":
        if len(rest) != 2:
            raise SecretError("用法：token [--replace] github|gitlab|gitlab-service ID")
        provider, raw_id = rest
        pid = _validate_positive_id(raw_id)
        if provider == "github":
            key = f"GITHUB_TOKEN_{pid}"
        elif provider == "gitlab":
            key = f"GITLAB_BOT_TOKEN_{pid}"
        elif provider == "gitlab-service":
            key = f"GITLAB_SERVICE_TOKEN_{pid}"
        else:
            raise SecretError("请选择 github、gitlab 或 gitlab-service。")
        return write_secret(
            workspace, key, raw, r"[A-Za-z0-9_.-]{16,512}", replace=replace
        )

    if cmd == "webhook":
        if len(rest) != 2 or rest[0] != "github":
            raise SecretError("用法：webhook [--replace] github ID")
        pid = _validate_positive_id(rest[1])
        return write_secret(
            workspace,
            f"GITHUB_WEBHOOK_SECRET_{pid}",
            raw,
            WEBHOOK_SECRET_PATTERN,
            replace=replace,
        )

    if cmd == "feishu":
        if len(rest) != 3:
            raise SecretError(
                "用法：feishu [--replace] app-id|app-secret|receive-id github|gitlab ID"
            )
        field_kind, provider, raw_id = rest
        if field_kind not in FEISHU_RULES:
            raise SecretError("请选择 app-id、app-secret 或 receive-id。")
        if provider not in ("github", "gitlab"):
            raise SecretError("请选择 github 或 gitlab。")
        pid = _validate_positive_id(raw_id)
        prefix, pattern = FEISHU_RULES[field_kind]
        suffix = f"GITHUB_{pid}" if provider == "github" else pid
        return write_secret(
            workspace, f"{prefix}_{suffix}", raw, pattern, replace=replace
        )

    raise SecretError(f"未知子命令：{cmd}")


def main():
    try:
        output = run_cli(sys.argv[1:])
    except SecretError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    print(output)


if __name__ == "__main__":
    main()
