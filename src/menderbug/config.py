"""Configuration, credential loading, secret redaction, and runtime directory layout."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import tomllib
from urllib.parse import parse_qs, urlsplit

_REPO_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(?::[0-9]{1,5})?$")
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_FEISHU_PREFIXES = {"ou_": "open_id", "oc_": "chat_id", "on_": "union_id"}
_FEISHU_RECEIVE_ID_TYPES = frozenset((*_FEISHU_PREFIXES.values(), "email", "user_id"))
_FEISHU_LINK_PARAM_TYPES = {
    "openchatid": "chat_id",
    "chat_id": "chat_id",
    "chatid": "chat_id",
    "openid": "open_id",
    "open_id": "open_id",
    "unionid": "union_id",
    "union_id": "union_id",
    "userid": "user_id",
    "user_id": "user_id",
    "email": "email",
}
_FEISHU_LINK_SCHEMES = ("http://", "https://", "feishu://", "lark://")
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SECRET_TOKEN_PATTERNS = (
    re.compile(r"(?i)glpat-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)github_pat_[A-Za-z0-9_]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
)


class ConfigError(ValueError):
    """Raised when configuration or credentials are missing or unsafe."""


@dataclass(frozen=True)
class RuntimePaths:
    root: Path
    data_dir: Path
    logs_dir: Path
    state_dir: Path
    repos_dir: Path
    worktrees_dir: Path
    mailboxes_dir: Path

    @classmethod
    def resolve(cls, root: Path, env: dict[str, str] | None = None) -> RuntimePaths:
        merged = dict(os.environ)
        if env:
            merged.update(env)
        base = root.resolve()
        data_raw = merged.get("MENDERBUG_DATA", "")
        logs_raw = merged.get("MENDERBUG_LOGS", "")
        data_dir = (Path(data_raw).expanduser() if data_raw else base / "state").resolve()
        logs_dir = (Path(logs_raw).expanduser() if logs_raw else base / "logs").resolve()
        return cls(
            root=base,
            data_dir=data_dir,
            logs_dir=logs_dir,
            state_dir=data_dir / "tasks",
            repos_dir=data_dir / "repos",
            worktrees_dir=data_dir / "worktrees",
            mailboxes_dir=data_dir / "mailboxes",
        )

    def ensure_dirs(self) -> None:
        for directory in (
            self.data_dir,
            self.logs_dir,
            self.state_dir,
            self.repos_dir,
            self.worktrees_dir,
            self.mailboxes_dir,
        ):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)


@dataclass(frozen=True)
class FeishuTarget:
    receive_id: str
    receive_id_type: str


@dataclass(frozen=True)
class ProjectConfig:
    provider: str  # "github" | "gitlab"
    path: str
    project_id: int
    token: str = field(repr=False)
    bot_login: str
    trusted_users: frozenset[str]  # lowercased logins allowed in the control thread
    features: frozenset[str]  # subset of {"review", "issues"}
    trusted_users_explicit: bool = True
    auto_assign: bool = True
    max_rounds: int = 3
    poll_seconds: int = 20
    network_access: bool = False
    test_command: str = ""
    gitlab_host: str = "gitlab.com"
    gitlab_scheme: str = "https"
    gitlab_service_account_id: int | None = None
    webhook_secret: str = field(default="", repr=False)
    api_base_url: str = ""
    git_url: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = field(default="", repr=False)
    feishu_receive_id: str = ""
    feishu_receive_id_type: str = ""
    feishu_targets: tuple[FeishuTarget, ...] = ()
    feishu_mentions: tuple[tuple[str, str], ...] = ()
    feishu_host: str = "open.feishu.cn"
    feishu_notify: bool = False
    busy_notify_seconds: int = 120

    @property
    def key(self) -> str:
        return f"{self.provider}-{self.project_id}"

    @property
    def mr_kind(self) -> str:
        return "PR" if self.provider == "github" else "MR"

    @property
    def enable_issues(self) -> bool:
        return "issues" in self.features

    @property
    def enable_review(self) -> bool:
        return "review" in self.features

    def is_trusted_login(self, login: str) -> bool:
        return bool(login) and login.casefold() in self.trusted_users


def parse_dotenv(path: Path, *, check_permissions: bool = True) -> dict[str, str]:
    """Parse KEY=VALUE lines strictly without shell evaluation or variable expansion."""
    if not path.exists():
        return {}
    if path.is_symlink() or not path.is_file():
        raise ConfigError(f"Unsafe .env file: {path}")
    if check_permissions and os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise ConfigError(f".env must be private (chmod 600 {path}), got {oct(mode)}")
    values: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"Invalid line {lineno} in {path.name}: missing '='")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            raise ConfigError(f"Invalid key {key!r} at {path.name}:{lineno}")
        if any(c in value for c in ("\r", "\n", "\x00")):
            raise ConfigError(f"Invalid control character in {key} at {path.name}:{lineno}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def write_secret_entry(env_path: Path, key: str, token: str, *, replace: bool = False) -> None:
    """Safely insert or update a single token key in .env with 0600 permissions."""
    if not _ENV_KEY_RE.fullmatch(key):
        raise ConfigError(f"Invalid secret key: {key!r}")
    cleaned = token.strip()
    if not cleaned or any(c in cleaned for c in ("\r", "\n", "\x00", " ")):
        raise ConfigError("Token must be a single non-empty line without whitespace")
    existing = parse_dotenv(env_path, check_permissions=False) if env_path.exists() else {}
    if key in existing and not replace:
        raise ConfigError(f"{key} already exists in {env_path.name} (pass --replace to overwrite)")

    lines: list[str] = []
    replaced = False
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k = stripped.split("=", 1)[0].strip()
                if k == key:
                    lines.append(f"{key}={cleaned}")
                    replaced = True
                    continue
            lines.append(raw)
    if not replaced:
        lines.append(f"{key}={cleaned}")

    env_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = env_path.with_suffix(".env.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(tmp, env_path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _resolve_token(provider: str, project_id: int, service_uid: int | None, env: dict[str, str]) -> str:
    if provider == "github":
        candidates = (f"GITHUB_TOKEN_{project_id}", "GITHUB_TOKEN")
    else:
        candidates = ()
        if service_uid is not None:
            candidates += (f"GITLAB_SERVICE_TOKEN_{service_uid}",)
        candidates += (
            f"GITLAB_BOT_TOKEN_{project_id}",
            f"GITLAB_TOKEN_{project_id}",
            "GITLAB_TOKEN",
        )
    for name in candidates:
        val = env.get(name, "").strip()
        if val:
            return val
    expected = candidates[0]
    raise ConfigError(f"Missing credential {expected} in .env for {provider} project {project_id}")


def _infer_feishu_receive_id_type(recipient: str) -> str:
    return _FEISHU_PREFIXES.get(recipient[:3], "email" if "@" in recipient else "user_id")


def _parse_feishu_target(raw: str, default_type: str, idx: int) -> FeishuTarget:
    item = raw.strip()
    if not item:
        raise ConfigError(f"projects[{idx}]: empty Feishu receive target")

    if item.lower().startswith(_FEISHU_LINK_SCHEMES):
        parsed = urlsplit(item)
        query = {k.lower(): [v.strip() for v in vals if v.strip()] for k, vals in parse_qs(parsed.query).items()}
        for param, kind in _FEISHU_LINK_PARAM_TYPES.items():
            values = query.get(param)
            if values:
                return FeishuTarget(values[0], kind)
        for segment in (seg.strip() for seg in parsed.path.split("/") if seg.strip()):
            if segment[:3] in _FEISHU_PREFIXES:
                return FeishuTarget(segment, _FEISHU_PREFIXES[segment[:3]])
        raise ConfigError(
            f"projects[{idx}]: unsupported Feishu link (expected openChatId/openId/unionId/userId/email parameter or oc_/ou_/on_ ID)"
        )

    if ":" in item:
        prefix, value = item.split(":", 1)
        explicit_type = prefix.strip().lower()
        explicit_id = value.strip()
        if explicit_type in _FEISHU_RECEIVE_ID_TYPES:
            if not explicit_id:
                raise ConfigError(f"projects[{idx}]: empty Feishu receive target after '{explicit_type}:'")
            return FeishuTarget(explicit_id, explicit_type)

    kind = default_type or _infer_feishu_receive_id_type(item)
    return FeishuTarget(item, kind)


_FEISHU_MENTION_ID_TYPES = frozenset(("open_id", "union_id", "user_id"))
_FEISHU_MENTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _parse_feishu_mentions(row: dict, idx: int) -> tuple[tuple[str, str], ...]:
    if "feishu_mentions" not in row:
        return ()
    raw_map = row.get("feishu_mentions")
    if not isinstance(raw_map, dict):
        raise ConfigError(f"projects[{idx}]: feishu_mentions must be a table mapping Git logins to Feishu users")
    parsed_items: dict[str, str] = {}
    for raw_login, raw_target in raw_map.items():
        if not isinstance(raw_login, str) or not isinstance(raw_target, str):
            raise ConfigError(f"projects[{idx}]: feishu_mentions keys and values must be strings")
        login = raw_login.strip()
        target = raw_target.strip()
        if not login or not _LOGIN_RE.fullmatch(login) or not target:
            raise ConfigError(f"projects[{idx}]: invalid entry in feishu_mentions for {raw_login!r}")

        normalized: str
        if target.lower().startswith(_FEISHU_LINK_SCHEMES):
            t = _parse_feishu_target(target, "", idx)
            if t.receive_id_type not in _FEISHU_MENTION_ID_TYPES:
                raise ConfigError(
                    f"projects[{idx}]: feishu_mentions[{raw_login!r}] link must point to openId/unionId/userId, not {t.receive_id_type}"
                )
            if t.receive_id.casefold() == "all" or not _FEISHU_MENTION_ID_RE.fullmatch(t.receive_id):
                raise ConfigError(f"projects[{idx}]: invalid Feishu user ID in feishu_mentions[{raw_login!r}]")
            normalized = f"{t.receive_id_type}:{t.receive_id}"
        elif ":" in target:
            prefix, uid = (part.strip() for part in target.split(":", 1))
            kind = prefix.lower()
            if kind in _FEISHU_RECEIVE_ID_TYPES:
                if kind not in _FEISHU_MENTION_ID_TYPES:
                    raise ConfigError(
                        f"projects[{idx}]: feishu_mentions[{raw_login!r}] supports open_id/union_id/user_id or display name, not {kind}"
                    )
                if not uid or uid.casefold() == "all" or not _FEISHU_MENTION_ID_RE.fullmatch(uid):
                    raise ConfigError(f"projects[{idx}]: invalid Feishu user ID in feishu_mentions[{raw_login!r}]")
                normalized = f"{kind}:{uid}"
            elif kind == "name":
                if not uid:
                    raise ConfigError(f"projects[{idx}]: empty name in feishu_mentions[{raw_login!r}]")
                normalized = f"name:{uid}"
            else:
                normalized = f"name:{target}"
        elif target[:3] in ("ou_", "on_"):
            if not _FEISHU_MENTION_ID_RE.fullmatch(target):
                raise ConfigError(f"projects[{idx}]: invalid Feishu user ID in feishu_mentions[{raw_login!r}]")
            normalized = f"{_FEISHU_PREFIXES[target[:3]]}:{target}"
        elif target[:3] == "oc_" or target.casefold() == "all":
            raise ConfigError(
                f"projects[{idx}]: feishu_mentions[{raw_login!r}] must map to a user ID/link or display name, not {target!r}"
            )
        else:
            normalized = f"name:{target}"

        parsed_items[login.casefold()] = normalized
    return tuple(parsed_items.items())


def _feishu_settings(env: dict[str, str], project_id: int, row: dict, idx: int) -> dict:
    def setting(name: str) -> str:
        key = f"FEISHU_{name}"
        return env.get(f"{key}_{project_id}", "").strip() or env.get(key, "").strip()

    raw_targets: list[str]
    has_toml_targets = "feishu_receive_ids" in row
    if has_toml_targets:
        configured = row.get("feishu_receive_ids")
        if not isinstance(configured, list) or not all(isinstance(v, str) and v.strip() for v in configured):
            raise ConfigError(f"projects[{idx}]: feishu_receive_ids must be a list of non-empty strings")
        raw_targets = [v.strip() for v in configured]
    else:
        raw_env = setting("RECEIVE_ID")
        raw_targets = [part.strip() for part in re.split(r"[,;\n]+", raw_env) if part.strip()] if raw_env else []

    notify = row.get("feishu_notify", True)
    if type(notify) is not bool:
        raise ConfigError(f"projects[{idx}]: feishu_notify must be a boolean")
    seconds = row.get("busy_notify_seconds", 120)
    if type(seconds) is not int or seconds < 0:
        raise ConfigError(f"projects[{idx}]: busy_notify_seconds must be an integer >= 0")

    explicitly_disabled = (not notify) or (has_toml_targets and not raw_targets)
    core = {
        "APP_ID": setting("APP_ID"),
        "APP_SECRET": setting("APP_SECRET"),
        "RECEIVE_ID": raw_targets[0] if raw_targets else "",
    }
    enabled = any(core.values())
    if not explicitly_disabled and enabled and not all(core.values()):
        missing = ", ".join(f"FEISHU_{name}" for name, value in core.items() if not value)
        raise ConfigError(f"projects[{idx}]: missing {missing} for Feishu notifications")

    host = setting("HOST") or "open.feishu.cn"
    if len(host) > 253 or not all(_HOST_LABEL_RE.fullmatch(label) for label in host.split(".")):
        raise ConfigError(f"projects[{idx}]: invalid FEISHU_HOST (expected hostname only)")

    default_type = setting("RECEIVE_ID_TYPE")
    if default_type and default_type not in _FEISHU_RECEIVE_ID_TYPES:
        raise ConfigError(f"projects[{idx}]: invalid FEISHU_RECEIVE_ID_TYPE")

    targets: list[FeishuTarget] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_targets:
        parsed_target = _parse_feishu_target(raw, default_type, idx)
        dedup_key = (parsed_target.receive_id, parsed_target.receive_id_type)
        if dedup_key not in seen:
            seen.add(dedup_key)
            targets.append(parsed_target)

    mentions = _parse_feishu_mentions(row, idx)
    first = targets[0] if targets else FeishuTarget("", default_type or "user_id")
    return {
        "feishu_app_id": core["APP_ID"],
        "feishu_app_secret": core["APP_SECRET"],
        "feishu_receive_id": first.receive_id,
        "feishu_receive_id_type": first.receive_id_type,
        "feishu_targets": tuple(targets),
        "feishu_mentions": mentions,
        "feishu_host": host,
        "feishu_notify": enabled and notify and bool(targets),
        "busy_notify_seconds": seconds,
    }


def load_projects(
    projects_path: Path,
    env_path: Path | None = None,
    *,
    extra_env: dict[str, str] | None = None,
    check_permissions: bool = True,
) -> tuple[list[ProjectConfig], dict[str, str]]:
    """Load and validate [[projects]] entries along with .env credentials."""
    if not projects_path.is_file() or projects_path.is_symlink():
        raise ConfigError(f"Missing or unsafe projects config: {projects_path}")
    env: dict[str, str] = {}
    if env_path is not None and env_path.exists():
        env.update(parse_dotenv(env_path, check_permissions=check_permissions))
    if extra_env:
        env.update(extra_env)

    try:
        raw_doc = tomllib.loads(projects_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {projects_path}: {exc}") from exc

    rows = raw_doc.get("projects")
    if not isinstance(rows, list) or not rows:
        raise ConfigError(f"No [[projects]] configured in {projects_path}")

    seen_keys: set[str] = set()
    configs: list[ProjectConfig] = []
    for idx, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ConfigError(f"projects[{idx}] must be a table")
        provider = str(row.get("provider") or ("github" if "github_bot_login" in row else "gitlab")).strip().lower()
        if provider not in ("github", "gitlab"):
            raise ConfigError(f"projects[{idx}]: unsupported provider {provider!r}")

        path = str(row.get("path") or "").strip().strip("/")
        if not _REPO_PATH_RE.fullmatch(path) or ".." in path.split("/"):
            raise ConfigError(f"projects[{idx}]: invalid repository path {path!r}")

        project_id = row.get("project_id")
        if type(project_id) is not int or project_id <= 0:
            raise ConfigError(f"projects[{idx}]: project_id must be a positive integer")

        key = f"{provider}-{project_id}"
        if key in seen_keys:
            raise ConfigError(f"Duplicate project configuration for {key}")
        seen_keys.add(key)

        bot_login = str(
            row.get("bot_login")
            or row.get("github_bot_login")
            or row.get("gitlab_bot_username")
            or ""
        ).strip()
        if provider == "github" and not bot_login:
            raise ConfigError(f"projects[{idx}]: bot_login (or github_bot_login) is required for GitHub")
        if bot_login and not _LOGIN_RE.fullmatch(bot_login):
            raise ConfigError(f"projects[{idx}]: invalid bot_login {bot_login!r}")

        raw_trusted = row.get("trusted_users")
        if raw_trusted is None:
            trusted_explicit = False
            owner_ns = path.split("/", 1)[0]
            defaults = ([owner_ns] if provider == "github" else []) + ([bot_login] if bot_login else [])
            trusted = frozenset(u.casefold() for u in defaults if _LOGIN_RE.fullmatch(u))
        else:
            trusted_explicit = True
            if not isinstance(raw_trusted, list) or not raw_trusted or not all(
                isinstance(u, str) and _LOGIN_RE.fullmatch(u.strip()) for u in raw_trusted
            ):
                raise ConfigError(f"projects[{idx}]: trusted_users must be a non-empty list of usernames")
            trusted = frozenset(u.strip().casefold() for u in raw_trusted)

        raw_features = row.get("features", ["review", "issues"])
        if not isinstance(raw_features, list) or not all(isinstance(f, str) for f in raw_features):
            raise ConfigError(f"projects[{idx}]: features must be a list of strings")
        allowed_features = {"review", "issues", "feishu"}
        unknown = set(raw_features) - allowed_features
        if unknown:
            raise ConfigError(f"projects[{idx}]: unknown features {sorted(unknown)}")
        features = frozenset(f for f in raw_features if f in ("review", "issues"))
        if not features:
            raise ConfigError(f"projects[{idx}]: at least one of 'review' or 'issues' must be enabled")

        service_uid = row.get("gitlab_service_account_id")
        if service_uid is not None and (type(service_uid) is not int or service_uid <= 0):
            raise ConfigError(f"projects[{idx}]: gitlab_service_account_id must be a positive integer")

        gitlab_host = str(row.get("gitlab_host") or env.get("GITLAB_HOST") or "gitlab.com").strip()
        if provider == "gitlab" and not _HOST_RE.fullmatch(gitlab_host):
            raise ConfigError(f"projects[{idx}]: invalid gitlab_host {gitlab_host!r}")

        max_rounds = row.get("max_rounds", row.get("issue_repair_rounds", 3))
        if type(max_rounds) is not int or not 1 <= max_rounds <= 10:
            raise ConfigError(f"projects[{idx}]: max_rounds must be an integer between 1 and 10")

        poll_seconds = row.get("poll_seconds", 20)
        if type(poll_seconds) is not int or poll_seconds < 2:
            raise ConfigError(f"projects[{idx}]: poll_seconds must be an integer >= 2")

        auto_assign = row.get("auto_assign", "issues" in features)
        if type(auto_assign) is not bool:
            raise ConfigError(f"projects[{idx}]: auto_assign must be a boolean")

        network_access = row.get("network_access", False)
        if type(network_access) is not bool:
            raise ConfigError(f"projects[{idx}]: network_access must be a boolean")

        test_command = str(row.get("test_command") or "").strip()
        api_base_url = str(row.get("api_base_url") or "").strip().rstrip("/")
        git_url = str(row.get("git_url") or "").strip()

        webhook_enabled = bool(row.get("webhook", False))
        webhook_secret = ""
        if webhook_enabled and provider == "github":
            webhook_secret = env.get(f"GITHUB_WEBHOOK_SECRET_{project_id}", "").strip()
            if len(webhook_secret) < 16:
                raise ConfigError(
                    f"projects[{idx}]: webhook=true requires GITHUB_WEBHOOK_SECRET_{project_id} (>=16 chars)"
                )

        token = _resolve_token(provider, project_id, service_uid, env)
        configs.append(
            ProjectConfig(
                provider=provider,
                path=path,
                project_id=project_id,
                token=token,
                bot_login=bot_login,
                trusted_users=trusted,
                trusted_users_explicit=trusted_explicit,
                features=features,
                auto_assign=auto_assign,
                max_rounds=max_rounds,
                poll_seconds=poll_seconds,
                network_access=network_access,
                test_command=test_command,
                gitlab_host=gitlab_host,
                gitlab_scheme=str(row.get("gitlab_scheme") or "https"),
                gitlab_service_account_id=service_uid,
                webhook_secret=webhook_secret,
                api_base_url=api_base_url,
                git_url=git_url,
                **_feishu_settings(env, project_id, row, idx),
            )
        )
    return configs, env


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub known credential values and common PAT patterns from text."""
    if not text:
        return ""
    cleaned = text
    for secret in extra_secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    for pattern in _SECRET_TOKEN_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned
