"""macOS menu bar app for claude-swap (``cswap --menubar``).

A thin GUI shell over ``ClaudeAccountSwitcher`` — it never re-implements
account logic. Built on ``rumps`` (an optional extra, macOS only). The pure
helpers below (settings, formatting, plist rendering) are import-safe without
rumps so they can be unit-tested in CI; ``rumps`` is imported lazily inside
the app glue.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from claude_swap import login_item, net_packets, notify, oauth
from claude_swap.credentials import looks_like_api_key
from claude_swap.json_output import USAGE_TOKEN_EXPIRED
from claude_swap.exceptions import ClaudeSwitchError, CredentialReadError
from claude_swap.locking import FileLock
from claude_swap.printer import abbreviate_path, entrypoint_label, ide_short_name
from claude_swap.process_detection import get_running_instances

ICON = "⇄"
# Backup accounts each refresh once per interval; the ACTIVE account polls
# ACTIVE_REFRESH_FACTOR times faster (see _active_roll_interval). The old 15s/30s
# choices are gone: with the active account already at the endpoint's 15s floor
# from the 1-minute setting, they only added requests without adding freshness.
REFRESH_CHOICES: tuple[int, ...] = (60, 120, 300)
ACTIVE_REFRESH_FACTOR = 4
AUTO_THRESHOLD_CHOICES: tuple[int, ...] = (80, 90, 95)
WARM_COOLDOWN = 600  # seconds an account is skipped after a successful warm/send
AUTO_CHECK_CHOICES: tuple[int, ...] = (0, 15, 30, 60, 180, 300)  # 0 == with display refresh
AUTO_STRATEGY_CHOICES: tuple[str, ...] = ("reactive", "consume-first")
AUTO_HYSTERESIS = 5.0  # dead band (percent) that prevents auto-switch thrash
TITLE_PCT_CHOICES: tuple[str, ...] = ("off", "5h", "7d", "both")
_FULL_REFRESH_EVERY = 300  # seconds between full (all-account) usage refreshes
APP_TITLE = "claude-swap 2"  # user-visible app name (notification banner title)


@dataclass
class MenuBarSettings:
    """User-configurable menu bar behavior, persisted as JSON."""

    show_account_name: bool = True
    title_pct: str = "both"  # one of TITLE_PCT_CHOICES
    refresh_interval: int = 60
    auto_switch_enabled: bool = False
    auto_switch_threshold: int = 95
    auto_switch_interval: int = 0  # 0 == evaluate with each display refresh
    auto_switch_strategy: str = "reactive"  # one of AUTO_STRATEGY_CHOICES
    auto_timer_start_enabled: bool = False
    # Point size for every dropdown row. Smaller than the macOS default (14pt) so
    # the menu — 8 accounts x (row + detail lines + Fable + sign-in), plus the
    # graph — still fits the screen height. int (not float) so a plain JSON number
    # survives load()'s isinstance type check.
    menu_font_size: int = 11

    @classmethod
    def load(cls, path: Path) -> "MenuBarSettings":
        """Load settings, falling back to defaults on any problem.

        Unknown keys are ignored; a value whose type doesn't match the field
        default is dropped (that field keeps its default). A missing or
        unparseable file yields all-defaults.
        """
        defaults = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        kwargs = {}
        for f in fields(cls):
            if f.name in raw and isinstance(raw[f.name], type(getattr(defaults, f.name))):
                kwargs[f.name] = raw[f.name]
        # A persisted interval from a build with other choices (15s/30s) maps to
        # the nearest valid choice, so the Settings submenu always has a checked
        # entry and the rolling drivers never run off an unsupported cadence.
        if "refresh_interval" in kwargs:
            kwargs["refresh_interval"] = normalize_refresh_interval(kwargs["refresh_interval"])
        return cls(**kwargs)

    def save(self, path: Path) -> None:
        """Write settings as pretty JSON, creating parent directories."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


def normalize_refresh_interval(value) -> int:
    """Snap a refresh interval to :data:`REFRESH_CHOICES`.

    A valid choice is kept; anything else rounds UP to the next choice (a legacy
    15s/30s setting becomes 1 minute) and caps at the longest; a non-positive or
    non-numeric value falls back to the default. Pure / import-safe.
    """
    default = MenuBarSettings.refresh_interval
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return default
    for choice in REFRESH_CHOICES:
        if value <= choice:
            return choice
    return REFRESH_CHOICES[-1]


@dataclass
class MenuBarState:
    """Notification/blocked bookkeeping for the auto-switcher, persisted as JSON.

    Separate from MenuBarSettings: settings are user choices, state is runtime
    bookkeeping that survives a relaunch. There is no switch cooldown — the
    auto-switch logic runs on every check cycle — so no switch timestamp is kept.
    """

    last_noswap_notify_at: float = 0.0
    blocked: list[str] = field(default_factory=list)  # 5h/limit-blocked account nums

    @classmethod
    def load(cls, path: Path) -> "MenuBarState":
        """Load state; defaults on missing/corrupt. Int timestamps coerce to float."""
        defaults = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        kwargs = {}
        for f in fields(cls):
            default = getattr(defaults, f.name)
            val = raw.get(f.name)
            if isinstance(default, float):
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    kwargs[f.name] = float(val)
            elif isinstance(default, list):
                if isinstance(val, list) and all(isinstance(x, str) for x in val):
                    kwargs[f.name] = list(val)
        return cls(**kwargs)

    def save(self, path: Path) -> None:
        """Write state as pretty JSON, creating parent directories."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


def tightest_pct(usage: dict | str | None) -> float | None:
    """Highest 5h/7d utilization percentage, or None if unknown.

    Mirrors ``oauth.account_headroom`` (which returns ``100 - max(pct)``) but
    surfaces the utilization itself for display. Spend is excluded — it isn't
    a rate-limit window.
    """
    if not isinstance(usage, dict):
        return None
    pcts = [
        window["pct"]
        for window in (usage.get("five_hour"), usage.get("seven_day"))
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float))
    ]
    return max(pcts) if pcts else None


def _live_countdown(window: dict | str | None, now: float) -> str | None:
    """Time until a usage window resets, computed live from ``resets_at``.

    The cached usage dict's ``countdown`` string is frozen at fetch time, so a
    stale (e.g. last-known-good) entry would show a wrong remaining time. Deriving
    it from the absolute ``resets_at`` keeps it correct between/without refetches.
    Returns ``None`` when there's no ``resets_at`` or it has already passed (the
    cached value is stale — omit rather than show a wrong/negative countdown).
    """
    ts = _resets_at_ts(window)
    if ts == float("inf"):
        return None
    remaining = int(ts - now)
    if remaining <= 0:
        return None
    days, rem = divmod(remaining, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def usage_summary(usage: dict | str | None, now: float | None = None) -> str:
    """One-line usage summary for an account row (reset countdown computed live)."""
    if isinstance(usage, str):
        # The token-expired sentinel is shown to the user as "login expired"
        # (the row invites a re-sign-in); other sentinels pass through verbatim.
        if usage == USAGE_TOKEN_EXPIRED:
            return "login expired"
        return usage
    if usage is None:
        return "usage unavailable"
    if now is None:
        now = time.time()
    parts: list[str] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = usage.get(key)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            seg = f"{label} {window['pct']:.0f}%"
            countdown = _live_countdown(window, now)
            if countdown:
                seg += f" ({countdown})"  # time until this window resets
            parts.append(seg)
    spend = usage.get("spend")
    if isinstance(spend, dict) and isinstance(spend.get("pct"), (int, float)):
        parts.append(f"$ {spend['pct']:.0f}%")
    return " · ".join(parts) if parts else "usage unavailable"


_STRATEGY_SHORT_LABELS = {"reactive": "Reactive", "consume-first": "Consume-first"}


def auto_switch_strategy_label(strategy: str) -> str:
    """Short, human-facing name for an auto-switch strategy (unknown -> as-is)."""
    return _STRATEGY_SHORT_LABELS.get(strategy, strategy)


def _fmt_mmss(seconds: float) -> str:
    """Whole seconds as ``M:SS`` (negative clamps to ``0:00``)."""
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def auto_switch_countdown_text(seconds_to_next: float, cadence: int) -> str:
    """The live 'next check' line: countdown to the next eval plus its cadence.

    Once the countdown hits zero the (background) usage check is running and the
    next-eval time hasn't advanced yet, so show a 'Checking now…' activity hint
    rather than a frozen ``0:00``.
    """
    if seconds_to_next <= 0:
        return f"Checking now… (every {cadence}s)"
    return f"Next check: {_fmt_mmss(seconds_to_next)} (every {cadence}s)"


_AUTO_SWITCH_FAIL_COOLDOWN = 60.0  # seconds before retrying after a failed auto-switch
_ROLL_MIN_INTERVAL = 15.0  # never fetch faster than this, however many accounts:
# matches the usage endpoint's observed ~1-success/15s per-IP tolerance so a full
# account list doesn't re-trip the 429 storm (a 5s floor let 8 accounts flap 429s).


def _roll_interval(refresh_interval: float, n_accounts: int) -> float:
    """Seconds between single-account rolls so all accounts refresh once per
    ``refresh_interval`` — floored so a large account list can't fetch fast
    enough to re-trip the usage endpoint's per-IP 429."""
    return max(_ROLL_MIN_INTERVAL, refresh_interval / max(1, n_accounts))


def _active_roll_interval(refresh_interval: float, near_limit: bool) -> float:
    """Seconds between polls of the ACTIVE account.

    The active account is the one burning quota, so it refreshes
    :data:`ACTIVE_REFRESH_FACTOR` times faster than the backups (1 min -> 15s,
    2 min -> 30s, 5 min -> 75s), floored at the endpoint's tolerance. Inside the
    near-limit band of the auto-switch threshold it drops to the floor whatever
    the setting: that is exactly when a poll-to-poll gap can hide the crossing.
    """
    if near_limit:
        return _ROLL_MIN_INTERVAL
    return max(_ROLL_MIN_INTERVAL, refresh_interval / ACTIVE_REFRESH_FACTOR)


_DISPATCH_GAP = _ROLL_MIN_INTERVAL / 2  # min spacing between ANY two fetch dispatches:
# the two drivers exclude each other via the guard, but exclusion alone lets them
# fire one round-trip apart whenever both are due (both sit on the 15s floor at a
# 1-min interval with 4+ backups) — the burst pattern that 429s the endpoint. A
# half-floor gap interleaves them evenly instead, and each keeps its own period.


def _dispatch_allowed(app, now: float) -> bool:
    """May a rolling driver start a fetch now? (no worker in flight, gap elapsed)"""
    if app._refresh_guard.in_flight:
        return False
    return now - getattr(app, "_last_fetch_dispatch", 0.0) >= _DISPATCH_GAP


def _active_roll_state(app, now: float) -> tuple[float, float] | None:
    """``(seconds since the last active poll, its period)`` or None if nothing to poll."""
    accounts = app.snapshot.get("accounts") or ()
    if not accounts:
        return None
    near = active_near_limit(
        accounts, getattr(app, "_usage_samples", {}) or {},
        app.settings.auto_switch_threshold, now,
    )
    return now - app._last_active_roll, _active_roll_interval(app.settings.refresh_interval, near)


def _backup_roll_state(app, now: float) -> tuple[float, float] | None:
    """``(seconds since the last backups roll, its period)`` or None if no backups."""
    accounts = app.snapshot.get("accounts") or ()
    n_backups = sum(1 for a in accounts if not a[2])
    if n_backups == 0:
        return None
    return now - app._last_roll, _roll_interval(app.settings.refresh_interval, n_backups)


def _maybe_roll_active(app) -> bool:
    """Poll the ACTIVE account's usage if its (fast) cadence is due.

    Separate driver from the backups roll (:func:`_maybe_roll`) so the two
    cadences never compete for the single stalest-first slot. ``max_age`` is
    half the period: the driver owns the cadence, so the cache TTL must never be
    able to skip a due poll on timer jitter, yet a poll moments after a manual
    "Refresh now" is still deduplicated. Skips (without stamping) while a worker
    is in flight or within :data:`_DISPATCH_GAP` of the last dispatch, so it
    retries on the next tick. Returns True if it dispatched.
    """
    now = time.time()
    state = _active_roll_state(app, now)
    if state is None:
        return False
    age, interval = state
    if age < interval or not _dispatch_allowed(app, now):
        return False
    app._last_active_roll = now
    app._last_fetch_dispatch = now
    app.refresh_async(full=False, max_fetch=1, scope="active", max_age=interval / 2)
    return True


def _maybe_roll(app) -> bool:
    """Fetch ONE backup account's usage if the backups roll is due.

    Spreads the backups' usage-API calls across the refresh interval — one
    account per :func:`_roll_interval` of the BACKUP count — so each backup
    refreshes once per interval and a burst never trips the endpoint's per-IP
    429. ``_collect_usage``'s stalest-first order rotates successive rolls across
    the backups. The active account has its own, faster driver
    (:func:`_maybe_roll_active`). Driven by the common-modes tick so it rolls
    whether the menu is open or closed. Returns True if it dispatched.
    """
    now = time.time()
    state = _backup_roll_state(app, now)
    if state is None:
        return False
    age, interval = state
    if age < interval or not _dispatch_allowed(app, now):
        return False
    app._last_roll = now
    app._last_fetch_dispatch = now
    app.refresh_async(full=True, max_fetch=1, scope="backups", max_age=interval / 2)
    return True


def _maybe_roll_all(app) -> None:
    """Run the rolling drivers: at most ONE dispatch per tick, most-overdue first.

    "Overdue" is relative to each driver's own period (``age / period``), so when
    both are due neither can systematically win the slot — the one that has
    waited the larger fraction of its period goes first and the other follows
    once :data:`_DISPATCH_GAP` has elapsed. With both on the 15s floor this
    settles into an even 7.5s interleave with each driver keeping its period.
    """
    now = time.time()
    a = _active_roll_state(app, now)
    b = _backup_roll_state(app, now)
    a_overdue = (a[0] / a[1]) if a else -1.0
    b_overdue = (b[0] / b[1]) if b else -1.0
    order = (_maybe_roll_active, _maybe_roll) if a_overdue >= b_overdue else (_maybe_roll, _maybe_roll_active)
    for driver in order:
        if driver(app):
            return


def auto_switch_header_lines(
    enabled: bool, strategy: str, cadence: int, seconds_to_next: float
) -> list[str]:
    """Status-header rows for the top of the menu.

    Enabled -> on/off, method, and a live countdown line (the only row the sync
    tick re-titles each second). Disabled -> a single ``OFF`` line, since there
    is no check to count down to.
    """
    if not enabled:
        return ["Auto-swap: OFF"]
    return [
        "Auto-swap: ON",
        f"Method: {auto_switch_strategy_label(strategy)}",
        auto_switch_countdown_text(seconds_to_next, cadence),
    ]


def auto_timer_start_label(enabled: bool) -> str:
    """Menu label for the auto-timer-start toggle line (ON/OFF)."""
    return f"Auto timer start: {'ON' if enabled else 'OFF'}"


def toggle_auto_timer_start(settings: "MenuBarSettings") -> "MenuBarSettings":
    """Return ``settings`` with ``auto_timer_start_enabled`` negated (pure).

    Import-safe helper so the menu callback's flip logic is unit-testable
    without rumps; the callback mutates in place, this returns the same object.
    """
    settings.auto_timer_start_enabled = not settings.auto_timer_start_enabled
    return settings


def login_item_menu_state(status: str) -> int:
    """Checkmark state (1/0) for the 'Start at login' item given a status string."""
    return 1 if status == "enabled" else 0


def format_refresh_age(valid_at: float | None, now: float) -> str:
    """Compact 'time since last valid usage refresh' (e.g. ``"3m ago"``).

    Empty when unknown (no successful fetch yet, or a clock-skew future stamp).
    Lets each row show how stale its (retained) usage is under a rate limit,
    instead of wiping the data.
    """
    if not valid_at or now < valid_at:
        return ""
    d = int(now - valid_at)
    if d < 60:
        return f"{d}s ago"
    if d < 3600:
        return f"{d // 60}m ago"
    return f"{d // 3600}h ago"


def format_account_label(
    num: int, email: str, usage: dict | str | None, now: float | None = None
) -> str:
    """Build one account row's menu label, with a 'last valid refresh' age.

    The age (``↻ <n> ago``) shows how fresh each account's usage is — under a
    usage-API rate limit the last-known ``%`` is kept and simply ages, rather
    than being wiped, so the row stays useful and the staleness is visible.
    """
    if now is None:
        now = time.time()
    label = f"{num}  {email}  {usage_summary(usage, now)}"
    if isinstance(usage, dict):
        age = format_refresh_age(usage.get("validAt"), now)
        if age:
            label += f"   ↻ {age}"
    return label


