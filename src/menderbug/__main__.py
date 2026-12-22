"""Host-native CLI entry point for running Menderbug, preflight diagnostics, and secret setup."""

from __future__ import annotations

import argparse
import fcntl
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import signal
import sys
import threading

from menderbug.codex_rpc import CodexAppClient, CodexRpcError, default_denied_paths, normalize_host_proxy
from menderbug.config import ConfigError, ProjectConfig, RuntimePaths, load_projects, write_secret_entry
from menderbug.coordinator import ProjectCoordinator
from menderbug.feishu import FeishuClient
from menderbug.providers import ProviderError, make_provider, start_github_webhook_server

log = logging.getLogger("menderbug")


def _configure_logging(logs_dir: Path) -> None:
    logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    file_handler = RotatingFileHandler(logs_dir / "menderbug.log", maxBytes=2_000_000, backupCount=3)
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    root = logging.getLogger("menderbug")
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(file_handler)
    root.addHandler(stream_handler)


def _cmd_secret(root: Path, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="menderbug secret")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    sub.add_parser("init", help="Initialize private .env, projects.toml, and state directories.")

    tok = sub.add_parser("token", help="Import a single token line from stdin into .env.")
    tok.add_argument("kind", choices=("github", "gitlab", "gitlab-service", "github-webhook"))
    tok.add_argument("target_id", type=int)
    tok.add_argument("--replace", action="store_true")

    feishu = sub.add_parser("feishu", help="Import a global Feishu setting from stdin into .env.")
    feishu.add_argument("kind", choices=("app-id", "app-secret", "receive-id", "receive-id-type", "host"))
    feishu.add_argument("--replace", action="store_true")

    args = parser.parse_args(argv)
    env_path = root / ".env"
    projects_path = root / "projects.toml"
    paths = RuntimePaths.resolve(root)

    if args.subcmd == "init":
        paths.ensure_dirs()
        for target in (env_path, projects_path):
            if not target.exists():
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
        print(f"Initialized private directories and config files in {root}")
        return 0

    if sys.stdin.isatty():
        sys.stderr.write("Refusing interactive terminal input; pipe token via stdin (< /path/to/token).\n")
        return 2
    raw_token = sys.stdin.read().strip()
    if args.subcmd == "feishu":
        key = "FEISHU_" + args.kind.upper().replace("-", "_")
    else:
        key = {
            "github": f"GITHUB_TOKEN_{args.target_id}",
            "gitlab": f"GITLAB_BOT_TOKEN_{args.target_id}",
            "gitlab-service": f"GITLAB_SERVICE_TOKEN_{args.target_id}",
            "github-webhook": f"GITHUB_WEBHOOK_SECRET_{args.target_id}",
        }[args.kind]
    write_secret_entry(env_path, key, raw_token, replace=args.replace)
    print(f"Saved {key} into {env_path.name}")
    return 0


def _apply_proxy_env(env: dict[str, str], configs: list[ProjectConfig]) -> str:
    proxy = normalize_host_proxy(env.get("CODEX_HTTPS_PROXY", "") or env.get("HTTPS_PROXY", ""))
    if proxy:
        os.environ.setdefault("HTTPS_PROXY", proxy)
        os.environ.setdefault("HTTP_PROXY", proxy)
    feishu_hosts = {cfg.feishu_host for cfg in configs if cfg.feishu_notify}
    if proxy or feishu_hosts:
        no_proxy_hosts = {"127.0.0.1", "localhost", *feishu_hosts}
        existing = ",".join((os.environ.get("no_proxy", ""), os.environ.get("NO_PROXY", ""), env.get("NO_PROXY", "")))
        for item in existing.split(","):
            if item.strip():
                no_proxy_hosts.add(item.strip())
        for cfg in configs:
            if cfg.provider == "gitlab" and cfg.gitlab_host:
                no_proxy_hosts.add(cfg.gitlab_host.split(":", 1)[0])
        os.environ["NO_PROXY"] = ",".join(sorted(no_proxy_hosts))
        if "no_proxy" in os.environ:
            os.environ["no_proxy"] = os.environ["NO_PROXY"]
    return proxy


def run_preflight(root: Path, *, codex_client: CodexAppClient | None = None) -> list[dict]:
    """Diagnostic check only: validates binaries, Codex App-Server, config, and repository API access."""
    if not shutil.which("git"):
        raise ConfigError("git binary not found on PATH")
    env_path = root / ".env"
    projects_path = root / "projects.toml"
    configs, env = load_projects(projects_path, env_path)
    proxy = _apply_proxy_env(env, configs)
    paths = RuntimePaths.resolve(root, env)
    paths.ensure_dirs()

    own_codex = codex_client is None
    denied = default_denied_paths(root=paths.root, data_dir=paths.data_dir, logs_dir=paths.logs_dir)
    client = codex_client or CodexAppClient(https_proxy=proxy, denied_paths=denied)
    try:
        server_info = client.preflight()
    finally:
        if own_codex:
            client.close()

    verified: list[dict] = []
    checked_apps = set()
    for cfg in configs:
        provider = make_provider(cfg)
        meta = provider.verify_project()
        app = (cfg.feishu_host, cfg.feishu_app_id, cfg.feishu_app_secret)
        if cfg.feishu_notify and app not in checked_apps:
            FeishuClient(cfg).check()
            checked_apps.add(app)
        verified.append(
            {
                "key": cfg.key,
                "provider": cfg.provider,
                "path": meta["path"],
                "bot": meta["bot"],
                "trusted_users": provider.trusted_logins(),
                "features": sorted(cfg.features),
                "max_rounds": cfg.max_rounds,
                "codex_home": server_info.get("codexHome", ""),
            }
        )
    return verified


