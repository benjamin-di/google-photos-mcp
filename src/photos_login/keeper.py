"""The keeper: every hour, each signed-in account's browser profile opens Google Photos once and writes a fresh
snapshot, so Google's rotating cookies stay current (README "Signing in with a link").

Only the browser decides that a session ended (as for the CLI exporter), and only on evidence seen twice in a row,
10 minutes apart: Google's sign-in page, its signed-out page, or a request to prove it is them again. Then the
snapshot is withdrawn (photos-mcp answers not_signed_in, and the person gets a new link). Another Google account in
the profile withdraws it at once. Anything else (an account notice, a slow page, a network error) keeps the
snapshot and tries again after 10 minutes. The keeper never signs in: it holds no password and types nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from signin_window.sessions import refresh_due

from photos_mcp.connection_controls import ConnectionAdmission, ConnectionSuspended, PublicationGuard
from photos_mcp.errors import PhotosError
from photos_mcp.session_export import ExportError, published_generation, unpublish

from . import window
from .profiles import ERROR, SIGNED_IN, SIGNED_OUT, Paths

log = logging.getLogger("photos-login")

EVERY = 3600  # seconds between refreshes of a signed-in account
RETRY = 600  # after a failed refresh
REQUEST_GAP = 300  # an early refresh (photos-mcp saw Google end a generation) at most this often
POLL = 60
LOCK_WAIT = 5  # a refresh waits this long for a sign-in window's browser, then tries next round
DISPLAY = ":80"
SIGNED_OUT_CODES = frozenset({"signed_out", "challenge"})  # withdrawn when seen on two refreshes in a row
ENDED_AT_ONCE = frozenset({"account_mismatch"})  # another Google account: the profile no longer serves this one

# (profile, session_dir, env, email, min_generation) -> export result
Refresher = Callable[..., dict[str, Any]]


def _write_private_bytes(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _seal_legacy_meta(target_dir: Path) -> None:
    """Ensure no legacy meta.json (without cookies_sha256) remains on disk before cookies.txt is
    replaced: seal it in place with the existing cookies.txt digest when possible, withdraw an
    orphaned/corrupt legacy meta.json when cookies.txt is absent, and fail closed on I/O errors."""
    meta_path, cookies_path = target_dir / "meta.json", target_dir / "cookies.txt"
    try:
        raw_meta = meta_path.read_bytes()
    except FileNotFoundError:
        return
    try:
        existing = json.loads(raw_meta.decode("utf-8"))
    except ValueError:
        meta_path.unlink(missing_ok=True)
        return
    if not isinstance(existing, dict):
        meta_path.unlink(missing_ok=True)
        return
    digest = existing.get("cookies_sha256")
    if isinstance(digest, str) and digest:
        return
    try:
        old_cookies = cookies_path.read_bytes()
    except FileNotFoundError:
        meta_path.unlink(missing_ok=True)
        return
    sealed = {**existing, "cookies_sha256": hashlib.sha256(old_cookies).hexdigest()}
    _write_private_bytes(meta_path, (json.dumps(sealed, indent=2) + "\n").encode("utf-8"))


def publish_staged(staging_dir: Path, target_dir: Path) -> None:
    """Publish a staged cookies.txt/meta.json pair atomically into target_dir (cookies first, meta last)."""
    cookies_path, meta_path = staging_dir / "cookies.txt", staging_dir / "meta.json"
    if not (cookies_path.is_file() and meta_path.is_file()):
        raise RuntimeError("staged snapshot is incomplete")
    cookies_bytes = cookies_path.read_bytes()
    meta_bytes = meta_path.read_bytes()
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _seal_legacy_meta(target_dir)
    _write_private_bytes(target_dir / "cookies.txt", cookies_bytes)
    _write_private_bytes(target_dir / "meta.json", meta_bytes)


class Keeper:
    def __init__(
        self,
        paths: Paths,
        browser_lock: threading.Lock,
        *,
        every: int = EVERY,
        retry: int = RETRY,
        xvfb: str = "Xvfb",
        refresher: Refresher | None = None,
        clock: Callable[[], float] = time.time,
        deployment=None,
        controls=None,
    ) -> None:
        self.deployment, self.controls = deployment, controls
        self.paths, self.browser_lock = paths, browser_lock
        self.every, self.retry = every, retry
        self.xvfb = xvfb
        self._refresher = refresher or self._refresh
        self._clock = clock
        self._requested: set[str] = set()
        self._lock = threading.Lock()

    def request(self, account: str) -> bool:
        """Refresh this account soon (not before REQUEST_GAP since its last look). False when it is not kept."""
        if account not in self.paths.kept():
            return False
        with self._lock:
            self._requested.add(account)
        return True

    def due(self, account: str) -> bool:
        data = self.paths.keeper(account) or {}
        checked = data.get("checked_at")
        if isinstance(checked, bool) or not isinstance(checked, int | float) or not math.isfinite(checked):
            return True
        with self._lock:
            requested = account in self._requested
        return refresh_due(
            checked,
            now=self._clock(),
            interval=self.retry if data.get("state") == ERROR else self.every,
            requested=requested,
            request_gap=REQUEST_GAP,
        )

    def round(self) -> None:
        for account in self.paths.kept():
            try:
                if self.due(account):
                    self.refresh_one(account)
            except Exception as exc:
                log.error("keeper: account %s round failed (%s)", account, type(exc).__name__)

    def refresh_one(self, account: str) -> str | None:
        from photos_mcp.deployment import Busy

        if self.deployment is None:
            return self._refresh_one(account)
        try:
            with self.deployment.work():
                return self._refresh_one(account)
        except Busy:
            return None

    def _refresh_one(self, account: str) -> str | None:
        """One refresh; returns the keeper state written, or None when the browser was busy (next round)."""
        if not self.browser_lock.acquire(timeout=LOCK_WAIT):
            return None
        try:
            # Re-read after waiting: forget or a window may have replaced the state.
            if self.controls is None:
                return self._refresh_locked(account)
            with ConnectionAdmission(self.controls).operation(account):
                guard = PublicationGuard(self.controls, account)
                epoch = guard.require_active()
                return self._refresh_locked(account, guard=guard, epoch=epoch)
        except ConnectionSuspended:
            return None
        except PhotosError as exc:
            if exc.code == "connection_disconnected":
                return None
            raise
        finally:
            self.browser_lock.release()

    def _refresh_locked(self, account, *, guard=None, epoch=None):
        from contextlib import nullcontext

        data = self.paths.keeper(account) or {}
        email = data.get("email")
        if data.get("state") not in (SIGNED_IN, ERROR) or not isinstance(email, str):
            return None
        with self._lock:
            self._requested.discard(account)
        staging_base: Path | None = None
        staging_root: Path | None = None
        min_gen = max(self.paths.generation(account), published_generation(self.paths.session(account)))
        try:
            try:
                self.paths.sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
                (self.paths.sessions / ".staging").mkdir(mode=0o700, exist_ok=True)
                staging_base = self.paths.staging(account)
                staging_base.mkdir(mode=0o700, exist_ok=True)
                staging_root = Path(tempfile.mkdtemp(prefix="run-", dir=staging_base))
                staging_dir = staging_root / account
                result = self._refresher(
                    profile=self.paths.profile(account),
                    session_dir=staging_dir,
                    email=email,
                    min_generation=min_gen,
                )
                state, error, generation = SIGNED_IN, None, int(result["generation"])
            except ExportError as exc:
                seen_before = data.get("state") == ERROR and data.get("error") in SIGNED_OUT_CODES
                state = (
                    SIGNED_OUT if exc.code in ENDED_AT_ONCE or (exc.code in SIGNED_OUT_CODES and seen_before) else ERROR
                )
                error, generation = exc.code, None
            except Exception as exc:
                state, error, generation = ERROR, "failed", None
                log.error("keeper: account %s crashed (%s)", account, type(exc).__name__)
            # Keep success, errors and withdrawal inside the browser lock and epoch fence.
            # A disconnect may already have rotated the epoch while this refresh ran.
            if state == SIGNED_IN:
                boundary = guard.snapshot(epoch) if guard else nullcontext()
                try:
                    with boundary:
                        publish_staged(staging_dir, self.paths.session(account))
                        self.paths.record(account, state, generation=generation, error=error, clock=self._clock)
                except ConnectionSuspended:
                    raise
                except Exception as exc:
                    state, error, generation = ERROR, "failed", None
                    log.error("keeper: account %s publish failed (%s)", account, type(exc).__name__)
                    status_boundary = guard.status(epoch) if guard else nullcontext()
                    try:
                        with status_boundary:
                            self.paths.record(account, state, generation=generation, error=error, clock=self._clock)
                    except ConnectionSuspended:
                        raise
                    except Exception as rec_exc:
                        log.error("keeper: account %s status record failed (%s)", account, type(rec_exc).__name__)
            else:
                boundary = guard.status(epoch) if guard else nullcontext()
                try:
                    with boundary:
                        if state == SIGNED_OUT:
                            unpublish(self.paths.session(account))
                        self.paths.record(account, state, generation=generation, error=error, clock=self._clock)
                except ConnectionSuspended:
                    raise
                except Exception as exc:
                    state = ERROR
                    log.error("keeper: account %s status update failed (%s)", account, type(exc).__name__)
            log.info("keeper: account %s checked (%s)", account, state)
            return state
        finally:
            if staging_root is not None:
                shutil.rmtree(staging_root, ignore_errors=True)
            if staging_base is not None:
                with contextlib.suppress(OSError):
                    staging_base.rmdir()

    def _refresh(self, *, profile, session_dir, email, min_generation) -> dict[str, Any]:  # type: ignore[no-untyped-def]
        width, height = window.LAYOUTS["desktop"]
        display = subprocess.Popen(
            [self.xvfb, DISPLAY, "-screen", "0", f"{width}x{height}x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.8)
            if display.poll() is not None:
                raise ExportError("the virtual display did not start", "failed")
            return window.refresh(
                profile=profile,
                session_dir=session_dir,
                env={**os.environ, "DISPLAY": DISPLAY},
                email=email,
                min_generation=min_generation,
            )
        finally:
            display.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                display.wait(timeout=5)

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.round()
            except Exception as exc:  # listing the accounts failed; try again next round
                log.error("keeper round crashed: %s", type(exc).__name__)
            stop.wait(POLL)
