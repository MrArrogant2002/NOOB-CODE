"""Git-stash-based workspace checkpointing before risky edits.

Creates a labelled git stash before the first file-write in a NOOB CODE task
so the workspace can be fully rolled back if the agent crashes mid-edit.
Also cleans up any orphaned Docker sandbox containers from crashed sessions.
"""

import logging
import subprocess
from datetime import datetime, timezone

from config import CHECKPOINT_KEEP_LAST

logger = logging.getLogger(__name__)

_LABEL = "noob-code checkpoint"


def create_checkpoint(workspace_path: str) -> str | None:
    """Stash all local changes with a timestamped label.

    Returns the stash output string on success, or None if there was nothing
    to stash or the workspace is not a git repo.
    """
    label = f"{_LABEL} {datetime.now(timezone.utc).isoformat()}"
    result = subprocess.run(
        ["git", "stash", "push", "-u", "-m", label],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0 or "No local changes" in result.stdout:
        logger.debug(
            "Checkpoint skipped (%s): %s", workspace_path, result.stdout.strip()
        )
        return None
    # `git stash push` also clears those changes from the working tree. Put them
    # straight back so the user's uncommitted work stays where it was; the stash
    # entry remains as the checkpoint.
    applied = _git(workspace_path, "stash", "apply", "--index", "stash@{0}")
    if applied.returncode != 0:
        logger.error(
            "Checkpoint stashed but could not be re-applied; your changes are safe in "
            "'git stash list' (%s): %s",
            label,
            applied.stderr.strip(),
        )
        raise RuntimeError(
            "checkpoint could not restore the working tree; run `git stash apply` "
            "to get your changes back"
        )
    logger.info("Checkpoint created: %s", label)
    cleanup_old_checkpoints(workspace_path)
    return result.stdout.strip()


def _git(workspace_path: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def list_checkpoints(workspace_path: str) -> list[str]:
    """Return stash-list lines that were created by NOOB CODE."""
    result = subprocess.run(
        ["git", "stash", "list"],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if _LABEL in line]


def restore_latest_checkpoint(workspace_path: str) -> bool:
    """Roll the workspace back to the most recent NOOB CODE checkpoint.

    Discards every change made since the checkpoint (tracked edits and new
    untracked files, ignored files are kept), then re-applies the checkpoint.
    The stash entry is kept, so the same checkpoint can be restored again.
    Returns True on success.
    """
    checkpoints = list_checkpoints(workspace_path)
    if not checkpoints:
        logger.info("No checkpoints to restore in %s", workspace_path)
        return False
    stash_ref = checkpoints[0].split(":")[0].strip()
    _git(workspace_path, "reset", "--hard", "HEAD")
    _git(workspace_path, "clean", "-fd")
    result = _git(workspace_path, "stash", "apply", "--index", stash_ref)
    if result.returncode == 0:
        logger.info("Restored checkpoint %s", stash_ref)
        return True
    logger.warning("Failed to restore checkpoint: %s", result.stderr.strip())
    return False


def cleanup_old_checkpoints(
    workspace_path: str, keep_last: int = CHECKPOINT_KEEP_LAST
) -> None:
    """Drop all but the most recent `keep_last` NOOB CODE checkpoints.

    Drops from the highest stash index downward so that dropping stash@{N}
    does not renumber stash@{N+1}, which would cause subsequent drops to miss.
    """
    to_drop = list_checkpoints(workspace_path)[keep_last:]
    for entry in reversed(to_drop):
        ref = entry.split(":")[0].strip()
        subprocess.run(
            ["git", "stash", "drop", ref],
            cwd=workspace_path,
            capture_output=True,
            check=False,
        )
        logger.debug("Dropped old checkpoint %s", ref)


def cleanup_orphaned_containers() -> None:
    """Kill any selfdebug-orch-* containers left from a previous crashed session."""
    result = subprocess.run(
        ["docker", "ps", "-q", "--filter", "name=selfdebug-orch"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if ids:
        subprocess.run(["docker", "rm", "-f"] + ids, capture_output=True, check=False)
        logger.info("Cleaned up %d orphaned container(s)", len(ids))