def account_detail_lines(usage: dict | str | None) -> list[str]:
    """Per-window detail rows for the dropdown, mirroring the CLI's usage tree.

    Each known rate-limit window (5h, 7d) becomes a row like
    ``"5h:  5%   resets 18:59   in 4h 46m"``. The clock-time + countdown are
    derived live from ``resets_at`` via :func:`oauth.format_reset` — the exact
    formatter the CLI uses — so a stale (cached) ``clock``/``countdown`` can't
    show a wrong time. A window with unknown ``pct`` is omitted entirely; the
    reset segment is dropped when ``resets_at`` is missing or unparseable.
    """
    if not isinstance(usage, dict):
        return []

    def _row(label: str, window: dict) -> str | None:
        pct = window.get("pct")
        if not isinstance(pct, (int, float)):
            return None
        row = f"{label}: {pct:>2.0f}%"
        resets_at = window.get("resets_at")
        if isinstance(resets_at, str):
            try:
                countdown, clock = oauth.format_reset(resets_at)
            except ValueError:
                pass  # unparseable -> show the percent without a reset segment
            else:
                row += f"   resets {clock}   in {countdown}"
        return row

    lines: list[str] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = usage.get(key)
        if isinstance(window, dict):
            row = _row(label, window)
            if row is not None:
                lines.append(row)
    # Model-scoped weekly limits (Fable-5 today; any future model limit) render
    # as their own rows labelled by model name, after the 5h/7d windows.
    model_weekly = usage.get("model_weekly")
    if isinstance(model_weekly, dict):
        for name, window in model_weekly.items():
            if isinstance(window, dict):
                row = _row(name, window)
                if row is not None:
                    lines.append(row)
    return lines


def group_running_instances(sessions, ides) -> list[tuple[str, str, int, bool]]:
    """Group running Claude Code sessions/IDEs for the dropdown.

    Mirrors ``switcher.status`` exactly: sessions group by
    ``(entrypoint_label, abbreviated cwd)``; each IDE lockfile contributes its
    workspace folders under ``(ide_short_name, abbreviated folder)``. A session
    and an IDE pointing at the same folder collapse into one group. Returns
    ``(label, folder, session_count, has_ide)`` tuples in first-seen order
    (sessions before IDE-only folders).
    """
    groups: dict[tuple[str, str], dict[str, int]] = {}
    for session in sessions:
        key = (entrypoint_label(session.entrypoint), abbreviate_path(session.cwd))
        groups.setdefault(key, {"sessions": 0, "ide": 0})["sessions"] += 1
    for ide in ides:
        name = ide_short_name(ide.ide_name)
        for folder in ide.workspace_folders:
            key = (name, abbreviate_path(folder))
            groups.setdefault(key, {"sessions": 0, "ide": 0})["ide"] += 1
    return [
        (label, folder, counts["sessions"], counts["ide"] > 0)
        for (label, folder), counts in groups.items()
    ]


def format_instance_row(group: tuple[str, str, int, bool]) -> str:
    """Render one running-instance group row, e.g.
    ``"VS Code   ~/Dev/TL-Starnav  (2 sessions, IDE)"``.

    The ``(... sessions, IDE)`` suffix mirrors ``switcher.status``: the session
    count is singular for 1, and ``IDE`` is appended when an IDE lockfile points
    at the same folder.
    """
    label, folder, session_count, has_ide = group
    parts: list[str] = []
    if session_count:
        parts.append(f"{session_count} session{'s' if session_count > 1 else ''}")
    if has_ide:
        parts.append("IDE")
    return f"{label}   {folder}  ({', '.join(parts)})"


def _local_part(email: str, limit: int = 12) -> str:
    """Email text before '@', truncated with a trailing '*' marker."""
    local = email.split("@", 1)[0]
    if len(local) > limit:
        return local[: limit - 1] + "*"
    return local


def format_title(
    active_email: str | None,
    active_usage: dict | str | None,
    settings: MenuBarSettings,
) -> str:
    """Build the menu-bar title from the active account and settings."""
    if active_email is None:
        return ICON
    segments: list[str] = []
    if settings.show_account_name:
        segments.append(_local_part(active_email))
    # In "both" mode the two percentages are otherwise indistinguishable, so
    # prefix each with a short window label ("5h"/"7d"). In single-window modes
    # the menu item already names the window, so the bare percentage is clear.
    both = settings.title_pct == "both"
    if settings.title_pct in ("5h", "both"):
        p = _window_pct(active_usage, "five_hour")
        if p is not None:
            segments.append(f"5h {p:.0f}%" if both else f"{p:.0f}%")
    if settings.title_pct in ("7d", "both"):
        p = _window_pct(active_usage, "seven_day")
        if p is not None:
            segments.append(f"7d {p:.0f}%" if both else f"{p:.0f}%")
    if not segments:
        return ICON
    return f"{ICON} " + " · ".join(segments)


NOSWAP_NOTIFY_EVERY = 3600  # seconds between repeat "no fresh account" notifications


def _window_pct(usage: dict | str | None, key: str) -> float | None:
    """Utilization pct for a usage window (``five_hour``/``seven_day``), or None."""
    if isinstance(usage, dict):
        window = usage.get(key)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            return float(window["pct"])
    return None


def _worst_pct(usage: dict | str | None) -> float | None:
    """Higher of the RAW 5h/7d utilization, or None if either window is unknown.

    Informational (usage alerts): the auto-switch decisions use
    :func:`_limiting_pct`, which puts the weekly window on the session scale.
    """
    five = _window_pct(usage, "five_hour")
    seven = _window_pct(usage, "seven_day")
    if five is None or seven is None:
        return None
    return max(five, seven)


WEEKLY_SCALE = 5.0  # a weekly window is worth this many sessions of quota


def weekly_equivalent_pct(seven: float) -> float:
    """Map a WEEKLY utilization onto the SESSION scale for threshold checks.

    The weekly budget is about :data:`WEEKLY_SCALE` sessions' worth, so weekly
    headroom is worth five times session headroom: 98% weekly (2% left, i.e. a
    tenth of a session) is as tight as 90% session; 96% weekly ~ 80% session.
    ``100 - (100 - seven) * WEEKLY_SCALE`` — 100 stays 100; low weekly usage goes
    (harmlessly) negative, so it never out-ranks the session axis in a ``max``.
    """
    return 100.0 - (100.0 - float(seven)) * WEEKLY_SCALE


def weekly_threshold(threshold: float) -> float:
    """The weekly % at which a SESSION threshold triggers (90 -> 98, 80 -> 96)."""
    return 100.0 - (100.0 - float(threshold)) / WEEKLY_SCALE


def _limiting_pct(usage: dict | str | None) -> float | None:
    """Auto-switch 'limiting %' on the session scale: ``max(5h, weekly-equiv(7d))``.

    None if either window is unknown (an account with unreadable usage is never
    auto-selected). This is what every decision compares against the user's
    threshold, so "switch at 90%" means 90% of a session OR 98% of the week —
    not 90% of the week, which used to swap accounts days early.
    """
    five = _window_pct(usage, "five_hour")
    seven = _window_pct(usage, "seven_day")
    if five is None or seven is None:
        return None
    return max(five, weekly_equivalent_pct(seven))


def threshold_label(pct: int) -> str:
    """Settings-row text for a threshold choice, with its weekly equivalent."""
    return f"{pct}%  (weekly {weekly_threshold(pct):.0f}%)"


def fable_exhausted(usage: dict | str | None) -> bool:
    """True when this account's weekly Fable-5 limit is spent (pct >= 100).

    Unknown Fable usage (no ``model_weekly`` / no ``Fable`` entry / non-numeric
    pct) is NOT exhausted — auto-swap never penalizes an account on missing data
    (mirrors the "unknown headroom is never auto-skipped" invariant). Used only as
    a last-resort tiebreak: a Fable-exhausted account is avoided as a switch target
    unless every candidate is Fable-exhausted. Fable is deliberately kept OUT of
    ``_worst_pct``/headroom — it must never, by itself, block a switch.
    """
    if not isinstance(usage, dict):
        return False
    mw = usage.get("model_weekly")
    if not isinstance(mw, dict):
        return False
    fable = mw.get("Fable")
    if not isinstance(fable, dict):
        return False
    pct = fable.get("pct")
    return isinstance(pct, (int, float)) and pct >= 100


def next_blocked(
    limiting_by_account: dict[str, float | None],
    threshold: float,
    hysteresis: float,
    prev_blocked,
) -> frozenset[str]:
    """Sticky 'at-limit' set with a dead band, to stop auto-switch thrash.

    An account enters the set when its limiting % is ``>= threshold`` and leaves
    only when it drops below ``threshold - hysteresis``. Unknown (``None``) usage
    carries the prior membership — a network blip never unblocks an account.
    """
    nxt: set[str] = set()
    for num, pct in limiting_by_account.items():
        if pct is None:
            if num in prev_blocked:
                nxt.add(num)
            continue
        if num in prev_blocked:
            if pct >= threshold - hysteresis:
                nxt.add(num)
        elif pct >= threshold:
            nxt.add(num)
    return frozenset(nxt)


def _resets_at_ts(window: dict | str | None) -> float:
    """POSIX timestamp of a usage window's ``resets_at``; inf if missing/bad.

    Total — never raises. A far-future/past ``resets_at`` can make
    ``.timestamp()`` raise ``OverflowError``/``OSError`` on some platforms, and
    an unparseable string raises ``ValueError``; all fall through to ``inf`` so
    a bad value ranks last (never auto-selected). A timezone-naive timestamp is
    normalized to UTC before conversion so it orders consistently against
    UTC-aware peers (treating it as *local* time would reorder the consume-first
    ranking depending on the host's offset).
    """
    if isinstance(window, dict):
        ra = window.get("resets_at")
        if isinstance(ra, str):
            try:
                dt = datetime.fromisoformat(ra)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except (ValueError, OverflowError, OSError):
                pass
    return float("inf")


_RESET_BUCKET = 300.0  # seconds; resets are 10-min quantized server-side, so
# 5-min rounding merges the reported jitter without merging distinct boundaries.


def _reset_bucket(ts: float) -> float:
    """Round a reset timestamp to its logical boundary for COMPARISON.

    The API quantizes 5h resets to 10-minute boundaries but reports them with
    sub-second jitter that is re-rolled on every fetch (measured 2026-08-15:
    04:59:59.818 vs 05:00:00.447 for the same boundary). Comparing raw values
    made consume-first's primary sort key flip order between refreshes — the
    active-wins tiebreak never engaged, and auto-switch flapped every cycle.
    Rounding to the nearest 5 minutes makes same-boundary resets compare EQUAL
    while keeping genuinely different (>=10 min apart) boundaries distinct.
    Total: inf/NaN pass through unchanged.
    """
    if ts != ts or ts == float("inf") or ts == float("-inf"):
        return ts
    return round(ts / _RESET_BUCKET) * _RESET_BUCKET


def decide_auto_switch(
    accounts: list[tuple[int, str, bool, dict | str | None]],
    threshold: float,
    blocked=frozenset(),
) -> tuple[str, int | None]:
    """Reactive auto-switch: switch when the active account hits the threshold.

    "Hits the threshold" is on the session scale (:func:`_limiting_pct`): the
    5h window at ``threshold`` OR the 7d window at :func:`weekly_threshold`.
    Candidates must be below the same (scaled) limit; ``blocked`` is the
    hysteresis set (account-number strings at/over limit) and a blocked
    candidate must clear ``threshold - AUTO_HYSTERESIS`` to be eligible again.

    Candidate ranking: the account whose WEEKLY window resets soonest first —
    its remaining weekly quota is the closest to being lost, so spend it — then
    most headroom (lowest limiting %, then raw 7d, then 5h). Weekly resets are
    bucketed (:func:`_reset_bucket`) so the API's re-rolled jitter can't reorder
    same-boundary resets between refreshes; a missing reset (idle window) ranks
    after every known one. Returns ``("switch", num)``, ``("none", None)``,
    ``("unknown_active", None)``, ``("no_candidate", None)`` (all peers exhausted),
    or ``("no_candidate_unverifiable", None)`` (a peer's usage was unreadable).
    Total — never raises.
    """
    active = next((a for a in accounts if a[2]), None)
    if active is None:
        return ("none", None)
    active_limiting = _limiting_pct(active[3])
    if active_limiting is None:
        return ("unknown_active", None)
    if active_limiting < threshold:
        return ("none", None)

    candidates: list[tuple[float, float, float, float, int, bool]] = []
    any_unverifiable = False
    for num, _email, is_active, usage in accounts:
        if is_active:
            continue
        limiting = _limiting_pct(usage)
        if limiting is None:
            any_unverifiable = True
            continue
        limit = threshold - AUTO_HYSTERESIS if str(num) in blocked else threshold
        if limiting >= limit:
            continue
        seven = _window_pct(usage, "seven_day")
        five = _window_pct(usage, "five_hour")
        weekly_reset = _reset_bucket(_resets_at_ts(usage.get("seven_day")))
        candidates.append((weekly_reset, limiting, seven, five, num, fable_exhausted(usage)))
    if not candidates:
        return ("no_candidate_unverifiable", None) if any_unverifiable else ("no_candidate", None)
    candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]))
    # Last-resort Fable avoidance: prefer a Fable-healthy candidate (in the ranked
    # order); fall back to a Fable-exhausted one only if EVERY candidate is
    # exhausted (never stall). Fable is not in the sort key, so the primary
    # ranking is unchanged within each group.
    fable_ok = [c for c in candidates if not c[5]]
    chosen = fable_ok[0] if fable_ok else candidates[0]
    return ("switch", chosen[4])


def decide_consume_first(
    accounts: list[tuple[int, str, bool, dict | str | None]],
    threshold: float,
    blocked=frozenset(),
) -> tuple[str, int | None]:
    """Proactive 'consume the soonest-resetting session first' strategy.

    Eligible accounts have 5h not blocked (hysteresis) AND 7d (weekly) below the
    threshold — on the session scale, i.e. below :func:`weekly_threshold` (see
    :func:`weekly_equivalent_pct`); the eligible account whose 5h (session) window resets soonest is
    optimal (reset ties: the ACTIVE account first, then most headroom, then
    rotation order). The weekly-below-cutoff gate means a weekly-exhausted account
    is never chosen even if its session resets soon. The active account winning
    reset ties is load-bearing: reset times are server-quantized, so equal resets
    are common, and any tiebreak that can rank a peer above the active account
    flip-flops as usage leapfrogs — the active account is consumed fully, then the
    peer. A missing/unparseable 5h reset time on the active account never demotes
    it below peers (an unknown reset means "no information", not "resets last"). Returns ``("switch", num)``, ``("none", None)`` (already
    optimal), ``("unknown_active", None)``, ``("no_candidate", None)`` (all
    weekly-exhausted -> notify), ``("no_candidate_unverifiable", None)``, or
    ``("all_session_limited", None)`` (weekly room but all 5h-blocked -> silent).
    Total — never raises.
    """
    active = next((a for a in accounts if a[2]), None)
    if active is None:
        return ("none", None)
    if _window_pct(active[3], "five_hour") is None or _window_pct(active[3], "seven_day") is None:
        return ("unknown_active", None)

    # The active account's known 5h (session) reset; if it's missing/unparseable
    # we treat it as "no information" rather than the worst case, so a peer never
    # displaces a healthy active account just because the API omitted its resets_at.
    # Bucketed (5-min) so same-boundary resets compare equal despite the API's
    # re-rolled sub-second jitter — see _reset_bucket.
    active_reset = _reset_bucket(_resets_at_ts(active[3].get("five_hour")))

    eligible: list[tuple[float, float, int, int, int, bool]] = []
    any_unverifiable = False
    any_weekly_room = False
    for idx, (num, _email, is_active, usage) in enumerate(accounts):
        five = _window_pct(usage, "five_hour")
        seven = _window_pct(usage, "seven_day")
        if five is None or seven is None:
            if not is_active:
                any_unverifiable = True
            continue
        seven_equiv = weekly_equivalent_pct(seven)  # weekly on the session scale
        if seven_equiv < threshold:
            any_weekly_room = True
        limit5 = threshold - AUTO_HYSTERESIS if str(num) in blocked else threshold
        if five < limit5 and seven_equiv < threshold:
            reset = _reset_bucket(_resets_at_ts(usage.get("five_hour")))
            # If the active account's reset is unknown, don't let a peer's known
            # (finite) reset rank ahead of it: raise the peer's reset to the
            # active's (inf) so only headroom/rotation can distinguish them.
            if not is_active and active_reset == float("inf"):
                reset = active_reset
            # A Fable-exhausted PEER is a last-resort target; the active account is
            # never demoted for Fable (the goal is to avoid switching TO an
            # exhausted account, not to switch AWAY from an exhausted active one).
            fable_bad = fable_exhausted(usage) and not is_active
            eligible.append((reset, _limiting_pct(usage), not is_active, idx, num, fable_bad))
    if not eligible:
        if any_unverifiable:
            return ("no_candidate_unverifiable", None)
        if any_weekly_room:
            return ("all_session_limited", None)
        return ("no_candidate", None)
    # Tie-break order: soonest 5h reset, then the ACTIVE account (not is_active ==
    # False sorts first), then most headroom, then rotation index. Activeness MUST
    # outrank headroom: reset times are server-quantized (:30 boundaries), so two
    # accounts consumed in the same period tie exactly — and with headroom ranked
    # higher, usage leapfrogs each check cycle (the active one accrues, drops
    # behind the peer, switch, repeat) -> constant A<->B flapping. Sticking with
    # the active account on reset ties consumes it fully (until the threshold /
    # hysteresis blocks it), THEN moves to the peer. Peer-vs-peer ties still rank
    # by headroom, then rotation.
    eligible.sort(key=lambda e: (e[0], e[2], e[1], e[3]))
    # Last-resort Fable avoidance (peers only): prefer a Fable-healthy candidate;
    # fall back to a Fable-exhausted one only if every candidate is exhausted.
    fable_ok = [e for e in eligible if not e[5]]
    chosen = fable_ok[0] if fable_ok else eligible[0]
    best_num = chosen[4]
    if best_num == active[0]:
        return ("none", None)
    return ("switch", best_num)


