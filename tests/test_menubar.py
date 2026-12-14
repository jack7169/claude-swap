"""Tests for the menu bar module.

These tests never import or run rumps/AppKit. They exercise the pure helpers
(settings store, title/label formatting, plist rendering) only.
"""

from __future__ import annotations

import json
import plistlib
import sys
import types
from pathlib import Path

import pytest

from claude_swap import menubar


def test_settings_defaults_when_file_missing(tmp_path: Path):
    s = menubar.MenuBarSettings.load(tmp_path / "nope.json")
    assert s.show_account_name is True
    assert s.title_pct == "both"
    assert s.refresh_interval == 60


def test_settings_round_trip(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    original = menubar.MenuBarSettings(
        show_account_name=False,
        title_pct="5h",
        refresh_interval=300,
    )
    original.save(path)
    loaded = menubar.MenuBarSettings.load(path)
    assert loaded == original


def test_settings_corrupt_file_falls_back_to_defaults(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text("{ this is not json", encoding="utf-8")
    s = menubar.MenuBarSettings.load(path)
    assert s == menubar.MenuBarSettings()


def test_settings_ignores_unknown_and_bad_types(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text(
        json.dumps(
            {"refresh_interval": "fast", "bogus": 1, "show_account_name": False}
        ),
        encoding="utf-8",
    )
    s = menubar.MenuBarSettings.load(path)
    # bad-typed refresh_interval falls back to default; valid bool is kept
    assert s.refresh_interval == 60
    assert s.show_account_name is False


_USAGE = {
    "five_hour": {"pct": 42.0},
    "seven_day": {"pct": 18.0},
    "spend": {"pct": 30.0, "used": 3.0, "limit": 10.0},
}


def test_tightest_pct_uses_max_window():
    assert menubar.tightest_pct(_USAGE) == 42.0


def test_tightest_pct_none_for_non_dict_or_empty():
    assert menubar.tightest_pct("no credentials") is None
    assert menubar.tightest_pct(None) is None
    assert menubar.tightest_pct({"spend": {"pct": 90.0}}) is None  # no 5h/7d


def test_usage_summary_dict():
    assert menubar.usage_summary(_USAGE) == "5h 42% · 7d 18% · $ 30%"


def test_usage_summary_partial_windows():
    assert menubar.usage_summary({"five_hour": {"pct": 5.0}}) == "5h 5%"


def test_usage_summary_string_sentinel_passthrough():
    assert menubar.usage_summary("no credentials") == "no credentials"


def test_usage_summary_none():
    assert menubar.usage_summary(None) == "usage unavailable"


def test_format_account_label():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_refresh_age_units():
    now = 1000.0
    assert menubar.format_refresh_age(now - 5, now) == "5s ago"
    assert menubar.format_refresh_age(now - 120, now) == "2m ago"
    assert menubar.format_refresh_age(now - 7200, now) == "2h ago"


def test_format_refresh_age_unknown_is_empty():
    assert menubar.format_refresh_age(None, 1000.0) == ""
    assert menubar.format_refresh_age(0.0, 1000.0) == ""


def test_account_label_shows_time_since_last_valid_refresh():
    # A stale (rate-limited) account keeps its % and shows how old it is.
    usage = {"five_hour": {"pct": 45.0}, "validAt": 1000.0 - 180}
    label = menubar.format_account_label(1, "a@x", usage, now=1000.0)
    assert "45%" in label       # % retained
    assert "3m ago" in label    # time since last valid refresh


def test_account_label_no_age_without_validat():
    label = menubar.format_account_label(1, "a@x", {"five_hour": {"pct": 45.0}}, now=1000.0)
    assert "ago" not in label


def test_auto_switch_strategy_label_known():
    assert menubar.auto_switch_strategy_label("reactive") == "Reactive"
    assert menubar.auto_switch_strategy_label("consume-first") == "Consume-first"


def test_auto_switch_strategy_label_unknown_passthrough():
    assert menubar.auto_switch_strategy_label("mystery") == "mystery"


def test_auto_switch_countdown_text_formats_mmss_and_cadence():
    assert menubar.auto_switch_countdown_text(42, 30) == "Next check: 0:42 (every 30s)"
    assert menubar.auto_switch_countdown_text(65, 60) == "Next check: 1:05 (every 60s)"


def test_auto_switch_countdown_text_shows_checking_when_due():
    # At/under zero the check is running (or about to) and _last_auto_eval hasn't
    # advanced yet, so show an activity indicator instead of a frozen "0:00".
    assert menubar.auto_switch_countdown_text(0, 30) == "Checking now… (every 30s)"
    assert menubar.auto_switch_countdown_text(-5, 30) == "Checking now… (every 30s)"


def test_auto_switch_header_lines_enabled():
    assert menubar.auto_switch_header_lines(True, "consume-first", 30, 42) == [
        "Auto-swap: ON",
        "Method: Consume-first",
        "Next check: 0:42 (every 30s)",
    ]


def test_auto_switch_header_lines_disabled_is_single_off_line():
    assert menubar.auto_switch_header_lines(False, "consume-first", 30, 42) == [
        "Auto-swap: OFF"
    ]


def test_format_title_name_and_5h():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 42%"


def test_format_title_name_only_when_pct_off():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc"


def test_format_title_5h_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 42%"


def test_format_title_7d_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 18%"


def test_format_title_both_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    # "both" labels each percentage so the two windows are distinguishable.
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 5h 42% · 7d 18%"


def test_format_title_both_windows_with_name():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 5h 42% · 7d 18%"


def test_format_title_icon_only_when_off():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄"


def test_format_title_icon_only_when_no_active_account():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title(None, None, s) == "⇄"


def test_format_title_truncates_long_local_part():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    title = menubar.format_title("averylonglocalpart@example.com", None, s)
    assert title == "⇄ averylonglo*"  # 12 chars: 11 letters + asterisk marker


def test_format_title_both_drops_unavailable_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@x.com", "no credentials", s) == "⇄"


def test_format_title_both_keeps_available_window():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    # only 5h present -> 7d dropped, no trailing separator; the kept window is
    # still labeled in "both" mode.
    assert menubar.format_title("loc@x.com", {"five_hour": {"pct": 9.0}}, s) == "⇄ 5h 9%"


def test_settings_auto_switch_defaults(tmp_path: Path):
    s = menubar.MenuBarSettings.load(tmp_path / "missing.json")
    assert s.auto_switch_enabled is False
    assert s.auto_switch_threshold == 95
    assert s.auto_switch_interval == 0


def test_settings_auto_switch_round_trip(tmp_path: Path):
    path = tmp_path / "settings.json"
    orig = menubar.MenuBarSettings(
        auto_switch_enabled=True,
        auto_switch_threshold=80,
        auto_switch_interval=180,
    )
    orig.save(path)
    assert menubar.MenuBarSettings.load(path) == orig


def test_settings_auto_timer_start_default(tmp_path: Path):
    s = menubar.MenuBarSettings.load(tmp_path / "missing.json")
    assert s.auto_timer_start_enabled is False


def test_settings_auto_timer_start_round_trip(tmp_path: Path):
    path = tmp_path / "settings.json"
    orig = menubar.MenuBarSettings(auto_timer_start_enabled=True)
    orig.save(path)
    assert menubar.MenuBarSettings.load(path) == orig


def test_state_defaults(tmp_path: Path):
    st = menubar.MenuBarState.load(tmp_path / "missing.json")
    assert st.last_noswap_notify_at == 0.0
    assert st.blocked == []


def test_state_round_trip(tmp_path: Path):
    path = tmp_path / "state.json"
    st = menubar.MenuBarState(last_noswap_notify_at=1750000123.0)
    st.save(path)
    assert menubar.MenuBarState.load(path) == st


def test_state_corrupt_falls_back(tmp_path: Path):
    path = tmp_path / "state.json"
    path.write_text("not json {", encoding="utf-8")
    assert menubar.MenuBarState.load(path) == menubar.MenuBarState()


def test_state_accepts_int_timestamps(tmp_path: Path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"last_noswap_notify_at": 1750000000}),
                    encoding="utf-8")
    st = menubar.MenuBarState.load(path)
    assert st.last_noswap_notify_at == 1750000000.0
    assert isinstance(st.last_noswap_notify_at, float)


def _acct(num, pct5, pct7, active=False):
    return (num, f"a{num}@x.com", active,
            {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7}})


def test_decide_active_has_headroom():
    accts = [_acct(1, 50, 10, active=True), _acct(2, 5, 5)]
    assert menubar.decide_auto_switch(accts, 95) == ("none", None)


def test_decide_active_over_5h_picks_best():
    # Headroom is compared on the SESSION scale: #3's weekly 80% is worth a whole
    # session of quota (0 on that scale), so #3 (5h 10%) has more immediate
    # headroom than #2 (5h 40%) and wins. No weekly resets -> ranking by headroom.
    accts = [_acct(1, 96, 10, active=True), _acct(2, 40, 30), _acct(3, 10, 80)]
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 3)


