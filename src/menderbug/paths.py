"""Fixed container paths. Compose controls the corresponding host mounts."""

from pathlib import Path

APP = Path("/app")
DATA = Path.home() / "Library/Application Support/menderbug"
LOG = Path.home() / "Library/Logs/menderbug/events.log"
REPORTS = APP / "reports"


# Enabled only by the listener after acquiring its exclusive data lock.
SCRATCH = None


def prepare_scratch(data):
    """Keep large repository checkouts/archives off the shared agent tmpfs."""
    import shutil

    global SCRATCH
    root = data / "scratch"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink():
        raise OSError("invalid scratch directory")
    root.chmod(0o700)
    for stale in root.glob("issue-apply-*"):
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
    SCRATCH = root
