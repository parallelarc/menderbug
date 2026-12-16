"""Build offline dependency images from operator-approved snapshots only. Run in a trusted CPython 3.12 venv."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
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


def build(pid, sha, stage=False, data_dir=data):
    repo = data_dir / "git" / f"{pid}.git"
    lock = subprocess.check_output(["git", "-C", repo, "show", f"{sha}:uv.lock"])
    cache = data_dir / "wheels"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = hashlib.sha256(lock).hexdigest()
    if stage:
        parent = root.parent / "trusted-deps" / pid
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = parent / digest
        if target.exists():
            raise FileExistsError(target)
    with tempfile.TemporaryDirectory(dir=parent if stage else None) as tmp:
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
        if stage:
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
            return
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("commit")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=data,
        help="Git and wheel cache root (Compose default: ./state)",
    )
    parser.add_argument(
        "--stage",
        action="store_true",
        help="Stage trusted inputs for offline builds on demand",
    )
    args = parser.parse_args()
    if not re.fullmatch(r"(?:github-)?[1-9][0-9]*", args.project):
        raise ValueError("invalid project key")
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise ValueError("expected full commit SHA")
    build(args.project, args.commit, args.stage, args.data_dir)