def test_decide_active_over_7d():
    # A 95% session threshold is a 99% WEEKLY threshold (weekly_threshold).
    accts = [_acct(1, 10, 99, active=True), _acct(2, 50, 20)]
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 2)
    accts = [_acct(1, 10, 97, active=True), _acct(2, 50, 20)]
    assert menubar.decide_auto_switch(accts, 95) == ("none", None)


def test_decide_skips_saturated_candidates():
    accts = [_acct(1, 99, 10, active=True), _acct(2, 96, 5), _acct(3, 97, 99)]
    assert menubar.decide_auto_switch(accts, 95) == ("no_candidate", None)


def test_decide_tie_break_by_7d_then_5h():
    # both candidates limiting=40 (5h-bound); lower raw 7d wins -> acct 3 (20 < 30)
    accts = [_acct(1, 99, 10, active=True), _acct(2, 40, 30), _acct(3, 40, 20)]
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 3)


def test_decide_tie_break_by_5h_when_worst_and_7d_equal():
    # Same raw 7d (40 -> far below the session axis on the weekly scale), so each
    # candidate's limiting % IS its 5h -> the lower 5h (acct 3) wins.
    accts = [_acct(1, 99, 10, active=True), _acct(2, 30, 40), _acct(3, 20, 40)]
    # acct2 key=(inf,30,40,30), acct3 key=(inf,20,40,20) -> acct3
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 3)


def test_decide_unknown_active():
    accts = [(1, "a@x", True, "no credentials"), _acct(2, 5, 5)]
    assert menubar.decide_auto_switch(accts, 95) == ("unknown_active", None)


def test_decide_active_missing_one_window_is_unknown():
    accts = [(1, "a@x", True, {"five_hour": {"pct": 99}}), _acct(2, 5, 5)]
    assert menubar.decide_auto_switch(accts, 95) == ("unknown_active", None)


def test_decide_excludes_unknown_candidate():
    accts = [_acct(1, 99, 10, active=True), (2, "b@x", False, None), _acct(3, 50, 50)]
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 3)


def test_decide_no_other_accounts():
    accts = [_acct(1, 99, 10, active=True)]
    assert menubar.decide_auto_switch(accts, 95) == ("no_candidate", None)


def test_decide_no_active_account():
    accts = [_acct(1, 50, 10), _acct(2, 5, 5)]
    assert menubar.decide_auto_switch(accts, 95) == ("none", None)


def test_plan_switch_acts_on_every_cycle_no_cooldown():
    # The auto-switch cooldown was removed: whenever a check cycle decides to
    # switch, it switches — including back-to-back cycles. Nothing rate-gates it.
    st, s = menubar.MenuBarState(), menubar.MenuBarSettings()
    for now in (0.0, 1.0, 2.0, 3.0):
        assert menubar.plan_auto_switch(("switch", 2), st, s, now) == ("switch", 2)


def test_cooldown_knobs_are_gone():
    # No phantom setting/menu that no longer does anything.
    assert not hasattr(menubar.MenuBarSettings(), "auto_switch_cooldown")
    assert not hasattr(menubar, "AUTO_COOLDOWN_CHOICES")
    assert not hasattr(menubar.MenuBarState(), "last_switch_at")


def test_no_candidate_notification_is_still_rate_limited():
    # Only the SWITCH gate was removed; the "nothing to switch to" notification
    # keeps its rate limit so it can't spam every cycle.
    st = menubar.MenuBarState(last_noswap_notify_at=4000.0)
    s = menubar.MenuBarSettings()
    assert menubar.plan_auto_switch(("no_candidate", None), st, s, 4001.0) == ("noop", None)


def test_plan_no_candidate_past_rate_limit():
    st = menubar.MenuBarState(last_noswap_notify_at=0.0)
    s = menubar.MenuBarSettings()
    assert menubar.plan_auto_switch(("no_candidate", None), st, s, 5000.0) == ("notify_noswap", None)


def test_plan_no_candidate_within_rate_limit():
    st = menubar.MenuBarState(last_noswap_notify_at=4000.0)
    s = menubar.MenuBarSettings()
    assert menubar.plan_auto_switch(("no_candidate", None), st, s, 5000.0) == ("noop", None)


def test_plan_none_and_unknown_are_noop():
    st, s = menubar.MenuBarState(), menubar.MenuBarSettings()
    assert menubar.plan_auto_switch(("none", None), st, s, 1e9) == ("noop", None)
    assert menubar.plan_auto_switch(("unknown_active", None), st, s, 1e9) == ("noop", None)


def test_snapshot_full_fetches_all(monkeypatch):
    seen = {}
    class _SW:
        _logger = type("L", (), {"debug": staticmethod(lambda *a, **k: None)})()
        def _build_accounts_info(self):
            creds = ""
            return [(1, "a@x", "", "", True, creds), (2, "b@x", "", "", False, creds)]
        def _collect_usage(self, info, only=None, force=False, max_fetch=None, max_age=None):
            seen["only"] = only
            return [None, None]
    menubar._snapshot(_SW(), full=True)
    assert seen["only"] is None  # full -> all accounts


def test_snapshot_incremental_fetches_active_only():
    seen = {}
    class _SW:
        _logger = type("L", (), {"debug": staticmethod(lambda *a, **k: None)})()
        def _build_accounts_info(self):
            return [(1, "a@x", "", "", False, ""), (2, "b@x", "", "", True, "")]
        def _collect_usage(self, info, only=None, force=False, max_fetch=None, max_age=None):
            seen["only"] = only
            return [None, None]
    menubar._snapshot(_SW(), full=False)
    assert seen["only"] == {"2"}  # incremental -> only the active account


def test_settings_strategy_default():
    assert menubar.MenuBarSettings().auto_switch_strategy == "reactive"


def test_settings_strategy_round_trip(tmp_path: Path):
    path = tmp_path / "s.json"
    s = menubar.MenuBarSettings(auto_switch_strategy="consume-first")
    s.save(path)
    assert menubar.MenuBarSettings.load(path).auto_switch_strategy == "consume-first"


def test_state_blocked_round_trip(tmp_path: Path):
    path = tmp_path / "state.json"
    st = menubar.MenuBarState(last_noswap_notify_at=1.0, blocked=["2", "3"])
    st.save(path)
    loaded = menubar.MenuBarState.load(path)
    assert loaded.blocked == ["2", "3"]
    assert loaded.last_noswap_notify_at == 1.0


def test_state_blocked_defaults_when_malformed(tmp_path: Path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"blocked": [1, 2]}), encoding="utf-8")  # non-str elems
    assert menubar.MenuBarState.load(path).blocked == []
    path.write_text(json.dumps({"blocked": "nope"}), encoding="utf-8")
    assert menubar.MenuBarState.load(path).blocked == []


def test_next_blocked_enter_stay_exit():
    prev = frozenset()
    # enter at >= threshold
    assert menubar.next_blocked({"1": 96.0}, 95, 5, prev) == frozenset({"1"})
    # stay blocked within the dead band (95-5=90 .. 95)
    assert menubar.next_blocked({"1": 92.0}, 95, 5, frozenset({"1"})) == frozenset({"1"})
    # exit only below threshold - hysteresis
    assert menubar.next_blocked({"1": 89.0}, 95, 5, frozenset({"1"})) == frozenset()
    # not blocked and below threshold -> stays out
    assert menubar.next_blocked({"1": 92.0}, 95, 5, frozenset()) == frozenset()


def test_next_blocked_unknown_carries_prev():
    assert menubar.next_blocked({"1": None}, 95, 5, frozenset({"1"})) == frozenset({"1"})
    assert menubar.next_blocked({"1": None}, 95, 5, frozenset()) == frozenset()


def test_resets_at_ts_orders_and_handles_missing():
    early = {"resets_at": "2026-06-24T07:00:00+00:00"}
    late = {"resets_at": "2026-06-26T07:00:00+00:00"}
    assert menubar._resets_at_ts(early) < menubar._resets_at_ts(late)
    assert menubar._resets_at_ts({"pct": 5.0}) == float("inf")   # no resets_at
    assert menubar._resets_at_ts({"resets_at": "garbage"}) == float("inf")
    assert menubar._resets_at_ts(None) == float("inf")


def _ra(num, pct5, pct7, active=False):
    return (num, f"a{num}@x.com", active,
            {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7}})


def test_decide_reactive_hysteresis_excludes_blocked_candidate():
    # active over limit; only peer (#2) is at 92 — within the 90..95 dead band.
    accts = [_ra(1, 99, 10, active=True), _ra(2, 92, 20)]
    # not blocked -> 92 < 95 -> eligible -> switch
    assert menubar.decide_auto_switch(accts, 95, frozenset()) == ("switch", 2)
    # blocked -> must clear 90 -> 92 >= 90 -> ineligible -> no candidate
    assert menubar.decide_auto_switch(accts, 95, frozenset({"2"})) == ("no_candidate", None)