def limiting_pct_by_account(
    accounts: list[tuple[int, str, bool, dict | str | None]],
    strategy: str,
) -> dict[str, float | None]:
    """Per-account 'limiting %' feeding the hysteresis FSM, per strategy.

    reactive -> max(5h, weekly-equivalent 7d) (:func:`_limiting_pct`);
    consume-first -> the 5h axis. None when unknown.
    """
    out: dict[str, float | None] = {}
    for num, _email, _is_active, usage in accounts:
        if strategy == "consume-first":
            out[str(num)] = _window_pct(usage, "five_hour")
        else:
            out[str(num)] = _limiting_pct(usage)
    return out


def evaluate_strategy(
    strategy: str,
    accounts: list[tuple[int, str, bool, dict | str | None]],
    threshold: float,
    blocked,
) -> tuple[str, int | None]:
    """Dispatch to the active strategy's decision function (unknown -> reactive)."""
    if strategy == "consume-first":
        return decide_consume_first(accounts, threshold, blocked)
    return decide_auto_switch(accounts, threshold, blocked)


def plan_auto_tick(
    *,
    now: float,
    last_eval: float,
    last_full_fetch: float,
    cadence: int,
    in_flight: bool,
) -> str:
    """Decide the auto-switch tick's next move: ``wait`` / ``refresh`` / ``evaluate``.

    The auto-switcher must decide on a *full* snapshot (every account's usage
    freshly fetched) no older than the cadence — the same data "Refresh now"
    produces. Gate on the last *full* fetch: the caller refreshes past the 15s
    usage cache so it re-fetches over the network. Because there is no rate-limit
    backoff, every ``full`` refresh stamps ``_last_full_fetch``, so a refresh is
    followed by an ``evaluate`` on the next tick (no busy-spin, no stall).

    ``refresh`` is only returned when no worker holds the slot; if one does we
    ``wait`` for it rather than evaluate on stale/partial data.
    """
    if now - last_eval < cadence:
        return "wait"
    if now - last_full_fetch > cadence:
        return "wait" if in_flight else "refresh"
    return "evaluate"


def plan_auto_eval(
    *,
    snapshot_taken_at: float,
    last_eval_snapshot_at: float,
    switch_done_at: float,
    active_over: bool,
    now: float,
    fail_until: float,
) -> str:
    """Event-driven auto-switch gate: ``hold`` / ``evaluate`` / ``periodic``.

    The periodic cadence (:func:`plan_auto_tick`) alone let a limit be burned
    through between checks. So, on every tick:

    * ``hold`` — a switch finished AFTER the current snapshot was taken (the
      rows still show the old active account; deciding on them would re-issue
      the switch), the auto-switch failure cooldown is running, or there is no
      snapshot yet.
    * ``evaluate`` — a NEW snapshot landed since the last evaluation (fresh data
      -> decide now, not up to a cadence later), or the PROJECTED active usage
      (:func:`project_active`) is at/over the threshold (the burn rate says the
      limit is being reached before the next poll).
    * ``periodic`` — nothing new; fall through to the cadence planner.
    """
    if now < fail_until:
        return "hold"
    if snapshot_taken_at <= switch_done_at:
        return "hold"
    if snapshot_taken_at > last_eval_snapshot_at:
        return "evaluate"
    if active_over:
        return "evaluate"
    return "periodic"


def plan_auto_switch(
    decision: tuple[str, int | None],
    state: "MenuBarState",
    settings: "MenuBarSettings",
    now: float,
) -> tuple[str, int | None]:
    """Apply notification rate-limiting to a decision.

    Returns ``("switch", num)``, ``("notify_noswap", None)``, or
    ``("noop", None)``. Total — never raises.

    A switch decision is ALWAYS acted on: there is deliberately no cooldown, so
    the auto-switch logic is live on every check cycle (an account crossing its
    threshold is swapped away from immediately, not up to N minutes later). Only
    the "nothing to switch to" NOTIFICATION is rate-limited, so it can't spam.
    """
    kind, num = decision
    if kind == "switch":
        return ("switch", num)
    if kind == "no_candidate":
        if now - state.last_noswap_notify_at >= NOSWAP_NOTIFY_EVERY:
            return ("notify_noswap", None)
        return ("noop", None)
    return ("noop", None)


def select_warm_candidates(
    accounts: list[tuple[int, str, str, dict | str | None]],
    now: float,
    cooldowns: dict[str, float],
    cooldown_seconds: int = WARM_COOLDOWN,
) -> list[int]:
    """Managed accounts whose 5-hour window is idle and due for a warm/send.

    ``accounts`` is the warm-cycle input shape ``(num, email, creds, usage)`` —
    the display snapshot shape ``(num, email, is_active, usage)`` with the
    active flag replaced by the stored credential (the token needed to send).
    Candidacy does not depend on active status: an idle active account is warmed
    exactly like an idle backup (per the design, warming never switches).

    An account is a candidate when ALL hold:

    * its credential is not a raw managed API key (``looks_like_api_key`` — an
      API-key account has no subscription window and a send would bill it);
    * its usage is a dict with a ``five_hour`` dict entry (a string sentinel
      like ``"rate limited"``, ``None``, or a missing 5h window means there is
      no window to start — not "idle");
    * that ``five_hour`` dict has **no** ``resets_at`` (the window has not
      started — mirrors ``oauth.build_usage_result``, which sets ``resets_at``
      only when the API returns one for an active window); and
    * it is not within the per-account cooldown: ``now - cooldowns[str(num)]``
      is at least ``cooldown_seconds`` (the cooldown prevents a double-send in
      the gap before the just-started window's ``resets_at`` is reflected).

    An OAuth account with no usable ``accessToken`` is still a candidate —
    attempting and failing produces the health-check signal. Total — never
    raises; ``now`` is passed in (no ``time.time()`` inside), matching the
    ``plan_auto_*`` pure-function convention.
    """
    out: list[int] = []
    for num, _email, creds, usage in accounts:
        if looks_like_api_key(creds):
            continue
        if not isinstance(usage, dict):
            continue
        five_hour = usage.get("five_hour")
        if not isinstance(five_hour, dict):
            continue
        if "resets_at" in five_hour:
            continue  # window already counting down — nothing to start
        if now - cooldowns.get(str(num), 0.0) < cooldown_seconds:
            continue
        out.append(num)
    return out


def warm_account(
    creds: str,
    *,
    model: str = "claude-haiku-4-5",
    max_tokens: int = 8,
    timeout: float = 5.0,
) -> tuple[str, str | None]:
    """Send one warming request for a candidate account; classify the result.

    Uses the account's stored token **directly, read-only** — no account switch,
    no refresh, no credential write of any kind. This is deliberate: refreshing
    rotates the server-side refresh token, and the warm path can only persist to
    the *backup* store, so refreshing the active account here would invalidate
    the live credential Claude Code reads (and racing a switch could do the same
    to a backup). It is also unnecessary — an account only becomes a warm
    candidate because its usage fetch just succeeded, so the stored token is
    valid for this immediately-following send, and genuinely-expired *backup*
    tokens are already refreshed under the sequence lock by the usage-fetch path
    (``oauth.fetch_usage_for_account``) that runs earlier in the same worker
    cycle.

    Returns ``(status, reason)``:

    * ``("ok", None)`` on a 2xx — the window is now warm;
    * ``("error", reason)`` on a 401 / network error / any exception, or when
      there's no usable ``accessToken`` (in which case no HTTP call is made).

    Never raises — every failure mode is folded into an ``("error", …)`` result.
    """
    oauth_data = oauth.extract_oauth_data(creds)
    if not oauth_data:
        return ("error", "no oauth credentials")

    access_token = oauth_data.get("accessToken")
    if not access_token:
        return ("error", "no token")

    try:
        oauth.send_warm_message(access_token, model, max_tokens, timeout)
    except urllib.error.HTTPError as e:
        return ("error", f"HTTP {e.code}")
    except urllib.error.URLError as e:
        return ("error", str(e.reason))
    except Exception as e:  # never raise out of a warm attempt
        return ("error", repr(e))
    return ("ok", None)


def run_warm_cycle(
    *,
    accounts: list[tuple[int, str, str, dict | str | None]],
    now: float,
    warmed_at: dict[str, float],
    notify_fn=notify.notify,
    warm=warm_account,
    cooldown_seconds: int = WARM_COOLDOWN,
) -> int:
    """Warm every idle candidate once; record cooldowns and notify.

    Selects candidates via :func:`select_warm_candidates`, then for each sends a
    single warming request through ``warm`` (defaults to :func:`warm_account`).
    On success it stamps ``warmed_at[str(num)] = now`` (the dedup cooldown) and
    counts it; on failure it posts a per-account banner
    (``"Account-<n> timer start failed: <reason>"``) and does NOT record a
    cooldown, so a broken account is retried next cycle. After the loop, a single
    summary banner (``"Started timers for N account(s)"``) is posted iff at least
    one send succeeded — failures are per-account, successes summarized.

    The warm path is send-only: it never refreshes or writes any credential (see
    :func:`warm_account`), so there is no persist step and no lock interaction.

    Returns the success count. Injected ``notify_fn`` / ``warm`` (mirroring
    ``_maybe_auto_switch``'s injected deps) keep it unit-testable without HTTP or
    Cocoa. Per-account work is wrapped so one exception can never abort the
    cycle. Never raises.
    """
    by_num = {num: (email, creds) for num, email, creds, _usage in accounts}
    candidates = select_warm_candidates(accounts, now, warmed_at, cooldown_seconds)
    success = 0
    for num in candidates:
        _email, creds = by_num[num]
        try:
            status, reason = warm(creds)
            if status == "ok":
                warmed_at[str(num)] = now
                success += 1
            else:
                notify_fn(
                    APP_TITLE,
                    f"Account-{num} timer start failed: {reason}",
                )
        except Exception:
            # A single account's failure can never break the whole cycle.
            notify_fn(APP_TITLE, f"Account-{num} timer start failed")
    if success > 0:
        notify_fn(APP_TITLE, f"Started timers for {success} account(s)")
    return success


def _snapshot(
    switcher,
    full: bool = True,
    force: bool = False,
    max_fetch: int | None = None,
    scope: str | None = None,
    max_age: float | None = None,
) -> dict:
    """Fetch accounts + usage off the main thread. Returns a render snapshot.

    Shape: ``{"accounts": [(num, email, is_active, usage), ...],
    "active_email": str | None, "active_usage": dict | str | None,
    "instances": [(label, folder, session_count, has_ide), ...]}``.
    Every snapshot carries EVERY account's row; ``scope`` says which may hit the
    network this pass — ``"all"``, ``"active"`` (the active account only; nothing
    when none is active) or ``"backups"`` (every non-active account) — the rest
    come from cache. ``scope=None`` derives it from the legacy ``full`` flag
    (``True`` -> all, ``False`` -> active). ``max_fetch`` caps how many are
    actually fetched (the rolling drivers pass 1 so calls spread across the
    refresh period); ``max_age`` overrides the cache TTLs (see
    ``_collect_usage``). ``force=True`` bypasses the fresh-cache shortcut so an
    explicit user refresh always re-fetches. The running-instance list is computed
    once per refresh and reused. Never raises — failures degrade to empty/unknown.
    """
    if scope is None:
        scope = "all" if full else "active"
    instances = _snapshot_instances(switcher)
    try:
        accounts_info = switcher._build_accounts_info()
        only = None
        if scope == "active":
            only = {str(info[0]) for info in accounts_info if info[4]}
        elif scope == "backups":
            only = {str(info[0]) for info in accounts_info if not info[4]}
        usages = switcher._collect_usage(
            accounts_info, only=only, force=force, max_fetch=max_fetch, max_age=max_age
        )
        # Attach the per-account "last valid fetch" epoch to a DISPLAY copy of
        # each usage dict (kept off the switcher's cached dicts / CLI / JSON) so
        # the row can show how stale a rate-limited-but-retained % is.
        valid_at = getattr(switcher, "_last_valid_at", {}) or {}
        usages = [
            {**u, "validAt": valid_at[str(info[0])]}
            if isinstance(u, dict) and valid_at.get(str(info[0]))
            else u
            for info, u in zip(accounts_info, usages)
        ]
    except Exception:
        switcher._logger.debug("menubar snapshot failed", exc_info=True)
        return {
            "accounts": [], "active_email": None, "active_usage": None,
            "instances": instances,
        }

    accounts = []
    active_email = None
    active_usage = None
    for (num, email, _org, _uuid, is_active, _creds), usage in zip(accounts_info, usages):
        accounts.append((num, email, is_active, usage))
        if is_active:
            active_email, active_usage = email, usage
    return {
        "accounts": accounts,
        "active_email": active_email,
        "active_usage": active_usage,
        "instances": instances,
    }


def _snapshot_instances(switcher) -> list[tuple[str, str, int, bool]]:
    """Grouped running Claude instances for the dropdown; ``[]`` on any failure.

    Detecting instances is local file I/O independent of the usage fetch, so it
    runs even when the account snapshot degrades. The menu must never break, so
    every failure mode (missing dirs, unreadable lockfiles) collapses to ``[]``.
    """
    try:
        sessions, ides = get_running_instances()
        return group_running_instances(sessions, ides)
    except Exception:
        switcher._logger.debug("menubar instance detection failed", exc_info=True)
        return []


def _snapshot_signature(snapshot: dict, settings: "MenuBarSettings") -> tuple:
    """A cheap, hashable signature of everything ``rebuild_menu`` renders.

    Comparing this between refreshes lets the sync tick skip rebuilding the
    whole NSMenu when nothing the user would see changed. It covers the title
    inputs (active email/usage + the settings that drive the title and menu
    rows), the per-account rows, and the running-instance rows — the same data
    ``rebuild_menu`` reads. Import-safe (no rumps) so it can be unit-tested.
    """
    accounts = tuple(
        (num, email, is_active, _usage_signature(usage))
        for (num, email, is_active, usage) in snapshot.get("accounts", [])
    )
    instances = tuple(tuple(group) for group in (snapshot.get("instances") or []))
    settings_sig = (
        settings.show_account_name,
        settings.title_pct,
        settings.auto_switch_enabled,
        settings.auto_switch_strategy,
        settings.auto_switch_threshold,
        settings.auto_switch_interval,
        settings.refresh_interval,
        settings.auto_timer_start_enabled,
    )
    return (
        snapshot.get("active_email"),
        _usage_signature(snapshot.get("active_usage")),
        accounts,
        instances,
        settings_sig,
    )


def _usage_signature(usage: dict | str | None):
    """Hashable projection of a usage value for the rebuild diff.

    A usage dict is rendered by ``format_account_label`` / ``account_detail_lines``
    via its per-window ``pct`` and ``resets_at``; project just those (plus any
    string sentinel / None) so equal renders compare equal without depending on
    dict ordering or unhashable nested values.
    """
    if isinstance(usage, dict):
        parts: list[tuple] = []
        for key, window in sorted(usage.items()):
            # model_weekly is a dict-of-windows (per model), not a single window;
            # project each so a Fable-only pct/reset change alters the signature
            # and the menu rebuilds to show it.
            if key == "model_weekly" and isinstance(window, dict):
                for name, w in sorted(window.items()):
                    parts.append((
                        f"model_weekly:{name}",
                        w.get("pct") if isinstance(w, dict) else None,
                        w.get("resets_at") if isinstance(w, dict) else None,
                    ))
            else:
                parts.append((
                    key,
                    window.get("pct") if isinstance(window, dict) else None,
                    window.get("resets_at") if isinstance(window, dict) else None,
                ))
        return tuple(parts)
    return usage  # str sentinel ("no credentials" / "rate limited") or None


# --- real-time usage estimation ----------------------------------------------
# A limit can be burned through between two polls (measured: <90% at one check,
# 100% before the next, at a 60s interval, with several agents running). The
# menu bar therefore keeps a short per-account sample history, derives the
# active account's burn rate from the last two successful fetches, and lets the
# auto-switcher decide on the PROJECTED usage (and poll faster) near the limit.
_MAX_SAMPLES = 4  # per account: (validAt, 5h pct, 7d pct) of the last fetches
_PROJECTION_HORIZON = 60.0  # seconds; never extrapolate further than this past
# the last sample — a stalled poll must not inflate the estimate without bound.
NEAR_LIMIT_BAND = 10.0  # percent points below the threshold that count as "near"


