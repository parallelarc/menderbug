"""Stage approved lock files and dependencies in the one-shot preparation container."""

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import distributions
from pathlib import Path
from urllib.parse import urlsplit

from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename

git_cache = Path("/git")
output = Path("/trusted-deps")
private_site = Path("/private")
platforms = [f"manylinux_2_{v}_aarch64" for v in range(36, 16, -1)] + [
    "manylinux2014_aarch64"
]
tags = set(cpython_tags(abis=["cp312"], platforms=platforms)) | set(
    compatible_tags(platforms=platforms)
)


def wheel(pkg, cache):
    item = next(
        w
        for w in pkg["wheels"]
        if parse_wheel_filename(w["url"].split("/")[-1])[-1] & tags
    )
    url = urlsplit(item["url"])
    if url.hostname not in (
        "pypi.tuna.tsinghua.edu.cn",
        "files.pythonhosted.org",
        "pypi.org",
    ) or not url.path.startswith("/packages/"):
        raise ValueError(pkg["name"])
    name = Path(url.path).name
    target = cache / name
    expected = item["hash"].removeprefix("sha256:")
    if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
        return target
    for host in ("pypi.tuna.tsinghua.edu.cn", "files.pythonhosted.org"):
        with tempfile.NamedTemporaryFile(dir=cache) as f:
            conn = http.client.HTTPSConnection(host, timeout=140)
            try:
                conn.request("GET", url.path)
                response = conn.getresponse()
                if response.status != 200:
                    continue
                shutil.copyfileobj(response, f)
            except (OSError, http.client.HTTPException):
                continue
            finally:
                conn.close()
            f.seek(0)
            if hashlib.file_digest(f, "sha256").hexdigest() == expected:
                shutil.copyfile(f.name, target)
                return target
    raise RuntimeError(name)


def private(pkg, dest):
    # Inspect metadata without importing private code or processing .pth files.
    matches = list(distributions(name=pkg["name"], path=[str(private_site)]))
    if len(matches) != 1:
        raise ValueError(
            f"Expected one trusted distribution for {pkg['name']} in /private"
        )
    dist = matches[0]
    if dist.version != pkg["version"] or "Tag: py3-none-any" not in dist.read_text(
        "WHEEL"
    ):
        raise ValueError(pkg["name"])
    if "git" in pkg["source"]:
        commit = json.loads(dist.read_text("direct_url.json"))["vcs_info"]["commit_id"]
        if commit != pkg["source"]["git"].split("#")[-1]:
            raise ValueError("wrong installed git revision")
    for item in dist.files:
        if (
            ".." in item.parts
            or item.is_absolute()
            or item.name in {"direct_url.json", "RECORD"}
            or "__pycache__" in item.parts
        ):
            continue
        if item.suffix in {".so", ".dylib", ".pyd"}:
            raise ValueError("unexpected native dependency")
        path = dest / str(item)
        path.parent.mkdir(exist_ok=True, parents=True)
        source = Path(dist.locate_file(item)).resolve(strict=True)
        if not source.is_relative_to(private_site):
            raise ValueError("private dependency outside /private")
        shutil.copyfile(source, path)


def stage(pid, sha):
    # The listener creates its Git cache with mode 0700. Drop privileges before
    # opening the repository, reading private packages or making network calls.
    if os.getuid() == 0:
        owner = git_cache.stat()
        os.setgroups([])
        os.setgid(owner.st_gid or 10001)
        os.setuid(owner.st_uid or 10001)
    repo = git_cache / f"{pid}.git"
    if not os.access(repo, os.R_OK | os.X_OK):
        raise PermissionError("Expected a readable cached repository in /git")
    if not os.access(output, os.W_OK | os.X_OK):
        raise PermissionError("Git cache owner needs write access to /trusted-deps")
    lock = subprocess.check_output(["git", "-C", repo, "show", f"{sha}:uv.lock"])
    cache = output / ".wheels"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = hashlib.sha256(lock).hexdigest()
    parent = output / pid
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = parent / digest
    if target.exists():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        dest = Path(tmp)
        deps = dest / "wheels"
        deps.mkdir()
        (dest / "private").mkdir()
        packages = []
        for pkg in tomllib.loads(lock.decode())["package"]:
            source = pkg["source"]
            if "git" in source or (
                "registry" in source
                and urlsplit(source["registry"]).hostname
                not in {"pypi.org", "pypi.tuna.tsinghua.edu.cn"}
            ):
                private(pkg, dest / "private")
            elif "registry" in source and pkg["name"] != "colorama":
                packages.append(pkg)
        with ThreadPoolExecutor(8) as pool:
            for path in pool.map(lambda pkg: wheel(pkg, cache), packages):
                shutil.copyfile(path, deps / path.name)
        (dest / "uv.lock").write_bytes(lock)
        files = {}
        for path in dest.rglob("*"):
            if path.is_file():
                with path.open("rb") as stream:
                    files[str(path.relative_to(dest))] = hashlib.file_digest(
                        stream, "sha256"
                    ).hexdigest()
        (dest / "manifest.json").write_text(json.dumps(files, sort_keys=True))
        dest.rename(target)
        print(target, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("commit")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:github-)?[1-9][0-9]*", args.project):
        raise ValueError("invalid project key")
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise ValueError("expected full commit SHA")
    if not Path("/.dockerenv").exists():
        parser.error("Use the Compose prepare service")
    os.umask(0o077)
    stage(args.project, args.commit)
