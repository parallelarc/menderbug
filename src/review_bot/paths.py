"""Fixed container paths. Compose controls the corresponding host mounts."""

from pathlib import Path

APP = Path("/app")
DATA = Path.home() / "Library/Application Support/gitlab-review-bot"
LOG = Path.home() / "Library/Logs/gitlab-review-bot/events.log"
REPORTS = APP / "reports"