def record_usage_samples(samples: dict, accounts) -> dict:
    """Append each account's latest successful fetch to its sample history.

    ``accounts`` are the snapshot's ``(num, email, is_active, usage)`` rows; a
    row contributes a ``(validAt, 5h pct, 7d pct)`` sample when its usage dict
    carries a ``validAt`` (attached by :func:`_snapshot` on a successful fetch)
    that differs from the last recorded one — a retained dict under a 429 keeps
    its old ``validAt`` and is not double-counted. A window with unknown pct is
    recorded as ``None``. Histories are capped at :data:`_MAX_SAMPLES`; accounts
    no longer present are dropped. Returns a NEW dict (the worker rebinds it for
    the main thread; nothing is mutated in place). Pure / import-safe.
    """
    out: dict[str, tuple] = {}
    for num, _email, _is_active, usage in accounts:
        key = str(num)
        hist = list(samples.get(key, ()))
        if isinstance(usage, dict):
            at = usage.get("validAt")
            five = _window_pct(usage, "five_hour")
            seven = _window_pct(usage, "seven_day")
            if (
                isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0
                and (five is not None or seven is not None)
                and (not hist or hist[-1][0] != float(at))
            ):
                hist.append((float(at), five, seven))
                hist = hist[-_MAX_SAMPLES:]
        if hist:
            out[key] = tuple(hist)
    return out


def usage_rates(history) -> tuple[float, float]:
    """Burn rate (percent points per second) of the 5h and 7d windows.

    From the LAST TWO samples only — responsive to a burst that started since
    the previous poll (one new sample is enough to see it). Clamped at zero: a
    drop means the window reset, and a negative slope must never be projected.
    Fewer than two samples, a non-positive time delta, or an unknown window ->
    0.0 for that axis. Pure / total.
    """
    if len(history) < 2:
        return (0.0, 0.0)
    (t0, f0, s0), (t1, f1, s1) = history[-2], history[-1]
    dt = t1 - t0
    if dt <= 0:
        return (0.0, 0.0)

    def rate(a, b) -> float:
        if a is None or b is None:
            return 0.0
        return max(0.0, (float(b) - float(a)) / dt)

    return (rate(f0, f1), rate(s0, s1))


def project_usage(
    usage: dict | str | None, history, now: float, horizon: float = _PROJECTION_HORIZON
) -> dict | str | None:
    """The usage dict extrapolated from its ``validAt`` to ``now`` at the burn rate.

    Each window's pct becomes ``pct + rate * elapsed`` (capped at 100), where
    ``elapsed`` is the time since the sample, bounded by ``horizon``. Returns the
    input object itself when there is nothing to project (no history, flat rate,
    sentinel/None usage, no ``validAt``) so callers can rely on identity for the
    no-op case; otherwise a shallow copy — the cached dict is never mutated.
    """
    if not isinstance(usage, dict) or not history:
        return usage
    at = usage.get("validAt")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or at <= 0:
        return usage
    r5, r7 = usage_rates(history)
    if r5 <= 0 and r7 <= 0:
        return usage
    elapsed = max(0.0, min(now - float(at), horizon))
    out = dict(usage)
    for key, rate in (("five_hour", r5), ("seven_day", r7)):
        pct = _window_pct(usage, key)
        if pct is None or rate <= 0:
            continue
        window = dict(usage[key])
        window["pct"] = min(100.0, pct + rate * elapsed)
        out[key] = window
    return out


def project_active(accounts, samples: dict, now: float) -> list:
    """Snapshot rows with the ACTIVE account's usage projected to ``now``.

    Only the active account is burning quota, so only its row is extrapolated;
    backups keep their last real sample (a stale burn rate from when THEY were
    active must not inflate them — it would flip-flop the switch right back).
    """
    return [
        (num, email, is_active,
         project_usage(usage, samples.get(str(num), ()), now) if is_active else usage)
        for num, email, is_active, usage in accounts
    ]


def active_limiting_pct(accounts) -> float | None:
    """The active account's limiting % on the session scale, or None.

    Lenient where :func:`_limiting_pct` is strict: with only one window known
    it returns that axis (this feeds "is it worth polling faster / evaluating
    now", not the switch decision itself, which stays strict).
    """
    for _num, _email, is_active, usage in accounts:
        if not is_active:
            continue
        five = _window_pct(usage, "five_hour")
        seven = _window_pct(usage, "seven_day")
        axes = [p for p in (five, weekly_equivalent_pct(seven) if seven is not None else None)
                if p is not None]
        return max(axes) if axes else None
    return None


def active_near_limit(
    accounts, samples: dict, threshold: float, now: float, band: float = NEAR_LIMIT_BAND
) -> bool:
    """True when the PROJECTED active usage is within ``band`` of ``threshold``.

    Drives the active poll down to the 15s floor (see
    :func:`_active_roll_interval`) exactly when a poll-to-poll gap could hide
    the crossing. Unknown usage is never "near".
    """
    pct = active_limiting_pct(project_active(accounts, samples, now))
    return pct is not None and pct >= threshold - band


def detect_dead_credential_edges(
    prev: dict[str, str], accounts
) -> tuple[list[tuple[int, str]], dict[str, str]]:
    """Backup credentials that transitioned to DEAD since the last snapshot.

    ``accounts`` are the snapshot's ``(num, email, is_active, usage)`` rows. A
    *backup* (non-active) account whose usage is the ``USAGE_TOKEN_EXPIRED``
    sentinel is dead — its refresh token is revoked/expired and cswap can't renew
    it. Returns ``(newly_dead, new_map)`` where ``newly_dead`` is the ``(num,
    email)`` list that was NOT dead in ``prev`` but is now (so the caller notifies
    exactly once per transition), and ``new_map`` is the current dead set (num-str
    -> email) to carry forward. A recovery drops the account from the map, so a
    later re-death is a fresh edge. The ACTIVE account is never included — Claude
    Code owns its refresh, so nagging the user to re-auth it would be wrong.
    Pure / import-safe (no rumps) so it unit-tests without the menu-bar extra.
    """
    new_map: dict[str, str] = {}
    newly: list[tuple[int, str]] = []
    for num, email, is_active, usage in accounts:
        if usage == USAGE_TOKEN_EXPIRED and not is_active:
            key = str(num)
            new_map[key] = email
            if key not in prev:
                newly.append((num, email))
    return newly, new_map


MENU_FONT_CHOICES = (9, 10, 11, 12, 13, 14)
_MENU_FONT_MIN, _MENU_FONT_MAX = 8.0, 18.0
_MENU_FONT_DEFAULT = 11.0


def menu_font_size(settings) -> float:
    """Point size for every dropdown row, clamped to a usable range.

    The whole menu is drawn at this size so a long account list (each account
    contributing a row, detail lines, a Fable row and a sign-in row) plus the
    packet graph still fits the screen. A missing/garbage value falls back to the
    default rather than rendering an unreadable or oversized menu. Pure /
    import-safe.
    """
    try:
        size = float(getattr(settings, "menu_font_size", _MENU_FONT_DEFAULT))
    except (TypeError, ValueError):
        return _MENU_FONT_DEFAULT
    return min(max(size, _MENU_FONT_MIN), _MENU_FONT_MAX)


USAGE_ALERT_THRESHOLDS = (75, 90, 95)


def detect_usage_alerts(
    prev: dict[str, int], accounts, thresholds=USAGE_ALERT_THRESHOLDS
) -> tuple[list[tuple[int, str]], dict[str, int]]:
    """Threshold crossings for the ACTIVE account, so the user can swap in time.

    ``accounts`` are the snapshot's ``(num, email, is_active, usage)`` rows. Two
    independent axes are watched on the active account: ``usage`` — the binding
    window (worst of 5h/7d, via :func:`_worst_pct`) — and ``fable``, its weekly
    Fable limit. Returns ``(alerts, new_state)`` where ``alerts`` is a list of
    ``(num, message)`` and ``new_state`` maps ``"<num>:<axis>" -> highest threshold
    already alerted``.

    Edge-only: a crossing fires ONE alert naming the highest threshold reached (a
    70 -> 96% jump alerts "95%", not three times), staying above re-alerts nothing,
    and dropping back below clears the axis so a later crossing (after the window
    resets) alerts again. Unknown usage — ``None``, a sentinel string, or a dict
    without the window — never alerts. Pure / import-safe (no rumps).
    """
    new_state: dict[str, int] = {}
    alerts: list[tuple[int, str]] = []
    ordered = sorted(thresholds)
    for num, email, is_active, usage in accounts:
        if not is_active or not isinstance(usage, dict):
            continue
        fable = usage.get("model_weekly", {}).get("Fable") or {}
        axes = (
            ("usage", _worst_pct(usage), "usage"),
            ("fable", fable.get("pct"), "Fable weekly"),
        )
        for axis, pct, label in axes:
            if not isinstance(pct, (int, float)):
                continue
            crossed = [t for t in ordered if pct >= t]
            if not crossed:
                continue  # below every threshold -> axis re-arms (dropped from state)
            highest = crossed[-1]
            key = f"{num}:{axis}"
            new_state[key] = highest
            if highest > prev.get(key, 0):
                alerts.append(
                    (num, f"Account {num} ({email}): {label} at {highest}% "
                          f"(now {pct:.0f}%)")
                )
    return alerts, new_state


def reauth_menu_title(usage: dict | str | None, is_active: bool) -> str | None:
    """Title for an account's in-place sign-in row, or ``None`` for no row.

    Every NON-ACTIVE account gets one, whatever its usage state — gating this on
    "login expired" stranded the user whenever an account showed anything else
    (rate limited / usage unavailable), leaving switching the active account as the
    only way to renew a login. An expired login keeps the loud warning; every other
    state gets a quiet entry. The active account has none: Claude Code owns that
    credential and prompts for itself. Pure / import-safe.
    """
    if is_active:
        return None
    if usage == USAGE_TOKEN_EXPIRED:
        return "    ⚠ Login expired — click to sign in"
    return "    Sign in again…"


def reauth_outcome_message(
    target_num: int, target_email: str, result_email: str | None
) -> str:
    """Banner text after a click-to-reauth browser sign-in for a specific account.

    ``add_account_from_oauth`` updates by identity, so signing in as the target
    account re-authenticates it in place; signing in as a *different* account must
    not claim the target was fixed. Pure / import-safe.
    """
    if result_email and target_email and result_email.lower() == target_email.lower():
        return f"Account {target_num} re-authenticated — {target_email}."
    who = result_email or "a different account"
    return (
        f"Signed in as {who} — account {target_num} ({target_email}) "
        f"still needs its own sign-in."
    )


def _apply_live_rows(app, now: float) -> None:
    """In-place refresh of everything a row shows, from the CURRENT snapshot.

    Rebuilding the NSMenu while it is open collapses it, so structural rebuilds
    are deferred to close (see :func:`_maybe_rebuild_on_dirty`); everything that
    is NOT structural is re-applied here on every common-modes tick, open or
    closed: the menu-bar title, each account row's label (usage %, countdowns,
    refresh age), its CHECKMARK (``state``), its detail lines and its sign-in row
    (hidden for the active account, titled for its login state). That is what
    makes a switch — from the menu, the CLI or the auto-switcher — visible while
    the menu is still dropped down, instead of after a close-and-reopen. Only
    values that actually differ are assigned (each assignment is a redraw).
    ``app._account_rows`` holds ``(num, label_item, [detail_items], reauth_item)``;
    items are duck-typed (``title`` / ``state`` / ``hidden``) so this is
    import-safe and unit-testable without rumps.
    """
    snap = app.snapshot
    title = format_title(snap.get("active_email"), snap.get("active_usage"), app.settings)
    if app.title != title:
        app.title = title
    by_num = {
        num: (email, is_active, usage)
        for (num, email, is_active, usage) in snap.get("accounts", [])
    }
    for num, label_item, detail_items, reauth_item in app._account_rows:
        cur = by_num.get(num)
        if cur is None:
            continue
        email, is_active, usage = cur
        new_label = format_account_label(num, email, usage, now)
        if label_item.title != new_label:
            label_item.title = new_label
        state = 1 if is_active else 0
        if label_item.state != state:
            label_item.state = state
        for ditem, line in zip(detail_items, account_detail_lines(usage)):
            text = f"    {line}"
            if ditem.title != text:
                ditem.title = text
        if reauth_item is not None:
            if reauth_item.hidden != is_active:
                reauth_item.hidden = is_active
            reauth_title = reauth_menu_title(usage, False)
            if reauth_title is not None and reauth_item.title != reauth_title:
                reauth_item.title = reauth_title


def _rumps_callback_registry(rumps_mod) -> dict | None:
    """rumps' private ``NSApp._ns_to_py_and_callback`` dict, or None if absent.

    Looked up defensively: it is a rumps implementation detail, and a future
    rumps that drops or renames it must never break the menu.
    """
    ns_app = getattr(getattr(rumps_mod, "rumps", None), "NSApp", None)
    registry = getattr(ns_app, "_ns_to_py_and_callback", None)
    return registry if isinstance(registry, dict) else None


def _menu_item_handles(menu) -> list:
    """Every NSMenuItem handle under ``menu``, recursing into submenus."""
    handles = []
    for item in list(menu.values()):
        ns_item = getattr(item, "_menuitem", None)
        if ns_item is not None:
            handles.append(ns_item)
        if hasattr(item, "values"):  # a MenuItem is itself a Menu (submenu)
            handles.extend(_menu_item_handles(item))
    return handles


def _retire_menu_items(menu, registry: dict | None, retired: list) -> list:
    """Unregister the PREVIOUS rebuild's items; return ``menu``'s to retire next.

    rumps (0.4.0) records EVERY ``MenuItem`` it builds — even ``callback=None``
    — in the class-level dict ``NSApp._ns_to_py_and_callback`` and never removes
    it: ``Menu.clear()`` only detaches the NSMenuItems. Never unregistering
    leaked every discarded item with its submenu, font and closure for the life
    of the process (2.4M NSMenuItems / ~3.8 GB after 10 days).

    But unregistering the outgoing items IMMEDIATELY drops clicks: AppKit sends
    ``menuDidClose:`` BEFORE it dispatches the clicked item's action, and
    ``menuDidClose_`` flushes the deferred rebuild — so the clicked item is
    discarded first, then rumps' ``callback_`` looks it up (unguarded), raises
    KeyError and the click silently does nothing ("first click on Sign in with
    browser does nothing, second works"). So each rebuild keeps exactly ONE
    discarded generation registered (in-flight clicks still dispatch) and
    releases the one before it: the registry stays bounded at two menus.

    Call on the outgoing menu right before clearing it, passing the list this
    returned last time. Entries outside ``menu`` are left alone. Import-safe.
    """
    if registry is None:
        return []
    for ns_item in retired:
        registry.pop(ns_item, None)
    return _menu_item_handles(menu)


def _maybe_rebuild_on_dirty(app) -> bool:
    """Rebuild the menu only when the rendered-state signature actually changed.

    Consumes ``app._dirty`` (set by a worker after it stores a new snapshot) and
    rebuilds via ``app.rebuild_menu()`` only if the signature differs from the
    last rendered one, avoiding a full NSMenu teardown/rebuild every refresh when
    nothing visible changed. Returns True if a rebuild happened. Import-safe so
    the diff logic is unit-testable without rumps.
    """
    if not app._dirty:
        return False
    sig = _snapshot_signature(app.snapshot, app.settings)
    if sig == getattr(app, "_menu_sig", None):
        app._dirty = False  # nothing visible changed; consume and skip
        return False
    # Never tear the NSMenu down underneath an open menu: removeAllItems +
    # re-add collapses whatever the user has dropped down (including a hovered
    # submenu), which reads as the menu flickering open/closed. Leave _dirty set
    # so the close handler (menuDidClose:) runs the deferred rebuild.
    if getattr(app, "_menu_open", False):
        return False
    app._dirty = False
    app._menu_sig = sig
    app.rebuild_menu()
    return True


# --- worker-concurrency census (instrumentation) --------------------------
# The refresh guard's invariant is exactly one live _worker_impl at a time (see
# _RefreshGuard). In the wild it was observed violated — ~14 workers live at
# once, all wedged in concurrent fork() — a runaway we could not reproduce
# headless (the guard provably conserves concurrency at 1 in isolation). This
# census is a canary: it counts admitted-but-not-finished workers and, the
# instant concurrency exceeds 1, logs the admitting call stack so the next live
# occurrence is fully captured. Cost in the normal path is one lock + int per
# worker; a stack is formatted only on the anomaly.
_worker_census_lock = threading.Lock()
_live_workers = 0


def _census_admit(app) -> int:
    """Record a newly admitted worker; return the live count after admitting.

    Logs a warning with the admitting stack when the count exceeds the guard's
    invariant of 1. Never raises.
    """
    global _live_workers
    with _worker_census_lock:
        _live_workers += 1
        count = _live_workers
    if count > 1:
        try:
            app.switcher._logger.warning(
                "menubar refresh concurrency anomaly: %d workers live at once "
                "(guard invariant is 1). Admitting call stack:\n%s",
                count, "".join(traceback.format_stack()),
            )
        except Exception:
            pass
    return count


def _census_release() -> None:
    """Record a finished worker. Never raises; floors at zero."""
    global _live_workers
    with _worker_census_lock:
        if _live_workers > 0:
            _live_workers -= 1


