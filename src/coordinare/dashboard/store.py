"""Dashboard state store: history, watcher and snapshot building (436)."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import shutil
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from coordinare import daemon as daemon_module
from coordinare.cancel import resolve_active_card
from coordinare.dashboard.availability import daemon_ready
from coordinare.dashboard.card_pipeline import card_pipeline_block
from coordinare.dashboard.helpers import (
    _json_default,
    compute_overall_health,
    format_phase_label,
    ownership_hint,
)
from coordinare.dashboard.sse import SSEBroadcaster
from coordinare.dashboard.symphony_rows import env_status, session_counts, week_spend
from coordinare.first_launch import board_idle_explanation
from coordinare.lib.clarifications import annotate_clarifications
from coordinare.lib.redaction import clip_session_error
from coordinare.services.activity_log import ActivityLog
from coordinare.services.block_cause import block_cause
from coordinare.services.board_provider import symphony_done_archive_days
from coordinare.services.bootstrap_status import symphony_view
from coordinare.services.config_seed import recovery_health_row
from coordinare.services.environment_findings import coverage_summary
from coordinare.services.merge_review_gate import merge_review_view
from coordinare.services.observer import OBSERVER_RECENT_VERDICTS
from coordinare.services.run_log import RunLogCollector
from coordinare.services.system_health import (
    PERFORMER_NO_ACTIVITY_FALLBACK_SECONDS,
    PERFORMER_RUNNING_PHASES,
    SYSTEM_HEALTH,
    SystemHealthInputs,
    build_system_health,
)
from coordinare.services.token_usage import (
    PriceTable,
    TokenLedger,
    disabled_usage_block,
    price_table_from_config,
    session_usage,
    usage_block,
    usage_summary,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from coordinare.daemon import CoordinareDaemon
    from coordinare.metrics import CoordinareMetrics
    from coordinare.observability import HealthRegistry

SESSION_EVENT_LIMIT = 40


def _usage_ledger(daemon: Any) -> TokenLedger | None:
    """134: the usage ledger when transcripts are on, else None (nothing is tracked)."""
    collector = daemon.state.get("transcript_collector")
    usage = getattr(collector, "usage", None)
    if isinstance(usage, TokenLedger) and getattr(collector, "enabled", False) is True:
        return usage
    return None


def _price_table(daemon: Any) -> PriceTable:
    """134: the per-model price table from the config (the flat rate only as a fallback)."""
    return price_table_from_config(getattr(daemon.state.get("config"), "cost_tracking", None))


def _token_usage_block(daemon: Any) -> dict[str, Any]:
    """134: today and the rolling UTC week, or "not tracked" when transcripts are off."""
    ledger = _usage_ledger(daemon)
    if ledger is None:
        return disabled_usage_block(reason="transcripts disabled")
    today = datetime.now(UTC).date()
    ledger.prune(today)
    # 139: the spend strip can show one symphony's figures, so each configured name gets its own.
    names = list(daemon.state.get("symphony_configs") or {})
    return usage_block(ledger, _price_table(daemon), today=today, symphonies=names)


def _session_usage(daemon: Any, *, run_id: str, card_id: str) -> dict[str, Any]:
    """134: one session's run and card figures, or "not tracked" with no figures."""
    ledger = _usage_ledger(daemon)
    if ledger is None:
        return {"tracked": False, "reason": "transcripts disabled", "run": None, "card": None}
    return session_usage(ledger, _price_table(daemon), run_id=run_id, card=card_id)


def run_usage_block(daemon: Any, *, run_id: str) -> dict[str, Any]:
    """211: one run's ledger figures for the transcript viewer header, or why they are not tracked."""
    ledger = _usage_ledger(daemon)
    if ledger is None:
        return {"tracked": False, "reason": "transcripts disabled"}
    totals = ledger.totals(run_id=run_id)
    # A run with no usage records is not in the live ledger, but a restart rebuilds it empty. Both
    # read the same way here, so the header never shows tracked zeros for a run with no usage.
    if sum(counts.total for counts in totals.values()) == 0:
        return {"tracked": False, "reason": "no usage records in this run"}
    return {
        "tracked": True,
        "reason": None,
        **usage_summary(totals, _price_table(daemon)),
    }


def _pending_control(raw: Any) -> dict[str, str] | None:
    """145: the queued, not yet applied operator control for a card, if any."""
    if not isinstance(raw, dict) or not raw or raw.get("applied"):
        return None
    action = str(raw.get("action") or "")
    if not action:
        return None
    return {"action": action, "target_stage": str(raw.get("target_stage") or "")}


