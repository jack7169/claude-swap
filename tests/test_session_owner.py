"""Tests for ``claude_swap.session_owner`` and its switch-time wiring.

After a switch the active credential changes, but a session that is still
running keeps its transcript pointing at the account it was started under. These
tests cover ``sync_live_session_owners`` directly (unit) and the call into it
from ``ClaudeAccountSwitcher._perform_switch`` (integration).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import session_owner
from claude_swap.switcher import ClaudeAccountSwitcher

# Old (starting) credential and new (switched-in) credential — both fixed-width
# UUIDs so a rewrite preserves each line's byte length.
OLD_ACCOUNT = "3bfbcbf1-317b-4dfd-ae22-a9f056b12a98"
OLD_ORG = "1ec0aa53-8b4d-4cf5-86c3-f905eff27f1e"
NEW_ACCOUNT = "a82a0908-caca-4bd6-8b87-80e4442ea79d"
NEW_ORG = "b3b7a216-ce6e-4c19-84b7-c18f90fad993"


def _owner_line(session_id: str, account: str, org: str) -> str:
    return json.dumps(
        {
            "type": "session-owner",
            "accountUuid": account,
            "organizationUuid": org,
            "via": "login",
            "sessionId": session_id,
        },
        separators=(",", ":"),
    )


def _dead_pid() -> int:
    """A PID that is guaranteed to be dead once this returns."""
    proc = subprocess.Popen(["true"])
    pid = proc.pid
    proc.wait()
    return pid


def _make_session(claude_dir: Path, session_id: str, pid: int) -> None:
    """Write a ``~/.claude/sessions/{pid}.json`` record for a live session."""
    sessions = claude_dir / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{pid}.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "sessionId": session_id,
                "cwd": f"/tmp/{session_id}",
                "startedAt": 0,  # 0 skips the ps-based PID-reuse check
                "kind": "interactive",
                "entrypoint": "claude-vscode",
            }
        )
    )


def _write_transcript(claude_dir: Path, session_id: str, lines: list[str]) -> Path:
    proj = claude_dir / "projects" / f"proj-{session_id}"
    proj.mkdir(parents=True, exist_ok=True)
    path = proj / f"{session_id}.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestRewriteOwnerLine:
    def test_repoints_only_owner_lines(self):
        line = _owner_line("sid", OLD_ACCOUNT, OLD_ORG)
        out = session_owner._rewrite_owner_line(line, NEW_ACCOUNT, NEW_ORG)
        record = json.loads(out)
        assert record["type"] == "session-owner"
        assert record["accountUuid"] == NEW_ACCOUNT
        assert record["organizationUuid"] == NEW_ORG
        # Other fields survive untouched.
        assert record["via"] == "login"
        assert record["sessionId"] == "sid"

    def test_non_owner_line_passes_through(self):
        line = '{"type":"attachment","accountUuid":"%s","name":"x"}' % OLD_ACCOUNT
        assert session_owner._rewrite_owner_line(line, NEW_ACCOUNT, NEW_ORG) == line

    def test_already_at_target_is_unchanged(self):
        line = _owner_line("sid", NEW_ACCOUNT, NEW_ORG)
        assert session_owner._rewrite_owner_line(line, NEW_ACCOUNT, NEW_ORG) == line

    def test_unparseable_line_passes_through(self):
        assert session_owner._rewrite_owner_line("not json", NEW_ACCOUNT, NEW_ORG) == "not json"

    def test_rewrite_preserves_line_length(self):
        line = _owner_line("sid", OLD_ACCOUNT, OLD_ORG)
        out = session_owner._rewrite_owner_line(line, NEW_ACCOUNT, NEW_ORG)
        assert len(out.encode("utf-8")) == len(line.encode("utf-8"))


class TestSyncLiveSessionOwners:
    def test_repoints_only_the_live_session(self, tmp_path: Path):
        claude_dir = tmp_path / "claude"
        live_sid, dead_sid = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
        _make_session(claude_dir, live_sid, os.getpid())
        _make_session(claude_dir, dead_sid, _dead_pid())

        user_line = '{"type":"user","message":{"content":"hi"}}'
        attach = '{"type":"attachment","accountUuid":"%s"}' % OLD_ACCOUNT
        live_transcript = _write_transcript(
            claude_dir, live_sid,
            [_owner_line(live_sid, OLD_ACCOUNT, OLD_ORG), user_line, attach],
        )
        dead_transcript = _write_transcript(
            claude_dir, dead_sid,
            [_owner_line(dead_sid, OLD_ACCOUNT, OLD_ORG)],
        )

        written = session_owner.sync_live_session_owners(
            claude_dir, account_uuid=NEW_ACCOUNT, organization_uuid=NEW_ORG
        )
        assert written == 1

        live_lines = live_transcript.read_text().splitlines()
        assert json.loads(live_lines[0])["accountUuid"] == NEW_ACCOUNT
        assert json.loads(live_lines[0])["organizationUuid"] == NEW_ORG
        # Non-owner and attachment lines are untouched.
        assert live_lines[1] == user_line
        assert json.loads(live_lines[2])["accountUuid"] == OLD_ACCOUNT
        # The dead (inactive) session was left exactly as it was.
        assert json.loads(dead_transcript.read_text().splitlines()[0])["accountUuid"] == OLD_ACCOUNT

    def test_noop_when_already_at_target(self, tmp_path: Path):
        claude_dir = tmp_path / "claude"
        sid = "33333333-3333-3333-3333-333333333333"
        _make_session(claude_dir, sid, os.getpid())
        transcript = _write_transcript(claude_dir, sid, [_owner_line(sid, NEW_ACCOUNT, NEW_ORG)])
        before = transcript.read_bytes()

        assert session_owner.sync_live_session_owners(
            claude_dir, account_uuid=NEW_ACCOUNT, organization_uuid=NEW_ORG
        ) == 0
        assert transcript.read_bytes() == before

    def test_missing_transcript_is_skipped(self, tmp_path: Path):
        claude_dir = tmp_path / "claude"
        _make_session(claude_dir, "44444444-4444-4444-4444-444444444444", os.getpid())
        # No projects/ tree at all: the live session has no transcript yet.
        assert (
            session_owner.sync_live_session_owners(
                claude_dir, account_uuid=NEW_ACCOUNT, organization_uuid=NEW_ORG
            )
            == 0
        )

    def test_no_running_sessions(self, tmp_path: Path):
        claude_dir = tmp_path / "claude"
        (claude_dir / "sessions").mkdir(parents=True)
        # An empty sessions dir means nothing running.
        assert (
            session_owner.sync_live_session_owners(
                claude_dir, account_uuid=NEW_ACCOUNT, organization_uuid=NEW_ORG
            )
            == 0
        )


class TestSwitchWiring:
    """A committed switch must re-point a live session at the landed account."""

    def test_perform_switch_repoints_live_session(self, temp_home: Path):
        from tests.test_switcher import TestPerformSwitchPostDisplay

        helper = TestPerformSwitchPostDisplay()
        sample = {
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1, 2],
            "accounts": {
                "1": {"email": "test@example.com", "uuid": "uuid-1"},
                "2": {"email": "account2@example.com", "uuid": "uuid-2"},
            },
        }
        switcher, creds_store, configs_store = helper._setup_two_accounts(temp_home, sample)
        # Live config names account 1 so the normal back-up-current branch runs.
        (temp_home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "test@example.com", "accountUuid": "uuid-1"}})
        )
        live_state = {"creds": json.dumps({"claudeAiOauth": {"accessToken": "sk-live-1"}})}
        patches = helper._install_store_patches(switcher, creds_store, configs_store, live_state)

        # A running session that started under account 1.
        claude_dir = temp_home / ".claude"
        sid = "55555555-5555-5555-5555-555555555555"
        _make_session(claude_dir, sid, os.getpid())
        transcript = _write_transcript(claude_dir, sid, [_owner_line(sid, "uuid-1", "org-1")])

        try:
            with patch.object(switcher, "_live_session_pids", return_value=[]):
                switcher._perform_switch("2", emit_output=False)
        finally:
            for p in patches:
                p.stop()

        record = json.loads(transcript.read_text().splitlines()[0])
        # Account 2's backup config has no org, so org re-points to null.
        assert record["accountUuid"] == "uuid-2"
        assert record["organizationUuid"] is None
        assert record["type"] == "session-owner"
        assert record["sessionId"] == sid