def _refresh_async_impl(
    app,
    full: bool = False,
    force: bool = False,
    max_fetch: int | None = None,
    scope: str | None = None,
    max_age: float | None = None,
) -> bool:
    """Start a background refresh worker, honoring the in-flight guard.

    Compare-and-set under the guard's lock so at most one worker runs at a time.
    A burst of callers (rolling drivers, manual "Refresh now", post-switch
    refresh) can't each pass the check and spawn a duplicate worker. A request
    that loses the slot to an in-flight worker is QUEUED (coalesced into one
    pending follow-up; forced if any queued request was forced) and the running
    worker launches it on completion — so neither a "Refresh now" click nor the
    refresh after a switch is ever dropped. Returns True if this call started a
    worker. Import-safe: spawning goes through ``app._spawn`` so tests can drive
    it without rumps.
    """
    if not app._refresh_guard.try_begin(force=force):
        return False
    # Census admit is paired with _census_release in the worker's finally. If
    # the spawn itself fails, release both the census slot and the guard so a
    # failed thread-create can't wedge future refreshes.
    _census_admit(app)
    try:
        app._spawn(_worker_impl, (app, full, force, max_fetch, scope, max_age))
    except BaseException:
        _census_release()
        app._refresh_guard.finish()
        raise
    return True


def _worker_impl(
    app,
    full: bool,
    force: bool = False,
    max_fetch: int | None = None,
    scope: str | None = None,
    max_age: float | None = None,
) -> None:
    """Background-refresh worker body (runs off the Cocoa main thread).

    Rebinds plain attributes (atomic in CPython) that the main-thread sync tick
    reads. At most one worker runs at a time (see ``_refresh_async_impl``). On
    completion, if a refresh was queued while this worker ran, it starts the
    follow-up (forced if the queued request was) so neither a "Refresh now"
    click nor a post-switch refresh gets dropped. Import-safe so the
    force-threading and follow-up logic are unit-testable.
    """
    try:
        started = time.time()
        if started - app._last_full_fetch >= _FULL_REFRESH_EVERY:
            # Safety net: nothing has completed for a long time -> fetch every
            # stale account this pass (TTL-gated), whatever scope was asked for.
            full, scope, max_fetch, max_age = True, "all", None, None
        # Re-arm Keychain probing each cycle (a one-off `security` timeout flips
        # the store to file mode and sticks for the process); confine the
        # capability-cache mutation under the guard's exclusive lock so a
        # concurrent main-thread read can't observe a torn state.
        with app._refresh_guard.run_exclusive():
            app.switcher.recheck_keychain()
            # Adopt BEFORE the snapshot so an account signed in via
            # `claude /login` renders checked-and-titled in this same pass
            # (otherwise the live login is invisible: bare-icon title, no
            # active row, auto-switch inert).
            _maybe_adopt_unmanaged(app)
            snap = _snapshot(
                app.switcher, full=full, force=force, max_fetch=max_fetch,
                scope=scope, max_age=max_age,
            )
        app.snapshot = snap
        app._snapshot_at = time.time()
        # When the rows were READ (not when the pass finished): the auto-switch
        # gate compares this against the completion time of a switch to know
        # whether the snapshot already reflects it.
        app._snapshot_taken_at = started
        # Extend the per-account sample history (burn-rate estimation); rebinding
        # a new dict keeps the main-thread reader from ever seeing a half-update.
        try:
            app._usage_samples = record_usage_samples(
                getattr(app, "_usage_samples", {}) or {}, snap.get("accounts", [])
            )
        except Exception:
            app.switcher._logger.debug("usage sample bookkeeping failed", exc_info=True)
        # Tell the user (once) when a BACKUP credential goes dead — otherwise a
        # revoked refresh token is invisible: the row just reads "token expired".
        # notify.notify (osascript) works from the non-bundled LaunchAgent, where
        # rumps.notification would raise. Guarded: a notify hiccup never aborts
        # the refresh.
        try:
            newly_dead, app._dead_cred_map = detect_dead_credential_edges(
                getattr(app, "_dead_cred_map", {}), snap.get("accounts", [])
            )
            for num, email in newly_dead:
                notify.notify(
                    APP_TITLE,
                    f"Account {num} ({email}): sign in again — refresh token expired",
                )
        except Exception:
            app.switcher._logger.debug(
                "dead-credential notify failed", exc_info=True
            )
        # Usage threshold alerts (75/90/95%) for the ACTIVE account — the whole point
        # of the app is catching a window before it runs out. Edge-only, same guarded
        # osascript path. Two axes (binding 5h/7d window + weekly Fable).
        try:
            usage_alerts, app._usage_alert_state = detect_usage_alerts(
                getattr(app, "_usage_alert_state", {}), snap.get("accounts", [])
            )
            for _num, message in usage_alerts:
                notify.notify(APP_TITLE, message)
        except Exception:
            app.switcher._logger.debug("usage-alert notify failed", exc_info=True)
        # Keep the packet-rate graph summing the right processes. One extra
        # local read of the session/IDE lockfiles per refresh cycle (cheap,
        # and independent of the usage snapshot). Guarded: no-op when no
        # monitor is attached (e.g. in unit tests / off macOS).
        monitor = getattr(app, "_packet_monitor", None)
        if monitor is not None:
            try:
                sessions, ides = get_running_instances()
                monitor.set_target_pids(
                    {os.getpid()}
                    | {s.pid for s in sessions}
                    | {i.pid for i in ides}
                )
            except Exception:
                app.switcher._logger.debug(
                    "packet monitor pid update failed", exc_info=True
                )
        # Every completed snapshot carries every account's row (backups from
        # cache, refreshed on their own roll), so any scope counts as fresh data
        # for the auto-switch gate in plan_auto_tick and for the safety-net
        # promotion above.
        app._last_full_fetch = app._snapshot_at
        # Auto timer start: keep every idle account's 5-hour window warm. Runs
        # here on the worker thread (off the Cocoa main thread) where the fresh
        # usage snapshot is available; urllib sends only, no fork, so it's
        # independent of the fork-serialization freeze fix and of auto-switch.
        # Guarded whole so a warm failure can never abort the refresh or leave
        # _dirty unset. See select_warm_candidates / run_warm_cycle.
        try:
            if app.settings.auto_timer_start_enabled:
                _run_warm_from_snapshot(app, snap)
        except Exception:
            app.switcher._logger.debug("menubar warm cycle failed", exc_info=True)
        app._dirty = True  # picked up by on_sync_tick on the main thread
    finally:
        # Record this worker as finished (paired with the _census_admit at its
        # spawn) BEFORE any follow-up admit, so the census reflects reality.
        _census_release()
        # Release the slot and atomically learn whether a refresh was queued
        # meanwhile; if so, run it now (exactly one worker still active at a
        # time, since the follow-up re-claims the freed slot). Forced only if a
        # queued request was — a queued post-switch refresh stays TTL-gated.
        pending, forced = app._refresh_guard.finish_and_take_pending()
        if pending:
            _refresh_async_impl(app, full=True, force=forced)


def _run_warm_from_snapshot(app, snap: dict) -> None:
    """Build the warm-cycle input from the snapshot + creds, then run it.

    The render snapshot's account rows are ``(num, email, is_active, usage)`` —
    they drop the credential that ``warm_account`` needs to send. Re-read the
    credentials from ``switcher._build_accounts_info()`` (a cheap local read)
    and join them to the snapshot usages by account number, producing the
    ``(num, email, creds, usage)`` input for :func:`run_warm_cycle` for ALL
    accounts (not just the active one). The warm path is send-only — it never
    writes credentials — so nothing here touches the credential store or the
    sequence lock. Runs on the worker thread under the caller's guard.
    """
    usage_by_num = {num: usage for (num, _e, _a, usage) in snap.get("accounts", [])}
    accounts = [
        (num, email, creds, usage_by_num.get(num))
        for (num, email, _org, _uuid, _is_active, creds) in app.switcher._build_accounts_info()
    ]

    run_warm_cycle(
        accounts=accounts,
        now=time.time(),
        warmed_at=app._warmed_at,
        notify_fn=notify.notify,
    )


_ADOPT_SETTLE_SECONDS = 3.0  # min age of a sighted login before it is adopted
_ADOPT_RETRY_SECONDS = 900.0  # cooldown before re-attempting a failed adoption


def _maybe_adopt_unmanaged(app) -> tuple[str, str] | None:
    """Adopt an unmanaged live login into the managed list; never raises.

    Runs each refresh-worker cycle before the snapshot. Import-safe: no
    rumps; notify.notify (osascript) works from the non-bundled LaunchAgent.

    Settle debounce: `claude /login` writes ~/.claude.json (identity) and the
    credential store as two separate writes, and the config-mtime watcher can
    land us here within ~1s of the first one — adopting then could capture the
    NEW identity with the OLD tokens. The same identity must therefore have
    been first sighted at least ``_ADOPT_SETTLE_SECONDS`` ago (elapsed time,
    not pass count — two worker passes can run back-to-back).

    Failures (API-key login, keychain hiccup) are notified once per identity
    and retried only after ``_ADOPT_RETRY_SECONDS`` — transient errors
    self-heal without a manual re-login, hopeless logins don't hammer the
    Keychain or spam notifications every tick. Sighting a different login
    resets both the settle window and the cooldown.
    """
    try:
        identity = app.switcher._get_current_account()
    except Exception:
        return None
    now = time.time()
    if identity is None:
        app._adopt_seen_identity = None
        return None
    if identity != getattr(app, "_adopt_seen_identity", None):
        # First sighting of this login: start the settle window and forget
        # the previous login's failure cooldown.
        app._adopt_seen_identity = identity
        app._adopt_seen_at = now
        app._adopt_retry_at = 0.0
        return None
    if now - getattr(app, "_adopt_seen_at", 0.0) < _ADOPT_SETTLE_SECONDS:
        return None
    if now < getattr(app, "_adopt_retry_at", 0.0):
        return None
    try:
        adopted = app.switcher.adopt_unmanaged_active()
    except Exception as e:
        app._adopt_retry_at = now + _ADOPT_RETRY_SECONDS
        try:
            app.switcher._logger.warning("auto-add of live login failed: %s", e)
        except Exception:
            pass
        if identity != getattr(app, "_adopt_notified_identity", None):
            app._adopt_notified_identity = identity
            notify.notify(
                APP_TITLE,
                f"Couldn't add {identity[0]}: {e}",
            )
        return None
    if adopted is None:
        return None
    num, email = adopted
    notify.notify(
        APP_TITLE,
        f"Added Account-{num}: {email} (from current login)",
    )
    return adopted


def _offload_action(app_guard, work, on_done=None) -> bool:
    """Run a blocking switcher action off the Cocoa main thread.

    Auto-switch and the menu switch/add/remove callbacks do keychain-subprocess
    and ``FileLock`` work that would freeze the UI if run on the main thread.
    This mirrors the refresh worker offload: claim the in-flight slot (so a
    second click can't spawn an overlapping worker), run ``work`` on a daemon
    thread, then release the slot and invoke ``on_done`` (used to mark the app
    dirty so the main-thread sync tick re-renders). Returns True if a worker was
    started, False if one was already in flight. Import-safe and unit-testable.
    """
    if not app_guard.try_begin():
        return False

    def runner():
        try:
            work()
        finally:
            app_guard.finish()
            if on_done is not None:
                on_done()

    threading.Thread(target=runner, daemon=True).start()
    return True


LAUNCH_AGENT_LABEL = "com.claude-swap.menubar"


def render_launch_agent_plist(
    *,
    label: str,
    program_args: list[str],
    stdout_path: str | None = None,
    stderr_path: str | None = None,
) -> str:
    """Render a per-user LaunchAgent plist for the menu bar app.

    The agent loads into the user's GUI (``Aqua``) session so the menu-bar icon
    can reach WindowServer *and* ``security`` can read the unlocked login
    Keychain — a background/daemon session can do neither. ``KeepAlive`` restarts
    the app only when it exits non-zero, so an explicit Quit from the menu stays
    quit while a crash is recovered automatically.
    """
    plist: dict = {
        "Label": label,
        "ProgramArguments": list(program_args),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
    }
    if stdout_path is not None:
        plist["StandardOutPath"] = stdout_path
    if stderr_path is not None:
        plist["StandardErrorPath"] = stderr_path
    return plistlib.dumps(plist).decode("utf-8")


def launch_agent_plist_path() -> Path:
    """Path of the menu-bar LaunchAgent plist in the user's ``LaunchAgents`` dir."""
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def _menubar_program_args() -> list[str]:
    """Argv launchd should run: the current interpreter + ``-m claude_swap``.

    Pinning to ``sys.executable -m claude_swap`` (rather than the ``cswap``
    console script) ties the agent to the exact interpreter cswap is installed
    in, with no dependence on ``PATH`` or a shebang being resolvable at login.
    """
    return [sys.executable, "-m", "claude_swap", "--menubar"]


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


_BOOTSTRAP_ATTEMPTS = 3
_BOOTSTRAP_RETRY_DELAY = 0.1  # seconds; lets an async bootout settle before retry


def install_startup() -> Path:
    """Write the LaunchAgent plist and (re)load it into the GUI session.

    Idempotent: re-running rewrites the plist and reloads the agent so a changed
    interpreter path or config takes effect. Returns the plist path.

    Refuses up front if this interpreter can't import ``rumps``: the plist pins
    ``sys.executable`` (see ``_menubar_program_args``), so a rumps-less
    interpreter would produce a LaunchAgent that crash-loops on every launch
    (``KeepAlive`` restarts it, it re-prints "menubar extra required", repeat)
    while we'd otherwise report "installed and running". Better to fail loudly
    before writing a plist that can never start the menu bar.
    """
    try:
        import rumps  # noqa: F401  presence check: the pinned interpreter must have it
    except ImportError:
        raise ClaudeSwitchError(
            "The menu bar can't be installed: the interpreter the LaunchAgent "
            "would launch\n"
            f"    {sys.executable}\n"
            "cannot import 'rumps' (the optional [menubar] extra), so the agent "
            "would crash-loop instead of showing the menu bar. Install the extra "
            "into that interpreter, or re-run --install-startup from one that "
            "has it:\n"
            "  uv tool install 'claude-swap[menubar]'"
            "   (or: pip install 'claude-swap[menubar]')"
        )
    log_dir = Path.home() / "Library" / "Logs" / "claude-swap"
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_path = launch_agent_plist_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(
        render_launch_agent_plist(
            label=LAUNCH_AGENT_LABEL,
            program_args=_menubar_program_args(),
            stdout_path=str(log_dir / "menubar.out.log"),
            stderr_path=str(log_dir / "menubar.err.log"),
        ),
        encoding="utf-8",
    )
    domain = _gui_domain()
    target = f"{domain}/{LAUNCH_AGENT_LABEL}"
    # bootout is best-effort AND asynchronous: re-installing over a running agent,
    # it can return before launchd has finished tearing the old job down, so an
    # immediate bootstrap of the same label transiently fails ("service already
    # bootstrapped" / EIO). Retry a few times — re-booting out and pausing briefly
    # between attempts — before treating a failure as real (e.g. no Aqua GUI domain
    # over SSH, or an MDM/SIP policy blocking it).
    bootstrap = None
    for attempt in range(_BOOTSTRAP_ATTEMPTS):
        subprocess.run(["launchctl", "bootout", domain, str(plist_path)], capture_output=True)
        bootstrap = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)], capture_output=True
        )
        if bootstrap.returncode == 0:
            break
        if attempt + 1 < _BOOTSTRAP_ATTEMPTS:
            time.sleep(_BOOTSTRAP_RETRY_DELAY)
    # If bootstrap still failed, the agent was NOT loaded. Surface that instead of
    # letting the caller report a misleading "installed and running" success.
    if bootstrap.returncode != 0:
        detail = (bootstrap.stderr or b"").decode("utf-8", "replace").strip()
        raise ClaudeSwitchError(
            "Failed to load the menu bar login item via "
            f"'launchctl bootstrap {domain}'"
            + (f": {detail}" if detail else ".")
        )
    # Start it now too, so installing also launches the app immediately.
    subprocess.run(["launchctl", "kickstart", "-k", target], capture_output=True)
    return plist_path


def uninstall_startup() -> bool:
    """Unload the agent and delete its plist. Returns True if a plist existed."""
    plist_path = launch_agent_plist_path()
    subprocess.run(
        ["launchctl", "bootout", _gui_domain(), str(plist_path)], capture_output=True
    )
    existed = plist_path.exists()
    if existed:
        # missing_ok guards a TOCTOU race: a concurrent uninstall or an external
        # deletion between exists() and unlink() must not raise FileNotFoundError.
        plist_path.unlink(missing_ok=True)
    return existed


