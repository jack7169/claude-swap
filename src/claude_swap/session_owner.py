"""Keep live session transcripts pointed at the active credential.

Switching the active credential (``~/.claude.json``'s ``oauthAccount``) does not
reach a session that is already running: that session's transcript keeps naming
the account it was started under in its ``session-owner`` records. This module
re-points the ``accountUuid`` / ``organizationUuid`` on those still-running
transcripts at the newly active account so the sessions continue to work with
the credential that is now signed in.

Only sessions that have a live process are touched; past and inactive sessions
are left byte-for-byte as they are. The rewrite is best-effort — a per-file
problem is logged and skipped so it can never fail the switch that triggered it.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Iterator

from claude_swap.paths import get_claude_config_home

logger = logging.getLogger(__name__)

# The transcript record type that carries a session's owning credential.
_OWNER_TYPE = "session-owner"


def _rewrite_owner_line(line: str, account_uuid, organization_uuid) -> str:
    """Re-point a ``session-owner`` line's credential at the active account.

    Returns the line untouched unless it is a ``session-owner`` record whose
    ``accountUuid`` or ``organizationUuid`` differs from the target; in that case
    both fields are set to the target values and the record is re-serialized
    compactly to match the on-disk format. Because the credential identifiers are
    fixed-width UUIDs, a rewritten line is the same length as the original.
    Non-owner and unparseable lines pass through unchanged.
    """
    try:
        record = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return line
    if not isinstance(record, dict) or record.get("type") != _OWNER_TYPE:
        return line
    if (
        record.get("accountUuid") == account_uuid
        and record.get("organizationUuid") == organization_uuid
    ):
        return line
    record["accountUuid"] = account_uuid
    record["organizationUuid"] = organization_uuid
    return json.dumps(record, separators=(",", ":"))


def _find_transcript(root: Path, session_id: str) -> Path | None:
    """Return a running session's transcript by session id, or None if absent.

    Transcripts live at ``<config_home>/projects/<project>/<sessionId>.jsonl``.
    The ``<project>`` segment is a lossy encoding of the cwd (it can collide),
    but the session id is a UUID, so matching on the file name is unambiguous.
    """
    matches = sorted(root.glob("projects/*/" + session_id + ".jsonl"))
    return matches[0] if matches else None


def _write_preserving_inode(path: Path, text: str) -> None:
    """Rewrite ``path`` in place so a process that has it open keeps the inode.

    A running Claude Code process appends to its transcript, so replacing the
    file with a fresh inode could leave that process writing to a detached copy.
    Writing back over the existing inode avoids that. If the in-place write is
    not possible, fall back to an atomic rename within the same directory.
    """
    data = text.encode("utf-8")
    try:
        with open(path, "r+b") as fh:
            fh.seek(0)
            fh.write(data)
            fh.flush()
            fh.truncate()
        return
    except OSError:
        pass
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
        if sys.platform != "win32":
            os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _iter_running_session_ids(root: Path) -> Iterator[str]:
    """Yield each live session's id, exactly once, in discovery order."""
    from claude_swap.process_detection import list_sessions  # local: keep the module light

    seen: set[str] = set()
    for session in list_sessions(root):
        session_id = (session.session_id or "").strip()
        if session_id and session_id not in seen:
            seen.add(session_id)
            yield session_id


def sync_live_session_owners(
    claude_dir: Path | None = None,
    *,
    account_uuid=None,
    organization_uuid=None,
) -> int:
    """Re-point every still-running session's credential-ownership records.

    After the active credential changes, a running session's transcript still
    names the account it was started under. This updates those ``session-owner``
    records to ``account_uuid`` / ``organization_uuid`` (the newly active
    account) so the live sessions continue to work with the switched-in
    credential.

    ``claude_dir`` defaults to ``get_claude_config_home()`` (``CLAUDE_CONFIG_DIR``
    or ``~/.claude``). Only sessions with a live process are considered, and each
    is located by session id. Records already at the target — and every past or
    inactive session — are left exactly as they are.

    Best-effort: a missing or unreadable transcript is logged and skipped.
    Returns the number of transcripts actually rewritten.
    """
    root = claude_dir or get_claude_config_home()
    rewritten = 0
    for session_id in _iter_running_session_ids(root):
        transcript = _find_transcript(root, session_id)
        if transcript is None:
            continue
        try:
            original = transcript.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("could not read session transcript %s: %s", transcript, exc)
            continue

        lines = original.split("\n")
        changed = False
        for i, line in enumerate(lines):
            new_line = _rewrite_owner_line(line, account_uuid, organization_uuid)
            if new_line != line:
                lines[i] = new_line
                changed = True
        if not changed:
            continue

        try:
            _write_preserving_inode(transcript, "\n".join(lines))
        except OSError as exc:
            logger.warning("could not update session transcript %s: %s", transcript, exc)
            continue
        rewritten += 1

    if rewritten:
        logger.info(
            "re-pointed %d live session transcript(s) at the active credential",
            rewritten,
        )
    return rewritten
