"""Build offline dependency images from operator-approved snapshots only. Run in a trusted CPython 3.12 venv."""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import urlsplit

from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename

root = Path(__file__).resolve().parent
data = Path.home() / "Library/Application Support/gitlab-review-bot"
platforms = [f"manylinux_2_{v}_aarch64" for v in range(36, 16, -1)] + [
    "manylinux2014_aarch64"
]
tags = set(cpython_tags(abis=["cp312"], platforms=platforms)) | set(
    compatible_tags(platforms=platforms)
)
cache = data / "wheels"
cache.mkdir(parents=True, exist_ok=True, mode=0o700)


def wheel(pkg):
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
            res = subprocess.run(
                check=False,
                args=[
                    "curl",
                    "-fsS",
                    "--max-time",
                    "140",
                    "--retry",
                    "1",
                    "-o",
                    f.name,
                    "https://" + host + url.path,
                ],
            )
            if (
                not res.returncode
                and hashlib.sha256(Path(f.name).read_bytes()).hexdigest() == expected
            ):
                shutil.copyfile(f.name, target)
                return target
    raise RuntimeError(name)


def private(pkg, dest):
    dist = distribution(pkg["name"])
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
        shutil.copyfile(dist.locate_file(item), path)


def build(pid, sha):
    repo = data / "git" / f"{pid}.git"
    lock = subprocess.check_output(["git", "-C", repo, "show", f"{sha}:uv.lock"])
    digest = hashlib.sha256(lock).hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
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
            for path in pool.map(wheel, packages):
                shutil.copyfile(path, deps / path.name)
        tag = f"local/mr-test-{pid}:{digest[:16]}"
        subprocess.run(
            [
                "docker",
                "build",
                "--network=none",
                "-t",
                tag,
                "--label",
                f"lock.sha256={digest}",
                "-f",
                root / "Deps.Dockerfile",
                dest,
            ],
            check=True,
        )
        print(tag, flush=True)


if __name__ == "__main__":
    if not re.fullmatch(r"(?:github-)?[1-9][0-9]*", sys.argv[1]):
        raise ValueError("invalid project key")
    build(sys.argv[1], sys.argv[2])