def _project_poll_loop(
    cfg: ProjectConfig,
    coordinator: ProjectCoordinator,
    wake: threading.Event,
    stop: threading.Event,
) -> None:
    log.info(
        "READY project=%s path=%s bot=%s trusted=%s features=%s max_rounds=%d",
        cfg.key,
        cfg.path,
        coordinator.provider.bot_actor().login,
        ",".join(coordinator.provider.trusted_logins()),
        ",".join(sorted(cfg.features)),
        cfg.max_rounds,
    )
    while not stop.is_set():
        wake.clear()
        try:
            coordinator.poll_once()
        except ProviderError as exc:
            log.warning("POLL_ERROR project=%s reason=%s", cfg.key, exc)
        except Exception:
            log.exception("UNEXPECTED_POLL_ERROR project=%s", cfg.key)
        wake.wait(timeout=cfg.poll_seconds)


def run_daemon(root: Path) -> int:
    env_path = root / ".env"
    projects_path = root / "projects.toml"
    configs, env = load_projects(projects_path, env_path)
    proxy = _apply_proxy_env(env, configs)
    paths = RuntimePaths.resolve(root, env)
    paths.ensure_dirs()
    _configure_logging(paths.logs_dir)

    lock_path = paths.data_dir / "listener.lock"
    with lock_path.open("a", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.stderr.write(f"Another Menderbug daemon already holds {lock_path}\n")
            return 1

        denied = default_denied_paths(root=paths.root, data_dir=paths.data_dir, logs_dir=paths.logs_dir)
        codex = CodexAppClient(https_proxy=proxy, denied_paths=denied)
        info = codex.preflight()
        log.info("CODEX_CONNECTED codex_home=%s projects=%d", info.get("codexHome", ""), len(configs))

        coordinators: list[tuple[ProjectConfig, ProjectCoordinator, threading.Event]] = []
        wakes: dict[str, threading.Event] = {}
        for cfg in configs:
            provider = make_provider(cfg)
            provider.verify_project()
            wake = threading.Event()
            wakes[cfg.key] = wake
            coordinators.append((cfg, ProjectCoordinator(cfg, provider, codex, paths), wake))

        webhook_srv = start_github_webhook_server(configs, wakes)
        stop = threading.Event()

        def _handle_sig(signum: int, _frame: object) -> None:
            log.info("SHUTDOWN signal=%d", signum)
            stop.set()
            for w in wakes.values():
                w.set()

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)

        threads = [
            threading.Thread(
                target=_project_poll_loop,
                args=(cfg, coord, wake, stop),
                name=f"poll-{cfg.key}",
                daemon=True,
            )
            for cfg, coord, wake in coordinators
        ]
        for t in threads:
            t.start()

        try:
            while not stop.is_set() and all(t.is_alive() for t in threads):
                stop.wait(timeout=2.0)
        finally:
            stop.set()
            for w in wakes.values():
                w.set()
            if webhook_srv is not None:
                webhook_srv.shutdown()
            for _, coord, _ in coordinators:
                coord.close()
            codex.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] == "secret":
        root = Path(os.environ.get("MENDERBUG_ROOT") or Path.cwd()).resolve()
        try:
            return _cmd_secret(root, raw_args[1:])
        except ConfigError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1

    parser = argparse.ArgumentParser(prog="menderbug", description="Thin host-native Codex harness for GitHub & GitLab.")
    parser.add_argument("--root", default="", help="Directory containing projects.toml and .env (defaults to CWD).")
    parser.add_argument("--check", action="store_true", help="Run read-only preflight diagnostics and exit.")
    args = parser.parse_args(raw_args)

    root = Path(args.root or os.environ.get("MENDERBUG_ROOT") or Path.cwd()).resolve()
    try:
        if args.check:
            results = run_preflight(root)
            for item in results:
                print(
                    f"OK {item['key']} path={item['path']} bot={item['bot']} "
                    f"trusted={','.join(item['trusted_users'])} features={','.join(item['features'])} "
                    f"max_rounds={item['max_rounds']}"
                )
            return 0
        return run_daemon(root)
    except (ConfigError, ProviderError, CodexRpcError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