def _poll_interval(config: Any) -> int | None:
    """138: seconds between board checks, or None when it is not known."""
    value = getattr(config, "poll_interval_seconds", None)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _daemon_started_at_iso() -> str | None:
    """#119: the daemon's start time as an ISO-8601 string the browser can parse.

    The old read went through ``metrics.build_info.labels()``, which raises for
    a label-less ``Info`` metric, so the dashboard always showed a dash. The
    daemon records its own start (``get_daemon_started_at``) in a K8s-label-safe
    spelling (``YYYYMMDDTHHMMSSZ``); convert that.
    """

    try:
        started = datetime.strptime(daemon_module.get_daemon_started_at(), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None
    return started.isoformat()


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _env_bootstrap_failed(state: object) -> bool:
    """151: a symphony's env cache has given up bootstrapping, or its last bootstrap failed."""
    return bool(getattr(state, "bootstrap_exhausted", False)) or getattr(state, "last_bootstrap_succeeded", None) is False


def _env_failures(
    state: Mapping[str, Any], env_states: Mapping[str, Any], now: datetime,
) -> tuple[tuple[str, str], ...]:
    """266: each failing symphony with the reason its bootstrap gives.

    The health row is shown under every scope, so it carries the words of a failure and not which symphony failed.
    """
    failures: list[tuple[str, str]] = []
    for name in sorted(env_states):
        if not _env_bootstrap_failed(env_states[name]):
            continue
        reason = symphony_view(state, name, configured=True, now=now)["reason"]
        failures.append((name, str(reason or "the reason was not recorded")))
    return tuple(failures)


def _disk_free_fraction(config: object) -> float | None:
    """151: free space on the volume that holds the state file, or None when it cannot be read."""
    state_file = getattr(config, "state_file_path", None)
    if not isinstance(state_file, Path):
        return None
    try:
        usage = shutil.disk_usage(state_file.resolve().parent)
    except OSError:
        return None
    return usage.free / usage.total if usage.total else None


_RUNNING_ACTIVITY_SCAN = 500


@dataclass
class _Running:
    """The performer sessions running now, and what is known of their activity (151)."""

    count: int
    since: datetime | None
    last_activity: datetime | None
    limit_seconds: int


def _iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _no_activity_limit(daemon: Any, stage: str) -> int:
    """151: how long a running performer may go without activity before it reads as hung.

    The stage's role timeout when one is configured, else the stall watchdog's timeout, else a fallback.
    """
    role_timeouts = daemon.state.get("role_timeouts")
    if isinstance(role_timeouts, dict):
        configured = role_timeouts.get(stage)
        if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
            return configured
    stall = getattr(getattr(daemon.state.get("coordinare_config"), "dispatcher_dedup", None), "stall_timeout_seconds", 0)
    if isinstance(stall, int) and not isinstance(stall, bool) and stall > 0:
        return stall
    return PERFORMER_NO_ACTIVITY_FALLBACK_SECONDS


@dataclass
class _PerfTelemetry:
    """Live performer telemetry threaded through the snapshot builders."""

    events: list[Any]
    metrics: Any
    backend: str | None
    logs: list[str]


@dataclass
class _SnapCtx:
    """Shared top-state context threaded through the snapshot builders."""

    daemon: CoordinareDaemon
    snapshot: Any
    phase: str
    card_dict: dict[str, Any]


class DashboardStore:
    """In-process state for the dashboard: cycle history + SSE broadcaster.

    One instance is created at daemon startup and passed to both
    create_dashboard_app() and CoordinareDaemon (as dashboard_store).
    """

    def __init__(self) -> None:
        self.broadcaster = SSEBroadcaster()
        # Rolling in-memory log (FR-009); deque drops oldest automatically
        self.history: deque[dict[str, Any]] = deque(maxlen=20)
        # Most recent cycle duration — stored here rather than reading prometheus internals
        self.last_cycle_duration: float | None = None
        # 065 US1: mid-cycle active_sessions watcher. The daemon only broadcasts
        # at cycle end (daemon.py:1655), so mutations made by in-cycle code
        # (kickbacks, stage advances, new dispatches) would otherwise be
        # invisible to SSE subscribers for up to a full cycle. A single shared
        # poll-and-fingerprint task started on first subscribe makes any
        # mutation observable within ~100 ms without requiring every call site
        # to notify explicitly.
        self._watcher_task: asyncio.Task[None] | None = None
        self._watcher_fingerprint: tuple[Any, ...] | None = None
        # 138 T015: the activity feed's bounded history. Writers are graph nodes
        # that hold the log but no broadcaster, so this sink wiring is the only
        # place the log and the transport meet — without it every pushed entry
        # would reach an open browser only on its next reconnect backfill.
        self.activity_log = ActivityLog()
        self.activity_log.sink = self.broadcaster.broadcast_activity

    def record_cycle(
        self,
        *,
        duration_seconds: float,
        phase: str,
        outcome: str,
    ) -> None:
        """Append a CycleHistoryEntry for the just-completed cycle.

        Uses appendleft so iteration order is newest-first.
        """
        if outcome == "success":
            self.last_cycle_duration = duration_seconds
        self.history.appendleft(
            {
                "timestamp": datetime.now(UTC).isoformat(),
                "phase": phase,
                "duration_seconds": round(duration_seconds, 3),
                "outcome": outcome,
            },
        )

    def shutdown(self) -> None:
        """Signal all active SSE streams to exit cleanly."""
        self.broadcaster.shutdown()
        if self._watcher_task is not None and not self._watcher_task.done():
            self._watcher_task.cancel()
            self._watcher_task = None

    @staticmethod
    def _watched_sessions(daemon: CoordinareDaemon) -> dict[str, Any]:
        """358: every symphony's sessions, including while one symphony's cycle runs.

        A symphony's cycle swaps ``active_sessions`` down to that symphony's own
        sessions (``current_symphony`` names it). Read alone, every other symphony's
        card looked departed and then picked up again when the aggregate returned.
        The other symphonies' last-known sessions fill the gap; the live map wins.
        """
        live = daemon.state.get("active_sessions") or {}
        current = daemon.state.get("current_symphony")
        if not current:
            return live
        merged: dict[str, Any] = {}
        for name, sym_state in (daemon.state.get("symphony_states") or {}).items():
            if name != current:
                merged.update(getattr(sym_state, "active_sessions", None) or {})
        merged.update(live)
        return merged

    @staticmethod
    def _board_card_label(daemon: CoordinareDaemon, card_id: str) -> tuple[Any, str]:
        """358: a card's issue number and title from the board maps the daemon holds."""
        sources: list[tuple[Any, Any]] = [
            (daemon.state.get("_board_issue_numbers"), daemon.state.get("_board_titles")),
        ]
        sources.extend(
            (getattr(sym_state, "board_issue_numbers", None), getattr(sym_state, "board_titles", None))
            for sym_state in (daemon.state.get("symphony_states") or {}).values()
        )
        number: Any = None
        title = ""
        for numbers, titles in sources:
            if number is None and isinstance(numbers, dict):
                number = numbers.get(card_id)
            if not title and isinstance(titles, dict):
                title = str(titles.get(card_id) or "")
        return number, title

    @staticmethod
    def _active_sessions_fingerprint(daemon: CoordinareDaemon) -> tuple[Any, ...]:
        """Identity-changing fields for each active session.

        Compared between watcher ticks to decide whether a broadcast is needed.
        Includes the fields the Active Performers panel renders (title, stage,
        phase, urls) plus dispatch identity (container_id) so a re-dispatch
        of the same card_id still trips a broadcast. The resolved active card
        also controls which row offers Cancel, including in single-card mode.
        """
        active_id, _ = resolve_active_card(daemon.state)
        active = DashboardStore._watched_sessions(daemon)
        parts: list[tuple[Any, ...]] = []
        for sid in sorted(active.keys()):
            sess = active[sid] or {}
            card = sess.get("current_card") or {}
            dispatch = sess.get("agent_dispatch") or {}
            parts.append((
                sid,
                card.get("title"),
                card.get("issue_url"),
                card.get("pr_url"),
                sess.get("phase"),
                sess.get("performer_stage"),
                dispatch.get("container_id"),
                # 343: a step transition is the most frequent meaningful change
                # during a turn. Without it here the trail would only refresh
                # when the stage or phase happened to move, which is minutes to
                # tens of minutes apart -- the exact gap this is meant to close.
                sess.get("workflow_step"),
                # 142: a change of cause (or a new environment hold) must reach the page.
                # The reason text is compared here only; it is never sent.
                sess.get("system_error_reason"),
                bool(sess.get("env_blocked")),
                block_cause(sess),
                sess.get("review_wait_reason"),
                sess.get("review_wait_detail"),
            ))
        return active_id, tuple(parts)

    async def _watch_active_sessions(
        self,
        daemon: CoordinareDaemon,
        metrics: CoordinareMetrics,
        health: HealthRegistry,
    ) -> None:
        """Poll active_sessions at 100 ms; broadcast when the fingerprint changes.

        ~100 ms is well under the 1 s contract in
        ``test_065_active_performer_staleness`` and small relative to user
        perception of a "live" panel. Snapshot building only happens on change,
        so an idle daemon costs one dict comparison per tick.

        The initial fingerprint must be captured by the caller *before*
        scheduling this task — otherwise a mutation that lands between
        ``create_task`` and the first event-loop turn would be silently
        baked into the baseline and never trigger a broadcast.
        """
        try:
            while True:
                await asyncio.sleep(0.1)
                fp = self._active_sessions_fingerprint(daemon)
                if fp == self._watcher_fingerprint:
                    continue
                # 138 T024: the transition needs both sides, and the assignment
                # below discards the old one.
                previous = self._watcher_fingerprint
                self._watcher_fingerprint = fp
                with contextlib.suppress(Exception):
                    self.broadcaster.broadcast(
                        self.build_snapshot(daemon, metrics, health),
                    )
                # After the snapshot broadcast, so the state_update a client
                # expects from a tick still arrives first (065's 1 s contract).
                with contextlib.suppress(Exception):
                    self._record_stage_changes(daemon, previous, fp)
        except asyncio.CancelledError:
            return

    def _record_stage_changes(
        self,
        daemon: CoordinareDaemon,
        previous: tuple[Any, ...] | None,
        current: tuple[Any, ...],
    ) -> None:
        """138 T024/T026: derive stage_change entries from the fingerprint delta.

        The watcher already fingerprints ``phase`` and ``performer_stage``, so
        the transition is free here. It is the watcher's only recording duty
        besides releasing dedup bookkeeping for departed cards (FR-024).
        """
        _, previous_sessions = previous if previous is not None else ("", ())
        _, current_sessions = current
        old = {p[0]: (p[4], p[5]) for p in previous_sessions}
        new = {p[0]: (p[4], p[5]) for p in current_sessions}
        active = self._watched_sessions(daemon)
        batch: list[dict[str, Any]] = []
        for sid, (phase, stage) in new.items():
            was = old.get(sid)
            if was == (phase, stage):
                continue
            if was is None:
                text = f"picked up in {stage or phase or 'idle'}"
            elif was[1] != stage:
                text = f"stage → {stage or 'none'}"
            else:
                text = f"phase → {phase or 'idle'}"
            card = (active.get(sid) or {}).get("current_card") or {}
            number, title = card.get("issue_number"), card.get("title", "")
            if number is None or not title:
                # 358: a session without its card still has a number on the board.
                board_number, board_title = self._board_card_label(daemon, sid)
                number = board_number if number is None else number
                title = title or board_title
            batch.append({
                "activity_type": "stage_change",
                "card_id": sid,
                "card_number": number,
                "card_title": title,
                "stage": stage or "",
                "text": text,
            })
        if batch:
            self.activity_log.record_many(batch)
        for sid in old.keys() - new.keys():
            self.activity_log.forget_card(sid)

    async def sse_stream(
        self,
        daemon: CoordinareDaemon,
        metrics: CoordinareMetrics,
        health: HealthRegistry,
    ) -> AsyncGenerator[str, None]:
        """Async generator for the SSE /events stream.

        Yields the current snapshot immediately on subscribe, then waits for
        broadcaster events with a 15-second keepalive timeout.  A None
        sentinel from broadcaster.shutdown() causes a clean exit.
        """
        q = self.broadcaster.subscribe()
        # 138 T013: snapshot the backfill at subscribe time, not when the client
        # first pulls. Everything recorded before this line is in the backfill,
        # everything after arrives on the queue — no entry is sent twice and
        # none is lost in the gap.
        backfill = self.activity_log.snapshot()
        # 065 US1: lazily start the active_sessions watcher on first subscribe
        # so mid-cycle mutations are broadcast without waiting for cycle end.
        if self._watcher_task is None or self._watcher_task.done():
            # Capture baseline synchronously — see _watch_active_sessions docstring.
            self._watcher_fingerprint = self._active_sessions_fingerprint(daemon)
            self._watcher_task = asyncio.create_task(
                self._watch_active_sessions(daemon, metrics, health),
            )
        try:
            # Send current state immediately on connect (FR-011)
            snapshot = self.build_snapshot(daemon, metrics, health)
            yield f"event: state_update\ndata: {json.dumps(snapshot, default=_json_default)}\n\n"
            # Activity backfill, always *after* the initial snapshot (FR-003).
            # snapshot() is already oldest-first — reversing here would render
            # the backfill upside down given the client's prepend.
            if backfill:
                _b = {"_event": "activity_event", "entries": backfill}
                yield f"event: activity_event\ndata: {json.dumps(_b, default=_json_default)}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=15.0)
                    if payload is None:
                        # Shutdown sentinel — exit the generator cleanly
                        break
                    # 138 T012: tagged payloads carry their own event name;
                    # everything else serialises byte-identically to pre-138.
                    _name = payload.get("_event") or "state_update"
                    yield f"event: {_name}\ndata: {json.dumps(payload, default=_json_default)}\n\n"
                except TimeoutError:
                    # 135: a stream that went quiet ends on its last count. Idempotent across
                    # clients: a count is sent once, and a second flush finds nothing pending.
                    self.activity_log.flush_pending_markers()
                    # Keepalive comment — prevents proxy/browser timeout.
                    # Order is load-bearing: test_dashboard.py reads exactly one
                    # message here and asserts this exact string (SC-007).
                    yield ": keepalive\n\n"
                    # 138 T014: SSE comments never surface to EventSource
                    # listeners, so the client needs a JS-visible liveness ping
                    # to drive its silence timer (FR-026).
                    yield 'event: heartbeat\ndata: {"_event": "heartbeat"}\n\n'
        finally:
            self.broadcaster.unsubscribe(q)

    def build_snapshot(
        self,
        daemon: CoordinareDaemon,
        metrics: CoordinareMetrics,
        health: HealthRegistry,
    ) -> dict[str, Any]:
        """Assemble the full DashboardState dict for an SSE state_update event."""
        # --- Phase / card / agent from persisted snapshot or live state ---
        snapshot = (
            daemon.state_store.last_snapshot
            if daemon.state_store is not None
            else None
        )
        phase = str(snapshot.phase if snapshot else daemon.state.get("phase", "idle"))
        subsystems = self._subsystem_rows(health)
        cycles_completed, started_at = self._metric_rows(metrics)
        error_count = int(daemon.state.get("error_count", 0))
        card = daemon.state.get("current_card")
        card_dict = card if isinstance(card, dict) else {}
        performer_telemetry = self._performer_state(daemon)
        board_summary, last_poll_at = self._board_and_poll(daemon)
        snapshot_ctx = _SnapCtx(
            daemon=daemon, snapshot=snapshot, phase=phase, card_dict=card_dict,
        )
        active_session_summaries = self._session_summaries(
            snapshot_ctx, performer_telemetry,
        )
        core = self._snapshot_core(
            snapshot_ctx, performer_telemetry,
            len(active_session_summaries), active_session_summaries, subsystems,
        )
        extras = self._snapshot_extras(
            daemon, board_summary, last_poll_at, (cycles_completed, started_at), error_count,
        )
        running = self._running_performers(daemon, active_session_summaries)
        system_health = self._system_health(daemon, subsystems, running)
        return {**core, **extras, "system_health": system_health}

    def _running_performers(self, daemon: CoordinareDaemon, summaries: list[dict[str, Any]]) -> _Running:
        """151: only sessions whose phase has a live performer job count as running (not CI or review waits)."""
        running = [s for s in summaries if s.get("phase") in PERFORMER_RUNNING_PHASES]
        stamps = [t for t in (_iso_datetime(s.get("agent_dispatch_at")) for s in running) if t is not None]
        card_ids = {str(s.get("card_id")) for s in running if s.get("card_id")}
        entries = self.activity_log.snapshot(limit=_RUNNING_ACTIVITY_SCAN)
        activity = [
            t for t in (_iso_datetime(e.get("timestamp")) for e in entries if str(e.get("card_id")) in card_ids)
            if t is not None
        ]
        stage = str(running[0].get("performer_stage") or "") if running else ""
        return _Running(
            count=len(running),
            since=min(stamps) if stamps else None,
            last_activity=max(activity) if activity else None,
            limit_seconds=_no_activity_limit(daemon, stage),
        )

    @staticmethod
    def _system_health(
        daemon: CoordinareDaemon, subsystems: list[dict[str, Any]], running: _Running,
    ) -> dict[str, Any]:
        """151: the System health card's rows, from what the daemon recorded, the config and the local disk.

        Reads only: no API call is made to build these rows.
        """
        config = daemon.state.get("config")
        env_cache = daemon.state.get("env_cache")
        env_states: dict[str, Any] = env_cache if isinstance(env_cache, dict) else {}
        inputs = SystemHealthInputs(
            now=datetime.now(UTC),
            health={str(row.get("name")): str(row.get("status")) for row in subsystems},
            poll_interval_seconds=_poll_interval(config),
            webhooks_enabled=bool(getattr(getattr(config, "webhooks", None), "enabled", False)),
            performer_modes=tuple(
                str(getattr(endpoint, "mode", "")) for endpoint in _as_list(getattr(config, "performer_endpoints", None))
            ),
            active_performers=running.count,
            running_since=running.since,
            last_activity_at=running.last_activity,
            no_activity_limit_seconds=running.limit_seconds,
            disk_free_fraction=_disk_free_fraction(config),
            env_symphonies=len(env_states),
            env_failed=tuple(sorted(name for name, state in env_states.items() if _env_bootstrap_failed(state))),
            env_failures=_env_failures(daemon.state, env_states, datetime.now(UTC)),
            env_ready=sum(1 for state in env_states.values() if env_status(configured=True, cache=state)["state"] == "ready"),
        )
        result = build_system_health(SYSTEM_HEALTH, inputs)
        recovery = recovery_health_row(daemon.state.get("config_path"))
        if recovery is not None:
            result["rows"].append(recovery)
            if result["overall"] != "down":
                result["overall"] = "degraded"
        event_store = daemon.state.get("event_store")
        if event_store is not None:
            result["event_store"] = event_store.health()
        return result

    @staticmethod
    def _subsystem_rows(health: HealthRegistry) -> list[dict[str, Any]]:
        """Flatten the HealthRegistry report into dashboard-ready rows."""
        health_report = health.snapshot()
        return [
            {
                "name": p.subsystem_name,
                "status": p.status.value,
                "required": p.is_required,
                "checked_at": p.checked_at.isoformat(),
                "details": p.details,
            }
            for p in health_report.probes
        ]

    @staticmethod
    def _metric_rows(metrics: CoordinareMetrics) -> tuple[int, str | None]:
        """Cycle counter and daemon start time from the metrics registry."""
        # Read prometheus counter value via the internal _value; this is stable
        # across prometheus-client 0.x for single-process use.
        try:
            cycles_completed = int(metrics.cycles_completed_total._value.get())
        except Exception:
            cycles_completed = 0

        return cycles_completed, _daemon_started_at_iso()

    @staticmethod
    def _performer_state(daemon: CoordinareDaemon) -> _PerfTelemetry:
        """Live performer events, metrics, backend and drained stderr logs."""
        performer_events = list(daemon.state.get("performer_events") or [])
        performer_metrics = daemon.state.get("performer_metrics")
        performer_backend = str(
            (daemon.state.get("agent_dispatch") or {}).get("backend") or "",
        ) or None

        # Stderr logs from the active performer process (drained continuously
        # by the transport to prevent pipe-buffer blocking)
        agent_service = daemon.state.get("agent_service")
        performer_logs: list[str] = []
        if agent_service is not None and hasattr(agent_service, "get_agent_logs"):
            with contextlib.suppress(Exception):
                performer_logs = agent_service.get_agent_logs()
        return _PerfTelemetry(
            events=performer_events,
            metrics=performer_metrics,
            backend=performer_backend,
            logs=performer_logs,
        )

    def _board_and_poll(
        self, daemon: CoordinareDaemon,
    ) -> tuple[dict[str, int], str | None]:
        """Board summary and last-poll timestamp for the idle-state panel."""
        # Aggregate board snapshots: top-level first, then symphony states as fallback.
        # When coordinare runs in symphony mode it has no top-level board of its own,
        # so we must fold symphony board_snapshots together to get accurate counts.
        _top_board = daemon.state.get("board_snapshot")
        if not _top_board:
            _agg_board: dict[str, list[Any]] = {}
            for _ss in (daemon.state.get("symphony_states") or {}).values():
                _sb = getattr(_ss, "board_snapshot", None)
                if isinstance(_sb, dict):
                    for _col, _items in _sb.items():
                        if isinstance(_items, list):
                            _agg_board.setdefault(_col, []).extend(_items)
            # Use None (not {}) so _build_board_summary treats missing board correctly.
            _top_board = _agg_board or None
        board_summary = self._build_board_summary(_top_board)
        # Prefer top-level last_poll_at; fall back to the most-recent symphony poll.
        # The outer `is None` guard means last_poll_at_raw starts as None in the loop
        # and is only ever set to a datetime (isinstance check on _sp), so the
        # `_sp > last_poll_at_raw` comparison is always datetime vs datetime — safe.
        last_poll_at_raw = daemon.state.get("last_poll_at")
        if last_poll_at_raw is None:
            for _ss in (daemon.state.get("symphony_states") or {}).values():
                _sp = getattr(_ss, "last_poll_at", None)
                if isinstance(_sp, datetime) and (last_poll_at_raw is None or _sp > last_poll_at_raw):
                    last_poll_at_raw = _sp
        last_poll_at = (
            last_poll_at_raw.isoformat()
            if isinstance(last_poll_at_raw, datetime)
            else (str(last_poll_at_raw) if last_poll_at_raw else None)
        )
        return board_summary, last_poll_at

    def _session_summaries(
        self,
        ctx: _SnapCtx,
        perf: _PerfTelemetry,
    ) -> list[dict[str, Any]]:
        """Summaries for every live session; synthesized from top state when solo."""
        # 035: Multi-card parallelism — active session summaries
        active_sessions_raw = ctx.daemon.state.get("active_sessions") or {}
        summaries = [
            self._session_summary(ctx.daemon, sid, sess)
            for sid, sess in active_sessions_raw.items()
        ]
        # Single-session mode compatibility: when multi-card ``active_sessions``
        # is empty but we're actively monitoring a performer, synthesize one
        # summary row from top-level state so the dashboard doesn't show
        # "No active performers" during in-flight work.
        if not summaries and ctx.phase in {
            "monitoring_agent",
            "monitoring_performer",
            "monitoring_pr",   # performer pushed a PR and is now watching CI/review
            "relay_feedback",
        }:
            summaries.append(
                self._top_state_summary(ctx, perf),
            )
        return summaries

    @staticmethod
    def _session_summary(daemon: CoordinareDaemon, sid: str, sess: dict[str, Any]) -> dict[str, Any]:
        """One summary row for a live session in multi-card mode."""
        sess_card = sess.get("current_card") or {}
        _sess_raw_stage = sess.get("performer_stage")
        _sess_stage = _sess_raw_stage if isinstance(_sess_raw_stage, str) else ""
        _sess_dispatch = sess.get("agent_dispatch_at")
        _sess_agent_dispatch = sess.get("agent_dispatch") or {}
        active_id, _ = resolve_active_card(daemon.state)
        return {
            # 348: per-session performer telemetry. These fields round-trip
            # through _SESSION_FIELDS, so in shared-pool/multi-symphony mode
            # the session entry is the only place they exist -- the daemon
            # aggregates active_sessions and phase and nothing else, which
            # left every live panel on /performers permanently empty.
            "performer_events": list(sess.get("performer_events") or [])[
                -SESSION_EVENT_LIMIT:
            ],
            # 429: the recent observer verdicts, newest last, for the
            # session view's "why did the coordinare do that" panel.
            "observer_verdicts": list(sess.get("observer_verdicts") or [])[
                -OBSERVER_RECENT_VERDICTS:
            ],
            "performer_metrics": sess.get("performer_metrics"),
            "session_stats": DashboardStore._serialise_session_stats(sess.get("session_stats")),
            "backend_ui_url": sess.get("backend_ui_url"),
            "performer_backend": str(_sess_agent_dispatch.get("backend") or "") or None,
            "session_id": _sess_agent_dispatch.get("session_id") or None,
            # 132: the card offers the full log only once the run's log is committed.
            "full_log_available": DashboardStore._full_log_available(
                daemon, _sess_agent_dispatch.get("session_id"),
            ),
            # 343: which workflow step, since when, and the observed trail.
            "workflow_step": sess.get("workflow_step"),
            "workflow_step_entered_at": (
                _ws_at.isoformat()
                if isinstance((_ws_at := sess.get("workflow_step_entered_at")), datetime)
                else (str(_ws_at) if _ws_at else None)
            ),
            "workflow_step_trail": list(sess.get("workflow_step_trail") or []),
            "performer_logs": DashboardStore._session_performer_logs(daemon, _sess_stage, sid),
            "card_id": sid,
            "cancel_available": bool(active_id) and sid == active_id,
            "card_title": str(sess_card.get("title", "")),
            # 145: a control the operator queued that the graph has not applied yet.
            "pending_control": _pending_control(sess.get("pending_override")),
            "issue_number": sess_card.get("issue_number"),
            "issue_url": str(sess_card.get("issue_url", "")) or None,
            "pr_url": str(sess_card.get("pr_url", "")) or None,
            "phase": str(sess.get("phase", "idle")),
            # 142: why a stopped card needs a person, as one code from a fixed set (no performer text).
            "block_cause": block_cause(sess),
            "review_wait_reason": sess.get("review_wait_reason"),
            "review_wait_detail": sess.get("review_wait_detail"),
            "performer_stage": _sess_stage,
            "card_tokens_total": sess.get("card_tokens_total", 0),
            "card_cost_estimate": sess.get("card_cost_estimate", 0.0),
            # 134: this run's and this card's tokens by kind, priced, or "not tracked".
            "usage": _session_usage(
                daemon,
                run_id=str(_sess_agent_dispatch.get("session_id") or ""),
                card_id=sid,
            ),
            "feedback_cycle_count": int(sess.get("feedback_cycle_count") or 0),
            "total_feedback_cycles": int(sess.get("total_feedback_cycles") or 0),
            "triage_blocks": int(sess.get("triage_blocks") or 0),
            "agent_dispatch_at": (
                _sess_dispatch.isoformat()
                if isinstance(_sess_dispatch, datetime)
                else None
            ),
            "slot_queued_since": (
                _sess_queued.isoformat()
                if isinstance((_sess_queued := sess.get("slot_queued_since")), datetime)
                else (str(_sess_queued) if _sess_queued else None)
            ),
            "container_id": _sess_agent_dispatch.get("container_id"),
        }

    @staticmethod
    def _top_state_summary(
        ctx: _SnapCtx,
        perf: _PerfTelemetry,
    ) -> dict[str, Any]:
        """One synthesized summary row from top-level state (single-session mode)."""
        daemon = ctx.daemon
        snapshot = ctx.snapshot
        phase = ctx.phase
        card_dict = ctx.card_dict
        performer_events = perf.events
        performer_metrics = perf.metrics
        performer_backend = perf.backend
        performer_logs = perf.logs
        _top_stage_raw = daemon.state.get("performer_stage")
        _top_stage = _top_stage_raw if isinstance(_top_stage_raw, str) else ""
        _top_dispatch = daemon.state.get("agent_dispatch_at")
        _dispatch = daemon.state.get("agent_dispatch") or {}
        _top_card_id = str(card_dict.get("id") or _dispatch.get("session_id") or "active")
        _top_card_title = str(card_dict.get("title") or (snapshot.active_card_title if snapshot else "") or "")
        active_id, _ = resolve_active_card(daemon.state)
        return {
            # 348: mirror the per-session telemetry keys from top-level state
            # so the UI can read the session row unconditionally, without a
            # separate single-symphony code path.
            "performer_events": performer_events[-SESSION_EVENT_LIMIT:],
            "performer_metrics": performer_metrics,
            "session_stats": DashboardStore._serialise_session_stats(
                daemon.state.get("session_stats"),
            ),
            "backend_ui_url": daemon.state.get("backend_ui_url"),
            "performer_backend": performer_backend,
            "session_id": _dispatch.get("session_id") or None,
            "workflow_step": daemon.state.get("workflow_step"),
            "workflow_step_entered_at": (
                _tws.isoformat()
                if isinstance((_tws := daemon.state.get("workflow_step_entered_at")), datetime)
                else (str(_tws) if _tws else None)
            ),
            "workflow_step_trail": list(daemon.state.get("workflow_step_trail") or []),
            "performer_logs": performer_logs,
            "card_id": _top_card_id,
            "cancel_available": bool(active_id) and _top_card_id == active_id,
            "card_title": _top_card_title,
            "issue_number": card_dict.get("issue_number"),
            "issue_url": str(card_dict.get("issue_url", "")) or None,
            "pr_url": str(card_dict.get("pr_url", "")) or (snapshot.pr_url if snapshot else None),
            "phase": phase,
            "performer_stage": _top_stage,
            "card_tokens_total": daemon.state.get("card_tokens_total", 0),
            "card_cost_estimate": daemon.state.get("card_cost_estimate", 0.0),
            "usage": _session_usage(
                daemon,
                run_id=str(_dispatch.get("session_id") or ""),
                card_id=str(_top_card_id or ""),
            ),
            "feedback_cycle_count": int(daemon.state.get("feedback_cycle_count") or 0),
            "total_feedback_cycles": int(daemon.state.get("total_feedback_cycles") or 0),
            "triage_blocks": int(daemon.state.get("triage_blocks") or 0),
            # 429: the solo path synthesizes from flat state, where the
            # monitor's observer phase wrote the recent verdicts.
            "observer_verdicts": list(
                daemon.state.get("observer_verdicts") or [],
            )[-OBSERVER_RECENT_VERDICTS:],
            "agent_dispatch_at": (
                _top_dispatch.isoformat()
                if isinstance(_top_dispatch, datetime)
                else None
            ),
            "slot_queued_since": (
                _top_queued.isoformat()
                if isinstance((_top_queued := daemon.state.get("slot_queued_since")), datetime)
                else (str(_top_queued) if _top_queued else None)
            ),
            "container_id": _dispatch.get("container_id"),
        }

    def _snapshot_core(
        self,
        ctx: _SnapCtx,
        perf: _PerfTelemetry,
        active_session_count: int,
        active_session_summaries: list[dict[str, Any]],
        subsystems: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The first half of the snapshot dict: state and performer telemetry."""
        daemon = ctx.daemon
        snapshot = ctx.snapshot
        phase = ctx.phase
        card_dict = ctx.card_dict
        performer_events = perf.events
        performer_metrics = perf.metrics
        performer_backend = perf.backend
        performer_logs = perf.logs
        active_card_issue_url = str(card_dict.get("issue_url", "")) or None
        card_clarifications = self._serialize_clarifications(daemon, snapshot, card_dict)
        # 138 T016: the ONE key this feature adds (FR-002 is additive-only).
        # Quiet detection's other input, agent_dispatch_at, is already on each
        # session summary above.
        _qt = getattr(
            getattr(daemon.state.get("config"), "stuck_alerts", None),
            "quiet_threshold_seconds",
            300,
        )
        return {
            "activity_quiet_threshold_seconds": _qt if isinstance(_qt, int) else 300,
            # 343: how long a single workflow step may sit before the trail
            # flags it. The stall watchdog's own threshold is the right one --
            # it is documented as "above the slowest legitimate no-output gap",
            # which is exactly the question the trail's timer asks. The quiet
            # threshold is a different question (no activity at all) and is far
            # lower; using it would paint a normal six-minute test baseline
            # amber and train the operator to ignore the colour.
            "stall_timeout_seconds": (
                _st
                if isinstance(
                    (
                        _st := getattr(
                            getattr(daemon.state.get("coordinare_config"), "dispatcher_dedup", None),
                            "stall_timeout_seconds",
                            0,
                        )
                    ),
                    int,
                )
                else 0
            ),
            "phase": phase,
            "phase_label": format_phase_label(phase),
            "active_card_title": snapshot.active_card_title if snapshot else None,
            "active_card_column": snapshot.active_card_column if snapshot else None,
            "active_card_issue_url": active_card_issue_url,
            "pr_url": snapshot.pr_url if snapshot else None,
            "agent_session_id": snapshot.agent_session_id if snapshot else None,
            "agent_dispatch_at": (
                daemon.state.get("agent_dispatch_at").isoformat()  # type: ignore[union-attr]
                if isinstance(daemon.state.get("agent_dispatch_at"), datetime)
                else None
            ),
            "open_questions": self._serialize_open_questions(daemon, snapshot, card_dict),
            "card_clarifications": card_clarifications,
            "performer_events": performer_events,
            "performer_metrics": performer_metrics,
            "performer_stage": (
                _top_performer_stage
                if isinstance((_top_performer_stage := daemon.state.get("performer_stage")), str)
                else ""
            ),
            "lifecycle_sequence": list(daemon.state.get("lifecycle_sequence") or []),
            "performer_backend": performer_backend,
            "performer_logs": performer_logs,
            "card_tokens_total": daemon.state.get("card_tokens_total", 0),
            "card_cost_estimate": daemon.state.get("card_cost_estimate", 0.0),
            "active_session_count": active_session_count,
            "active_sessions": active_session_summaries,
            "subsystems": subsystems,
            "overall_health": compute_overall_health(subsystems),
            "daemon_ready": daemon_ready(daemon) and compute_overall_health(subsystems) == "healthy",
        }

    def _snapshot_extras(
        self,
        daemon: CoordinareDaemon,
        board_summary: dict[str, int],
        last_poll_at: str | None,
        metric_rows: tuple[int, str | None],
        error_count: int,
    ) -> dict[str, Any]:
        """The second half of the snapshot dict: cycles, board and ownership."""
        cycles_completed, started_at = metric_rows
        # 156: read once, so the symphony rows and the spend strip cannot disagree.
        token_block = _token_usage_block(daemon)
        symphonies = self._build_symphonies_data(daemon, cycles_completed, token_block)
        return {
            "project_name": getattr(_cfg, "project_name", "") if (_cfg := daemon.state.get("config")) else "",
            "project_board_url": f"https://github.com/orgs/{_cfg.github_org}/projects/{_cfg.github_project_number}" if _cfg else "",
            "cycles_completed": cycles_completed,
            "last_cycle_duration_seconds": self.last_cycle_duration,
            "consecutive_error_count": error_count,
            "daemon_start_time": started_at,
            # 138: lets the conductor headline say "next check in 18s".
            "poll_interval_seconds": _poll_interval(daemon.state.get("config")),
            # 134: spend today and this week, with the pricing date, from the usage ledger.
            "token_usage": token_block,
            # 147: each logged card's board strip, per symphony, computed from memory.
            "card_pipeline": card_pipeline_block(daemon),
            "activity_run_id": self.activity_log.run_id,
            "cycle_history": list(self.history),
            "cycle_active": daemon._cycle_active,
            "daemon_running": daemon.running,
            # 046: Dependency state for the current card — list of blocker dicts
            # consumed by the dashboard JS to render "Blocked by #N (COLUMN)" badges.
            "blocked_by_dependencies": list(daemon.state.get("blocked_by_dependencies") or []),
            # 047/555: Last divergence sweep for per-card status display.
            "last_rebase_round": daemon.state.get("last_rebase_round"),
            # 048: Per-role performer utilization for scaling visibility.
            "role_utilization": self._build_role_utilization(daemon),
            # 050: Active assignee filter for dashboard idle-state hint.
            "assignee_filter": getattr(daemon.state.get("config"), "assignee_filter", None),
            # 160: whether that filter also admits unassigned cards. Without it
            # the hint reads "Filter: coordinare-bot" on a board that is in fact
            # picking up everything nobody claimed -- true as far as it goes and
            # wrong about what coordinare will do next.
            "include_unassigned": bool(
                getattr(daemon.state.get("config"), "include_unassigned", False),
            ),
            # 160: the policy named as one string, computed from the same
            # ownership_policy() the gate consults. The two raw fields above are
            # kept for consumers that predate this key; the UI reads only this.
            "ownership_hint": ownership_hint(daemon.state.get("config")),
            # 053: Idle observability summary from board snapshot + poll timing.
            "board_summary": board_summary,
            "last_poll_at": last_poll_at,
            # 052: Backend transparency — live URL and session stats.
            "backend_ui_url": daemon.state.get("backend_ui_url"),
            "session_stats": self._serialise_session_stats(daemon.state.get("session_stats")),
            # 054: Per-cycle skip reasons for ineligible sessions.
            "session_skip_reasons": copy.deepcopy(daemon.state.get("session_skip_reasons") or {}),
            # 057: Multi-symphony orchestration
            "symphonies": symphonies,
            # 155: the server's clock when this snapshot was taken. The browser cuts its 24-hour lane
            # against it, so a snapshot read late still counts the merges it counted when it was taken.
            "snapshot_at": datetime.now(UTC).isoformat(),
            "coordinare": {
                "current_symphony": daemon.state.get("current_symphony"),
                "config_version": daemon.state.get("config_version", 0),
            },
        }

    @staticmethod
    def _serialize_open_questions(
        daemon: Any,
        snapshot: Any,
        card_dict: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """355: card-attributed open questions, scoped to live blocked state.

        Each entry is ``{card_id, card_number, card_title, stage, text,
        asked_at, issue_url}`` instead of the pre-355 bare string, so the
        Open Questions panel can say which card asked what, when, and link
        to it.

        Sessions are authoritative: a question renders only while its owning
        session's phase is still ``blocked`` (FR: the panel must not outlive
        the condition that produced it — the #355 incident showed an
        env-blocker question persisting after the card had left the Blocked
        column). The legacy fallback below keeps single-card / pre-355
        snapshots renderable, gated on the daemon's LIVE phase rather than
        the snapshot's, which is what makes the stale panel go away.
        """
        questions: list[dict[str, Any]] = []
        sessions = daemon.state.get("active_sessions") or {}
        for sid, sess in sessions.items():
            if not isinstance(sess, dict) or str(sess.get("phase") or "") != "blocked":
                continue
            sess_card = sess.get("current_card") or {}
            sess_card = sess_card if isinstance(sess_card, dict) else {}
            asked_at = sess.get("last_blocked_notified_at")
            stage = sess.get("performer_stage")
            questions.extend(
                {
                    "card_id": str(sid),
                    "card_number": sess_card.get("issue_number"),
                    "card_title": str(sess_card.get("title", "")),
                    "stage": str(stage) if isinstance(stage, str) else "",
                    "text": str(q),
                    "asked_at": asked_at.isoformat() if isinstance(asked_at, datetime) else None,
                    "issue_url": str(sess_card.get("issue_url", "")) or None,
                }
                for q in sess.get("open_questions") or []
            )
        if questions or sessions:
            return questions
        # Legacy fallback: flat bare strings from the snapshot (single-card
        # mode, or a pre-355 persisted snapshot). Attributed to the top-level
        # active card and gated on the LIVE phase so a question whose card
        # has moved on never renders.
        live_phase = str(daemon.state.get("phase", "idle"))
        if live_phase != "blocked" or not snapshot or not snapshot.open_questions:
            return []
        asked_at = snapshot.last_blocked_notified_at
        return [
            {
                "card_id": snapshot.active_card_id,
                "card_number": card_dict.get("issue_number") or snapshot.active_card_issue_number,
                "card_title": str(
                    card_dict.get("title") or snapshot.active_card_title or "",
                ),
                "stage": str(snapshot.performer_stage) if snapshot.performer_stage else "",
                "text": str(q),
                "asked_at": asked_at.isoformat() if isinstance(asked_at, datetime) else None,
                "issue_url": str(card_dict.get("issue_url", "")) or snapshot.active_card_issue_url,
            }
            for q in snapshot.open_questions
        ]

    @staticmethod
    def _serialize_clarifications(
        daemon: Any, snapshot: Any, card_dict: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Prefer each live owner's history over a stale flat mirror."""
        sessions = daemon.state.get("active_sessions") or {}
        if sessions:
            rounds: list[dict[str, Any]] = []
            for sid, session in sessions.items():
                if not isinstance(session, dict):
                    continue
                card = session.get("current_card")
                stage = session.get("performer_stage")
                rounds.extend(DashboardStore._annotate_clarifications(
                    list(session.get("card_clarifications") or []),
                    card if isinstance(card, dict) else {}, None,
                    card_id=str(sid), stage=stage if isinstance(stage, str) else "",
                ))
            return rounds
        return DashboardStore._annotate_clarifications(
            list(snapshot.card_clarifications) if snapshot else [], card_dict, snapshot,
        )

    @staticmethod
    def _annotate_clarifications(
        rounds: list[Any],
        card_dict: dict[str, Any],
        snapshot: Any,
        *,
        card_id: str | None = None,
        stage: str | None = None,
    ) -> list[dict[str, Any]]:
        """355: label each Clarification History round with its card and stage.

        Live session callers supply their own card and stage. Legacy snapshot
        callers use the top-level card fields. Existing round attribution and
        content are preserved rather than relabelled.
        """
        if not rounds:
            return []
        card_number = card_dict.get("issue_number") or (
            snapshot.active_card_issue_number if snapshot else None
        )
        card_title = str(card_dict.get("title") or (snapshot.active_card_title if snapshot else "") or "")
        if stage is None:
            stage = (snapshot.performer_stage if snapshot else None) or ""
        if card_id is None:
            card_id = snapshot.active_card_id if snapshot else None
        issue_url = str(card_dict.get("issue_url", "")) or (
            snapshot.active_card_issue_url if snapshot else None
        )
        return annotate_clarifications(rounds, {
            "card_id": card_id, "card_number": card_number, "card_title": card_title,
            "stage": stage, "issue_url": issue_url,
        })

    @staticmethod
    def _full_log_available(daemon: Any, run_id: object) -> bool:
        """132: whether this run's complete log is committed (it exists only after teardown).

        Answered from the collector's record of commits, never the disk: the snapshot path
        must not wait on a stuck volume.
        """
        collector = daemon.state.get("run_log_collector")
        if not run_id or not isinstance(collector, RunLogCollector) or not collector.enabled:
            return False
        return collector.is_committed(str(run_id))

    @staticmethod
    def _session_performer_logs(daemon: Any, stage: str, card_id: str) -> list[str]:
        """Return the stderr/stdout buffer of the service serving this card (348).

        Mirrors monitor_performer's service resolution but is strictly
        read-only: it reads the pool's existing slot rather than calling
        ``acquire()``, so rendering the dashboard can never consume a
        performer slot.

        The buffer lives on the service *instance*, and with
        ``max_concurrency > 1`` each slot holds a different instance -- so
        resolving by slot is what makes the logs belong to this card rather
        than to whichever card the primary service happened to run last.
        When the card holds no slot there is no honest answer, so this
        returns nothing rather than another card's output. The legacy
        single-service path (no slot pools at all) keeps its old behaviour.
        """
        slot_mgr = daemon.state.get("slot_manager")
        pools = getattr(slot_mgr, "pools", None)
        service: Any = None
        if isinstance(pools, dict) and pools:
            pool = pools.get(stage)
            slots = getattr(pool, "active_slots", None) or {}
            slot = slots.get(card_id)
            services = getattr(pool, "services", None) or []
            if slot is None:
                return []
            idx = getattr(slot, "service_index", 0)
            if 0 <= idx < len(services):
                service = services[idx]
        else:
            service = daemon.state.get("agent_service")
        if service is None or not hasattr(service, "get_agent_logs"):
            return []
        with contextlib.suppress(Exception):
            return list(service.get_agent_logs())
        return []

    @staticmethod
    def _serialise_session_stats(stats: Any) -> dict[str, Any] | None:
        """Convert a SessionStats dataclass to a JSON-serialisable dict, or None."""
        if stats is None:
            return None
        try:
            return {
                "title": getattr(stats, "title", None),
                "files_changed": getattr(stats, "files_changed", 0),
                "lines_added": getattr(stats, "lines_added", 0),
                "lines_removed": getattr(stats, "lines_removed", 0),
            }
        except Exception:
            return None

    @staticmethod
    def _build_role_utilization(daemon: Any) -> list[dict[str, Any]]:
        """Build per-role utilization with queued counts from active_sessions."""
        slot_mgr = daemon.state.get("slot_manager")
        if slot_mgr is None or not hasattr(slot_mgr, "utilization"):
            return []
        # Count cards in dispatching phase per performer_stage
        queued: dict[str, int] = {}
        for session in (daemon.state.get("active_sessions") or {}).values():
            if isinstance(session, dict) and session.get("phase") == "dispatching":
                stage = session.get("performer_stage", "")
                if stage:
                    queued[stage] = queued.get(stage, 0) + 1
        return slot_mgr.utilization(queued_by_stage=queued)  # type: ignore[no-any-return]

    @staticmethod
    def _build_board_summary(board_snapshot: Any) -> dict[str, int]:
        """Derive stable board column counts from state.board_snapshot."""
        snapshot = board_snapshot if isinstance(board_snapshot, dict) else {}
        columns = ("TODO", "IN_PROGRESS", "IN_REVIEW", "DONE", "BLOCKED", "BACKLOG")
        summary: dict[str, int] = {}
        for column in columns:
            value = snapshot.get(column)
            summary[column] = len(value) if isinstance(value, list) else 0
        return summary

    @staticmethod
    def _symphony_repository(sym_name: str, sym_cfg: Any, global_cfg: Any) -> tuple[str, str]:
        """139: the owner and repository a symphony works against, as the config resolves them.

        Mirrors ``SymphonyConfig.effective_config``: an override wins, then the global
        value, and the repository falls back to the symphony name. Unknown parts are "".
        """
        overrides = getattr(sym_cfg, "overrides", None)
        overrides = overrides if isinstance(overrides, dict) else {}

        def _text(value: Any) -> str:
            return value if isinstance(value, str) else ""

        # A key present in the overrides wins even when it is empty (effective_config
        # updates the global dict with the overrides). Only an empty repository then
        # falls back to the symphony name.
        org = _text(overrides["github_org"]) if "github_org" in overrides else _text(getattr(global_cfg, "github_org", ""))
        repo = (
            _text(overrides["project_name"]) if "project_name" in overrides
            else _text(getattr(global_cfg, "project_name", ""))
        )
        return org, repo or sym_name

    @staticmethod
    def _symphony_effective(sym_cfg: Any, global_cfg: Any) -> Any:
        """139: the config one symphony runs with (its effective_config), or the global one when that cannot be resolved."""
        resolve = getattr(sym_cfg, "effective_config", None)
        if global_cfg is None or not callable(resolve):
            return global_cfg
        try:
            return resolve(global_cfg)
        except (AttributeError, TypeError, ValueError):
            return global_cfg

    @staticmethod
    def _symphony_hint(effective: Any) -> str:
        """139: the card-ownership hint for one symphony's config, or "" when it cannot be read."""
        try:
            return ownership_hint(effective)
        except (AttributeError, TypeError, ValueError):
            return ""

    @staticmethod
    def _build_symphonies_data(
        daemon: Any,
        daemon_cycles: int | None = None,
        token_usage: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Build symphony state for the dashboard snapshot (spec 057).

        ``daemon_cycles`` is the daemon-wide count of full cycles. Each entry carries it, because the
        scoped view overwrites the top-level count with the symphony's own, and a symphony that was
        never reached needs the daemon count to tell "not checked yet" from "never checked".
        ``token_usage`` is the spend block; each entry takes only its own symphony's week (156).
        """
        symphony_configs = daemon.state.get("symphony_configs") or {}
        symphony_states = daemon.state.get("symphony_states") or {}
        global_cfg = daemon.state.get("config")
        symphonies_data = []
        for i, (sym_name, sym_cfg) in enumerate(symphony_configs.items()):
            sym_state = symphony_states.get(sym_name)
            last_poll_raw = getattr(sym_state, "last_poll_at", None) if sym_state else None
            cache = (daemon.state.get("env_cache") or {}).get(sym_name)
            github_org, repo = DashboardStore._symphony_repository(sym_name, sym_cfg, global_cfg)
            effective = DashboardStore._symphony_effective(sym_cfg, global_cfg)
            runtime_sessions = (getattr(sym_state, "active_sessions", None) or {}) if sym_state else {}
            counts = session_counts(runtime_sessions)
            configured = getattr(sym_cfg, "env_bootstrap_performer_id", None) is not None
            sym_entry = {
                "name": sym_name,
                "priority": i,
                "github_project_number": getattr(sym_cfg, "github_project_number", None),
                # 139: the identity line reads "GitHub Project #N · owner/repo".
                "github_org": github_org,
                "repo": repo,
                # 139: the timing and ownership this symphony runs with, so the
                # dashboard never shows another symphony's.
                "poll_interval_seconds": _poll_interval(effective),
                "daemon_cycles_completed": daemon_cycles,
                # 156: the Status column. A disabled symphony is not polled; "paused" is a card
                # the board paused, counted in cards_paused.
                "enabled": bool(getattr(sym_cfg, "enabled", True)),
                "env_status": env_status(configured=configured, cache=cache),
                # 266: the bootstrap in words (state, attempt, times, reason, running job) and its recent attempts.
                "env_bootstrap": symphony_view(
                    daemon.state, sym_name, configured=configured, now=datetime.now(UTC),
                ),
                "cards_active": counts["active"],
                "cards_queued": counts["queued"],
                "cards_paused": counts["paused"],
                "spend_week": week_spend(token_usage, sym_name),
                # 365: the Done lane says when this symphony's project archives finished items.
                "done_archive_days": symphony_done_archive_days(sym_cfg),
                "ownership_hint": DashboardStore._symphony_hint(effective),
                "idle_reason": board_idle_explanation(
                    getattr(sym_state, "board_snapshot", None),
                    getattr(sym_state, "todo_waits", None) or {}, runtime_sessions,
                ),
                "env_bootstrap_performer_id": getattr(sym_cfg, "env_bootstrap_performer_id", None),
                "bootstrap_in_flight": bool(getattr(cache, "bootstrap_in_flight", False)),
                "cache_dir_ready": bool(getattr(cache, "cache_dir_ready", False)),
                "last_bootstrap_succeeded": getattr(cache, "last_bootstrap_succeeded", None),
                "environment_assessment": coverage_summary(getattr(cache, "environment_assessment", None)),
                "environment_verification": getattr(cache, "environment_verification", None),
                # 156: clipped where the snapshot is built, so no bootstrap error reaches the page unbounded.
                "last_bootstrap_error": (
                    clip_session_error(_bootstrap_error)
                    if isinstance(_bootstrap_error := getattr(cache, "last_bootstrap_error", None), str)
                    else None
                ),
                "cycle_count": getattr(sym_state, "cycle_count", 0) if sym_state else 0,
                "error_count": getattr(sym_state, "error_count", 0) if sym_state else 0,
                # 101: the target branch's review requirement against coordinare's identity, or None before the first read.
                "merge_review": merge_review_view(sym_state),
                "last_poll_at": (
                    last_poll_raw.isoformat() if isinstance(last_poll_raw, datetime) else None
                ),
                "state": {
                    # 155: clipped again here, so a value stored before the daemon clipped it stays small too.
                    "last_error": (
                        clip_session_error(str(sym_state.last_error))
                        if sym_state is not None and isinstance(getattr(sym_state, "last_error", None), str)
                        else None
                    ),
                    "active_card": getattr(sym_state, "active_card", None) if sym_state else None,
                    "board_snapshot": getattr(sym_state, "board_snapshot", None) if sym_state else None,
                    "board_titles": getattr(sym_state, "board_titles", None) or {},
                    "board_issue_numbers": getattr(sym_state, "board_issue_numbers", None) or {},
                    "board_issue_urls": getattr(sym_state, "board_issue_urls", None) or {},
                    "board_pr_urls": getattr(sym_state, "board_pr_urls", None) or {},
                    # 149: why each card with a session is queued or blocked. The top-level
                    # field is restored to its pre-cycle value after a symphony runs, so the
                    # browser reads each board's own.
                    "session_skip_reasons": getattr(sym_state, "session_skip_reasons", None) or {},
                    # 149: why each To Do card waits, and the slots they were judged against.
                    "todo_waits": getattr(sym_state, "todo_waits", None) or {},
                    "todo_capacity": getattr(sym_state, "todo_capacity", None),
                    "active_sessions": getattr(sym_state, "active_sessions", None) or {},
                } if sym_state is not None else None,
            }
            symphonies_data.append(sym_entry)
        return symphonies_data