class _RefreshGuard:
    """Thread-safe in-flight guard for the menu bar's background refresh.

    Import-safe (no rumps) so the cross-thread synchronization can be unit
    tested in isolation. Two responsibilities, both backed by one lock:

    * ``try_begin`` / ``finish`` — a compare-and-set admission control so at
      most one worker runs at a time. The check ("is a worker already in
      flight?") and the flip (mark one in flight) happen atomically under the
      lock, so a burst of concurrent ``refresh_async`` calls can't each pass
      the check and spawn a duplicate worker. ``finish`` clears the flag (idle
      when there's nothing in flight is a safe no-op).
    * ``run_exclusive`` — a serialized critical section used to confine the
      keychain-capability-cache mutation. ``recheck_keychain`` rebinds the
      switcher's shared cache and the snapshot's keychain reads re-learn it;
      running that under this lock keeps the mutation single-threaded so a
      concurrent reader can't observe a torn state. It uses a *separate* lock
      from the admission flag (so it is independent of the in-flight slot and
      can never deadlock against ``finish``/``try_begin``).
    """

    def __init__(self) -> None:
        self._flag_lock = threading.Lock()
        self._cap_lock = threading.Lock()
        self._in_flight = False
        self._pending = False
        self._pending_force = False

    @property
    def in_flight(self) -> bool:
        with self._flag_lock:
            return self._in_flight

    def try_begin(self, force: bool = False) -> bool:
        """Atomically claim the single worker slot.

        Returns True if the caller won the right to start a worker (no worker
        was in flight), False if one is already running. The check-and-flip is
        done under the lock so concurrent callers serialize and exactly one
        wins.

        When a worker is already in flight the request is rejected (False) but
        QUEUED: a pending flag is recorded so the running worker launches one
        follow-up refresh on completion — forced if any queued request was
        forced. So a user "Refresh now" click and the refresh after a switch are
        never silently dropped (the rolling drivers check ``in_flight`` first
        and simply retry next tick, so they don't pile up here).
        """
        with self._flag_lock:
            if self._in_flight:
                self._pending = True
                if force:
                    self._pending_force = True
                return False
            self._in_flight = True
            return True

    def finish(self) -> None:
        """Release the worker slot. Safe to call when already idle."""
        with self._flag_lock:
            self._in_flight = False

    def finish_and_take_pending(self) -> tuple[bool, bool]:
        """Release the slot and atomically consume any queued refresh.

        Returns ``(pending, forced)``: whether a refresh was queued while this
        worker ran (the caller should then start one follow-up), and whether
        that follow-up must be forced. Clearing the slot and reading-and-clearing
        the pending flags happen under the same lock so a request arriving in
        this instant is never lost nor double-counted.
        """
        with self._flag_lock:
            self._in_flight = False
            pending, forced = self._pending, self._pending_force
            self._pending = False
            self._pending_force = False
            return pending, forced

    def run_exclusive(self):
        """Context manager serializing its body against other callers."""
        return self._cap_lock


def _guard_against_terminal_suspend() -> None:
    """Ignore SIGTSTP so Ctrl+Z in a controlling terminal can't suspend the app.

    Run as ``cswap --menubar`` in a foreground terminal, the menu bar app owns an
    NSStatusItem but its Cocoa runloop is an ordinary foreground job. Ctrl+Z
    sends SIGTSTP and *stops* the process: the icon stays drawn but is frozen and
    unresponsive, and a stopped process can't act on the SIGHUP sent when the
    terminal later closes — so the icon lingers as a phantom that's hard to kill.

    Ignoring SIGTSTP keeps the runloop alive (Ctrl+Z becomes a no-op); a normal
    terminal close then delivers SIGHUP, the process exits, and the system clears
    the icon. No-op under launchd (no controlling tty) and anywhere SIGTSTP is
    absent or can't be set (e.g. not the main thread).
    """
    import signal

    try:
        signal.signal(signal.SIGTSTP, signal.SIG_IGN)
    except (ValueError, AttributeError, OSError):
        # ValueError: not on the main thread; AttributeError: no SIGTSTP (Windows).
        pass


# Seconds to wait for the single-instance lock before giving up. Non-zero so a
# `launchctl kickstart -k` restart (which kills the old process then immediately
# starts the new one) doesn't lose the race against the dying instance releasing
# its flock — the new instance briefly retries until the old fd closes. A genuine
# second launch (a healthy instance keeps holding the lock) still fails and exits.
_SINGLE_INSTANCE_TIMEOUT = 3.0


def _acquire_menubar_lock(backup_dir, *, timeout: float = _SINGLE_INSTANCE_TIMEOUT):
    """Acquire the process-wide single-instance lock, or return ``None`` if held.

    Uses a ``FileLock`` (``flock``) on ``menubar.lock`` in the backup dir. The
    lock is tied to the open file description, so it is released automatically
    when the holding process dies — no stale-lock cleanup needed. Returns the
    held ``FileLock`` (keep it referenced for the process lifetime) on success,
    or ``None`` when another menu-bar instance already holds it.
    """
    lock = FileLock(backup_dir / "menubar.lock", timeout=timeout)
    return lock if lock.acquire(timeout=timeout) else None


