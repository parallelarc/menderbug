"""Build stage only. Use the same review-agent revision and digest as the worker."""

import hashlib
import urllib.request

from codex import SKILL, SKILL_REV, SKILL_SHA256

url = (
    f"https://raw.githubusercontent.com/openai/codex/{SKILL_REV}/"
    "codex-rs/skills/src/assets/samples/review-agent/SKILL.md"
)
with urllib.request.urlopen(url, timeout=60) as response:
    data = response.read()
if hashlib.sha256(data).hexdigest() != SKILL_SHA256:
    raise ValueError("OpenAI review-agent checksum mismatch")

SKILL.parent.mkdir(parents=True, exist_ok=True)
SKILL.write_bytes(data)
SKILL.chmod(0o444)
