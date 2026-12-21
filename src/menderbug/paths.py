"""Fixed container paths. Compose controls the corresponding host mounts."""

from pathlib import Path

APP = Path("/app")
DATA = Path.home() / "Library/Application Support/menderbug"
LOG = Path.home() / "Library/Logs/menderbug/events.log"
REPORTS = APP / "reports"