def run(switcher) -> int:
    """Entry point for ``cswap --menubar``. Blocks until the user quits."""
    import rumps  # lazy: optional dependency, imported only when launching
    from Foundation import (  # pyobjc (pulled in by rumps' Cocoa dep)
        NSObject,
        NSRunLoop,
        NSRunLoopCommonModes,
        NSTimer,
        NSMakeRect,
        NSMakePoint,
        NSString,
    )
    from AppKit import (  # pyobjc; only present with the [menubar] extra
        NSView,
        NSViewWidthSizable,
        NSMenuItem,
        NSColor,
        NSBezierPath,
        NSFont,
        NSFontAttributeName,
        NSForegroundColorAttributeName,
    )
    import objc

    _guard_against_terminal_suspend()

    # Single-instance guard: refuse to start a second menu bar. Two copies would
    # each run their own refresh/auto-switch loop and fight over the active
    # account — and because each holds its own in-memory settings, one could keep
    # auto-switching after the user disabled auto-switch in the other's menu.
    # Exit 0 (not an error) so the LaunchAgent's KeepAlive (SuccessfulExit=False)
    # does not treat yielding-to-an-existing-instance as a crash and restart-loop.
    _singleton_lock = _acquire_menubar_lock(switcher.backup_dir)
    if _singleton_lock is None:
        switcher._logger.info(
            "menu bar already running; not starting a second copy (single-instance guard)"
        )
        notify.notify(APP_TITLE, "Menu bar is already running.")
        return 0

    settings_path = switcher.backup_dir / "menubar_settings.json"
    state_path = switcher.backup_dir / "menubar_state.json"

    # Packet-rate graph: one long-lived nettop stream, started before the app so
    # the dropdown has data as soon as it opens. Seeded with cswap's own PID; the
    # refresh worker adds the running Claude Code PIDs each cycle.
    packet_monitor = net_packets.PacketRateMonitor(window=60)  # ~60 s span
    packet_monitor.set_target_pids({os.getpid()})
    packet_monitor.start()

    _GRAPH_W, _GRAPH_H = 260.0, 128.0
    _GRAPH_PAD = 8.0
    # Curve smoothing strength: 1.0 = full quadratic-midpoint curve, 0.0 =
    # straight segments. 0.5 halves the curvature (per user request).
    _GRAPH_SMOOTHING = 0.5

    class _PacketGraphView(NSView):
        """Stats-style drawn area/line chart of packets/sec (reads the monitor)."""

        def initWithMonitor_(self, monitor):
            self = objc.super(_PacketGraphView, self).initWithFrame_(
                NSMakeRect(0, 0, _GRAPH_W, _GRAPH_H)
            )
            if self is None:
                return None
            self._monitor = monitor
            # The dropdown is as wide as its widest text row — wider than this
            # view's initial frame. Flexible width makes AppKit stretch the view
            # to the full menu width so the graph fills the row (no blank right
            # half); drawRect_ reads self.bounds() so it follows the new width.
            self.setAutoresizingMask_(NSViewWidthSizable)
            return self

        def drawRect_(self, _rect):
            bounds = self.bounds()
            w = bounds.size.width
            h = bounds.size.height
            # One atomic read so the series lengths and the sample time can't be
            # torn across a concurrent sample append (that caused a one-frame
            # rightward jump). up = packets_out/s (up), down = packets_in/s.
            up, down, last_at = self._monitor.snapshot()
            has_data = bool(up or down)

            # Header label, top-left: latest up/down (linear; log2 removed).
            up_now = up[-1] if up else 0
            down_now = down[-1] if down else 0
            label = (f"Claude  ↑{up_now}  ↓{down_now} pkt/s" if has_data
                     else "Claude  ↑—  ↓—")
            attrs = {
                NSFontAttributeName: NSFont.systemFontOfSize_(11.0),
                NSForegroundColorAttributeName: NSColor.secondaryLabelColor(),
            }
            NSString.stringWithString_(label).drawAtPoint_withAttributes_(
                NSMakePoint(_GRAPH_PAD, h - 18.0), attrs
            )

            # Plot geometry — bipolar: zero line centered, up above, down below.
            plot_bottom = _GRAPH_PAD
            plot_top = h - 22.0
            plot_h = max(1.0, plot_top - plot_bottom)
            mid_y = plot_bottom + plot_h / 2.0
            half_h = plot_h / 2.0
            left = _GRAPH_PAD
            right = w - _GRAPH_PAD
            span = max(1.0, right - left)
            window = max(2, self._monitor.window)
            step = span / (window - 1)  # px per sample == px per second (1 Hz)

            # Zero baseline + time-axis gridlines every 15 s. Fixed (the data
            # scrolls behind them); the right edge is "now", so each line is
            # labelled how many seconds ago it marks. Shown even before data.
            NSColor.separatorColor().setStroke()
            baseline = NSBezierPath.bezierPath()
            baseline.moveToPoint_(NSMakePoint(left, mid_y))
            baseline.lineToPoint_(NSMakePoint(right, mid_y))
            baseline.setLineWidth_(0.5)
            baseline.stroke()
            grid_attrs = {
                NSFontAttributeName: NSFont.systemFontOfSize_(9.0),
                NSForegroundColorAttributeName: NSColor.tertiaryLabelColor(),
            }
            secs = 15
            while secs < window:
                gx = right - secs * step
                if gx <= left:
                    break
                gridline = NSBezierPath.bezierPath()
                gridline.moveToPoint_(NSMakePoint(gx, plot_bottom))
                gridline.lineToPoint_(NSMakePoint(gx, plot_top))
                gridline.setLineWidth_(0.5)
                NSColor.separatorColor().setStroke()
                gridline.stroke()
                NSString.stringWithString_(f"{secs}s").drawAtPoint_withAttributes_(
                    NSMakePoint(gx + 2.0, plot_bottom), grid_attrs)
                secs += 15

            if not has_data:
                return

            # Shared scale so up/down magnitudes are comparable about the zero
            # line. All-zero window -> nothing to plot (just baseline/grid).
            peak = max([0] + up + down)
            if peak <= 0:
                return

            # Continuous scroll: samples land at 1 Hz but we advance the plot
            # every redraw; each sample sits `frac` of a step further left as
            # time passes toward the next.
            frac = net_packets.scroll_fraction(
                time.monotonic(), last_at, self._monitor.interval,
            )

            def _smooth(path, points):
                # Catmull-Rom spline expressed as cubic Béziers. Unlike the old
                # midpoint method, the curve passes THROUGH every point, so a
                # sample looks the same whether it is at an edge or the middle
                # (no control-vs-anchor flip that made edge points overshoot the
                # tick before they scrolled off). Endpoint tangents are clamped
                # (one-sided) so the visible ends don't overshoot the data.
                # _GRAPH_SMOOTHING scales the tangents: 0.0 = straight segments,
                # 1.0 = full Catmull-Rom. `path` must already be at points[0].
                m = len(points)
                if m < 3:
                    for p in points[1:]:
                        path.lineToPoint_(NSMakePoint(*p))
                    return
                s = _GRAPH_SMOOTHING
                for i in range(m - 1):
                    p0 = points[i - 1] if i > 0 else points[0]
                    p1 = points[i]
                    p2 = points[i + 1]
                    p3 = points[i + 2] if i + 2 < m else points[m - 1]
                    cp1 = (p1[0] + s * (p2[0] - p0[0]) / 6.0,
                           p1[1] + s * (p2[1] - p0[1]) / 6.0)
                    cp2 = (p2[0] - s * (p3[0] - p1[0]) / 6.0,
                           p2[1] - s * (p3[1] - p1[1]) / 6.0)
                    path.curveToPoint_controlPoint1_controlPoint2_(
                        NSMakePoint(*p2), NSMakePoint(*cp1), NSMakePoint(*cp2))

            # Clip to the plot rect so points scrolled off the left don't paint
            # over the rest of the row.
            NSBezierPath.bezierPathWithRect_(
                NSMakeRect(left, plot_bottom, span, plot_h)
            ).addClip()

            def _draw_series(values, color, sign):
                m = len(values)
                if m == 0:
                    return
                # i = 0 (oldest) .. m-1 (newest); newest sits at right-frac*step.
                # sign +1 draws upward from the zero line, -1 downward.
                pts = [
                    (right - ((m - 1 - i) + frac) * step,
                     mid_y + sign * (values[i] / peak) * half_h)
                    for i in range(m)
                ]
                pts.append((right, pts[-1][1]))  # flat-hold to the right edge
                area = NSBezierPath.bezierPath()
                area.moveToPoint_(NSMakePoint(pts[0][0], mid_y))
                area.lineToPoint_(NSMakePoint(*pts[0]))
                _smooth(area, pts)
                area.lineToPoint_(NSMakePoint(pts[-1][0], mid_y))
                area.closePath()
                color.colorWithAlphaComponent_(0.18).setFill()
                area.fill()
                line = NSBezierPath.bezierPath()
                line.setLineWidth_(1.5)
                line.moveToPoint_(NSMakePoint(*pts[0]))
                _smooth(line, pts)
                color.setStroke()
                line.stroke()

            _draw_series(up, NSColor.systemBlueColor(), 1.0)     # upload, above
            _draw_series(down, NSColor.systemGreenColor(), -1.0)  # download, below

    class _MenuObserver(NSObject):
        """NSMenu delegate + countdown timer target. ``app`` is set by the owner
        right after ``alloc().init()``.

        As a menu delegate it tracks open/close so the sync tick can defer a
        rebuild while the menu is dropped down (avoids the open/close flicker).
        As a timer target it drives the live 'next check' countdown from a timer
        registered in the run loop's *common* modes, so it keeps firing while a
        menu is being tracked (default-mode timers like rumps.Timer are
        suspended during menu tracking, which is why the countdown only moved on
        open/close)."""

        def menuWillOpen_(self, _menu):
            self.app._menu_open = True

        def menuDidClose_(self, _menu):
            self.app._menu_open = False
            _maybe_rebuild_on_dirty(self.app)  # flush any deferred rebuild

        def tick_(self, _timer):
            app = self.app
            # Rolling refresh: keep usage current — the active account on its
            # fast cadence, the backups one at a time — whether the menu is open
            # or closed (the default-mode refresh_timer is paused during menu
            # tracking, so drive rolling from the common-modes tick). This also
            # keeps _last_full_fetch fresh, so the auto-switch below just
            # evaluates on the rolling snapshot rather than bursting its own fetch.
            _maybe_roll_all(app)
            if app.settings.auto_switch_enabled:
                app._auto_tick()  # run the check in common modes (works while open)
            # Notice an external switch (CLI / auto-switch) while the menu is
            # open too — the refresh it kicks feeds the in-place row update.
            app._detect_active_change()
            app._update_live_rows()

        def graphTick_(self, _timer):
            # Fast (~30 Hz) redraw so the packet graph scrolls smoothly between
            # the 1 Hz samples. Only while the menu is open (the view is
            # invisible otherwise); kept out of _snapshot_signature so it never
            # triggers a full menu rebuild.
            app = self.app
            if getattr(app, "_menu_open", False):
                graph_view = getattr(app, "_graph_view", None)
                if graph_view is not None:
                    graph_view.setNeedsDisplay_(True)

    class MenuBarApp(rumps.App):
        def __init__(self):
            super().__init__(ICON, quit_button=None)
            self.switcher = switcher
            self.settings = MenuBarSettings.load(settings_path)
            self.snapshot = {
                "accounts": [], "active_email": None, "active_usage": None,
                "instances": [],
            }
            self._dirty = False
            self._menu_sig = None  # signature of the last rendered menu (3.3)
            self._countdown_item = None  # live "Next check:" header item, if any
            self._account_rows = []  # [(num, label_item, [detail_items], reauth_item)]
            # NSMenuItem handles discarded by the last rebuild, still registered
            # with rumps so a click AppKit dispatches after menuDidClose: (which
            # flushed that rebuild) lands. Released on the next rebuild.
            self._retired_menu_items = []
            self._menu_open = False  # set by the NSMenu delegate; gates rebuilds
            self.state = MenuBarState.load(state_path)
            self._snapshot_at = 0.0
            self._snapshot_taken_at = 0.0  # when the current snapshot's rows were read
            self._last_auto_eval = 0.0
            self._last_eval_snapshot_at = 0.0  # snapshot the last evaluation decided on
            self._switch_done_at = 0.0  # completion time of the last auto-switch
            self._auto_fail_until = 0.0  # auto-switch failure cooldown
            self._last_full_fetch = 0.0
            self._last_roll = 0.0  # last backups rolling-refresh fetch
            self._last_active_roll = 0.0  # last active-account (fast) poll
            self._last_fetch_dispatch = 0.0  # last dispatch by EITHER driver (pacing)
            # Per-account usage sample history (num-str -> ((validAt, 5h, 7d), ...))
            # for the burn-rate projection; rebound (never mutated) by the worker.
            self._usage_samples: dict[str, tuple] = {}
            # Per-account warm cooldown (account-num-str -> last successful warm
            # epoch); prevents a double-send in the gap before a just-started
            # window's resets_at is reflected. In-memory for the MVP.
            self._warmed_at = {}
            # Auto-adoption state (see _maybe_adopt_unmanaged): the login
            # last sighted + when (the settle debounce), the earliest time a
            # failed adoption may retry, and the identity already notified
            # about a failure (one banner per login, not one per tick).
            self._adopt_seen_identity = None
            self._adopt_seen_at = 0.0
            self._adopt_retry_at = 0.0
            self._adopt_notified_identity = None
            # Currently-dead backup credentials (num-str -> email). Diffed each
            # refresh so a credential going dead posts exactly one re-auth banner.
            self._dead_cred_map: dict[str, str] = {}
            # Highest usage threshold already alerted per "<num>:<axis>", so a
            # crossing notifies once and re-arms after the window resets.
            self._usage_alert_state: dict[str, int] = {}
            # Thread-safe in-flight guard: the compare-and-set that admits at
            # most one worker, plus the lock that confines the keychain-
            # capability-cache mutation to one thread at a time.
            self._refresh_guard = _RefreshGuard()
            # Separate guard for blocking switch/add/remove actions so a click
            # can't spawn an overlapping action worker (3.2).
            self._action_guard = _RefreshGuard()
            self._config_path = switcher._get_claude_config_path()
            self._config_mtime = 0.0
            # Packet-rate graph: attach the monitor (started in run()) so the
            # refresh worker can retarget it, and build the host view + menu
            # item once. rebuild_menu re-inserts the item at the top each pass.
            self._packet_monitor = packet_monitor
            self._graph_view = _PacketGraphView.alloc().initWithMonitor_(packet_monitor)
            self._graph_item = NSMenuItem.alloc().init()
            self._graph_item.setView_(self._graph_view)
            self.rebuild_menu()
            # Observe the status-bar menu's open/close so background refreshes
            # don't tear it down while the user has it dropped down (flicker).
            # rumps leaves the NSMenu delegate free, and the NSMenu survives
            # clear() (removeAllItems), so this delegate persists across rebuilds.
            self._menu_observer = _MenuObserver.alloc().init()
            self._menu_observer.app = self
            self.menu._menu.setDelegate_(self._menu_observer)
            # Drive the live countdown from a common-modes timer so it keeps
            # ticking while the menu is open (the rumps sync timer runs in the
            # default mode, which macOS suspends during menu tracking). Sample
            # several times a second (not once) so timer jitter can't make the
            # truncated seconds display skip a number (e.g. 0:13 -> 0:11);
            # change-detection in _update_live_rows keeps actual redraws to ~1/s.
            self._countdown_nstimer = (
                NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
                    0.25, self._menu_observer, "tick:", None, True
                )
            )
            self._countdown_nstimer.setTolerance_(0.05)
            NSRunLoop.currentRunLoop().addTimer_forMode_(
                self._countdown_nstimer, NSRunLoopCommonModes
            )
            # Separate fast timer (~30 Hz) that only repaints the packet graph
            # while the menu is open, so its scroll is smooth without running the
            # heavier tick_ logic (rolling/auto-switch) at that rate. Common
            # modes so it keeps firing during menu tracking; no tolerance so the
            # animation stays even.
            self._graph_nstimer = (
                NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
                    1.0 / 30.0, self._menu_observer, "graphTick:", None, True
                )
            )
            NSRunLoop.currentRunLoop().addTimer_forMode_(
                self._graph_nstimer, NSRunLoopCommonModes
            )
            # Background refresh on the user's interval, plus a fast UI-sync tick
            # that applies snapshots produced by worker threads on the main thread.
            self.refresh_timer = rumps.Timer(self.on_refresh_tick, self.settings.refresh_interval)
            self.refresh_timer.start()
            self.sync_timer = rumps.Timer(self.on_sync_tick, 1)
            self.sync_timer.start()
            # First fetch is active-only (a single call) for immediate title/active
            # usage; the rolling driver (_maybe_roll) then fills in the backups one
            # at a time, so startup never bursts all accounts at once.
            self.refresh_async(full=False)

        # ---- refresh plumbing -------------------------------------------------
        def _spawn(self, target, args):
            """Start a daemon worker thread (indirection so the import-safe
            ``_refresh_async_impl`` can spawn without referencing rumps)."""
            threading.Thread(target=target, args=args, daemon=True).start()

        def refresh_async(self, full=False, force=False, max_fetch=None, scope=None,
                          max_age=None):
            # Compare-and-set under a lock: at most one worker runs at a time.
            # A refresh that loses the slot is queued as one follow-up (forced if
            # it was forced), never dropped. See _refresh_async_impl /
            # _RefreshGuard. ``max_fetch`` caps how many accounts a single refresh
            # fetches (the rolling drivers pass 1); ``scope``/``max_age`` pick
            # which accounts may hit the network and how fresh is fresh enough.
            return _refresh_async_impl(
                self, full=full, force=force, max_fetch=max_fetch, scope=scope,
                max_age=max_age,
            )

        def _worker(self, full, force=False):
            # Handoff: the worker rebinds plain attributes (atomic in CPython);
            # the main-thread sync tick reads them. recheck_keychain() re-arms
            # Keychain probing each cycle so a transient `security` timeout
            # self-heals; the capability-cache mutation is confined under the
            # guard's exclusive lock. force threads through to bypass the 15s
            # cache TTL; a queued refresh runs as a follow-up on finish.
            _worker_impl(self, full, force=force)

        def _offload(self, work):
            """Run a blocking switcher action off the Cocoa main thread (3.2).

            Auto-switch and the menu switch/add/remove callbacks do keychain-
            subprocess + FileLock work that would freeze the UI on the main
            thread. Offload it onto a daemon worker, guarded so a click can't
            spawn an overlapping action; on completion mark the app dirty so the
            sync tick re-renders. Returns True if a worker was started.
            """
            return _offload_action(
                self._action_guard, work,
                on_done=lambda: setattr(self, "_dirty", True),
            )

        def on_refresh_tick(self, _timer):
            # Rolling refresh: the active account on its fast cadence, the
            # backups one per roll spaced across the refresh interval, so a
            # burst never trips the usage endpoint's 429. Driven here (default
            # mode, menu closed) and from the common-modes tick (menu open);
            # both go through the same drivers, coordinated by their last-roll
            # stamps so they never double-fetch.
            _maybe_roll_all(self)

        def on_sync_tick(self, _timer):
            # Rebuild the menu only when the rendered-state signature changed
            # (3.3) — avoids a full NSMenu teardown every refresh when nothing
            # the user sees has changed. Everything else (live rows, active-
            # change detection, the auto-switch evaluation) runs on the
            # common-modes timer (see _MenuObserver.tick_ / __init__) so it keeps
            # working while the menu is open — this default-mode sync timer is
            # suspended during menu tracking, and a rebuild is deferred then anyway.
            _maybe_rebuild_on_dirty(self)

        def _update_live_rows(self):
            """Live, in-place refresh of all time-/usage-/state-derived menu text.

            Covers the auto-switch 'next check' countdown and, via
            :func:`_apply_live_rows`, the menu-bar title and every account row's
            label, checkmark, detail lines and sign-in row — re-titled in place
            (no structural rebuild, which would flicker). Driven by the
            common-modes timer so it ticks while the menu is open. Everything is
            read from the *current* snapshot, so a switch or refresh that lands
            while the menu is open is reflected without closing it. Skipped while
            a child submenu is showing (mutating the parent dismisses it).
            """
            highlighted = self.menu._menu.highlightedItem()
            if highlighted is not None and highlighted.hasSubmenu():
                return
            now = time.time()

            item = self._countdown_item
            if item is not None and self.settings.auto_switch_enabled:
                cadence = self.settings.auto_switch_interval or self.settings.refresh_interval
                text = auto_switch_countdown_text(
                    max(0.0, (self._last_auto_eval + cadence) - now), cadence
                )
                if item.title != text:
                    item.title = text

            _apply_live_rows(self, now)

        def _detect_active_change(self):
            # Reflect account switches from any source (menu, CLI, auto-switcher)
            # within ~1s. Detecting *which* account is active is a cheap local
            # read of ~/.claude.json -- no Keychain or usage API -- so we can do
            # it on every tick. We gate the read on the file's mtime (a cheap
            # stat) so a large config isn't parsed each second, and only kick a
            # refresh when the active email actually changed (Claude Code rewrites
            # this file often for unrelated reasons).
            if self._refresh_guard.in_flight:
                return  # a worker is already in-flight; it refreshes the marker
            try:
                mtime = self._config_path.stat().st_mtime
            except OSError:
                return
            if mtime == self._config_mtime:
                return
            self._config_mtime = mtime
            current = self.switcher._get_current_account()
            email = current[0] if current else None
            if email and email != self.snapshot.get("active_email"):
                self.refresh_async(full=True)

        def _auto_tick(self):
            now = time.time()
            threshold = self.settings.auto_switch_threshold
            # Event-driven gate first: decide the moment fresh data lands, or the
            # moment the PROJECTED active usage (burn rate since the last two
            # polls) reaches the threshold — not up to a cadence later, by which
            # time a busy account has hit 100% and every agent has died.
            projected = project_active(self.snapshot["accounts"], self._usage_samples, now)
            pct = active_limiting_pct(projected)
            gate = plan_auto_eval(
                snapshot_taken_at=self._snapshot_taken_at,
                last_eval_snapshot_at=self._last_eval_snapshot_at,
                switch_done_at=self._switch_done_at,
                active_over=pct is not None and pct >= threshold,
                now=now,
                fail_until=self._auto_fail_until,
            )
            if gate == "hold":
                return
            if gate == "evaluate":
                self._last_auto_eval = now
                self._last_eval_snapshot_at = self._snapshot_taken_at
                self._maybe_auto_switch(now, projected)
                return
            cadence = self.settings.auto_switch_interval or self.settings.refresh_interval
            action = plan_auto_tick(
                now=now,
                last_eval=self._last_auto_eval,
                last_full_fetch=self._last_full_fetch,
                cadence=cadence,
                in_flight=self._refresh_guard.in_flight,
            )
            if action == "wait":
                return
            if action == "refresh":
                # Refresh every account's usage before deciding, but WITHOUT
                # force: honor the per-account TTLs (active ~15s, backups ~60s) so
                # the pre-eval fetch is a handful of calls, not all accounts every
                # cadence. Forcing all of them each tick is what tripped the usage
                # endpoint's per-IP 429 in the first place. Evaluate on a later
                # tick once the snapshot lands.
                self.refresh_async(full=True)
                return
            self._last_auto_eval = now
            self._last_eval_snapshot_at = self._snapshot_taken_at
            self._maybe_auto_switch(now, projected)

        def _maybe_auto_switch(self, now, accounts=None):
            # ``accounts`` is the snapshot with the ACTIVE row projected to now
            # (project_active): the hysteresis set and the decision both see the
            # estimated usage, so an account switched away from on a projection
            # is blocked (no immediate switch back) until it really drops below
            # threshold - hysteresis.
            if accounts is None:
                accounts = project_active(self.snapshot["accounts"], self._usage_samples, now)
            strategy = self.settings.auto_switch_strategy
            threshold = self.settings.auto_switch_threshold
            limiting = limiting_pct_by_account(accounts, strategy)
            blocked = sorted(
                next_blocked(limiting, threshold, AUTO_HYSTERESIS, frozenset(self.state.blocked))
            )
            if blocked != self.state.blocked:
                self.state.blocked = blocked
                self.state.save(state_path)  # evaluated often now; write only on change
            decision = evaluate_strategy(strategy, accounts, threshold, frozenset(self.state.blocked))
            action, num = plan_auto_switch(decision, self.state, self.settings, now)
            if action == "switch":
                # No cooldown to stamp — the auto-switch logic is live on every
                # check cycle. The keychain + FileLock work is still offloaded off
                # the Cocoa main thread so the UI never freezes (3.2). Completion
                # is stamped (success or failure) so plan_auto_eval holds until a
                # snapshot taken AFTER the switch lands — deciding on the old rows
                # would re-issue the switch.
                def do_switch(num=num):
                    try:
                        self.switcher.switch_to(str(num))
                    except ClaudeSwitchError as e:
                        self.switcher._logger.warning("auto-switch failed: %s", e)
                        # notify.notify (osascript) works from this non-bundled
                        # LaunchAgent process; rumps.notification would raise here.
                        notify.notify(APP_TITLE, f"Auto-switch failed: {e}")
                        # Back off: with evaluation now event-driven, a failing
                        # target would otherwise be retried (and re-notified)
                        # every poll.
                        self._auto_fail_until = time.time() + _AUTO_SWITCH_FAIL_COOLDOWN
                        return
                    finally:
                        self._switch_done_at = time.time()
                    # No rumps.notification here: the swap notification is posted
                    # by the unified notifier (switch_to -> _perform_switch ->
                    # _announce_switch -> notify.notify), wired in cli.main.
                    # Posting one here too would double-notify.
                    self.refresh_async(full=True)

                self._offload(do_switch)
            elif action == "notify_noswap":
                # Post first, then record the rate-limit timestamp only after the
                # alert is dispatched — otherwise a failed notification would burn
                # the NOSWAP_NOTIFY_EVERY budget and suppress retries for an hour.
                # notify.notify (osascript) works from this non-bundled process and
                # never raises; rumps.notification would raise here.
                notify.notify(
                    APP_TITLE,
                    f"Claude limit — no fresh account. Active account is at its "
                    f"limit (≥{self.settings.auto_switch_threshold}%) but no other "
                    "account has headroom.",
                )
                self.state.last_noswap_notify_at = now
                self.state.save(state_path)

        # ---- menu construction ------------------------------------------------
        def rebuild_menu(self):
            self.title = format_title(
                self.snapshot["active_email"], self.snapshot["active_usage"], self.settings
            )
            # Built imperatively (not via `self.menu = [list]`) because the
            # disabled detail/instance rows can share identical text across
            # accounts (e.g. two unused accounts both "5h:  0%"). rumps keys
            # menu items by title and silently drops a duplicate-titled item, so
            # those rows are added with explicit unique keys via `self.menu[k]=`.
            # Retire the outgoing items first: rumps' clear() leaves them in its
            # callback registry (a leak if never released), but the item the
            # user just clicked may still be awaiting dispatch, so release
            # them one rebuild late (see _retire_menu_items).
            self._retired_menu_items = _retire_menu_items(
                self.menu, _rumps_callback_registry(rumps), self._retired_menu_items
            )
            self.menu.clear()

            # Auto-swap status header at the very top. Line 0 ("Auto-swap:
            # ON/OFF") is the clickable enable toggle — moved here from Settings
            # so it's a one-click control on the main page. The remaining lines
            # (method, countdown) are non-clickable status; the countdown is
            # re-titled in place each second and stays OUT of the rebuild
            # signature (else it'd force a full NSMenu rebuild every tick).
            cadence = self.settings.auto_switch_interval or self.settings.refresh_interval
            seconds_to_next = max(0.0, (self._last_auto_eval + cadence) - time.time())
            header = auto_switch_header_lines(
                self.settings.auto_switch_enabled,
                self.settings.auto_switch_strategy,
                cadence,
                seconds_to_next,
            )
            self._countdown_item = None
            for idx, line in enumerate(header):
                cb = self.on_toggle_autoswitch if idx == 0 else None
                item = rumps.MenuItem(line, callback=cb)
                self.menu.add(item)
                if self.settings.auto_switch_enabled and idx == len(header) - 1:
                    self._countdown_item = item  # the live "Next check:" line
            # (Rolling refresh continuously updates one account at a time; each
            # account row shows its own "↻ <n> ago" freshness via
            # format_account_label, so there is no single global refresh countdown.)
            # Auto-timer-start toggle: its own clickable line directly below the
            # Auto-swap header, mirroring on_toggle_autoswitch (flip -> save ->
            # rebuild, no restart). Keeps warming every idle account's 5h window.
            self.menu.add(
                rumps.MenuItem(
                    auto_timer_start_label(self.settings.auto_timer_start_enabled),
                    callback=self.on_toggle_auto_timer_start,
                )
            )
            # Native Login Item toggle — only meaningful (and only shown) when
            # running from the .app bundle; the pip/terminal install uses the
            # `cswap --install-startup` LaunchAgent instead.
            if login_item.is_bundled():
                login_toggle = rumps.MenuItem(
                    "Start at login", callback=self.on_toggle_login_item
                )
                login_toggle.state = login_item_menu_state(login_item.status())
                self.menu["Start at login"] = login_toggle
            self.menu.add(None)

            accounts = self.snapshot["accounts"]
            self._account_rows = []
            for num, email, is_active, usage in accounts:
                item = rumps.MenuItem(
                    format_account_label(num, email, usage),
                    callback=self._make_switch_to(num),
                )
                item.state = 1 if is_active else 0
                self.menu.add(item)  # title carries the slot number -> unique
                detail_items = []
                for i, line in enumerate(account_detail_lines(usage)):
                    d = rumps.MenuItem(f"    {line}", callback=None)
                    self.menu[f"detail-{num}-{i}"] = d
                    detail_items.append(d)
                # Every non-active account gets a CLICKABLE re-auth row: clicking
                # runs the browser sign-in for THIS account (no switch, no terminal),
                # re-authenticating it in place. Loud when the login is expired, quiet
                # otherwise — but ALWAYS present, so no account state can strand the
                # user without a way to renew its login. The row is built for EVERY
                # account and hidden for the active one (Claude Code owns that
                # credential), so a switch while the menu is open can move the
                # row in place (_apply_live_rows) instead of needing a rebuild.
                reauth = rumps.MenuItem(
                    reauth_menu_title(usage, False), callback=self._make_reauth(num, email)
                )
                reauth.hidden = is_active
                self.menu[f"reauth-{num}"] = reauth
                # Keep references so the common-modes timer can refresh each
                # row's label, checkmark, detail lines and sign-in row in place.
                self._account_rows.append((num, item, detail_items, reauth))
            if not accounts:
                self.menu.add(rumps.MenuItem("No managed accounts", callback=None))

            instances = self.snapshot.get("instances") or []
            if instances:
                self.menu.add(None)
                self.menu.add(rumps.MenuItem("Running instances", callback=None))
                for i, group in enumerate(instances):
                    self.menu[f"instance-{i}"] = rumps.MenuItem(
                        f"    {format_instance_row(group)}", callback=None
                    )

            # The packet-rate graph goes directly below the running-instances
            # block (or where it would be, if none). Record that slot now; the
            # view item is inserted onto the NSMenu at the end of the rebuild.
            graph_index = self.menu._menu.numberOfItems()

            self.menu.add(None)
            self.menu.add(rumps.MenuItem("Rotate to next", callback=self._switch(None)))
            self.menu.add(rumps.MenuItem("Switch to best", callback=self._switch("best")))
            self.menu.add(
                rumps.MenuItem("Next available", callback=self._switch("next-available"))
            )
            self.menu.add(None)
            self.menu.add(self._add_menu(rumps))
            self.menu.add(self._remove_menu(rumps))
            self.menu.add(
                rumps.MenuItem("Refresh current credentials", callback=self.on_refresh_creds)
            )
            self.menu.add(None)
            self.menu.add(self._settings_menu(rumps))
            self.menu.add(rumps.MenuItem("Refresh now", callback=self.on_refresh_now))
            self.menu.add(rumps.MenuItem("Quit", callback=rumps.quit_application))

            # Insert the packet-rate graph directly below the running-instances
            # block (index captured above), preceded by a section-break
            # separator matching the rest of the menu. menu.clear() at the top
            # detached the persistent view item (its history survives rebuilds),
            # so re-insert it each rebuild. Inserted directly on the NSMenu (a
            # view item has no useful title key for rumps' dict). Kept OUT of
            # _snapshot_signature so redraws never force a rebuild.
            graph_item = getattr(self, "_graph_item", None)
            if graph_item is not None:
                nsmenu = self.menu._menu
                nsmenu.insertItem_atIndex_(NSMenuItem.separatorItem(), graph_index)
                nsmenu.insertItem_atIndex_(graph_item, graph_index + 1)

            # Render every row at the configured point size (last, so it catches
            # every item this rebuild added).
            self._apply_menu_font()

        def _apply_menu_font(self):
            """Draw the whole dropdown at the configured point size.

            Set on the NSMenu (and recursively on every submenu) rather than per
            item, so it covers rows rumps created as well as ones inserted
            directly. Shorter rows = a menu that still fits the screen when many
            accounts are managed. Guarded: a font failure must never break the menu.
            """
            try:
                font = NSFont.menuFontOfSize_(menu_font_size(self.settings))
            except Exception:
                return
            seen = set()

            def _walk(nsmenu):
                if nsmenu is None or id(nsmenu) in seen:
                    return
                seen.add(id(nsmenu))
                nsmenu.setFont_(font)
                for i in range(nsmenu.numberOfItems()):
                    _walk(nsmenu.itemAtIndex_(i).submenu())

            try:
                _walk(self.menu._menu)
            except Exception:
                self.switcher._logger.debug("menu font apply failed", exc_info=True)

        def _make_font_size(self, size):
            def cb(_sender):
                self.settings.menu_font_size = size
                self._save_and_rebuild()
            return cb

        def _add_menu(self, rumps):
            menu = rumps.MenuItem("Add account")
            menu.add(rumps.MenuItem("From current login", callback=self.on_add_login))
            if hasattr(self.switcher, "add_account_from_token"):
                menu.add(rumps.MenuItem("From setup-token…", callback=self.on_add_token))
            if hasattr(self.switcher, "add_account_from_oauth"):
                menu.add(rumps.MenuItem("Sign in with browser…", callback=self.on_add_browser_login))
            return menu

        def _remove_menu(self, rumps):
            menu = rumps.MenuItem("Remove account")
            accounts = self.snapshot["accounts"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            for num, email, _is_active, _usage in accounts:
                menu.add(rumps.MenuItem(f"{num}  {email}", callback=self._make_remove(num)))
            return menu

        def _settings_menu(self, rumps):
            menu = rumps.MenuItem("Settings")
            name_item = rumps.MenuItem("Show account name in menu bar", callback=self.on_toggle_name)
            name_item.state = 1 if self.settings.show_account_name else 0
            menu.add(name_item)
            title_pct = rumps.MenuItem("Title percentage")
            tp_labels = {"off": "None", "5h": "Session (5h)",
                         "7d": "Weekly (7d)", "both": "Both (5h · 7d)"}
            for mode in TITLE_PCT_CHOICES:
                ch = rumps.MenuItem(tp_labels[mode], callback=self._make_title_pct(mode))
                ch.state = 1 if self.settings.title_pct == mode else 0
                title_pct.add(ch)
            menu.add(title_pct)
            # Backups refresh once per interval; the active account 4x as often
            # (see _active_roll_interval), so the label says both.
            interval = rumps.MenuItem("Refresh interval")
            labels = {60: "1 minute", 120: "2 minutes", 300: "5 minutes"}
            for secs in REFRESH_CHOICES:
                active_every = int(_active_roll_interval(secs, near_limit=False))
                choice = rumps.MenuItem(
                    f"{labels[secs]}  (active every {active_every}s)",
                    callback=self._make_interval(secs),
                )
                choice.state = 1 if self.settings.refresh_interval == secs else 0
                interval.add(choice)
            menu.add(interval)

            # Text size: the dropdown grows with the account list, so let the user
            # shrink every row until it fits their screen height.
            text_size = rumps.MenuItem("Text size")
            for pt in MENU_FONT_CHOICES:
                choice = rumps.MenuItem(f"{pt} pt", callback=self._make_font_size(pt))
                choice.state = 1 if self.settings.menu_font_size == pt else 0
                text_size.add(choice)
            menu.add(text_size)

            # The auto-switch ON/OFF toggle lives on the main menu (the header's
            # "Auto-swap: ON/OFF" line), not here. Settings keeps only the
            # auto-switch *tuning* (strategy / threshold / cooldown / check).
            strategy_menu = rumps.MenuItem("Auto-switch strategy")
            st_labels = {"reactive": "Reactive (threshold)",
                         "consume-first": "Consume-first (soonest reset)"}
            for name in AUTO_STRATEGY_CHOICES:
                ch = rumps.MenuItem(st_labels[name], callback=self._make_strategy(name))
                ch.state = 1 if self.settings.auto_switch_strategy == name else 0
                strategy_menu.add(ch)
            menu.add(strategy_menu)

            threshold_menu = rumps.MenuItem("Auto-switch threshold")
            for pct in AUTO_THRESHOLD_CHOICES:
                ch = rumps.MenuItem(threshold_label(pct), callback=self._make_threshold(pct))
                ch.state = 1 if self.settings.auto_switch_threshold == pct else 0
                threshold_menu.add(ch)
            menu.add(threshold_menu)

            check_menu = rumps.MenuItem("Auto-switch check")
            ck_labels = {0: "With display refresh", 15: "Every 15 seconds",
                         30: "Every 30 seconds", 60: "Every 1 minute",
                         180: "Every 3 minutes", 300: "Every 5 minutes"}
            for secs in AUTO_CHECK_CHOICES:
                ch = rumps.MenuItem(ck_labels[secs], callback=self._make_check(secs))
                ch.state = 1 if self.settings.auto_switch_interval == secs else 0
                check_menu.add(ch)
            menu.add(check_menu)

            return menu

        # ---- callbacks --------------------------------------------------------
        def _save_and_rebuild(self):
            self.settings.save(settings_path)
            self.rebuild_menu()

        def _offload_switch(self, fn):
            """Offload a blocking switcher mutation (switch/add/remove) (3.2).

            The keychain-subprocess + FileLock work runs on a daemon worker so
            the Cocoa main thread (and the menu) never freezes. Errors are
            surfaced via notify.notify — rumps.alert can't be shown from a
            worker thread. On success a full refresh is queued (the swap
            notification itself is posted by the unified notifier wired in
            cli.main).
            """
            def work():
                try:
                    fn()
                except ClaudeSwitchError as e:
                    # notify.notify (osascript) works from this non-bundled
                    # process and never raises; rumps.alert would need the main
                    # thread and isn't safe here.
                    notify.notify(APP_TITLE, str(e))
                    return
                self.refresh_async(full=True)
            self._offload(work)

        # Swap notifications are posted by the unified notifier wired in
        # cli.main (switch/switch_to -> _perform_switch -> _announce_switch ->
        # notify.notify), so the menu callbacks below no longer post their own.

        def _make_switch_to(self, num):
            def cb(_sender):
                self._offload_switch(
                    lambda: self.switcher.switch_to(str(num))
                )
            return cb

        def _switch(self, strategy):
            def cb(_sender):
                self._offload_switch(
                    lambda: self.switcher.switch(strategy=strategy)
                )
            return cb

        def _make_remove(self, num):
            def cb(_sender):
                # The confirmation dialog stays on the main thread (it's UI);
                # only the blocking removal is offloaded.
                if rumps.alert(
                    title="Remove account",
                    message=f"Remove account {num}?",
                    ok="Remove",
                    cancel="Cancel",
                ) == 1:  # 1 == OK
                    self._offload_switch(
                        lambda: self.switcher.remove_account(str(num), force=True)
                    )
            return cb

        def on_add_login(self, _sender):
            self._offload_switch(self.switcher.add_account)

        def on_add_token(self, _sender):
            # A menu-bar (accessory) app isn't the active app, so a modal
            # rumps.Window can render black/blank until we bring the app
            # forward. Activate before showing the input dialogs.
            import AppKit
            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            email_win = rumps.Window(
                title="Add account from setup-token",
                message="Email for this token:",
                ok="Next", cancel="Cancel", dimensions=(320, 24),
            )
            email_resp = email_win.run()
            if email_resp.clicked != 1 or not email_resp.text.strip():
                return
            token_win = rumps.Window(
                title="Add account from setup-token",
                message="Setup token (sk-ant-oat01-…):",
                ok="Add", cancel="Cancel", dimensions=(320, 24),
            )
            token_resp = token_win.run()
            if token_resp.clicked != 1 or not token_resp.text.strip():
                return
            # Dialogs ran on the main thread; offload the blocking add (keychain
            # + FileLock) so the UI doesn't freeze (3.2).
            token = token_resp.text.strip()
            email = email_resp.text.strip()
            self._offload_switch(lambda: self.switcher.add_account_from_token(
                token=token, email=email, slot=None,
            ))

        def on_add_browser_login(self, _sender):
            self._browser_login(target=None)

        def _make_reauth(self, num, email):
            """Callback for a login-expired row: re-auth THIS account via browser."""
            def cb(_sender):
                self._browser_login(target=(num, email))
            return cb

        def _browser_login(self, target=None):
            """Run the browser OAuth flow off the main thread (it blocks on the
            callback). ``target=(num, email)`` re-authenticates that existing
            account in place — ``add_account_from_oauth`` updates by identity, so a
            sign-in matching the target refreshes its stored credentials without a
            switch; a mismatched sign-in touches its own slot and the target is
            reported as still needing sign-in. ``target=None`` is the add-account
            entry point."""
            import webbrowser

            import AppKit
            from claude_swap import oauth_login

            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

            def worker():
                try:
                    result = oauth_login.run_login_flow(
                        open_browser=webbrowser.open,
                        make_server=oauth_login.LoopbackServer,
                        exchange=oauth_login.exchange_code,
                    )
                    num = self.switcher.add_account_from_oauth(
                        credentials=result.credentials,
                        email=result.identity.email,
                        org_name=result.identity.org_name,
                        org_uuid=result.identity.org_uuid,
                        account_uuid=result.identity.account_uuid,
                    )
                    # The just-signed-in account may be sitting in the dead-reprobe
                    # backoff (armed while it showed "login expired"): clear its
                    # health so it's eligible again, and FORCE the refresh so it is
                    # actually re-fetched now (a non-forced refresh would skip a
                    # backed-off account and leave the stale "login expired" up).
                    self.switcher.clear_usage_health(str(num))
                    # Refresh first so a notification failure can never skip the
                    # UI refresh and leave the just-added account missing.
                    self.refresh_async(full=True, force=True)
                    # notify.notify (osascript) works from this non-bundled process
                    # and never raises; rumps.notification would raise here.
                    if target is not None:
                        t_num, t_email = target
                        self.switcher._logger.info(
                            "browser re-auth for account %s (signed in as %s)",
                            t_num, result.identity.email,
                        )
                        notify.notify(
                            APP_TITLE,
                            reauth_outcome_message(t_num, t_email, result.identity.email),
                        )
                    else:
                        self.switcher._logger.info("browser sign-in added account %s", num)
                        notify.notify(
                            APP_TITLE,
                            f"Account added — signed in and added "
                            f"{result.identity.email or f'Account-{num}'}. "
                            "Switch to it from the menu when ready.",
                        )
                except ClaudeSwitchError as e:
                    self.switcher._logger.warning("browser sign-in failed: %s", e)
                    notify.notify(APP_TITLE, f"Sign-in failed: {e}")
                except Exception:
                    self.switcher._logger.debug("browser sign-in error", exc_info=True)
                    notify.notify(APP_TITLE,
                                  "Sign-in failed: an unexpected error occurred "
                                  "during sign-in.")

            threading.Thread(target=worker, daemon=True).start()

        def on_refresh_creds(self, _sender):
            if self.switcher._get_current_account() is None:
                rumps.alert(title=APP_TITLE,
                            message="No active Claude Code login detected. Log in first.")
                return

            # Offload the blocking add (keychain read + FileLock) so the menu
            # doesn't freeze (3.2). Errors are surfaced via notify.notify — a
            # worker thread can't safely show a rumps.alert.
            def work():
                try:
                    self.switcher.add_account(slot=None)
                except CredentialReadError:
                    # Almost always a launchd/login-agent Keychain block: the
                    # active credential lives in the macOS Keychain, which a
                    # background agent can't read (the security call times out).
                    notify.notify(
                        APP_TITLE,
                        "Couldn't read the active credential. If the menu bar is "
                        "running as a background/login agent, macOS blocks its "
                        "Keychain access — quit and relaunch it from a Terminal "
                        "with: cswap --menubar",
                    )
                    return
                except ClaudeSwitchError as e:
                    notify.notify(APP_TITLE, str(e))
                    return
                self.refresh_async(full=True)

            self._offload(work)

        def on_refresh_now(self, _sender):
            # Force past the 15s usage-cache TTL so the click fetches fresh data
            # immediately; if a worker is mid-fetch the force is queued (3.1).
            self.refresh_async(full=True, force=True)

        def on_toggle_name(self, _sender):
            self.settings.show_account_name = not self.settings.show_account_name
            self._save_and_rebuild()

        def _make_title_pct(self, mode):
            def cb(_sender):
                self.settings.title_pct = mode
                self._save_and_rebuild()
            return cb

        def _make_interval(self, secs):
            def cb(_sender):
                self.settings.refresh_interval = secs
                # rumps 0.4.0's Timer.interval setter is a no-op while running
                # unless a full interval has elapsed; stop/start forces the new
                # cadence to take effect immediately.
                self.refresh_timer.stop()
                self.refresh_timer.interval = secs
                self.refresh_timer.start()
                self._save_and_rebuild()
            return cb

        def on_toggle_autoswitch(self, _sender):
            self.settings.auto_switch_enabled = not self.settings.auto_switch_enabled
            self._last_auto_eval = 0.0  # let it evaluate on the next tick when enabling
            self._save_and_rebuild()

        def on_toggle_auto_timer_start(self, _sender):
            toggle_auto_timer_start(self.settings)
            self._save_and_rebuild()

        def on_toggle_login_item(self, _sender):
            # SMAppService is the source of truth (not MenuBarSettings), so just
            # flip the registration and repaint the checkmark from its status.
            ok, err = login_item.toggle()
            if not ok:
                notify.notify(APP_TITLE, f"Start-at-login change failed: {err}")
            self.rebuild_menu()

        def _make_strategy(self, name):
            def cb(_sender):
                self.settings.auto_switch_strategy = name
                self._last_auto_eval = 0.0  # re-evaluate promptly on change
                self._save_and_rebuild()
            return cb

        def _make_threshold(self, pct):
            def cb(_sender):
                self.settings.auto_switch_threshold = pct
                self._save_and_rebuild()
            return cb

        def _make_check(self, secs):
            def cb(_sender):
                self.settings.auto_switch_interval = secs
                self._last_auto_eval = 0.0
                self._save_and_rebuild()
            return cb

    try:
        MenuBarApp().run()
    finally:
        # Belt-and-suspenders for the graceful path. The real guarantee is in
        # net_packets: nettop owns the pty as its controlling terminal, so it
        # gets SIGHUP and dies whenever this process closes the master fd —
        # including on SIGTERM/SIGKILL/crash, where this finally never runs.
        packet_monitor.stop()
    return 0
