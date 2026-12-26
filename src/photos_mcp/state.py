"""State that survives restarts, in ``PHOTOS_STATE_DIR/state.json``: breaker, daily budgets,
the generation known to be dead, and the last error. Written atomically on every change.

With several accounts (``accounts``) each has its own store for its budgets, dead generation
and last error, while the breaker stays in the default account's store (``breaker=``): Google's
pushback is about this server's traffic, whichever account caused it."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from .errors import PhotosError

log = logging.getLogger(__name__)

BREAKER_STEPS = (30 * 60, 2 * 3600, 8 * 3600)
# A block within this long after the previous breaker closed escalates to the next step.
ESCALATE_WINDOW = 24 * 3600


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds") if ts else None


class StateStore:
    def __init__(
        self,
        state_dir: Path,
        *,
        rpc_budget: int,
        thumb_budget: int,
        budget_tz: tzinfo = UTC,
        clock: Callable[[], float] = time.time,
        breaker: StateStore | None = None,
        aggregate: StateStore | None = None,
        server_rpc_budget: int | None = None,
        server_thumb_budget: int | None = None,
        write_budget: int = 500,
    ) -> None:
        self.path = Path(state_dir) / "state.json"
        # Another store that owns the breaker (the default account's), or None: this one does.
        self._breaker_store = breaker
        # Another store that owns the server-wide daily aggregate cap (the default account's), or None.
        self._aggregate_store = aggregate
        self.rpc_budget = rpc_budget
        self.thumb_budget = thumb_budget
        self.server_rpc_budget = server_rpc_budget
        self.server_thumb_budget = server_thumb_budget
        # Album changes a day (items added or removed, albums created): each account's own, never split.
        self.write_budget = write_budget
        # Daily budgets reset at midnight in this zone (PHOTOS_BUDGET_TZ).
        self.budget_tz = budget_tz
        self._clock = clock
        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._load()

    # -- persistence --------------------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("state.json unreadable (%s); starting from defaults", type(exc).__name__)
        return {}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w") as handle:
                    json.dump(self._data, handle, separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError as exc:
            # The in-memory state still applies; only persistence across restarts is lost.
            log.error("could not persist state.json (%s)", type(exc).__name__)

    # -- budgets ------------------------------------------------------------------------

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock(), self.budget_tz).date().isoformat()

    def _next_reset(self) -> float:
        today = datetime.fromtimestamp(self._clock(), self.budget_tz).date()
        midnight = datetime.combine(today + timedelta(days=1), datetime.min.time(), self.budget_tz)
        return midnight.timestamp()

    def _budget(self) -> dict[str, Any]:
        budget = self._data.get("budget")
        today = self._today()
        if not isinstance(budget, dict) or budget.get("day") != today:
            budget = {"day": today, "rpc": 0, "thumb": 0, "write": 0}
            self._data["budget"] = budget
        return budget

    def _server_budget(self) -> dict[str, Any]:
        budget = self._data.get("server_budget")
        today = self._today()
        if not isinstance(budget, dict) or budget.get("day") != today:
            own = self._budget()
            already_seeded = bool(
                self._data.get("server_budget_seeded") or (isinstance(budget, dict) and budget.get("seeded"))
            )
            budget = {
                "day": today,
                "rpc": int(own.get("rpc") or 0),
                "thumb": int(own.get("thumb") or 0),
            }
            if already_seeded:
                budget["seeded"] = True
            self._data["server_budget"] = budget
        return budget

    def seed_server_budget(self, peer_state_dirs: list[Path]) -> None:
        """Import today's pre-existing spend from peer account state.json files once when
        initializing aggregate server budgets after an upgrade."""
        with self._lock:
            if self.server_rpc_budget is None and self.server_thumb_budget is None:
                return
            if self._data.get("server_budget_seeded"):
                return
            today = self._today()
            existing = self._data.get("server_budget")
            if isinstance(existing, dict) and existing.get("seeded"):
                self._data["server_budget_seeded"] = True
                self._save()
                return
            budget = self._server_budget()
            if budget.get("seeded"):
                self._data["server_budget_seeded"] = True
                self._save()
                return
            extra_rpc = 0
            extra_thumb = 0
            for directory in peer_state_dirs:
                peer_file = Path(directory) / "state.json"
                if peer_file == self.path:
                    continue
                try:
                    raw = json.loads(peer_file.read_text())
                except (OSError, ValueError):
                    continue
                if not isinstance(raw, dict):
                    continue
                peer_budget = raw.get("budget")
                if isinstance(peer_budget, dict) and peer_budget.get("day") == today:
                    rpc_used = peer_budget.get("rpc")
                    thumb_used = peer_budget.get("thumb")
                    if isinstance(rpc_used, int) and not isinstance(rpc_used, bool) and rpc_used > 0:
                        extra_rpc += rpc_used
                    if isinstance(thumb_used, int) and not isinstance(thumb_used, bool) and thumb_used > 0:
                        extra_thumb += thumb_used
            budget["rpc"] = int(budget.get("rpc") or 0) + extra_rpc
            budget["thumb"] = int(budget.get("thumb") or 0) + extra_thumb
            budget["seeded"] = True
            self._data["server_budget_seeded"] = True
            self._save()

    def set_budgets(self, *, rpc_budget: int, thumb_budget: int) -> None:
        """New daily limits (an account's share changed); what was spent today still counts."""
        with self._lock:
            self.rpc_budget, self.thumb_budget = rpc_budget, thumb_budget

    def set_server_budgets(self, *, rpc_budget: int | None, thumb_budget: int | None) -> None:
        """New server-wide daily aggregate caps for rpc and thumb."""
        with self._lock:
            self.server_rpc_budget, self.server_thumb_budget = rpc_budget, thumb_budget

    def take_server(self, kind: str, count: int = 1) -> None:
        """Spend ``count`` units of the server-wide daily ``rpc`` or ``thumb`` cap."""
        if kind not in ("rpc", "thumb"):
            return
        with self._lock:
            limit = self.server_rpc_budget if kind == "rpc" else self.server_thumb_budget
            if limit is None:
                return
            budget = self._server_budget()
            used = int(budget.get(kind) or 0)
            if used + count > limit:
                raise PhotosError("budget_exhausted", log_detail=f"server {kind} budget {limit} spent")
            budget[kind] = used + count
            self._save()

    def server_left(self, kind: str) -> int | None:
        if kind not in ("rpc", "thumb"):
            return None
        if self._aggregate_store is not None:
            return self._aggregate_store.server_left(kind)
        with self._lock:
            limit = self.server_rpc_budget if kind == "rpc" else self.server_thumb_budget
            if limit is None:
                return None
            budget = self._server_budget()
            return max(0, limit - int(budget.get(kind) or 0))

    def take(self, kind: str, count: int = 1) -> None:
        """Spend ``count`` units of the ``rpc``, ``thumb`` or ``write`` budget, or raise budget_exhausted."""
        with self._lock:
            limit = {"rpc": self.rpc_budget, "thumb": self.thumb_budget, "write": self.write_budget}[kind]
            budget = self._budget()
            used = int(budget.get(kind) or 0)
            if used + count > limit:
                if kind == "write" and limit == 0:
                    raise PhotosError(
                        "budget_exhausted",
                        log_detail="write budget disabled (0)",
                        reason="writes_disabled",
                    )
                raise PhotosError("budget_exhausted", log_detail=f"{kind} budget {limit} spent")
            if kind in ("rpc", "thumb"):
                if self._aggregate_store is not None:
                    self._aggregate_store.take_server(kind, count)
                else:
                    server_limit = self.server_rpc_budget if kind == "rpc" else self.server_thumb_budget
                    if server_limit is not None:
                        server_budget = self._server_budget()
                        server_used = int(server_budget.get(kind) or 0)
                        if server_used + count > server_limit:
                            raise PhotosError(
                                "budget_exhausted", log_detail=f"server {kind} budget {server_limit} spent"
                            )
                        server_budget[kind] = server_used + count
            budget[kind] = used + count
            self._save()

    # -- breaker ------------------------------------------------------------------------

    def check_breaker(self) -> None:
        if self._breaker_store is not None:
            return self._breaker_store.check_breaker()
        with self._lock:
            breaker = self._data.get("breaker") or {}
            until = breaker.get("until") or 0
            if until > self._clock():
                raise PhotosError("blocked", log_detail="breaker open")

    def trip_breaker(self) -> float:
        """Open the breaker after Google pushed back; returns when it closes."""
        if self._breaker_store is not None:
            return self._breaker_store.trip_breaker()
        now = self._clock()
        with self._lock:
            breaker = self._data.get("breaker") or {}
            level = int(breaker.get("level") or 0)
            previous_until = breaker.get("until") or 0
            if previous_until > now:
                return float(previous_until)  # already open
            level = min(level + 1, len(BREAKER_STEPS)) if now - previous_until < ESCALATE_WINDOW else 1
            until = now + BREAKER_STEPS[level - 1]
            self._data["breaker"] = {"level": level, "until": until, "tripped_at": now}
            self._save()
            log.warning("breaker open for %d s (level %d)", BREAKER_STEPS[level - 1], level)
            return until

    # -- dead generations ---------------------------------------------------------------

    def mark_dead(self, generation: int, code: str) -> None:
        with self._lock:
            self._data["dead"] = {"generation": generation, "code": code, "at": self._clock()}
            self._save()

    def dead_code(self, generation: int) -> str | None:
        """The error a generation died with, if Google already rejected it (no re-hit)."""
        with self._lock:
            dead = self._data.get("dead") or {}
            if isinstance(dead.get("generation"), int) and dead["generation"] >= generation:
                return str(dead.get("code") or "session_expired")
            return None

    def clear_dead(self) -> None:
        """Clear any dead-generation marker (e.g. when a connection epoch advances)."""
        with self._lock:
            if self._data.pop("dead", None) is not None:
                self._save()

    def sync_epoch(self, epoch: str | None) -> bool:
        """Record the active connection epoch; when it advances, clear any dead-generation marker
        from the previous connection while preserving daily budgets and breaker state."""
        if epoch is None:
            return False
        with self._lock:
            previous = self._data.get("epoch")
            if previous == epoch:
                return False
            self._data["epoch"] = epoch
            changed = previous is not None
            if changed:
                self._data.pop("dead", None)
            self._save()
            return changed

    # -- last error ---------------------------------------------------------------------

    def audit(self, entry: dict[str, Any]) -> None:
        """One line per album change in ``audit.jsonl`` beside state.json (ids and counts, never content)."""
        line = json.dumps({"at": _iso(self._clock()), **entry}, separators=(",", ":"))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.parent / "audit.jsonl", "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            log.error("could not append to audit.jsonl (%s)", type(exc).__name__)

    def record_error(self, code: str) -> None:
        with self._lock:
            self._data["last_error"] = {"code": code, "at": self._clock()}
            self._save()

    # -- status -------------------------------------------------------------------------

    def _breaker(self) -> dict[str, Any]:
        if self._breaker_store is not None:
            with self._breaker_store._lock:
                return dict(self._breaker_store._data.get("breaker") or {})
        return dict(self._data.get("breaker") or {})

    def describe(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            budget = dict(self._budget())
            breaker = self._breaker()
            until = breaker.get("until") or 0
            last = self._data.get("last_error") or {}
            dead = self._data.get("dead") or {}
            rpc_left = max(0, self.rpc_budget - int(budget.get("rpc") or 0))
            thumb_left = max(0, self.thumb_budget - int(budget.get("thumb") or 0))
            server_rpc_left = self.server_left("rpc")
            server_thumb_left = self.server_left("thumb")
            if server_rpc_left is not None:
                rpc_left = min(rpc_left, server_rpc_left)
            if server_thumb_left is not None:
                thumb_left = min(thumb_left, server_thumb_left)
            return {
                "breaker": {
                    "open": until > now,
                    "closes_at": _iso(until) if until > now else None,
                    "level": breaker.get("level") or 0,
                },
                "budgets": {
                    "day": budget["day"],
                    "timezone": str(self.budget_tz),
                    "resets_at": _iso(self._next_reset()),
                    "rpc_left": rpc_left,
                    "rpc_daily": self.rpc_budget,
                    "thumb_left": thumb_left,
                    "thumb_daily": self.thumb_budget,
                    "write_left": max(0, self.write_budget - int(budget.get("write") or 0)),
                    "write_daily": self.write_budget,
                },
                "last_error": {"code": last.get("code"), "at": _iso(last.get("at"))} if last else None,
                "dead_generation": dead.get("generation"),
            }