def test_decide_reactive_unverifiable_when_only_peer_unreadable():
    accts = [_ra(1, 99, 10, active=True), (2, "b@x", False, "no credentials")]
    assert menubar.decide_auto_switch(accts, 95, frozenset()) == ("no_candidate_unverifiable", None)


def test_decide_reactive_exhausted_stays_no_candidate():
    accts = [_ra(1, 99, 10, active=True), _ra(2, 96, 50)]  # peer over limit, readable
    assert menubar.decide_auto_switch(accts, 95, frozenset()) == ("no_candidate", None)


def test_plan_silent_outcomes_are_noop():
    st, s = menubar.MenuBarState(), menubar.MenuBarSettings()
    assert menubar.plan_auto_switch(("no_candidate_unverifiable", None), st, s, 1e9) == ("noop", None)
    assert menubar.plan_auto_switch(("all_session_limited", None), st, s, 1e9) == ("noop", None)


def _cf(num, pct5, pct7, reset5, active=False):
    # reset5 is the 5h (session) reset — the consume-first ranking axis.
    # Eligibility still gates on the 7d (weekly) percentage being below cutoff.
    return (num, f"a{num}@x.com", active,
            {"five_hour": {"pct": pct5, "resets_at": reset5},
             "seven_day": {"pct": pct7}})

_R_EARLY = "2026-06-24T07:00:00+00:00"
_R_MID = "2026-06-25T07:00:00+00:00"
_R_LATE = "2026-06-26T07:00:00+00:00"


