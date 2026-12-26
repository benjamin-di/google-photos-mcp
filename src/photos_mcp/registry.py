"""Epoch-keyed account service registry for photos-mcp.

Holds the default account's service and one service per further account, built on first use and rebuilt
when the account's binding, identity, or connection epoch advances. Rebuilding on an epoch advance evicts
the session reader, transport, dead-generation marker, and in-memory service caches while preserving daily
budgets (including the server-wide aggregate daily cap) and the shared circuit breaker.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from typing import Any

from . import accounts
from .accounts import Account
from .cache import ThumbCache
from .client import PhotosService
from .config import ConfigError, Settings
from .connection_controls import ConnectionAdmission, publication_pending
from .connections_auth import BrowserStore
from .errors import PhotosError
from .login_client import LoginClient, LoginUnavailable, RoutedLoginClient
from .session import SessionReader
from .state import StateStore
from .transport import (
    IMAGE_CONCURRENCY,
    IMAGE_JITTER,
    IMAGE_MIN_INTERVAL,
    MEDIA_CONCURRENCY,
    UPLOAD_CONCURRENCY,
    CurlSender,
    GoogleTransport,
    Pacer,
)

log = logging.getLogger("photos")


class Accounts:
    """The default account's service, and one per further account (``accounts``), built on first use and rebuilt
    when the operator changes the account, its first sign-in binds it, or its connection epoch advances. All share
    the default account's pacers, aggregate daily cap and breaker; the default account's budgets are what the
    further accounts' shares leave."""

    def __init__(
        self,
        default: PhotosService,
        settings: Settings | None = None,
        *,
        sender_factory: Callable[..., Any] = CurlSender,
        login: LoginClient | None = None,
    ) -> None:
        self.default = default
        self.settings = settings  # None: one account only (a server built around one service)
        self.login = login
        # Explicit custody assertion: every publisher of this native account uses
        # the same durable PublicationGuard. Standalone/further accounts cannot opt in.
        self.conditional_native_account = os.environ.get("PHOTOS_CONDITIONAL_NATIVE_ACCOUNT")
        self.account_access = None
        self.admission = None
        if settings is not None:
            folder = settings.state_dir / "connections"
            marker = settings.state_dir / "connections-controls-initialized"
            if (
                os.environ.get("CONNECTIONS_REQUIRE_CONTROLS", "0") != "0"
                or folder.exists()
                or folder.is_symlink()
                or marker.exists()
                or marker.is_symlink()
            ):
                access = BrowserStore(folder)
                self.account_access = lambda account: (
                    not access.control(account)[1] and not publication_pending(access, account)
                )
                self.admission = ConnectionAdmission(access)
        self._sender_factory = sender_factory
        transport = getattr(default, "_t", None)
        self.pacer = getattr(transport, "pacer", None) or Pacer()
        self.image_pacer = getattr(transport, "image_pacer", None) or Pacer(
            concurrency=IMAGE_CONCURRENCY, min_interval=IMAGE_MIN_INTERVAL, jitter=IMAGE_JITTER
        )
        self.upload_pacer = getattr(transport, "upload_pacer", None) or Pacer(concurrency=UPLOAD_CONCURRENCY)
        self.media_pacer = getattr(transport, "media_pacer", None) or Pacer(concurrency=MEDIA_CONCURRENCY)
        self._default_epoch: str | None = self._epoch(settings.default_account) if settings is not None else None
        if self._default_epoch is not None and hasattr(default, "state") and hasattr(default.state, "sync_epoch"):
            default.state.sync_epoch(self._default_epoch)
        if settings is not None and hasattr(default, "state") and hasattr(default.state, "seed_server_budget"):
            peer_dirs = [settings.state_dir / accounts.ACCOUNTS_DIR / name for name in accounts.shares(settings)]
            default.state.seed_server_budget(peer_dirs)
        self._others: dict[str, tuple[tuple[str | None, int, str | None], PhotosService]] = {}
        self._lock = threading.Lock()

    def account_count(self) -> int:
        if self.settings is None:
            return 1
        return 1 + len(accounts.shares(self.settings))

    @classmethod
    def from_settings(
        cls, settings: Settings, *, login: LoginClient | None = None, sender_factory: Callable[..., Any] = CurlSender
    ) -> Accounts:
        if login is None and settings.login_url and settings.login_token:
            if not settings.default_login_url:
                raise ConfigError("Hosted connections require PHOTOS_DEFAULT_LOGIN_URL for the native default account")
            login = LoginClient(settings.login_url, settings.login_token)
            if settings.default_login_url:
                login = RoutedLoginClient(
                    login, LoginClient(settings.default_login_url, settings.login_token), settings.default_account
                )
        account = accounts.default(settings)
        state = StateStore(
            settings.state_dir,
            rpc_budget=account.rpc_budget,
            thumb_budget=account.thumb_budget,
            server_rpc_budget=settings.daily_rpc_budget,
            server_thumb_budget=settings.daily_thumb_budget,
            budget_tz=settings.budget_tz,
            write_budget=settings.daily_write_budget,
        )
        transport = GoogleTransport(
            SessionReader(settings.session_dir),
            state,
            expected_email=settings.expected_email,
            sender_factory=sender_factory,
        )
        service = PhotosService(
            transport,
            ThumbCache(settings.cache_dir, settings.cache_max_bytes),
            account=account,
            sign_in_links=settings.connect_enabled,
        )
        return cls(service, settings, sender_factory=sender_factory, login=login)

    def _epoch(self, account_id: str) -> str | None:
        return self.admission.store.control(account_id)[0] if self.admission is not None else None

    def get(self, account_id: str | None) -> PhotosService:
        """The service of ``account_id`` (None: the default account). Unknown accounts are account_not_connected."""
        settings = self.settings
        if self.account_access is not None and not self.account_access(account_id or settings.default_account):
            raise PhotosError("connection_disconnected", log_detail="connection suspended")
        if settings is None:
            if account_id is not None:
                raise PhotosError("account_not_connected", log_detail="a one-account server")
            return self.default
        shares = accounts.shares(settings)
        rest = accounts.default(settings, shares)
        self.default.state.set_budgets(rpc_budget=rest.rpc_budget, thumb_budget=rest.thumb_budget)
        if account_id is None or account_id == settings.default_account:
            epoch = self._epoch(settings.default_account)
            with self._lock:
                if epoch is not None:
                    if self._default_epoch is None:
                        self._default_epoch = epoch
                        changed = (
                            self.default.state.sync_epoch(epoch)
                            if hasattr(self.default, "state") and hasattr(self.default.state, "sync_epoch")
                            else False
                        )
                        if changed:
                            self.default = self._rebuild_default(settings, rest, epoch)
                    elif epoch != self._default_epoch:
                        self.default = self._rebuild_default(settings, rest, epoch)
                        self._default_epoch = epoch
                return self.default
        try:
            account = accounts.load(settings, account_id)  # account_not_connected when unknown
            if account.email is None and accounts.bind_from_keeper(settings, account):
                log.info("account %s bound to the address its sign-in proved", account_id)
                account = accounts.load(settings, account_id)
        except PhotosError:
            with self._lock:
                self._others.pop(account_id, None)  # removed: a later account of that name starts afresh
            raise
        epoch = self._epoch(account_id)
        cache_key = (account.email, account.created_at, epoch)
        with self._lock:
            cached = self._others.get(account_id)
            if cached is not None and cached[0] == cache_key:
                cached[1].state.set_budgets(rpc_budget=account.rpc_budget, thumb_budget=account.thumb_budget)
                return cached[1]
            existing_state: StateStore | None = None
            if cached is not None and cached[0][:2] == (account.email, account.created_at):
                # Same bound account on a new connection epoch: preserve daily budgets and shared breaker,
                # but clear any dead-generation marker and rebuild session/transport/service caches.
                existing_state = cached[1].state
                existing_state.set_budgets(rpc_budget=account.rpc_budget, thumb_budget=account.thumb_budget)
                existing_state.clear_dead()
            service = self._build(settings, account, state=existing_state, epoch=epoch)
            self._others[account_id] = (cache_key, service)
            return service

    def operation(self, account_id):
        account = account_id or (self.settings.default_account if self.settings else None)
        return self.admission.operation(account) if self.admission else contextlib.nullcontext()

    def revision(self, account_id):
        account = account_id or (self.settings.default_account if self.settings else None)
        return self.admission.store.control(account) if self.admission else None

    def run(self, account_id, operation, *, expected_connection=None, connection_listing=False):
        settings = self.settings
        account = account_id or (settings.default_account if settings else None)
        # Further-account and standalone exporters do not share the native publication fence.
        supported = (
            self.admission is not None
            and settings is not None
            and account == settings.default_account
            and account == self.conditional_native_account
            and bool(settings.default_login_url)
            and self.admission.store.adopted(account)
            and self.admission.store.control(account)[0] != "initial"
        )
        if expected_connection is not None and not supported:
            raise PhotosError("connection_changed")
        if supported and (connection_listing or expected_connection is not None):
            scope = str(settings.session_dir) + "\0" + (settings.expected_email or "")
            try:
                with self.admission.bound_operation(account, scope, expected_connection) as token:
                    # Concurrent unbound calls must not relabel old cached pages.
                    service = self.get(account_id).fresh_view(connection_binding=token)
                    result = operation(service)
                    return {**result, "connection_epoch": token}
            except sqlite3.OperationalError:
                raise PhotosError("busy", log_detail="connection control database unavailable") from None
        with self.operation(account_id):
            return operation(self.get(account_id))

    def _rebuild_default(self, settings: Settings, account: Account, epoch: str | None) -> PhotosService:
        state = self.default.state
        state.set_budgets(rpc_budget=account.rpc_budget, thumb_budget=account.thumb_budget)
        state.clear_dead()
        state.sync_epoch(epoch)
        old_transport = getattr(self.default, "_t", None)
        if not isinstance(old_transport, GoogleTransport):
            return self.default.fresh_view() if hasattr(self.default, "fresh_view") else self.default
        session_dir = getattr(getattr(old_transport, "reader", None), "directory", settings.session_dir)
        sender_factory = getattr(old_transport, "_sender_factory", self._sender_factory)
        expected_email = getattr(old_transport, "expected_email", settings.expected_email)
        transport = GoogleTransport(
            SessionReader(session_dir),
            state,
            expected_email=expected_email,
            sender_factory=sender_factory,
            pacer=self.pacer,
            image_pacer=self.image_pacer,
            upload_pacer=self.upload_pacer,
            media_pacer=self.media_pacer,
        )
        cache = getattr(self.default, "_cache", None) or ThumbCache(settings.cache_dir, settings.cache_max_bytes)
        return PhotosService(transport, cache, account=account, sign_in_links=settings.connect_enabled)

    def _build(
        self,
        settings: Settings,
        account: Account,
        *,
        state: StateStore | None = None,
        epoch: str | None = None,
    ) -> PhotosService:
        if state is None:
            state = StateStore(
                account.state_dir,
                rpc_budget=account.rpc_budget,
                thumb_budget=account.thumb_budget,
                budget_tz=settings.budget_tz,
                breaker=self.default.state,
                aggregate=self.default.state,
                write_budget=settings.daily_write_budget,
            )
        state.sync_epoch(epoch)
        transport = GoogleTransport(
            SessionReader(account.session_dir, missing_code="not_signed_in"),
            state,
            expected_email=account.email,
            sender_factory=self._sender_factory,
            pacer=self.pacer,
            image_pacer=self.image_pacer,
            upload_pacer=self.upload_pacer,
            media_pacer=self.media_pacer,
            on_dead=lambda _generation, _code: self._ask_keeper(account.id),
        )
        cache = ThumbCache(account.state_dir / "cache", settings.cache_max_bytes)
        return PhotosService(transport, cache, account=account, sign_in_links=settings.connect_enabled)

    def _ask_keeper(self, account_id: str) -> None:
        """Google ended a linked account's generation: ask the login service to look at its browser now, so the
        person hears not_signed_in (and gets a link) soon instead of after the next hourly refresh."""
        login = self.login
        if login is None:
            return

        def ask() -> None:
            try:
                login.refresh(account_id)
            except LoginUnavailable:
                log.warning("the login service did not take a refresh for account %s", account_id)

        threading.Thread(target=ask, daemon=True).start()
