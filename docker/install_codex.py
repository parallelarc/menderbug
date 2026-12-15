"""Extract the pinned native CLI from its official platform npm archive."""

import base64
import hashlib
import platform
import shutil
import tarfile
import urllib.request
from pathlib import Path

VERSION = "0.167.0"
PLATFORMS = {
    "aarch64": (
        "arm64",
        "5cv+sybRWqpRJL6KCv3YSnIx1GHRmjek997C38n1Zfno4HomKDLkNSjWLDOOc2+ISlVNSRRnySWq4zKmzlY12g==",
    ),
    "x86_64": (
        "x64",
        "FNc7danfUng9Sp6w+Fh7kofNHHZpA6VMyNKWsWrS3OwHly69gywTWeiuwrUPXpJSho8Df4xqRsHfHRPzj7zYQg==",
    ),
}
arch, checksum = PLATFORMS[platform.machine()]
url = f"https://registry.npmjs.org/@openai/codex/-/codex-{VERSION}-linux-{arch}.tgz"
cache = Path("/var/cache/review-cli") / f"codex-{VERSION}-linux-{arch}.tgz"
if not cache.is_file():
    with (
        urllib.request.urlopen(url, timeout=180) as response,
        cache.with_suffix(".part").open("wb") as out,
    ):
        shutil.copyfileobj(response, out)
    cache.with_suffix(".part").replace(cache)
with cache.open("rb") as archive:
    if hashlib.file_digest(archive, "sha512").digest() != base64.b64decode(checksum):
        cache.unlink()
        raise ValueError("Codex archive checksum mismatch")
    archive.seek(0)
    with tarfile.open(fileobj=archive, mode="r|gz") as tar:
        for member in tar:
            if member.isfile() and member.name.endswith("/bin/codex"):
                dest = Path("/usr/local/bin/codex")
                with tar.extractfile(member) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out)
                dest.chmod(0o755)
                break
        else:
            raise ValueError("No native Codex executable in package")