def test_consume_first_picks_soonest_session_reset():
    # active #1's session resets late; #2's resets early -> switch to #2
    # (consume the soonest-resetting session first).
    accts = [_cf(1, 10, 20, _R_LATE, active=True), _cf(2, 10, 20, _R_EARLY)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("switch", 2)


def test_consume_first_session_reset_gated_on_weekly_room():
    # #2's session resets soonest, but its weekly is over the cutoff -> excluded;
    # stay on the active, whose weekly still has room. The weekly cutoff is on
    # the session scale: a 95% threshold gates weekly at 99% (weekly_threshold).
    accts = [_cf(1, 10, 20, _R_LATE, active=True), _cf(2, 10, 99, _R_EARLY)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("none", None)
    # 98% weekly is still below that cutoff -> eligible -> switch.
    accts = [_cf(1, 10, 20, _R_LATE, active=True), _cf(2, 10, 98, _R_EARLY)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("switch", 2)


def test_consume_first_stays_when_active_is_optimal():
    accts = [_cf(1, 10, 20, _R_EARLY, active=True), _cf(2, 10, 20, _R_LATE)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("none", None)


def test_consume_first_tie_break_headroom_then_rotation():
    # equal reset -> more headroom (lower limiting %) wins; then rotation order.
    accts = [_cf(1, 99, 99, _R_LATE, active=True),
             _cf(2, 40, 30, _R_EARLY), _cf(3, 60, 30, _R_EARLY)]
    # #2 limiting=40, #3 limiting=60 -> #2
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("switch", 2)


def test_consume_first_tie_break_by_rotation_index():
    # #2 and #3 share reset time AND worst pct -> lower snapshot index (#2) wins.
    accts = [_cf(1, 99, 99, _R_LATE, active=True),
             _cf(2, 40, 40, _R_EARLY), _cf(3, 40, 40, _R_EARLY)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("switch", 2)


def test_consume_first_equal_reset_sticks_with_active_despite_peer_headroom():
    # Reset TIES must never demote the active account — not even for a peer with
    # far more headroom. Reset times are server-quantized (:30 boundaries), so two
    # accounts consumed in the same period tie exactly; ranking headroom above
    # activeness made usage leapfrog each check cycle -> constant A<->B switching.
    # Consume-first means: drain the current one, THEN the other.
    accts = [_cf(1, 60, 60, _R_EARLY, active=True), _cf(2, 10, 10, _R_EARLY)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("none", None)


def test_consume_first_equal_reset_no_pingpong_either_orientation():
    # Whichever of the two equal-reset accounts is active, it stays active:
    # the decision is stable under the usage leapfrog that a switch causes.
    a_active = [_cf(1, 60, 60, _R_EARLY, active=True), _cf(2, 59, 59, _R_EARLY)]
    b_active = [_cf(1, 60, 60, _R_EARLY), _cf(2, 61, 61, _R_EARLY, active=True)]
    assert menubar.decide_consume_first(a_active, 95, frozenset()) == ("none", None)
    assert menubar.decide_consume_first(b_active, 95, frozenset()) == ("none", None)


def test_consume_first_equal_reset_moves_on_when_active_is_consumed():
    # ...and once the active account IS consumed (over threshold -> ineligible),
    # the equal-reset peer takes over: one, then the other.
    accts = [_cf(1, 96, 60, _R_EARLY, active=True), _cf(2, 40, 40, _R_EARLY)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("switch", 2)


def test_consume_first_jittered_reset_boundary_is_a_tie():
    # Live-measured 2026-08-15: the API quantizes 5h resets to 10-min boundaries
    # but reports them with sub-second jitter that is RE-ROLLED on every fetch
    # (acct 9: 04:59:59.818, acct 10: 05:00:00.447 — same 05:00 boundary). Raw
    # comparison made the PRIMARY sort key flip order between refreshes, so the
    # active-wins tiebreak never engaged -> a switch every refresh cycle. Resets
    # within the same 5-min bucket must compare EQUAL, letting activeness decide.
    j9 = "2026-08-16T04:59:59.818076+00:00"
    j10 = "2026-08-16T05:00:00.447370+00:00"
    a_active = [_cf(9, 20, 38, j9, active=True), _cf(10, 2, 23, j10)]
    b_active = [_cf(9, 20, 38, j9), _cf(10, 2, 23, j10, active=True)]
    assert menubar.decide_consume_first(a_active, 90, frozenset()) == ("none", None)
    assert menubar.decide_consume_first(b_active, 90, frozenset()) == ("none", None)


def test_consume_first_jitter_rerolled_across_fetches_stays_stable():
    # The jitter direction can INVERT between fetches (9 later than 10 on one
    # fetch, earlier on the next). Whichever way it lands, the decision must not
    # change while the same account is active.
    for r9, r10 in [
        ("2026-08-16T05:00:00.9+00:00", "2026-08-16T04:59:59.1+00:00"),
        ("2026-08-16T04:59:59.1+00:00", "2026-08-16T05:00:00.9+00:00"),
    ]:
        accts = [_cf(9, 20, 38, r9, active=True), _cf(10, 2, 23, r10)]
        assert menubar.decide_consume_first(accts, 90, frozenset()) == ("none", None)


def test_consume_first_distinct_boundaries_still_ordered():
    # Genuinely different reset boundaries (10-min quantized -> >=10 min apart)
    # must NOT merge: soonest reset still wins across buckets.
    early = "2026-08-16T04:50:00.3+00:00"
    late = "2026-08-16T05:00:00.1+00:00"
    accts = [_cf(1, 10, 20, late, active=True), _cf(2, 10, 20, early)]
    assert menubar.decide_consume_first(accts, 90, frozenset()) == ("switch", 2)


def test_consume_first_all_session_limited_is_silent():
    # everyone 5h-saturated but weekly has room -> temporary, silent stay.
    accts = [_cf(1, 99, 10, _R_EARLY, active=True), _cf(2, 98, 20, _R_LATE)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("all_session_limited", None)


def test_consume_first_exhausted_notifies():
    accts = [_cf(1, 99, 99, _R_EARLY, active=True), _cf(2, 98, 99, _R_LATE)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("no_candidate", None)


def test_consume_first_unverifiable_is_silent():
    accts = [_cf(1, 99, 99, _R_EARLY, active=True), (2, "b@x", False, None)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("no_candidate_unverifiable", None)


def test_consume_first_unknown_active():
    accts = [(1, "a@x", True, "no credentials"), _cf(2, 10, 20, _R_EARLY)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("unknown_active", None)


def test_limiting_pct_by_account_per_strategy():
    accts = [_ra(1, 80, 50, active=True), (2, "b@x", False, None)]
    assert menubar.limiting_pct_by_account(accts, "reactive") == {"1": 80.0, "2": None}
    assert menubar.limiting_pct_by_account(accts, "consume-first") == {"1": 80.0, "2": None}


def test_evaluate_strategy_dispatch():
    accts = [_cf(1, 10, 20, _R_LATE, active=True), _cf(2, 10, 20, _R_EARLY)]
    assert menubar.evaluate_strategy("consume-first", accts, 95, frozenset()) == ("switch", 2)
    # reactive: active not over limit -> none
    assert menubar.evaluate_strategy("reactive", accts, 95, frozenset()) == ("none", None)



# --- reset countdown (computed LIVE from resets_at, not the frozen string) -----

import datetime as _dt

_NOW = 1_000_000.0


def _iso(delta_s):  # ISO-8601 for _NOW + delta_s, UTC
    return _dt.datetime.fromtimestamp(_NOW + delta_s, _dt.timezone.utc).isoformat()


def test_live_countdown_formats_from_resets_at():
    assert menubar._live_countdown({"resets_at": _iso(9 * 3600 + 5 * 60)}, _NOW) == "9h 5m"
    assert menubar._live_countdown({"resets_at": _iso(86400 + 19 * 3600)}, _NOW) == "1d 19h"
    assert menubar._live_countdown({"resets_at": _iso(34 * 60)}, _NOW) == "34m"


def test_live_countdown_none_when_passed_or_missing():
    assert menubar._live_countdown({"resets_at": _iso(-60)}, _NOW) is None   # already reset
    assert menubar._live_countdown({"pct": 5.0}, _NOW) is None               # no resets_at
    assert menubar._live_countdown("no credentials", _NOW) is None


def test_usage_summary_live_countdown_from_resets_at():
    usage = {
        "five_hour": {"pct": 42.0, "resets_at": _iso(2 * 3600 + 33 * 60)},
        "seven_day": {"pct": 18.0, "resets_at": _iso(86400 + 19 * 3600)},
        "spend": {"pct": 30.0},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h 42% (2h 33m) · 7d 18% (1d 19h) · $ 30%"


def test_usage_summary_omits_countdown_when_passed_or_missing():
    # 5h reset already passed (stale data) -> omit; 7d has no resets_at -> omit
    usage = {"five_hour": {"pct": 53.0, "resets_at": _iso(-60)}, "seven_day": {"pct": 8.0}}
    assert menubar.usage_summary(usage, _NOW) == "5h 53% · 7d 8%"


# --- LaunchAgent plist rendering (cswap --install-startup) -------------------

def test_render_launch_agent_plist_has_core_keys():
    xml = menubar.render_launch_agent_plist(
        label="com.claude-swap.menubar",
        program_args=["/path/python", "-m", "claude_swap", "--menubar"],
    )
    parsed = plistlib.loads(xml.encode("utf-8"))
    assert parsed["Label"] == "com.claude-swap.menubar"
    assert parsed["ProgramArguments"] == [
        "/path/python", "-m", "claude_swap", "--menubar",
    ]
    # Start at login and whenever the agent is bootstrapped.
    assert parsed["RunAtLoad"] is True
    # Must load into the GUI (Aqua) session: a menu-bar icon needs WindowServer,
    # and Keychain access only works from the user's unlocked GUI session.
    assert parsed["LimitLoadToSessionType"] == "Aqua"


def test_guard_against_terminal_suspend_ignores_sigtstp():
    """Ctrl+Z must not be able to suspend (freeze) the menu bar: SIGTSTP is set
    to SIG_IGN. Save/restore the disposition so we don't disable job control for
    the rest of the test session."""
    import signal

    prev = signal.getsignal(signal.SIGTSTP)
    try:
        menubar._guard_against_terminal_suspend()
        assert signal.getsignal(signal.SIGTSTP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTSTP, prev)


def test_render_launch_agent_plist_keepalive_respects_clean_quit():
    # Restart on crash, but a clean Quit from the menu must stay quit
    # (KeepAlive only when the process exited non-zero).
    xml = menubar.render_launch_agent_plist(
        label="x", program_args=["cswap", "--menubar"],
    )
    parsed = plistlib.loads(xml.encode("utf-8"))
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}


def test_render_launch_agent_plist_includes_log_paths_when_given():
    xml = menubar.render_launch_agent_plist(
        label="x",
        program_args=["cswap", "--menubar"],
        stdout_path="/tmp/out.log",
        stderr_path="/tmp/err.log",
    )
    parsed = plistlib.loads(xml.encode("utf-8"))
    assert parsed["StandardOutPath"] == "/tmp/out.log"
    assert parsed["StandardErrorPath"] == "/tmp/err.log"


def test_render_launch_agent_plist_omits_log_paths_when_absent():
    xml = menubar.render_launch_agent_plist(
        label="x", program_args=["cswap", "--menubar"],
    )
    parsed = plistlib.loads(xml.encode("utf-8"))
    assert "StandardOutPath" not in parsed
    assert "StandardErrorPath" not in parsed


def _fake_home(monkeypatch, tmp_path):
    monkeypatch.setattr(menubar.Path, "home", classmethod(lambda cls: tmp_path))


def _fake_completed(returncode=0, stderr=b""):
    """Minimal stand-in for subprocess.CompletedProcess (returncode + stderr)."""
    return type("CP", (), {"returncode": returncode, "stderr": stderr})()


def _capture_launchctl(monkeypatch, returncode=0, stderr=b""):
    """Stub subprocess.run so tests never load a real launchd agent.

    Returns a fake CompletedProcess so install_startup can inspect the bootstrap
    returncode without spawning launchctl.
    """
    calls: list[list[str]] = []

    def fake_run(*a, **k):
        calls.append(list(a[0]))
        return _fake_completed(returncode=returncode, stderr=stderr)

    monkeypatch.setattr(menubar.subprocess, "run", fake_run)
    return calls


@pytest.fixture
def menubar_extra_present(monkeypatch):
    """Make ``import rumps`` succeed so install_startup clears its dependency
    guard. CI runs without the [menubar] extra, so tests exercising the
    install/bootstrap path must declare rumps present rather than depend on the
    ambient interpreter."""
    monkeypatch.setitem(sys.modules, "rumps", types.ModuleType("rumps"))


def test_install_startup_writes_valid_plist_and_bootstraps(
    tmp_path, monkeypatch, menubar_extra_present
):
    _fake_home(monkeypatch, tmp_path)
    calls = _capture_launchctl(monkeypatch)

    path = menubar.install_startup()

    assert path == tmp_path / "Library/LaunchAgents/com.claude-swap.menubar.plist"
    parsed = plistlib.loads(path.read_bytes())
    assert parsed["Label"] == menubar.LAUNCH_AGENT_LABEL
    assert parsed["ProgramArguments"][-1] == "--menubar"
    # It must (re)load into the user's GUI domain.
    assert any("bootstrap" in c and any("gui/" in a for a in c) for c in calls)


def test_uninstall_startup_unloads_and_removes_plist(
    tmp_path, monkeypatch, menubar_extra_present
):
    _fake_home(monkeypatch, tmp_path)
    calls = _capture_launchctl(monkeypatch)

    path = menubar.install_startup()
    assert path.exists()

    existed = menubar.uninstall_startup()

    assert existed is True
    assert not path.exists()
    assert any("bootout" in c for c in calls)


def test_uninstall_startup_returns_false_when_not_installed(tmp_path, monkeypatch):
    _fake_home(monkeypatch, tmp_path)
    _capture_launchctl(monkeypatch)
    assert menubar.uninstall_startup() is False


# --- Finding 1: install_startup must surface a launchctl bootstrap failure -----

def test_install_startup_raises_when_bootstrap_fails(
    tmp_path, monkeypatch, menubar_extra_present
):
    # Over SSH/headless or under an MDM/SIP policy, `launchctl bootstrap gui/$UID`
    # returns non-zero and nothing is loaded. install_startup must NOT report
    # success: it raises ClaudeSwitchError so the CLI can report the real failure
    # instead of claiming the agent is installed and running.
    _fake_home(monkeypatch, tmp_path)

    def fake_run(*a, **k):
        argv = list(a[0])
        if "bootstrap" in argv:
            return _fake_completed(returncode=5, stderr=b"Could not find domain for: gui/501")
        return _fake_completed(returncode=0)

    monkeypatch.setattr(menubar.subprocess, "run", fake_run)

    with pytest.raises(menubar.ClaudeSwitchError) as exc:
        menubar.install_startup()
    # The captured launchctl stderr is surfaced for diagnosis.
    assert "Could not find domain" in str(exc.value)


def test_install_startup_retries_transient_bootstrap_failure(
    tmp_path, monkeypatch, menubar_extra_present
):
    # Re-installing over a running agent, the async bootout can leave the first
    # bootstrap racing ("already bootstrapped"). A transient failure that clears on
    # retry must NOT raise — the agent loads on a subsequent attempt.
    _fake_home(monkeypatch, tmp_path)
    monkeypatch.setattr(menubar.time, "sleep", lambda *_a, **_k: None)
    seq = {"n": 0}

    def fake_run(*a, **k):
        argv = list(a[0])
        if "bootstrap" in argv:
            seq["n"] += 1
            # First bootstrap fails (race), second succeeds.
            return _fake_completed(returncode=5 if seq["n"] == 1 else 0,
                                   stderr=b"Bootstrap failed: 5: Input/output error")
        return _fake_completed(returncode=0)

    monkeypatch.setattr(menubar.subprocess, "run", fake_run)
    path = menubar.install_startup()  # must not raise
    assert path.exists()
    assert seq["n"] >= 2  # retried past the transient failure


def test_install_startup_succeeds_when_bootstrap_ok(
    tmp_path, monkeypatch, menubar_extra_present
):
    # The common interactive-GUI path: bootstrap returns 0 -> no exception, and
    # the kickstart call still runs (install also launches the app immediately).
    _fake_home(monkeypatch, tmp_path)
    calls = _capture_launchctl(monkeypatch)  # returncode 0
    path = menubar.install_startup()
    assert path.exists()
    assert any("kickstart" in c for c in calls)


# --- install_startup must refuse a rumps-less interpreter ---------------------

def test_install_startup_refuses_when_menubar_extra_missing(tmp_path, monkeypatch):
    # The plist pins ``sys.executable``. If THAT interpreter can't import rumps,
    # the LaunchAgent crash-loops forever while --install-startup falsely reports
    # "installed and running" (the real bug that shipped a plist pointing at a
    # rumps-less dev venv). install_startup must refuse up front: raise, write no
    # plist, and touch neither launchd nor the filesystem.
    _fake_home(monkeypatch, tmp_path)
    # None in sys.modules makes ``import rumps`` raise ImportError in-process,
    # simulating an interpreter without the [menubar] extra — regardless of
    # whether the ambient interpreter actually has rumps.
    monkeypatch.setitem(sys.modules, "rumps", None)
    ran: list[list[str]] = []
    monkeypatch.setattr(
        menubar.subprocess, "run",
        lambda *a, **k: (ran.append(list(a[0])), _fake_completed())[1],
    )

    with pytest.raises(menubar.ClaudeSwitchError) as exc:
        menubar.install_startup()

    msg = str(exc.value)
    assert "rumps" in msg
    assert "menubar" in msg
    # The message names the offending interpreter — the diagnostic that pinpoints
    # which of several installs is the rumps-less one.
    assert sys.executable in msg
    # No half-installed state: no plist written, launchd never invoked.
    assert not menubar.launch_agent_plist_path().exists()
    assert ran == []


# --- Finding 2: uninstall_startup must survive a unlink TOCTOU race ------------

def test_uninstall_startup_tolerates_plist_vanishing_after_exists(
    tmp_path, monkeypatch, menubar_extra_present
):
    # Simulate the TOCTOU window: exists() returns True, then the plist is gone
    # before unlink() (a concurrent uninstall, manual rm, or external cleanup).
    # uninstall must not raise FileNotFoundError.
    _fake_home(monkeypatch, tmp_path)
    _capture_launchctl(monkeypatch)
    path = menubar.install_startup()
    assert path.exists()

    real_exists = menubar.Path.exists

    def exists_then_delete(self):
        result = real_exists(self)
        if self == path and result:
            # Delete the file in the window between exists() and unlink().
            real_unlink = type(self).unlink
            real_unlink(self)
        return result

    monkeypatch.setattr(menubar.Path, "exists", exists_then_delete)

    # Without missing_ok=True this raises FileNotFoundError.
    assert menubar.uninstall_startup() is True
    assert not path.exists()


# --- Findings 3/4/5: menu-bar banner notifications must route through ----------
# notify.notify (osascript, works from the non-bundled LaunchAgent) and never
# through rumps.notification (raises RuntimeError without a .app bundle).

import ast as _ast


def _menubar_source_tree():
    src_path = Path(menubar.__file__)
    return _ast.parse(src_path.read_text(encoding="utf-8"))


def _find_function(tree, name):
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"function {name!r} not found")


def _attr_calls(node, attr_path):
    """Yield Call nodes whose func is the dotted ``attr_path`` (e.g. 'rumps.notification')."""
    obj, attr = attr_path.split(".")
    for n in _ast.walk(node):
        if (
            isinstance(n, _ast.Call)
            and isinstance(n.func, _ast.Attribute)
            and n.func.attr == attr
            and isinstance(n.func.value, _ast.Name)
            and n.func.value.id == obj
        ):
            yield n


def test_no_rumps_notification_calls_remain():
    # rumps.notification raises under the LaunchAgent (no bundle id); every
    # banner must go through notify.notify instead. Comments/docstrings are
    # ignored because we inspect the AST, not the text.
    tree = _menubar_source_tree()
    calls = list(_attr_calls(tree, "rumps.notification"))
    assert calls == [], f"rumps.notification still called at lines {[c.lineno for c in calls]}"


def test_menubar_imports_notify():
    # The module must use the osascript notifier.
    assert hasattr(menubar, "notify")
    assert menubar.notify.notify.__module__ == "claude_swap.notify"


def test_notify_noswap_persists_timestamp_after_notifying():
    # Finding 4: the rate-limit timestamp (last_noswap_notify_at) must be written
    # AFTER the notification is dispatched, or a failed notification would burn the
    # NOSWAP_NOTIFY_EVERY budget and suppress retries for an hour.
    run_fn = _find_function(_menubar_source_tree(), "_maybe_auto_switch")
    notify_line = None
    persist_line = None
    for n in _ast.walk(run_fn):
        # The notify.notify call for the no-swap banner.
        if (
            isinstance(n, _ast.Call)
            and isinstance(n.func, _ast.Attribute)
            and n.func.attr == "notify"
            and isinstance(n.func.value, _ast.Name)
            and n.func.value.id == "notify"
        ):
            notify_line = n.lineno
        # The assignment self.state.last_noswap_notify_at = now
        if isinstance(n, _ast.Assign):
            for tgt in n.targets:
                if isinstance(tgt, _ast.Attribute) and tgt.attr == "last_noswap_notify_at":
                    persist_line = n.lineno
    assert notify_line is not None and persist_line is not None
    assert notify_line < persist_line, "must notify before persisting the rate-limit timestamp"


def test_browser_signin_refreshes_before_success_notification():
    # Finding 5: refresh_async(full=True) must run BEFORE the "Account added"
    # notification so a notification failure can never skip the UI refresh and
    # leave the just-added account missing from the menu.
    tree = _menubar_source_tree()
    worker = _find_function(tree, "worker")
    refresh_lines = []
    notify_lines = []
    for n in _ast.walk(worker):
        if (
            isinstance(n, _ast.Call)
            and isinstance(n.func, _ast.Attribute)
            and n.func.attr == "refresh_async"
        ):
            refresh_lines.append(n.lineno)
        if (
            isinstance(n, _ast.Call)
            and isinstance(n.func, _ast.Attribute)
            and n.func.attr == "notify"
            and isinstance(n.func.value, _ast.Name)
            and n.func.value.id == "notify"
        ):
            notify_lines.append(n.lineno)
    assert refresh_lines and notify_lines
    # The success-path refresh must precede the success-path "Account added" notify
    # (the earliest notify in source order).
    assert min(refresh_lines) < min(notify_lines), \
        "must refresh before the success notification"


# --- Finding 6: consume-first must not switch off an equally-optimal active ----

def test_consume_first_stays_on_tie_when_active_listed_after_peer():
    # Active account ties a peer on BOTH the 5h reset time AND worst-pct, and the
    # active account is listed AFTER the equally-good peer. The active account is
    # already optimal -> stay, not a pointless switch to the peer.
    accts = [_cf(1, 10, 10, _R_EARLY), _cf(2, 10, 10, _R_EARLY, active=True)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("none", None)


# --- Finding 7: consume-first must not churn off a healthy active account whose
# 5h reset time is missing/unparseable (API omitted resets_at). ----------------

def _cf_no_reset(num, pct5, pct7, active=False):
    return (num, f"a{num}@x.com", active,
            {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7}})  # no resets_at


def test_consume_first_stays_when_active_reset_missing():
    # Active #2 has a healthy 5h pct but no resets_at; peer #1 has a parseable
    # reset. The active must not be demoted below the peer (an unknown reset is
    # "no information", not "resets last").
    accts = [_cf(1, 10, 10, _R_EARLY), _cf_no_reset(2, 10, 10, active=True)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("none", None)


def test_consume_first_missing_active_reset_does_not_switch_to_worse_peer():
    # Active #2 has huge headroom (5%/5%) but no resets_at; peer #1 is far worse
    # (50%/50%) with a parseable reset. Switching to the strictly worse account
    # would be wrong.
    accts = [_cf(1, 50, 50, _R_EARLY), _cf_no_reset(2, 5, 5, active=True)]
    assert menubar.decide_consume_first(accts, 95, frozenset()) == ("none", None)


# --- account_detail_lines (Feature 1: flat indented status view) -------------
# Mirrors the CLI's per-window tree rows in the dropdown. format_reset is mocked
# so the clock/countdown are deterministic and free of tz/now coupling.

def test_account_detail_lines_both_windows(monkeypatch):
    resets = {"r5": ("4h 46m", "18:59"), "r7": ("2d 3h", "Jul 1 09:00")}
    monkeypatch.setattr(menubar.oauth, "format_reset", lambda ra: resets[ra])
    usage = {
        "five_hour": {"pct": 5, "resets_at": "r5"},
        "seven_day": {"pct": 42, "resets_at": "r7"},
    }
    assert menubar.account_detail_lines(usage) == [
        "5h:  5%   resets 18:59   in 4h 46m",
        "7d: 42%   resets Jul 1 09:00   in 2d 3h",
    ]


def test_account_detail_lines_omits_window_with_unknown_pct(monkeypatch):
    monkeypatch.setattr(menubar.oauth, "format_reset", lambda ra: ("1h", "10:00"))
    usage = {
        "five_hour": {"resets_at": "x"},          # no pct -> omitted
        "seven_day": {"pct": 30, "resets_at": "x"},
    }
    assert menubar.account_detail_lines(usage) == ["7d: 30%   resets 10:00   in 1h"]


def test_account_detail_lines_omits_reset_segment_when_no_resets_at():
    # No resets_at -> just the percent, and format_reset is never called.
    assert menubar.account_detail_lines({"five_hour": {"pct": 12}}) == ["5h: 12%"]


def test_account_detail_lines_omits_reset_segment_when_unparseable(monkeypatch):
    def boom(_ra):
        raise ValueError("bad date")
    monkeypatch.setattr(menubar.oauth, "format_reset", boom)
    usage = {"five_hour": {"pct": 12, "resets_at": "not-a-date"}}
    assert menubar.account_detail_lines(usage) == ["5h: 12%"]


def test_account_detail_lines_non_dict_returns_empty():
    assert menubar.account_detail_lines("rate limited") == []
    assert menubar.account_detail_lines(None) == []
    assert menubar.account_detail_lines({}) == []


def test_account_detail_lines_ignores_spend_window():
    # Only the 5h/7d rate-limit windows are rendered; the $ spend axis is omitted.
    usage = {"five_hour": {"pct": 5}, "spend": {"pct": 30}}
    assert menubar.account_detail_lines(usage) == ["5h:  5%"]


# --- group_running_instances (Feature 1: "Running instances" section) --------
# Grouping mirrors switcher.status exactly, reusing the same printer helpers.

from claude_swap.process_detection import ClaudeSession, IdeInstance  # noqa: E402


def _session(entrypoint, cwd, pid=1234):
    return ClaudeSession(
        pid=pid, session_id="s", cwd=cwd, started_at=0,
        kind="interactive", entrypoint=entrypoint,
    )


def _ide(ide_name, folders, pid=4321, port=5000):
    return IdeInstance(
        port=port, pid=pid, ide_name=ide_name, workspace_folders=list(folders),
    )


def test_group_running_instances_counts_sessions_per_group():
    sessions = [
        _session("cli", "/work/a"),
        _session("cli", "/work/a"),
        _session("claude-vscode", "/work/b"),
    ]
    groups = menubar.group_running_instances(sessions, [])
    assert ("CLI", "/work/a", 2, False) in groups
    assert ("VS Code", "/work/b", 1, False) in groups
    assert len(groups) == 2


def test_group_running_instances_merges_ide_into_session_group():
    # A session and an IDE lockfile on the same folder collapse into one group.
    sessions = [_session("claude-vscode", "/work/proj")]
    ides = [_ide("Visual Studio Code", ["/work/proj"])]
    assert menubar.group_running_instances(sessions, ides) == [
        ("VS Code", "/work/proj", 1, True),
    ]


def test_group_running_instances_ide_only_group_per_folder():
    ides = [_ide("Cursor", ["/work/x", "/work/y"])]
    assert menubar.group_running_instances([], ides) == [
        ("Cursor", "/work/x", 0, True),
        ("Cursor", "/work/y", 0, True),
    ]


def test_group_running_instances_empty():
    assert menubar.group_running_instances([], []) == []


def test_group_running_instances_abbreviates_home(monkeypatch, tmp_path):
    _fake_home(monkeypatch, tmp_path)
    sess = _session("cli", str(tmp_path / "Dev" / "proj"))
    assert menubar.group_running_instances([sess], []) == [
        ("CLI", "~/Dev/proj", 1, False),
    ]


# --- format_instance_row (Feature 1) -----------------------------------------

def test_format_instance_row_sessions_and_ide():
    assert menubar.format_instance_row(("VS Code", "~/Dev/TL-Starnav", 2, True)) == (
        "VS Code   ~/Dev/TL-Starnav  (2 sessions, IDE)"
    )


def test_format_instance_row_single_session_is_singular():
    assert menubar.format_instance_row(("CLI", "~/x", 1, False)) == "CLI   ~/x  (1 session)"


def test_format_instance_row_ide_only():
    assert menubar.format_instance_row(("Cursor", "~/y", 0, True)) == "Cursor   ~/y  (IDE)"


# --- _snapshot grows a grouped "instances" list (Feature 1) ------------------

class _SnapSW:
    _logger = type("L", (), {"debug": staticmethod(lambda *a, **k: None)})()

    def _build_accounts_info(self):
        return [(1, "a@x", "", "", True, "")]

    def _collect_usage(self, info, only=None, force=False, max_fetch=None, max_age=None):
        return [None]


def test_snapshot_includes_grouped_instances(monkeypatch):
    monkeypatch.setattr(
        menubar, "get_running_instances",
        lambda: ([_session("claude-vscode", "/work/a")],
                 [_ide("Visual Studio Code", ["/work/a"])]),
    )
    snap = menubar._snapshot(_SnapSW(), full=True)
    assert snap["instances"] == [("VS Code", "/work/a", 1, True)]


def test_snapshot_instances_degrade_to_empty_on_failure(monkeypatch):
    def boom():
        raise OSError("filesystem unavailable")
    monkeypatch.setattr(menubar, "get_running_instances", boom)
    snap = menubar._snapshot(_SnapSW(), full=True)
    assert snap["instances"] == []


def test_snapshot_degraded_path_includes_empty_instances(monkeypatch):
    class _BrokenSW:
        _logger = type("L", (), {"debug": staticmethod(lambda *a, **k: None)})()

        def _build_accounts_info(self):
            raise RuntimeError("boom")

    snap = menubar._snapshot(_BrokenSW(), full=True)
    assert snap["instances"] == []
    assert snap["accounts"] == []


# ---------------------------------------------------------------------------
# Single-instance guard — only one menu-bar process may run at a time
# ---------------------------------------------------------------------------


def test_single_instance_lock_blocks_a_second_holder(tmp_path: Path):
    # The first caller acquires the menu-bar lock; a second concurrent caller
    # (a second `cswap --menubar`) must be refused so two copies can't run and
    # fight over the active account / auto-switch state.
    lock1 = menubar._acquire_menubar_lock(tmp_path, timeout=0)
    assert lock1 is not None
    try:
        assert menubar._acquire_menubar_lock(tmp_path, timeout=0) is None
    finally:
        lock1.release()


def test_single_instance_lock_reacquirable_after_release(tmp_path: Path):
    # When the holder exits (lock released), a fresh instance can acquire again.
    lock1 = menubar._acquire_menubar_lock(tmp_path, timeout=0)
    assert lock1 is not None
    lock1.release()
    lock2 = menubar._acquire_menubar_lock(tmp_path, timeout=0)
    assert lock2 is not None
    lock2.release()


def test_login_item_menu_state_checked_only_when_enabled():
    assert menubar.login_item_menu_state("enabled") == 1
    assert menubar.login_item_menu_state("not-registered") == 0
    assert menubar.login_item_menu_state("requires-approval") == 0
    assert menubar.login_item_menu_state("unavailable") == 0


# ---------------------------------------------------------------------------
# Dead-credential edge detection (drives the one-time re-auth notification)
# ---------------------------------------------------------------------------

_DEAD = "token expired"  # == json_output.USAGE_TOKEN_EXPIRED


def test_dead_credential_edge_detected_once():
    # A backup account going dead is reported once; the same dead state on the
    # next snapshot is NOT re-reported (edge-only, so the user gets one banner).
    accounts = [
        (1, "a@x.com", True, {"five_hour": {"pct": 5.0}}),   # active, healthy
        (4, "b@x.com", False, _DEAD),                        # backup, DEAD
    ]
    newly, m = menubar.detect_dead_credential_edges({}, accounts)
    assert newly == [(4, "b@x.com")]
    assert "4" in m

    newly2, m2 = menubar.detect_dead_credential_edges(m, accounts)
    assert newly2 == []            # still dead -> no new banner
    assert "4" in m2


def test_active_token_expired_never_flagged():
    # The active account's token expiring is Claude Code's job to refresh, so it
    # must never trigger a re-auth banner.
    accounts = [(1, "a@x.com", True, _DEAD)]
    newly, m = menubar.detect_dead_credential_edges({}, accounts)
    assert newly == []
    assert m == {}


def test_dead_recovery_then_dead_re_notifies():
    dead = [(4, "b@x.com", False, _DEAD)]
    healthy = [(4, "b@x.com", False, {"five_hour": {"pct": 5.0}})]

    newly, m = menubar.detect_dead_credential_edges({}, dead)
    assert newly == [(4, "b@x.com")]

    # Recovered: dropped from the map (so a later re-death is a fresh edge).
    newly, m = menubar.detect_dead_credential_edges(m, healthy)
    assert newly == [] and m == {}

    # Dead again -> a new edge -> re-notified.
    newly, m = menubar.detect_dead_credential_edges(m, dead)
    assert newly == [(4, "b@x.com")]


# ---------------------------------------------------------------------------
# Fable-5 weekly limit display
# ---------------------------------------------------------------------------


def test_account_detail_lines_includes_fable_row():
    usage = {
        "five_hour": {"pct": 8.0},
        "model_weekly": {"Fable": {"pct": 46.0, "is_active": True, "severity": "normal"}},
    }
    lines = menubar.account_detail_lines(usage)
    assert any(line.startswith("Fable: 46%") for line in lines)
    # existing windows still render
    assert any(line.startswith("5h:") for line in lines)


def test_account_detail_lines_no_fable_when_absent():
    usage = {"five_hour": {"pct": 8.0}, "seven_day": {"pct": 27.0}}
    lines = menubar.account_detail_lines(usage)
    assert not any("Fable" in line for line in lines)


def test_usage_signature_reflects_fable_change():
    # A Fable-only pct change must alter the render signature so the menu rebuilds
    # to show the new value (otherwise a Fable-only update would be invisible).
    a = {"five_hour": {"pct": 8.0}, "model_weekly": {"Fable": {"pct": 46.0}}}
    b = {"five_hour": {"pct": 8.0}, "model_weekly": {"Fable": {"pct": 99.0}}}
    assert menubar._usage_signature(a) != menubar._usage_signature(b)


# ---------------------------------------------------------------------------
# Last-resort Fable avoidance in auto-swap
# ---------------------------------------------------------------------------


def _acct_fable(num, pct5, pct7, fable_pct=None, active=False):
    usage = {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7}}
    if fable_pct is not None:
        usage["model_weekly"] = {"Fable": {"pct": fable_pct}}
    return (num, f"a{num}@x.com", active, usage)


def test_fable_exhausted_helper():
    assert menubar.fable_exhausted({"model_weekly": {"Fable": {"pct": 100.0}}}) is True
    assert menubar.fable_exhausted({"model_weekly": {"Fable": {"pct": 99.0}}}) is False
    assert menubar.fable_exhausted({"five_hour": {"pct": 5.0}}) is False  # unknown -> ok
    assert menubar.fable_exhausted("rate limited") is False


def test_auto_switch_prefers_fable_healthy_over_fable_exhausted():
    # Exhausted peer 3 ranks BETTER on 5h/7d, but is skipped for the Fable-healthy
    # peer 2 (last-resort avoidance never picks a Fable-exhausted target first).
    accts = [
        _acct_fable(1, 99, 99, active=True),
        _acct_fable(2, 20, 20, fable_pct=None),   # healthy, worse primary
        _acct_fable(3, 5, 5, fable_pct=100.0),     # exhausted, better primary
    ]
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 2)


def test_auto_switch_falls_back_when_all_fable_exhausted():
    accts = [
        _acct_fable(1, 99, 99, active=True),
        _acct_fable(2, 20, 20, fable_pct=100.0),
        _acct_fable(3, 5, 5, fable_pct=100.0),     # better primary
    ]
    # All peers Fable-exhausted -> don't stall; pick the best by existing order.
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 3)


def test_auto_switch_unknown_fable_treated_as_ok():
    accts = [
        _acct_fable(1, 99, 99, active=True),
        _acct_fable(2, 5, 5, fable_pct=None),      # unknown fable -> ok, best primary
        _acct_fable(3, 20, 20, fable_pct=50.0),
    ]
    assert menubar.decide_auto_switch(accts, 95) == ("switch", 2)


def test_consume_first_avoids_fable_exhausted_peer():
    soon = "2026-07-23T00:00:00+00:00"
    late = "2026-07-24T00:00:00+00:00"
    accts = [
        (1, "a1", True, {"five_hour": {"pct": 99, "resets_at": soon},
                         "seven_day": {"pct": 10}}),
        (2, "a2", False, {"five_hour": {"pct": 10, "resets_at": late},
                          "seven_day": {"pct": 10}}),
        (3, "a3", False, {"five_hour": {"pct": 10, "resets_at": soon},
                          "seven_day": {"pct": 10},
                          "model_weekly": {"Fable": {"pct": 100.0}}}),
    ]
    # Peer 3 resets soonest (would win) but is Fable-exhausted -> peer 2 chosen.
    assert menubar.decide_consume_first(accts, 95) == ("switch", 2)


def test_usage_summary_renders_login_expired():
    # The token-expired sentinel renders as the user-facing "login expired"
    # (the account row's one-liner), not the raw internal string.
    from claude_swap.json_output import USAGE_TOKEN_EXPIRED
    assert menubar.usage_summary(USAGE_TOKEN_EXPIRED) == "login expired"
    # other sentinels pass through unchanged
    assert menubar.usage_summary("rate limited") == "rate limited"


def test_reauth_outcome_message_identity_match():
    m = menubar.reauth_outcome_message(4, "b@x.com", "b@x.com")
    assert "4" in m and "re-authenticated" in m.lower()

def test_reauth_outcome_message_identity_mismatch():
    # Signing in as a different account must NOT claim the target was fixed.
    m = menubar.reauth_outcome_message(4, "b@x.com", "other@x.com")
    assert "other@x.com" in m
    assert "4" in m and "still needs" in m.lower()

def test_reauth_outcome_message_no_email():
    m = menubar.reauth_outcome_message(4, "b@x.com", None)
    assert "4" in m and "still needs" in m.lower()


class TestMenuFontSize:
    """The dropdown must fit the screen: with 8 accounts (each carrying detail rows,
    a Fable row and a sign-in row) plus the graph, the menu grew taller than the
    display. The menu text is rendered at a configurable point size, defaulting
    smaller than the macOS default (14pt), and settable live from the menu.
    """

    def test_default_is_smaller_than_the_macos_default(self):
        assert menubar.menu_font_size(menubar.MenuBarSettings()) < 14.0

    def test_reads_the_configured_size(self):
        s = menubar.MenuBarSettings(menu_font_size=13)
        assert menubar.menu_font_size(s) == 13.0

    def test_clamped_to_a_usable_range(self):
        assert menubar.menu_font_size(menubar.MenuBarSettings(menu_font_size=1)) >= 8.0
        assert menubar.menu_font_size(menubar.MenuBarSettings(menu_font_size=99)) <= 18.0

    def test_bad_value_falls_back_to_the_default(self):
        class _Bad:
            menu_font_size = "huge"
        assert menubar.menu_font_size(_Bad()) == menubar.menu_font_size(
            menubar.MenuBarSettings()
        )

    def test_choices_are_offered_and_include_the_default(self):
        assert menubar.MenuBarSettings().menu_font_size in menubar.MENU_FONT_CHOICES

    def test_size_survives_a_save_load_round_trip(self, tmp_path):
        p = tmp_path / "settings.json"
        menubar.MenuBarSettings(menu_font_size=10).save(p)
        assert menubar.MenuBarSettings.load(p).menu_font_size == 10


class TestUsageThresholdAlerts:
    """Notify when the ACTIVE account crosses 75/90/95% so the user can swap in time.

    Two independent axes: the binding window (worst of 5h/7d) and the weekly Fable
    limit. Edge-only — one alert per upward crossing, naming the highest threshold
    reached — and it re-arms once usage falls back (a window reset), so the next
    cycle alerts again. Pure / import-safe.
    """

    @staticmethod
    def _acct(pct, *, fable=None, num=4, active=True):
        usage = {"five_hour": {"pct": pct}, "seven_day": {"pct": 0.0}}
        if fable is not None:
            usage["model_weekly"] = {"Fable": {"pct": fable}}
        return [(num, "a@x.com", active, usage)]

    def test_crossing_a_threshold_alerts_once(self):
        alerts, state = menubar.detect_usage_alerts({}, self._acct(76.0))
        assert len(alerts) == 1
        assert "75" in alerts[0][1] and "a@x.com" in alerts[0][1]
        # Staying above the same threshold does NOT re-alert.
        again, state2 = menubar.detect_usage_alerts(state, self._acct(80.0))
        assert again == []

    def test_each_higher_threshold_alerts_again(self):
        _, state = menubar.detect_usage_alerts({}, self._acct(76.0))
        alerts, state = menubar.detect_usage_alerts(state, self._acct(91.0))
        assert len(alerts) == 1 and "90" in alerts[0][1]
        alerts, _ = menubar.detect_usage_alerts(state, self._acct(96.0))
        assert len(alerts) == 1 and "95" in alerts[0][1]

    def test_jump_past_several_fires_one_alert_for_the_highest(self):
        alerts, _ = menubar.detect_usage_alerts({}, self._acct(96.0))
        assert len(alerts) == 1
        assert "95" in alerts[0][1] and "75" not in alerts[0][1]

    def test_below_threshold_is_silent_and_rearms_after_reset(self):
        assert menubar.detect_usage_alerts({}, self._acct(74.9))[0] == []
        _, state = menubar.detect_usage_alerts({}, self._acct(96.0))
        # Window resets -> usage drops -> state clears -> crossing alerts again.
        _, state = menubar.detect_usage_alerts(state, self._acct(2.0))
        alerts, _ = menubar.detect_usage_alerts(state, self._acct(76.0))
        assert len(alerts) == 1 and "75" in alerts[0][1]

    def test_backup_accounts_never_alert(self):
        alerts, _ = menubar.detect_usage_alerts({}, self._acct(99.0, active=False))
        assert alerts == []

    def test_fable_is_an_independent_axis(self):
        # Low 5h/7d but high Fable -> exactly one Fable-labelled alert.
        alerts, state = menubar.detect_usage_alerts({}, self._acct(10.0, fable=91.0))
        assert len(alerts) == 1
        assert "fable" in alerts[0][1].lower() and "90" in alerts[0][1]
        # Both axes can alert in the same round, one each.
        alerts, _ = menubar.detect_usage_alerts(state, self._acct(96.0, fable=96.0))
        assert len(alerts) == 2
        assert sum("fable" in m.lower() for _, m in alerts) == 1

    def test_unknown_usage_never_alerts(self):
        for usage in (None, "rate limited", menubar.USAGE_TOKEN_EXPIRED, {}):
            alerts, _ = menubar.detect_usage_alerts({}, [(4, "a@x.com", True, usage)])
            assert alerts == []


class TestReauthAlwaysAvailable:
    """Every non-active account offers an in-place sign-in, whatever its state.

    Gating the re-auth row on "login expired" left the user stuck when an account
    showed anything else (rate limited / usage unavailable): the only way to renew a
    login was to switch the active account. Sign-in must always be reachable.
    """

    def test_expired_account_gets_the_prominent_warning(self):
        title = menubar.reauth_menu_title(menubar.USAGE_TOKEN_EXPIRED, False)
        assert title is not None
        assert "sign in" in title.lower() and "expired" in title.lower()

    def test_healthy_account_still_offers_sign_in(self):
        title = menubar.reauth_menu_title({"five_hour": {"pct": 10.0}}, False)
        assert title is not None
        assert "sign in" in title.lower()
        assert "expired" not in title.lower()      # quiet, not an alarm

    def test_rate_limited_account_offers_sign_in(self):
        # The state that stranded the user: transient, but re-auth must be reachable.
        title = menubar.reauth_menu_title("rate limited", False)
        assert title is not None and "sign in" in title.lower()

    def test_active_account_has_no_reauth_row(self):
        # Claude Code owns the live credential; it prompts for itself.
        assert menubar.reauth_menu_title({"five_hour": {"pct": 10.0}}, True) is None
        assert menubar.reauth_menu_title(menubar.USAGE_TOKEN_EXPIRED, True) is None


# --- rebuild_menu must release rumps' callback registry -----------------------
# rumps registers EVERY MenuItem (even callback=None) in the class-level dict
# NSApp._ns_to_py_and_callback and Menu.clear() never unregisters it, so each
# rebuild_menu (~80 items, every ~30s under rolling refresh) leaked its items,
# their submenus and closures for the life of the process — 2.4M NSMenuItems /
# ~3.8 GB after 10 days of uptime.


class _FakeMenu(dict):
    """Stand-in for a rumps Menu/MenuItem: a dict of children + its NS handle."""

    def __init__(self, ns=None):
        super().__init__()
        self._menuitem = ns


class _FakeSeparator:
    """rumps.SeparatorMenuItem: an NS handle, no children, never registered."""

    def __init__(self, ns):
        self._menuitem = ns


def _rumps_dispatch(registry, ns_item):
    """What rumps 0.4.0's NSApp.callback_ does when AppKit sends a menu action:
    an UNGUARDED registry lookup, then the callback. A missing entry raises
    KeyError into AppKit, which logs "Exception thrown while attempting to
    perform a menu item's action" and drops the click."""
    item, callback = registry[ns_item]
    return callback(item)


def _register_generation(root, registry, n, clicks, tag):
    """Populate ``root`` the way rebuild_menu does: n rows, one submenu child."""
    for i in range(n):
        item = _FakeMenu(ns=object())
        registry[item._menuitem] = (item, lambda _s, k=f"{tag}-{i}": clicks.append(k))
        root[f"row-{i}"] = item
    root["sep"] = _FakeSeparator(object())  # never registered by rumps
    sub = _FakeMenu(ns=object())
    registry[sub._menuitem] = (sub, None)
    child = _FakeMenu(ns=object())
    registry[child._menuitem] = (child, lambda _s, k=f"{tag}-child": clicks.append(k))
    sub["child"] = child
    root["Add account"] = sub


def _rebuild(root, registry, retired, clicks, tag, n=3):
    """One rebuild_menu cycle in production order: retire, clear, re-populate."""
    retired = menubar._retire_menu_items(root, registry, retired)
    root.clear()
    _register_generation(root, registry, n, clicks, tag)
    return retired


class TestRetireMenuItems:
    def test_click_on_item_discarded_by_latest_rebuild_still_dispatches(self):
        # AppKit sends menuDidClose: BEFORE dispatching the clicked item's action,
        # and menuDidClose_ flushes the deferred rebuild — so the clicked item is
        # discarded first. It must still be registered when the action arrives.
        registry, clicks = {}, []
        root = _FakeMenu()
        _register_generation(root, registry, 3, clicks, "gen1")
        clicked_row = root["row-1"]._menuitem
        clicked_child = root["Add account"]["child"]._menuitem

        _rebuild(root, registry, [], clicks, "gen2")

        _rumps_dispatch(registry, clicked_row)
        _rumps_dispatch(registry, clicked_child)
        assert clicks == ["gen1-1", "gen1-child"]

    def test_retired_generation_is_released_on_the_following_rebuild(self):
        registry, clicks = {}, []
        root = _FakeMenu()
        _register_generation(root, registry, 3, clicks, "gen1")
        gen1 = [root["row-0"]._menuitem, root["Add account"]["child"]._menuitem]

        retired = _rebuild(root, registry, [], clicks, "gen2")
        _rebuild(root, registry, retired, clicks, "gen3")

        for ns_item in gen1:
            assert ns_item not in registry

    def test_registry_stays_bounded_across_rebuilds(self):
        # The original leak: rumps' clear() never unregisters, so without
        # retirement the registry grows by a full menu every rebuild.
        registry, clicks = {}, []
        root = _FakeMenu()
        _register_generation(root, registry, 5, clicks, "gen0")
        retired = []
        for g in range(50):
            retired = _rebuild(root, registry, retired, clicks, f"gen{g}", n=5)
        # 7 registered items per generation (5 rows + submenu + child):
        # the live menu plus the one retired generation, never more.
        assert len(registry) == 14

    def test_leaves_entries_outside_the_menu_alone(self):
        registry, clicks = {"elsewhere": (object(), None)}, []
        root = _FakeMenu()
        _register_generation(root, registry, 2, clicks, "gen1")
        retired = _rebuild(root, registry, [], clicks, "gen2")
        _rebuild(root, registry, retired, clicks, "gen3")
        assert "elsewhere" in registry

    def test_missing_registry_is_a_no_op(self):
        # A future rumps without the private dict must never break the menu.
        root = _FakeMenu()
        _register_generation(root, {}, 2, [], "gen1")
        assert menubar._retire_menu_items(root, None, ["stale"]) == []


class TestRumpsCallbackRegistry:
    def test_finds_the_private_registry(self):
        registry = {}
        fake = types.SimpleNamespace(
            rumps=types.SimpleNamespace(
                NSApp=types.SimpleNamespace(_ns_to_py_and_callback=registry)
            )
        )
        assert menubar._rumps_callback_registry(fake) is registry

    def test_absent_registry_is_none(self):
        assert menubar._rumps_callback_registry(types.ModuleType("rumps")) is None


def test_rebuild_menu_retires_items_before_clearing():
    # rebuild_menu is rumps glue (never executed in CI), so guard the call
    # order structurally: retirement must run before self.menu.clear(), while
    # the outgoing items are still reachable through self.menu.
    fn = _find_function(_menubar_source_tree(), "rebuild_menu")
    release_lines = [
        n.lineno
        for n in _ast.walk(fn)
        if isinstance(n, _ast.Call)
        and isinstance(n.func, _ast.Name)
        and n.func.id == "_retire_menu_items"
    ]
    clear_lines = [
        n.lineno
        for n in _ast.walk(fn)
        if isinstance(n, _ast.Call)
        and isinstance(n.func, _ast.Attribute)
        and n.func.attr == "clear"
    ]
    assert release_lines, "rebuild_menu never retires rumps' callback registry"
    assert clear_lines
    assert min(release_lines) < min(clear_lines)
