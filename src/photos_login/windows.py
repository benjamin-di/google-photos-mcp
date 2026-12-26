"""Sign-in windows (signin-window's service): one virtual display, one remote-desktop server on loopback and the
account's own browser profile, in which ``SignIn`` (the runner) shows Google's sign-in page.

States: ``starting`` (checking whether the profile is still signed in) -> ``waiting`` (Google's sign-in page is up;
the person is signing in; the only state with a live view) -> ``saving`` (signed in; the snapshot is being written) ->
``connected``; or ``wrong_account`` / ``in_use`` (signed in as a Google account this account may not use: the
profile is wiped), ``empty_library``, ``busy`` (the browser stayed in use), ``failed`` (also when the profile showed
something nobody may watch, such as a signed-in account's notice), ``expired`` or ``cancelled``. A cancel once the
window is ``saving`` changes nothing: the sign-in is finished and kept. Ended windows stay readable for a while so
photos-mcp sees how they ended.

Only one browser runs at a time (the service's lock, shared with the keeper): a window waits for a refresh to
finish. Each window has its own view token, which only the caller that started it gets.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from signin_window.service import Window

from photos_mcp.connection_controls import ConnectionSuspended, PublicationGuard
from photos_mcp.session_export import ExportError, published_generation

from . import window
from .keeper import publish_staged
from .profiles import ERROR, SIGNED_IN, Paths

log = logging.getLogger("photos-login")


@contextlib.contextmanager
def _attempt_fence(controls, account: str, epoch: str):
    """Fence a sign-in publication to its attempt epoch without prematurely opening admission."""
    guard = PublicationGuard(controls, account)
    with controls.db() as db:
        db.execute("BEGIN IMMEDIATE")
        guard._check_epoch(db, epoch, allow_suspended=True)
        yield


class SignIn:
    """The runner: Google's sign-in in the account's own profile, on the window's display. A plain function (the
    browser library is synchronous), so it runs in a thread and stops when ``window.cancelled`` is set."""

    def __init__(self, paths: Paths, *, require_policy: bool = True,
                 sign_in: Callable[..., dict[str, Any]] = window.sign_in,
                 controls=None) -> None:  # fmt: skip
        # Without the managed Chromium policy no window opens (window.py): it keeps the window from reaching the
        # profiles and snapshots of every other account here. Only tests turn this off.
        self.paths, self.require_policy, self._sign_in = paths, require_policy, sign_in
        self.controls = controls

    def _controls(self):
        if self.controls is not None:
            return self.controls
        controls_dir = os.environ.get("PHOTOS_CONNECTIONS_CONTROLS_DIR")
        if not controls_dir:
            return None
        from photos_mcp.connections_auth import BrowserStore

        self.controls = BrowserStore(Path(controls_dir), track_location=False, require_existing=True)
        return self.controls

    def __call__(self, login: Window) -> None:
        account = str(login.params["account"])
        login.report(account=account)
        previous = self.paths.keeper(account) or {}
        kept_before = previous.get("state") in (SIGNED_IN, ERROR)
        controls = self._controls()
        epoch: str | None = None
        if controls is not None:
            epoch = str(login.params.get("epoch") or controls.control(account)[0])
            try:
                PublicationGuard(controls, account).attempt(epoch)
            except ConnectionSuspended:
                login.finish("failed", "connection_changed")
                return

        def on_state(state: str, host: str) -> None:
            if host:
                login.at(host)
            if state == "waiting":
                login.waiting()
            elif state == "saving":
                login.saving()

        staging_base: Path | None = None
        staging_root: Path | None = None
        min_gen = max(self.paths.generation(account), published_generation(self.paths.session(account)), 0)
        try:
            self.paths.sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
            (self.paths.sessions / ".staging").mkdir(mode=0o700, exist_ok=True)
            staging_base = self.paths.staging(account)
            staging_base.mkdir(mode=0o700, exist_ok=True)
            staging_root = Path(tempfile.mkdtemp(prefix="run-", dir=staging_base))
            staging_dir = staging_root / account
            result = self._sign_in(
                profile=self.paths.profile(account),
                session_dir=staging_dir,
                layout=login.layout,
                env=login.env(),
                email=login.params.get("email"),
                taken=list(login.params.get("taken") or []),
                min_generation=min_gen,
                cancel=login.cancelled,
                deadline=login.deadline,
                on_state=on_state,
                require_policy=self.require_policy,
            )
            email = str(result["email"])
            fence = (
                _attempt_fence(controls, account, epoch)
                if controls is not None and epoch is not None
                else contextlib.nullcontext()
            )
            with fence:
                publish_staged(staging_dir, self.paths.session(account))
                self.paths.record(account, SIGNED_IN, email=email, generation=int(result["generation"]))
            login.report(email=email)
            login.finish("connected")
        except ConnectionSuspended:
            login.finish("failed", "connection_changed")
        except window.Refused as refused:
            # Discard the refused browser identity, while preserving the last accepted snapshot for verification.
            self.paths.wipe_profile(account)
            if kept_before:
                try:
                    fence = (
                        _attempt_fence(controls, account, epoch)
                        if controls is not None and epoch is not None
                        else contextlib.nullcontext()
                    )
                    with fence:
                        self.paths.record(account, ERROR, email=previous.get("email"), error=refused.code)
                except ConnectionSuspended:
                    pass
            login.finish(refused.code)
        except window.NotViewable as exc:
            self._tidy(account, kept_before)
            login.finish("failed", exc.code)
        except window.Cancelled:
            self._tidy(account, kept_before)  # the service says cancelled or expired
        except window.WindowClosed:
            self._tidy(account, kept_before)
            login.finish("cancelled")
        except ExportError as exc:
            self._tidy(account, kept_before)
            login.finish("empty_library" if exc.code == "empty_library" else "failed", exc.code)
        except Exception as exc:
            self._tidy(account, kept_before)
            login.finish("failed", type(exc).__name__)
        finally:
            if staging_root is not None:
                shutil.rmtree(staging_root, ignore_errors=True)
            if staging_base is not None:
                with contextlib.suppress(OSError):
                    staging_base.rmdir()

    def _tidy(self, account: str, kept_before: bool) -> None:
        """A window that did not connect an account nobody keeps leaves no browser profile behind (it may hold a
        half-finished or unchecked sign-in). A kept account's profile stays: it may still be signed in."""
        if not kept_before:
            self.paths.wipe_profile(account)
